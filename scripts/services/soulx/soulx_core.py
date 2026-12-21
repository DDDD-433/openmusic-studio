"""Isolated SoulX-Singer inference core and dry-reference score builder.

Runs inside the user-installed SoulX .venv (Apache-2.0 SoulX-Singer core +
permissive G2P/DSP packages). Never invokes SoulX-Singer-Preprocess, never
downloads models at runtime, and never imports GPL packages.
"""

from __future__ import annotations

import array
import io
import json
import math
import os
import random
import re
import statistics
import struct
import sys
import tempfile
import wave
from collections.abc import Callable
from pathlib import Path
from typing import Any

SAMPLE_RATE = 24000
HOP_SIZE = 480
FRAME_RATE_HZ = SAMPLE_RATE // HOP_SIZE  # 50 Hz (20 ms per frame)
MIN_REF_DURATION_S = 1.5
MAX_REF_DURATION_S = 30.0
MAX_REFERENCE_BYTES = 32 * 1024 * 1024
MIN_SILENCE_FRAMES = 8  # 160 ms unvoiced/silent island -> <SP>
MIN_MIDI_PITCH = 24
MAX_MIDI_PITCH = 96

_EN_WORD_RE = re.compile(r"^[A-Za-z]+(?:'[A-Za-z]+)*$")
_ZH_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_PUNCT_STRIP_RE = re.compile(r"""[?.,!;:"'()\[\]{}]+""")

G2pFn = Callable[[list[str], str], list[str]]


