"""Deterministic, offline mock vocal synth (Phase 4, experimental).

This is the only vocal backend in Phase 4. No neural singing voicebank with
permissive commercial weights exists, so the backend renders an honest,
deterministic formant/harmonic preview with syllable-timed envelopes. It also
hosts the stdlib-only Standard MIDI File parser used by the Vocal Lab importer.
No new dependencies, no network access, no model downloads.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import struct
import wave
from pathlib import Path
from typing import Any

from openmusic.backends.base import ProgressFn
from openmusic.backends.vocal import VocalRequest, VocalResult

RATE = 44100
CHANNELS = 1
SAMPLE_WIDTH = 2
TAIL_S = 0.15
MIN_DURATION_S = 0.25
MAX_MIDI_BYTES = 1024 * 1024
ENCODE_BLOCK_SAMPLES = 4096

TAU = 2.0 * math.pi
_HARMONIC_LIMIT = 18

MOCK_VOICE_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "mock-soprano",
        "name": "Mock Soprano (Experimental)",
        "kind": "preset",
        "experimental": True,
        "description": (
            "Deterministic experimental formant synth preview; "
            "not a neural singing voicebank."
        ),
        "range_midi": [60, 84],
        "default_pitch_hz": 440.0,
    },
    {
        "id": "mock-alto",
        "name": "Mock Alto (Experimental)",
        "kind": "preset",
        "experimental": True,
        "description": (
            "Warm mid-register experimental formant synth preview; "
            "not a neural singing voicebank."
        ),
        "range_midi": [53, 77],
        "default_pitch_hz": 349.23,
    },
    {
        "id": "mock-tenor",
        "name": "Mock Tenor (Experimental)",
        "kind": "preset",
        "experimental": True,
        "description": (
            "Reedy low-mid experimental formant synth preview; "
            "not a neural singing voicebank."
        ),
        "range_midi": [48, 72],
        "default_pitch_hz": 261.63,
    },
    {
        "id": "mock-bass",
        "name": "Mock Bass (Experimental)",
        "kind": "preset",
        "experimental": True,
        "description": (
            "Deep fundamental-heavy experimental formant synth preview; "
            "not a neural singing voicebank."
        ),
        "range_midi": [40, 64],
        "default_pitch_hz": 196.0,
    },
)

VOICE_IDS = frozenset(preset["id"] for preset in MOCK_VOICE_PRESETS)

# Fixed vocal-tract formants per preset make the four mock voices clearly
# different without pretending to be a neural singer.
_VOICE_TONES: dict[str, dict[str, Any]] = {
    "mock-soprano": {
        "formants": ((900.0, 170.0, 1.05), (2800.0, 280.0, 0.72), (3500.0, 360.0, 0.35)),
        "rolloff": 0.82,
        "even_boost": 0.18,
        "breath": 0.020,
        "sub": 0.03,
    },
    "mock-alto": {
        "formants": ((720.0, 150.0, 1.05), (2050.0, 260.0, 0.70), (2950.0, 340.0, 0.32)),
        "rolloff": 1.00,
        "even_boost": 0.10,
        "breath": 0.026,
        "sub": 0.07,
    },
    "mock-tenor": {
        "formants": ((520.0, 130.0, 1.05), (1650.0, 240.0, 0.68), (2600.0, 320.0, 0.30)),
        "rolloff": 1.18,
        "even_boost": 0.05,
        "breath": 0.030,
        "sub": 0.14,
    },
    "mock-bass": {
        "formants": ((350.0, 110.0, 1.10), (950.0, 210.0, 0.62), (2250.0, 300.0, 0.26)),
        "rolloff": 1.36,
        "even_boost": 0.02,
        "breath": 0.033,
        "sub": 0.22,
    },
}


def _midi_hz(pitch: int) -> float:
    return 440.0 * (2.0 ** ((pitch - 69) / 12.0))


def _syllable_count(lyric: str) -> int:
    vowels = set("aeiouyàáâäãåèéêëìíîïòóôöõøùúûüýÿ")
    count = 0
    previous = False
    for char in lyric.casefold():
        is_vowel = char in vowels
        if is_vowel and not previous:
            count += 1
        previous = is_vowel
    return max(1, count)


def _reference_digest(req: VocalRequest, seed: int) -> bytes | None:
    if not req.reference_asset_id and not req.reference_audio_path:
        return None
    digest = hashlib.sha256()
    digest.update(str(seed).encode("ascii"))
    if req.reference_asset_id:
        digest.update(req.reference_asset_id.encode("utf-8"))
    if req.reference_audio_path:
        path = Path(req.reference_audio_path)
        digest.update(str(path).encode("utf-8", errors="surrogatepass"))
        try:
            digest.update(str(path.stat().st_size).encode("ascii"))
            with path.open("rb") as handle:
                digest.update(handle.read(262144))
        except OSError:
            # The API validates the reference before dispatch; a hash of the
            # recorded path keeps synthesis deterministic if it vanishes.
            digest.update(b"unreadable")
    return digest.digest()


def _effective_seed(req: VocalRequest) -> int:
    if req.seed is not None:
        return req.seed
    digest = hashlib.sha256()
    digest.update(req.voice.encode("utf-8"))
    digest.update(f"|{req.bpm}|{req.time_signature}|{req.vibrato}|{req.vibrato_rate}".encode())
    for note in req.notes:
        digest.update(
            (
                f"|{note.start_s:.6f}|{note.duration_s:.6f}|{note.midi_pitch}|"
                f"{note.lyric or ''}"
            ).encode()
        )
    for override in req.per_note or []:
        digest.update(override.model_dump_json().encode("utf-8"))
    if req.reference_asset_id:
        digest.update(req.reference_asset_id.encode("utf-8"))
    if req.reference_audio_path:
        digest.update(req.reference_audio_path.encode("utf-8", errors="surrogatepass"))
    return int.from_bytes(digest.digest()[:4], "big")


def _voice_character(
    voice: str, reference_digest: bytes | None, seed: int
) -> dict[str, Any]:
    tone = _VOICE_TONES[voice]
    character: dict[str, Any] = {
        "formants": tuple(tone["formants"]),
        "rolloff": float(tone["rolloff"]),
        "even_boost": float(tone["even_boost"]),
        "breath": float(tone["breath"]),
        "sub": float(tone["sub"]),
        "vibrato_scale": 1.0,
    }
    # Even without a reference the seed makes a tiny, deterministic timbre
    # variation so a fixed seed always reproduces the same preview and a
    # different seed does not silently produce identical audio.
    seed_bytes = hashlib.sha256(f"{voice}|{seed}".encode()).digest()
    seed_unit = [value / 255.0 for value in seed_bytes[:4]]
    character["formants"] = tuple(
        (center * (0.975 + 0.05 * seed_unit[0]), width, gain)
        for center, width, gain in character["formants"]
    )
    character["breath"] = float(tone["breath"]) * (0.90 + 0.20 * seed_unit[1])
    character["vibrato_scale"] = 0.95 + 0.10 * seed_unit[2]
    if reference_digest is None:
        return character
    unit = [value / 255.0 for value in reference_digest[:8]]
    formant_scale = 0.88 + 0.26 * unit[0]
    character["formants"] = tuple(
        (center * formant_scale, width * (0.90 + 0.22 * unit[1]), gain)
        for center, width, gain in character["formants"]
    )
    character["rolloff"] = float(tone["rolloff"]) * (0.82 + 0.36 * unit[2])
    character["even_boost"] = float(tone["even_boost"]) + (unit[3] - 0.5) * 0.16
    character["breath"] = float(tone["breath"]) * (0.65 + 1.10 * unit[4])
    character["sub"] = float(tone["sub"]) * (0.65 + 0.90 * unit[5])
    character["vibrato_scale"] = 0.82 + 0.42 * unit[6]
    return character


def _harmonic_weights(
    frequency: float, character: dict[str, Any]
) -> list[tuple[float, float]]:
    weights: list[tuple[float, float]] = []
    rolloff = float(character["rolloff"])
    even_boost = float(character["even_boost"])
    formants = character["formants"]
    for harmonic in range(1, _HARMONIC_LIMIT + 1):
        partial = frequency * harmonic
        if partial >= RATE * 0.45:
            break
        amplitude = 1.0 / (harmonic**rolloff)
        if harmonic % 2 == 0:
            amplitude *= 1.0 + even_boost
        for center, width, gain in formants:
            amplitude += gain * math.exp(-0.5 * ((partial - center) / width) ** 2) / (
                harmonic**0.55
            )
        weights.append((float(harmonic), max(0.0, amplitude)))
    total = sum(amplitude for _, amplitude in weights)
    if total <= 0.0:
        return [(1.0, 1.0)]
    # Keep notes comfortably below full scale so gain overrides and the soft
    # limiter stay musically useful instead of hard-clipping.
    scale = 0.55 / total
    weights = [(harmonic, amplitude * scale) for harmonic, amplitude in weights]
    sub = float(character["sub"])
    if sub > 0.0:
        weights.append((0.5, sub))
    return weights


def _note_envelope(local: float, duration: float, sustain: float) -> float:
    attack = min(0.035, duration * 0.30)
    release = min(0.075, duration * 0.35)
    if attack <= 0.0:
        level = 1.0
    elif local < attack:
        level = local / attack
    else:
        level = sustain + (1.0 - sustain) * math.exp(-(local - attack) / 0.09)
    if release > 0.0 and local > duration - release:
        level *= max(0.0, (duration - local) / release)
    return max(0.0, min(1.0, level))


def _render_note(
    buffer: list[float],
    start_sample: int,
    note_index: int,
    request: VocalRequest,
    character: dict[str, Any],
    cancelled: asyncio.Event,
) -> None:
    note = request.notes[note_index]
    override = None
    for candidate in request.per_note or []:
        if candidate.index == note_index:
            override = candidate
    pitch_shift = override.pitch_shift if override and override.pitch_shift else 0.0
    vibrato = (
        override.vibrato
        if override is not None and override.vibrato is not None
        else request.vibrato
    )
    vibrato_rate = (
        override.vibrato_rate
        if override is not None and override.vibrato_rate is not None
        else request.vibrato_rate
    )
    note_gain = request.gain
    if override is not None and override.gain is not None:
        note_gain *= override.gain

    frequency = _midi_hz(note.midi_pitch) * (2.0 ** (pitch_shift / 12.0))
    if frequency <= 0.0:
        return
    duration = note.duration_s
    sample_count = max(1, int(round(duration * RATE)))
    end_sample = min(len(buffer), start_sample + sample_count)
    if end_sample <= start_sample:
        return
    sample_count = end_sample - start_sample

    lyric = (note.lyric or "").strip()
    lyric_digest = hashlib.sha256(lyric.encode("utf-8")).digest() if lyric else None
    if lyric_digest is not None:
        depth = 0.14 + 0.14 * (lyric_digest[0] / 255.0)
        syllables = _syllable_count(lyric)
        modulation_phase = TAU * (lyric_digest[1] / 255.0)
        sustain = 0.62 + 0.18 * (lyric_digest[6] / 255.0)
        breath_seed = int.from_bytes(lyric_digest[2:6], "big")
    else:
        depth = 0.0
        syllables = 1
        modulation_phase = 0.0
        sustain = 0.78
        breath_seed = int.from_bytes(
            hashlib.sha256(f"note{note_index}".encode()).digest()[:4], "big"
        )

    render_character = character
    if lyric_digest is not None:
        vowel_scale = 0.90 + 0.20 * (lyric_digest[7] / 255.0)
        render_character = {
            **character,
            "formants": tuple(
                (center * vowel_scale, width, gain)
                for center, width, gain in character["formants"]
            ),
        }
    components = _harmonic_weights(frequency, render_character)
    vibrato_depth_semitones = 0.45 * vibrato * float(character["vibrato_scale"])
    vibrato_phase = TAU * ((note_index * 0.37) % 1.0)
    breath_amount = float(character["breath"])
    phase = TAU * ((note_index * 0.61803398875) % 1.0)
    noise_state = (breath_seed ^ (note_index * 2654435761)) & 0x7FFFFFFF or 1
    noise_low = 0.0
    note_amp = note_gain

    for sample in range(sample_count):
        if sample % 4096 == 0 and cancelled.is_set():
            raise asyncio.CancelledError
        local = sample / RATE
        if vibrato_depth_semitones > 0.0:
            bend = vibrato_depth_semitones * math.sin(
                TAU * vibrato_rate * local + vibrato_phase
            )
            instant = frequency * (2.0 ** (bend / 12.0))
        else:
            instant = frequency
        phase += TAU * instant / RATE

        value = 0.0
        for harmonic, amplitude in components:
            value += amplitude * math.sin(phase * harmonic)

        noise_state = (noise_state * 1103515245 + 12345) & 0x7FFFFFFF
        white = (noise_state / 1073741823.5) - 1.0
        noise_low = 0.94 * noise_low + 0.06 * white
        value += breath_amount * noise_low

        envelope = _note_envelope(local, duration, sustain)
        if depth > 0.0:
            position = local / duration
            syllable = 0.5 + 0.5 * math.cos(
                TAU * syllables * position + modulation_phase
            )
            value *= 1.0 - depth * syllable
            value *= 1.0 - 0.32 * depth * math.exp(-local / 0.022)
            value *= 1.0 + 0.07 * depth * math.sin(
                TAU * syllables * position + modulation_phase * 0.5
            )

        buffer[start_sample + sample] += value * envelope * note_amp


def _pcm_block_bytes(buffer: list[float], block_start: int, block_size: int) -> bytes:
    block = bytearray()
    for value in buffer[block_start : block_start + block_size]:
        limited = math.tanh(value * 0.9)
        sample = int(round(max(-1.0, min(1.0, limited)) * 32767.0))
        block.extend(struct.pack("<h", sample))
    return bytes(block)


class MockVocalBackend:
    """Deterministic offline formant preview backend (never a real clone)."""

    name = "mock-vocal"

    def __init__(self) -> None:
        self._cancelled = asyncio.Event()

    async def is_available(self) -> bool:
        return True

    async def cancel(self) -> None:
        self._cancelled.set()

    async def synthesize(
        self,
        req: VocalRequest,
        output_path: str,
        on_progress: ProgressFn,
    ) -> VocalResult:
        if req.voice not in VOICE_IDS:
            raise RuntimeError(f"Unknown mock vocal preset '{req.voice}'")
        if self._cancelled.is_set():
            raise asyncio.CancelledError

        seed = _effective_seed(req)
        reference_digest = _reference_digest(req, seed)
        character = _voice_character(req.voice, reference_digest, seed)
        clone_preview = bool(req.reference_asset_id)

        last_end = max(note.start_s + note.duration_s for note in req.notes)
        duration = max(MIN_DURATION_S, last_end + TAIL_S)
        total_samples = max(1, int(round(duration * RATE)))
        buffer = [0.0] * total_samples

        await on_progress(1, "planning")
        note_total = len(req.notes)
        for index, note in enumerate(req.notes):
            if self._cancelled.is_set():
                raise asyncio.CancelledError
            start_sample = min(total_samples, int(round(note.start_s * RATE)))
            await asyncio.to_thread(
                _render_note, buffer, start_sample, index, req, character, self._cancelled
            )
            percent = min(93, 5 + int(88 * (index + 1) / note_total))
            await on_progress(percent, "synthesizing")
            await asyncio.sleep(0)

        if self._cancelled.is_set():
            raise asyncio.CancelledError
        await on_progress(95, "encoding")

        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f"{path.name}.part")
        try:
            with wave.open(str(temporary), "wb") as audio:
                audio.setparams((CHANNELS, SAMPLE_WIDTH, RATE, 0, "NONE", "not compressed"))
                for block_start in range(0, total_samples, ENCODE_BLOCK_SAMPLES):
                    if self._cancelled.is_set():
                        raise asyncio.CancelledError
                    block = await asyncio.to_thread(
                        _pcm_block_bytes, buffer, block_start, ENCODE_BLOCK_SAMPLES
                    )
                    if self._cancelled.is_set():
                        raise asyncio.CancelledError
                    await asyncio.to_thread(audio.writeframes, block)
                    await asyncio.sleep(0)
            if self._cancelled.is_set():
                raise asyncio.CancelledError
            temporary.replace(path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

        await on_progress(100, "done")
        return VocalResult(
            output_path=str(path),
            duration_s=total_samples / RATE,
            sample_rate=RATE,
            channels=CHANNELS,
            metadata={
                "experimental": True,
                "mock_vocal": True,
                "mock_clone_preview": clone_preview,
                "voice": req.voice,
                "seed": seed,
            },
        )


# ---------------------------------------------------------------------------
# Stdlib Standard MIDI File parser (format 0 and 1)
# ---------------------------------------------------------------------------


class MidiParseError(ValueError):
    """Raised when MIDI bytes cannot be imported into the Vocal Lab."""


def _read_vlq(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    for _ in range(4):
        if offset >= len(data):
            raise MidiParseError("Malformed MIDI variable-length quantity")
        byte = data[offset]
        offset += 1
        value = (value << 7) | (byte & 0x7F)
        if not byte & 0x80:
            return value, offset
    raise MidiParseError("Malformed MIDI variable-length quantity")


def _need(data: bytes, offset: int, count: int) -> bytes:
    if offset + count > len(data):
        raise MidiParseError("Truncated MIDI event data")
    return data[offset : offset + count]


def _parse_track(
    data: bytes,
) -> tuple[
    list[tuple[int, int, int]],
    list[tuple[int, int]],
    list[tuple[int, str]],
    list[tuple[int, str]],
]:
    notes: list[tuple[int, int, int]] = []
    tempos: list[tuple[int, int]] = []
    time_signatures: list[tuple[int, str]] = []
    lyrics: list[tuple[int, str]] = []
    active: dict[tuple[int, int], int] = {}
    running_status: int | None = None
    offset = 0
    tick = 0

    while offset < len(data):
        delta, offset = _read_vlq(data, offset)
        tick += delta
        if offset >= len(data):
            raise MidiParseError("Truncated MIDI track")
        first = data[offset]

        if first < 0x80:
            if running_status is None:
                raise MidiParseError("MIDI running status without a channel message")
            status = running_status
        else:
            status = first
            offset += 1
            if status < 0xF0:
                running_status = status
            elif status <= 0xF6 or status in (0xF0, 0xF7, 0xFF):
                running_status = None

        if status == 0xFF:
            meta_type = _need(data, offset, 1)[0]
            offset += 1
            length, offset = _read_vlq(data, offset)
            payload = _need(data, offset, length)
            offset += length
            if meta_type == 0x51:
                if length != 3:
                    raise MidiParseError("Invalid MIDI tempo event")
                tempos.append((tick, int.from_bytes(payload, "big")))
            elif meta_type == 0x58:
                if length < 2:
                    raise MidiParseError("Invalid MIDI time-signature event")
                denominator = 1 << min(int(payload[1]), 8)
                time_signatures.append((tick, f"{int(payload[0])}/{denominator}"))
            elif meta_type == 0x05:
                text = payload.decode("utf-8", errors="replace").replace("\x00", "").strip()
                if text:
                    lyrics.append((tick, text[:120]))
            elif meta_type == 0x2F:
                break
            continue

        if status in (0xF0, 0xF7):
            length, offset = _read_vlq(data, offset)
            _need(data, offset, length)
            offset += length
            continue

        if 0xF1 <= status <= 0xF6:
            length = {0xF1: 1, 0xF2: 2, 0xF3: 1}.get(status, 0)
            _need(data, offset, length)
            offset += length
            continue
        if status >= 0xF8:
            continue

        message = status & 0xF0
        data_length = 1 if message in (0xC0, 0xD0) else 2
        payload = _need(data, offset, data_length)
        offset += data_length
        if message not in (0x80, 0x90):
            continue

        channel = status & 0x0F
        pitch = int(payload[0])
        velocity = int(payload[1])
        key = (channel, pitch)
        if message == 0x90 and velocity > 0:
            if key in active:
                started = active.pop(key)
                if tick <= started:
                    raise MidiParseError("MIDI note has a non-positive duration")
                notes.append((started, tick, pitch))
            active[key] = tick
        else:
            started = active.pop(key, None)
            if started is None:
                continue
            if tick <= started:
                raise MidiParseError("MIDI note has a non-positive duration")
            notes.append((started, tick, pitch))

    for (_, pitch), started in active.items():
        if tick > started:
            notes.append((started, tick, pitch))

    return notes, tempos, time_signatures, lyrics


def _tempo_seconds(
    tempo_map: list[tuple[int, int]], ppqn: int, ticks: int, cache: dict[int, float]
) -> float:
    if ticks in cache:
        return cache[ticks]
    seconds = 0.0
    previous_tick = 0
    micros = 500000
    for event_tick, event_micros in tempo_map:
        if event_tick >= ticks:
            break
        seconds += (event_tick - previous_tick) * micros / ppqn / 1_000_000.0
        previous_tick = event_tick
        micros = event_micros
    seconds += (ticks - previous_tick) * micros / ppqn / 1_000_000.0
    cache[ticks] = seconds
    return seconds


def parse_midi(data: bytes) -> dict[str, Any]:
    """Parse an SMF format 0/1 byte string into Vocal Lab notes."""
    if not data:
        raise MidiParseError("MIDI file is empty")
    if len(data) > MAX_MIDI_BYTES:
        raise MidiParseError("MIDI file exceeds the 1 MiB limit")
    if len(data) < 14 or data[:4] != b"MThd":
        raise MidiParseError("Not a Standard MIDI File (missing MThd header)")
    header_length = int.from_bytes(_need(data, 4, 4), "big")
    if header_length < 6 or 8 + header_length > len(data):
        raise MidiParseError("Malformed MIDI header")
    fmt = int.from_bytes(_need(data, 8, 2), "big")
    declared_tracks = int.from_bytes(_need(data, 10, 2), "big")
    division = int.from_bytes(_need(data, 12, 2), "big")
    if fmt not in (0, 1):
        raise MidiParseError("Only MIDI format 0 and 1 files are supported")
    if division & 0x8000:
        raise MidiParseError("SMPTE MIDI timing is not supported")
    if division == 0:
        raise MidiParseError("MIDI division must be a positive PPQN value")
    if declared_tracks == 0:
        raise MidiParseError("MIDI file declares no tracks")

    offset = 8 + header_length
    tracks: list[bytes] = []
    while offset < len(data):
        if offset + 8 > len(data):
            raise MidiParseError("Truncated MIDI chunk header")
        chunk = data[offset : offset + 4]
        length = int.from_bytes(data[offset + 4 : offset + 8], "big")
        offset += 8
        payload = _need(data, offset, length)
        offset += length
        if chunk == b"MTrk":
            tracks.append(payload)
    if len(tracks) != declared_tracks:
        raise MidiParseError("MIDI track count does not match the header")
    if not tracks:
        raise MidiParseError("MIDI file contains no tracks")

    note_events: list[tuple[int, int, int]] = []
    tempos: list[tuple[int, int]] = []
    time_signatures: list[tuple[int, str]] = []
    lyrics: list[tuple[int, str]] = []
    for track in tracks:
        track_notes, track_tempos, track_signatures, track_lyrics = _parse_track(track)
        note_events.extend(track_notes)
        tempos.extend(track_tempos)
        time_signatures.extend(track_signatures)
        lyrics.extend(track_lyrics)

    tempo_map: dict[int, int] = {0: 500000}
    for tick, micros in tempos:
        if micros > 0:
            tempo_map[tick] = micros
    ordered_tempos = sorted(tempo_map.items())
    first_tempo = next(((tick, micros) for tick, micros in ordered_tempos if tick >= 0), None)
    if first_tempo is None:
        bpm = 120
    else:
        bpm = int(round(60_000_000 / first_tempo[1]))
    bpm = min(300, max(30, bpm))
    if time_signatures:
        time_signature = sorted(time_signatures)[0][1]
    else:
        time_signature = "4/4"

    lyric_by_tick: dict[int, str] = {}
    for tick, text in lyrics:
        lyric_by_tick[tick] = text

    cache: dict[int, float] = {}
    notes: list[dict[str, Any]] = []
    for start_tick, end_tick, pitch in note_events:
        start_s = round(_tempo_seconds(ordered_tempos, division, start_tick, cache), 6)
        end_s = round(_tempo_seconds(ordered_tempos, division, end_tick, cache), 6)
        duration = round(end_s - start_s, 6)
        if duration <= 0.0:
            raise MidiParseError("MIDI note has a non-positive duration")
        notes.append(
            {
                "start_s": start_s,
                "duration_s": duration,
                "midi_pitch": pitch,
                "lyric": lyric_by_tick.get(start_tick),
            }
        )

    notes.sort(key=lambda item: (item["start_s"], item["midi_pitch"]))
    if not notes:
        raise MidiParseError("MIDI file contains no notes")
    if len(notes) > 512:
        raise MidiParseError("MIDI file contains more than 512 notes")
    for note in notes:
        if note["midi_pitch"] < 21 or note["midi_pitch"] > 108:
            raise MidiParseError(
                f"MIDI pitch {note['midi_pitch']} is outside the supported range 21..108"
            )
    for previous, current in zip(notes, notes[1:], strict=False):
        if previous["start_s"] + previous["duration_s"] > current["start_s"] + 1e-6:
            raise MidiParseError("MIDI notes overlap; the Vocal Lab needs one note at a time")

    return {
        "notes": notes,
        "bpm": bpm,
        "time_signature": time_signature,
        "note_count": len(notes),
    }