def load_phone_set(path: Path) -> set[str]:
    """Load SoulX-Singer phone_set.json tokens."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, list):
        raise ValueError(f"Expected list in phone_set.json, got {type(data).__name__}")
    return {str(tok) for tok in data}


def validate_phone_token(token: str, phone_set: set[str]) -> str:
    """Validate a phoneme token against SoulX phone_set.json; fallback to <SP>."""
    if token in {"<SP>", "<AP>"}:
        return "<SP>"
    if token.startswith("en_"):
        parts = [part for part in token[3:].split("-") if part]
        if not parts:
            return "<SP>"
        if all(f"en_{part}" in phone_set for part in parts):
            return "en_" + "-".join(parts)
        return "<SP>"
    if token in phone_set:
        return token
    return "<SP>"


def tokenize_transcript(transcript: str, language: str) -> list[str]:
    """Split transcript into English words and/or CJK syllable characters."""
    tokens: list[str] = []
    for raw in transcript.strip().split():
        cleaned = _PUNCT_STRIP_RE.sub("", raw)
        if not cleaned or cleaned in {"<SP>", "<AP>", "-", "~"}:
            continue
        if language == "English" and _EN_WORD_RE.fullmatch(cleaned):
            tokens.append(cleaned)
            continue
        # Split CJK runs character-by-character and keep embedded ASCII words intact.
        buf = ""
        for ch in cleaned:
            if _ZH_CHAR_RE.fullmatch(ch):
                if buf and _EN_WORD_RE.fullmatch(buf):
                    tokens.append(buf)
                buf = ""
                tokens.append(ch)
            else:
                buf += ch
        if buf and _EN_WORD_RE.fullmatch(buf):
            tokens.append(buf)
    if not tokens:
        raise ValueError("Transcript produced no valid English, Mandarin, or Cantonese tokens")
    return tokens


def _hz_to_midi(hz: float) -> int:
    midi = int(round(69.0 + 12.0 * math.log2(hz / 440.0)))
    return max(MIN_MIDI_PITCH, min(MAX_MIDI_PITCH, midi))


def _active_islands(
    f0_hz: list[float],
    rms_frames: list[float],
) -> tuple[list[tuple[int, int]], float]:
    total = min(len(f0_hz), len(rms_frames))
    if total <= 0:
        raise ValueError("Dry reference audio has no frames")
    peak_rms = max(rms_frames[:total])
    if peak_rms < 5e-4:
        raise ValueError("Dry reference vocal audio is silent")
    energy_thresh = max(peak_rms * 0.04, 1e-3)

    active = [
        (rms_frames[i] >= energy_thresh) or (f0_hz[i] > 0.0)
        for i in range(total)
    ]

    # Bridge short unvoiced consonant gaps (< MIN_SILENCE_FRAMES) inside phrases.
    idx = 0
    while idx < total:
        if active[idx]:
            idx += 1
            continue
        gap_start = idx
        while idx < total and not active[idx]:
            idx += 1
        if 0 < gap_start and idx < total and (idx - gap_start) < MIN_SILENCE_FRAMES:
            for j in range(gap_start, idx):
                active[j] = True

    islands: list[tuple[int, int]] = []
    start: int | None = None
    for i, flag in enumerate(active):
        if flag and start is None:
            start = i
        elif not flag and start is not None:
            if i - start >= 2:
                islands.append((start, i))
            start = None
    if start is not None and total - start >= 2:
        islands.append((start, total))

    voiced_count = sum(1 for v in f0_hz[:total] if v > 0.0)
    if not islands or voiced_count < 3:
        raise ValueError("Dry reference vocal audio contains insufficient voiced singing")

    voiced_vals = [v for v in f0_hz[:total] if v > 0.0]
    global_median_hz = statistics.median(voiced_vals)
    return islands, global_median_hz


def align_transcript_to_prompt_meta(
    f0_hz: list[float],
    rms_frames: list[float],
    transcript: str,
    language: str,
    *,
    g2p_fn: G2pFn,
    phone_set: set[str],
    index: str = "user_reference_0",
) -> dict[str, Any]:
    """Build SoulX prompt_meta deterministically from F0/RMS and user transcript."""
    total_frames = min(len(f0_hz), len(rms_frames))
    tokens = tokenize_transcript(transcript, language)
    islands, global_median_hz = _active_islands(f0_hz[:total_frames], rms_frames[:total_frames])
    global_midi = _hz_to_midi(global_median_hz)

    island_lengths = [end - start for start, end in islands]
    total_active = sum(island_lengths)
    if total_active < len(tokens):
        # Not enough active frames for 1 frame/token; expand across whole clip.
        islands = [(0, total_frames)]
        island_lengths = [total_frames]
        total_active = total_frames
        if total_frames < len(tokens):
            raise ValueError(
                f"Dry reference ({total_frames / FRAME_RATE_HZ:.2f}s) is too short for "
                f"{len(tokens)} transcript tokens"
            )

    # Distribute tokens proportionally across active vocal islands (min 1 token if >=1 island).
    counts: list[int] = [0] * len(islands)
    if len(tokens) <= len(islands):
        # Assign tokens to the longest islands first, preserving temporal order.
        chosen = sorted(
            sorted(range(len(islands)), key=lambda i: island_lengths[i], reverse=True)[
                : len(tokens)
            ]
        )
        for i in chosen:
            counts[i] = 1
    else:
        raw_alloc = [len(tokens) * (length / total_active) for length in island_lengths]
        counts = [
            max(1, min(island_lengths[i], int(math.floor(raw_alloc[i]))))
            for i in range(len(islands))
        ]
        while sum(counts) > len(tokens):
            best = max((i for i in range(len(islands)) if counts[i] > 1), key=lambda i: counts[i])
            counts[best] -= 1
        while sum(counts) < len(tokens):
            candidates = [i for i in range(len(islands)) if counts[i] < island_lengths[i]]
            if not candidates:
                break
            best = max(candidates, key=lambda i: raw_alloc[i] - counts[i])
            counts[best] += 1

    # Build frame-aligned items with <SP> silences and word tokens.
    raw_items: list[tuple[int, int, str, int, int]] = []  # (start_f, end_f, word, pitch, type)
    cursor_f = 0
    tok_pos = 0

    for (start_f, end_f), count in zip(islands, counts, strict=True):
        if count <= 0:
            continue
        if start_f > cursor_f:
            raw_items.append((cursor_f, start_f, "<SP>", 0, 1))
        span = end_f - start_f
        for k in range(count):
            seg_s = start_f + (span * k) // count
            seg_e = start_f + (span * (k + 1)) // count
            if seg_e <= seg_s:
                seg_e = min(end_f, seg_s + 1)
            voiced_span = [v for v in f0_hz[seg_s:seg_e] if v > 0.0]
            midi = _hz_to_midi(statistics.median(voiced_span)) if voiced_span else global_midi
            raw_items.append((seg_s, seg_e, tokens[tok_pos], midi, 2))
            tok_pos += 1
        cursor_f = end_f

    if cursor_f < total_frames:
        raw_items.append((cursor_f, total_frames, "<SP>", 0, 1))

    # Merge any adjacent <SP> entries and run G2P + phone_set validation.
    merged: list[tuple[float, str, int, int]] = []
    for seg_s, seg_e, word, pitch, ntype in raw_items:
        dur_s = (seg_e - seg_s) / FRAME_RATE_HZ
        if dur_s <= 0.0:
            continue
        if merged and word == "<SP>" and merged[-1][1] == "<SP>":
            prev_d, prev_w, prev_p, prev_t = merged[-1]
            merged[-1] = (prev_d + dur_s, prev_w, prev_p, prev_t)
        else:
            merged.append((dur_s, word, pitch, ntype))

    words = [item[1] for item in merged]
    phonemes_raw = g2p_fn(words, language)
    phonemes: list[str] = []
    pitches: list[int] = []
    types: list[int] = []
    durations: list[float] = []
    for (dur_s, _word, pitch, ntype), raw_ph in zip(merged, phonemes_raw, strict=True):
        checked_ph = validate_phone_token(raw_ph, phone_set)
        durations.append(round(dur_s, 4))
        if checked_ph == "<SP>":
            phonemes.append("<SP>")
            pitches.append(0)
            types.append(1)
        else:
            phonemes.append(checked_ph)
            pitches.append(pitch)
            types.append(ntype)

    end_ms = int(round(sum(durations) * 1000.0))
    return {
        "index": index,
        "language": language,
        "time": [0, end_ms],
        "duration": " ".join(f"{d:.4f}" for d in durations),
        "text": " ".join(words),
        "phoneme": " ".join(phonemes),
        "note_pitch": " ".join(str(p) for p in pitches),
        "note_type": " ".join(str(t) for t in types),
    }


def build_target_segment_meta(
    segment: dict[str, Any],
    *,
    g2p_fn: G2pFn,
    phone_set: set[str],
) -> dict[str, Any]:
    """Convert one SoulxScoreSegment dict into DataProcessor-compatible target_meta."""
    language = str(segment.get("language", "English"))
    texts = [str(x) for x in segment["texts"]]
    durations = [float(x) for x in segment["durations_s"]]
    pitches = [int(x) for x in segment["note_pitches"]]
    types = [int(x) for x in segment["note_types"]]
    if not (len(texts) == len(durations) == len(pitches) == len(types) and texts):
        raise ValueError("Target segment arrays must be non-empty and equal length")

    phonemes_raw = g2p_fn(texts, language)
    phonemes: list[str] = []
    final_pitches: list[int] = []
    final_types: list[int] = []
    for text, pitch, ntype, raw_ph in zip(texts, pitches, types, phonemes_raw, strict=True):
        if text == "<SP>":
            phonemes.append("<SP>")
            final_pitches.append(0)
            final_types.append(1)
            continue
        checked = validate_phone_token(raw_ph, phone_set)
        if checked == "<SP>":
            phonemes.append("<SP>")
            final_pitches.append(0)
            final_types.append(1)
        else:
            phonemes.append(checked)
            final_pitches.append(pitch)
            final_types.append(ntype)

    time_ms = segment.get("time_ms") or [0, int(round(sum(durations) * 1000.0))]
    return {
        "index": str(segment.get("index", "target_0")),
        "language": language,
        "time": [int(time_ms[0]), int(time_ms[1])],
        "duration": " ".join(f"{d:.4f}" for d in durations),
        "text": " ".join(texts),
        "phoneme": " ".join(phonemes),
        "note_pitch": " ".join(str(p) for p in final_pitches),
        "note_type": " ".join(str(t) for t in final_types),
    }


def encode_pcm16_wav(samples_float: list[float] | Any, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Encode 1D mono [-1, 1] float samples as 16-bit PCM RIFF/WAVE bytes."""
    pcm = array.array("h")
    peak = max((abs(float(x)) for x in samples_float), default=0.0)
    scale = 0.99 / peak if peak > 0.99 else 1.0
    for val in samples_float:
        v = float(val) * scale
        clamped = max(-1.0, min(1.0, v))
        pcm.append(max(-32768, min(32767, int(round(clamped * 32767.0)))))
    if sys.byteorder != "little":
        pcm.byteswap()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setparams((1, 2, sample_rate, 0, "NONE", "not compressed"))
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def extract_f0_and_rms(audio_24k: Any) -> tuple[list[float], list[float]]:
    """Extract 50 Hz voiced F0 contour and RMS energy using librosa.yin (no extra weights)."""
    import librosa
    import numpy as np

    audio = np.asarray(audio_24k, dtype=np.float32).reshape(-1)
    n_frames = max(1, len(audio) // HOP_SIZE)

    rms = librosa.feature.rms(y=audio, frame_length=2048, hop_length=HOP_SIZE, center=True)[0]
    f0 = librosa.yin(
        audio,
        fmin=65.0,
        fmax=1100.0,
        sr=SAMPLE_RATE,
        frame_length=2048,
        hop_length=HOP_SIZE,
        center=True,
    )
    n_frames = min(n_frames, len(rms), len(f0))
    rms = rms[:n_frames]
    f0 = f0[:n_frames]

    peak_rms = float(np.max(rms)) if len(rms) else 0.0
    gate = max(peak_rms * 0.04, 1e-3)
    voiced = (rms >= gate) & np.isfinite(f0) & (f0 >= 65.0) & (f0 <= 1100.0)
    f0_clean = np.where(voiced, f0, 0.0)

    # 5-frame median smoothing on voiced entries to reject isolated octave glitches.
    smoothed = f0_clean.copy()
    for i in range(len(f0_clean)):
        if f0_clean[i] <= 0.0:
            continue
        win = [float(x) for x in f0_clean[max(0, i - 2) : min(len(f0_clean), i + 3)] if x > 0.0]
        if win:
            smoothed[i] = float(np.median(win))

    return [float(x) for x in smoothed], [float(x) for x in rms]


def ensure_offline_nltk(nltk_dir: Path) -> None:
    """Force NLTK to read strictly from local nltk_dir and block runtime downloads."""
    os.environ["NLTK_DATA"] = str(nltk_dir.resolve())
    import nltk

    if str(nltk_dir.resolve()) not in nltk.data.path:
        nltk.data.path.insert(0, str(nltk_dir.resolve()))

    def _blocked_download(*_args: Any, **_kwargs: Any) -> bool:
        raise RuntimeError(
            "Hidden runtime nltk.download() is blocked. Run install.ps1 -DownloadWeights first."
        )

    nltk.download = _blocked_download  # type: ignore[assignment]
    try:
        nltk.data.find("corpora/cmudict")
    except LookupError:
        nltk.data.find("corpora/cmudict.zip")
    for tagger in (
        "taggers/averaged_perceptron_tagger_eng",
        "taggers/averaged_perceptron_tagger",
        "taggers/averaged_perceptron_tagger.zip",
    ):
        try:
            nltk.data.find(tagger)
            return
        except LookupError:
            continue
    raise LookupError(
        f"NLTK averaged_perceptron_tagger missing in {nltk_dir}; run install.ps1 -DownloadWeights"
    )


def create_offline_g2p(nltk_dir: Path) -> G2pFn:
    """Build offline EN/ZH/YUE G2P converter matching upstream g2p_transform without GPL."""
    ensure_offline_nltk(nltk_dir)
    import ToJyutping
    from g2p_en import G2p as G2pE
    from g2pM import G2pM

    g2p_zh = G2pM()
    g2p_en = G2pE()

    def convert(words: list[str], language: str) -> list[str]:
        out: list[Any] = [""] * len(words)
        zh_items: list[tuple[int, str]] = []
        for idx, raw in enumerate(words):
            if raw == "<SP>":
                out[idx] = "<SP>"
                continue
            word = _PUNCT_STRIP_RE.sub("", raw)
            if len(word) == 1 and _ZH_CHAR_RE.fullmatch(word):
                zh_items.append((idx, word))
            elif _EN_WORD_RE.fullmatch(word):
                phones = [str(p).strip() for p in g2p_en(word.lower()) if str(p).strip()]
                out[idx] = "en_" + "-".join(phones) if phones else "<SP>"
            else:
                out[idx] = "<SP>"
        if zh_items:
            sent = "".join(ch for _, ch in zh_items)
            if language == "Cantonese":
                res = [f"yue_{item[1]}" for item in ToJyutping.get_jyutping_list(sent)]
            else:
                res = [f"zh_{item}" for item in g2p_zh(sent, tone=True, char_split=False)]
            for (pos, _), ph in zip(zh_items, res, strict=False):
                out[pos] = ph
        return [str(x) or "<SP>" for x in out]

    return convert


def patch_upstream_runtime(code_root: Path) -> None:
    """Apply Windows-safe scipy.signal.cosine and soundfile load_wav shims."""
    if str(code_root) not in sys.path:
        sys.path.insert(0, str(code_root))

    import scipy.signal
    import scipy.signal.windows

    if not hasattr(scipy.signal, "cosine"):
        scipy.signal.cosine = scipy.signal.windows.cosine  # type: ignore[attr-defined]

    import soundfile as sf
    import torch
    import torchaudio

    def safe_load_wav(wav_path: str, sample_rate: int) -> torch.Tensor:
        data, sr = sf.read(wav_path, dtype="float32", always_2d=True)
        mono = data.mean(axis=1, keepdims=False)
        tensor = torch.from_numpy(mono).unsqueeze(0)
        if sr != sample_rate:
            tensor = torchaudio.functional.resample(tensor, sr, sample_rate)
        return tensor

    import soulxsinger.utils.audio_utils as audio_utils
    import soulxsinger.utils.data_processor as data_processor

    audio_utils.load_wav = safe_load_wav
    data_processor.load_wav = safe_load_wav


def patch_diff_llama_sdpa(model: Any) -> bool:
    """Upgrade eager LlamaAttention layers to LlamaSdpaAttention without altering weights."""
    try:
        from transformers.models.llama.modeling_llama import LlamaSdpaAttention
    except ImportError:
        return False

    decoder = getattr(model, "cfm_decoder", None)
    inner = getattr(decoder, "model", None)
    estimator = getattr(inner, "diff_estimator", None)
    layers = getattr(estimator, "layers", None)
    if layers is None:
        return False

    patched = False
    for layer in layers:
        attn = getattr(layer, "self_attn", None)
        if attn is not None and attn.__class__ is not LlamaSdpaAttention:
            attn.__class__ = LlamaSdpaAttention
            patched = True
    return patched


class SoulxRuntimeEngine:
    """Loaded SoulX-Singer SVS engine for score-conditioned loopback synthesis."""

    def __init__(
        self,
        *,
        code_root: Path,
        snapshot_dir: Path,
        nltk_dir: Path,
        device: str | None = None,
        use_fp16: bool = True,
    ) -> None:
        self.code_root = code_root.resolve()
        self.snapshot_dir = snapshot_dir.resolve()
        self.nltk_dir = nltk_dir.resolve()
        patch_upstream_runtime(self.code_root)

        import torch

        self.device = device or ("cuda:0" if torch.cuda.is_available() else "cpu")
        self.use_fp16 = bool(use_fp16 and "cuda" in self.device)

        from cli.inference import build_model
        from soulxsinger.utils.data_processor import DataProcessor
        from soulxsinger.utils.file_utils import load_config

        cfg_path = self.snapshot_dir / "config.yaml"
        if not cfg_path.is_file():
            cfg_path = self.code_root / "soulxsinger" / "config" / "soulxsinger.yaml"
        self.config = load_config(str(cfg_path))
        self.phoneset_path = self.code_root / "soulxsinger" / "utils" / "phoneme" / "phone_set.json"
        self.phone_set = load_phone_set(self.phoneset_path)
        self.g2p_fn = create_offline_g2p(self.nltk_dir)
        self.model = build_model(
            model_path=str(self.snapshot_dir / "model.pt"),
            config=self.config,
            device=self.device,
            use_fp16=self.use_fp16,
        )
        self.sdpa_patched = patch_diff_llama_sdpa(self.model)
        self.processor = DataProcessor(
            hop_size=self.config.audio.hop_size,
            sample_rate=self.config.audio.sample_rate,
            phoneset_path=str(self.phoneset_path),
            device=self.device,
        )

    def synthesize(
        self,
        *,
        reference_wav_bytes: bytes,
        payload: dict[str, Any],
    ) -> tuple[bytes, float, dict[str, Any]]:
        """Synthesize 24 kHz mono PCM WAV from bounded reference bytes + score payload."""
        import numpy as np
        import soundfile as sf
        import torch
        from scipy.signal import resample_poly

        if len(reference_wav_bytes) == 0 or len(reference_wav_bytes) > MAX_REFERENCE_BYTES:
            raise ValueError("Reference WAV size is out of bounds")

        data, sr = sf.read(io.BytesIO(reference_wav_bytes), dtype="float32", always_2d=True)
        mono = data.mean(axis=1)
        if sr != SAMPLE_RATE:
            gcd = math.gcd(int(sr), SAMPLE_RATE)
            mono = resample_poly(mono, SAMPLE_RATE // gcd, int(sr) // gcd).astype(np.float32)

        dur_s = len(mono) / SAMPLE_RATE
        if dur_s < MIN_REF_DURATION_S or dur_s > MAX_REF_DURATION_S:
            raise ValueError(
                f"Dry reference duration {dur_s:.2f}s outside "
                f"{MIN_REF_DURATION_S}..{MAX_REF_DURATION_S}s"
            )

        transcript = str(payload.get("reference_transcript", "")).strip()
        language = str(payload.get("reference_language", "English"))
        f0_hz, rms_frames = extract_f0_and_rms(mono)
        prompt_meta = align_transcript_to_prompt_meta(
            f0_hz,
            rms_frames,
            transcript,
            language,
            g2p_fn=self.g2p_fn,
            phone_set=self.phone_set,
        )

        segments = payload.get("segments")
        if not isinstance(segments, list) or not segments:
            raise ValueError("Score segments are required")

        seed = int(payload.get("seed") or 0)
        n_steps = max(1, min(100, int(payload.get("n_steps") or self.config.infer.n_steps)))
        cfg = float(payload.get("cfg") if payload.get("cfg") is not None else self.config.infer.cfg)
        auto_shift = bool(payload.get("auto_shift", False))
        pitch_shift = int(payload.get("pitch_shift", 0))

        torch.manual_seed(seed)
        np.random.seed(seed & 0xFFFFFFFF)
        random.seed(seed)
        if torch.cuda.is_available():
            torch.cuda.manual_seed_all(seed)

        with tempfile.TemporaryDirectory(prefix="soulx_ref_") as tmp_dir:
            prompt_wav_path = Path(tmp_dir) / "prompt_24k.wav"
            sf.write(str(prompt_wav_path), mono, SAMPLE_RATE, subtype="PCM_16")
            prompt_data = self.processor.process(prompt_meta, str(prompt_wav_path))

        target_metas = [
            build_target_segment_meta(seg, g2p_fn=self.g2p_fn, phone_set=self.phone_set)
            for seg in segments
        ]
        total_samples = max(
            1,
            int(round(target_metas[-1]["time"][1] / 1000.0 * self.config.audio.sample_rate)),
        )
        merged = np.zeros(total_samples, dtype=np.float32)

        for target_meta in target_metas:
            start_idx = max(
                0,
                int(round(target_meta["time"][0] / 1000.0 * self.config.audio.sample_rate)),
            )
            target_data = self.processor.process(target_meta, None)
            infer_data = {"prompt": prompt_data, "target": target_data}
            with torch.no_grad():
                audio_tensor = self.model.infer(
                    infer_data,
                    auto_shift=auto_shift,
                    pitch_shift=pitch_shift,
                    n_steps=n_steps,
                    cfg=cfg,
                    control="score",
                    use_fp16=self.use_fp16,
                )
            seg_audio = audio_tensor.squeeze().float().cpu().numpy()
            take = min(len(seg_audio), len(merged) - start_idx)
            if take > 0:
                merged[start_idx : start_idx + take] = seg_audio[:take]

        wav_bytes = encode_pcm16_wav(merged, sample_rate=self.config.audio.sample_rate)
        audio_seconds = len(merged) / float(self.config.audio.sample_rate)
        return wav_bytes, audio_seconds, {
            "prompt_tokens": len(prompt_meta["text"].split()),
            "segments": len(target_metas),
            "seed": seed,
            "sdpa_patched": self.sdpa_patched,
        }


def encode_struct_pcm_test_wave(
    seconds: float = 2.0, freq_hz: float = 220.0, sr: int = SAMPLE_RATE
) -> bytes:
    """Create a deterministic mono 16-bit PCM WAV (used in offline tests)."""
    frames = max(1, int(round(seconds * sr)))
    samples = [0.25 * math.sin(2.0 * math.pi * freq_hz * i / sr) for i in range(frames)]
    raw = struct.pack(f"<{frames}h", *[int(round(s * 32767.0)) for s in samples])
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setparams((1, 2, sr, 0, "NONE", "not compressed"))
        wf.writeframes(raw)
    return buf.getvalue()
