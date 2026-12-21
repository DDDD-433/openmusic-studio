import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import {
  ApiError,
  cancelVocalJob,
  createVocalRender,
  exportAsset,
  generationAsset,
  getAsset,
  getSong,
  getSongs,
  getVocalJob,
  getVocalVoices,
  importVocalMidi,
} from '../../lib/api';
import type { Asset, Song, VocalNoteOverride, VocalSoulxStatus, VocalVoice } from '../../lib/types';
import { EmptyState, ErrorNotice, PageHeading, useApp } from '../../app/App';
import { PianoRoll } from './PianoRoll';
import {
  SOULX_VOICE_ID,
  VOCAL_CLONE_CONSENT_STATEMENT,
  VOCAL_CLONE_REAL_CONSENT_STATEMENT,
  VOCAL_EXPERIMENTAL_BANNER,
  VOCAL_MOCK_CLIP_LABEL,
  VOCAL_MOCK_CLONE_LABEL,
  VOCAL_MOCK_VOICE_BADGE,
  VOCAL_REAL_SYNTHESIS_HINT,
  VOCAL_REGENERATE_HINT,
  VOCAL_SOULX_CLIP_LABEL,
  VOCAL_SOULX_REFERENCE_LABEL,
  VOCAL_SOULX_UNAVAILABLE_HINT,
  VOCAL_SPLITTER_LABEL,
} from './constants';
import { buildPerNote, type RollNote, toApiNotes, uid, validateNoteCount } from './notes';
import { splitLyricsAcrossNotes } from './syllables';

export function VocalLabPage() {
  const { projectId, system } = useApp();
  const [searchParams, setSearchParams] = useSearchParams();
  const [songs, setSongs] = useState<Song[]>([]);
  const [songId, setSongId] = useState(searchParams.get('song') ?? '');
  const [detailAssets, setDetailAssets] = useState<Asset[]>([]);
  const [voices, setVoices] = useState<VocalVoice[]>([]);
  const [soulxStatus, setSoulxStatus] = useState<VocalSoulxStatus | null>(null);
  const [voiceId, setVoiceId] = useState('mock-alto');
  const [referenceTranscript, setReferenceTranscript] = useState('');
  const [referenceLanguage, setReferenceLanguage] = useState('en');
  const [bpm, setBpm] = useState(120);
  const [notes, setNotes] = useState<RollNote[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [perNote, setPerNote] = useState<Map<string, VocalNoteOverride>>(new Map());
  const [flowLyrics, setFlowLyrics] = useState('');
  const [alignAssetId, setAlignAssetId] = useState('');
  const [referenceAssetId, setReferenceAssetId] = useState<string | null>(null);
  const [referenceConsented, setReferenceConsented] = useState(false);
  const [consentOpen, setConsentOpen] = useState(false);
  const [pendingReferenceId, setPendingReferenceId] = useState<string | null>(null);
  const [consentChecked, setConsentChecked] = useState(false);
  const [jobId, setJobId] = useState('');
  const [jobStatus, setJobStatus] = useState('');
  const [jobMockClone, setJobMockClone] = useState(false);
  const [jobMockVocal, setJobMockVocal] = useState(true);
  const [vocalAssetId, setVocalAssetId] = useState('');
  const [vocalDuration, setVocalDuration] = useState(0);
  const [generating, setGenerating] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [exportMessage, setExportMessage] = useState('');
  const [error, setError] = useState<{ message: string; details?: string }>();
  const [withInstrumental, setWithInstrumental] = useState(false);
  const [playing, setPlaying] = useState(false);
  const [playTime, setPlayTime] = useState(0);
  const [loadingSongs, setLoadingSongs] = useState(true);
  const [cancellingJob, setCancellingJob] = useState(false);
  const vocalRef = useRef<HTMLAudioElement>(null);
  const instrumentalRef = useRef<HTMLAudioElement>(null);
  const playSeekRef = useRef(0);
  const midiInputRef = useRef<HTMLInputElement>(null);

  const selectedIndex = useMemo(
    () => notes.findIndex((note) => note.clientId === selectedId),
    [notes, selectedId],
  );
  const selectedNote = selectedIndex >= 0 ? notes[selectedIndex] : undefined;
  const audioAssets = useMemo(
    () => detailAssets.filter((asset) => asset.kind === 'audio'),
    [detailAssets],
  );
  const soulxVoiceSelected = voiceId === SOULX_VOICE_ID;
  const consentStatement = soulxVoiceSelected
    ? VOCAL_CLONE_REAL_CONSENT_STATEMENT
    : VOCAL_CLONE_CONSENT_STATEMENT;

  const loadVoices = useCallback(async () => {
    try {
      const response = await getVocalVoices();
      setVoices(response.items);
      setSoulxStatus(response.soulx ?? null);
      if (response.items.length && !response.items.some((voice) => voice.id === voiceId)) {
        setVoiceId(response.items[0]?.id ?? 'mock-alto');
      }
    } catch (caught) {
      setError({ message: caught instanceof Error ? caught.message : 'Could not load mock voices.' });
    }
  }, [voiceId]);

  const loadSongs = useCallback(async () => {
    if (!projectId) {
      setSongs([]);
      setLoadingSongs(false);
      return;
    }
    setLoadingSongs(true);
    try {
      const items = await getSongs(projectId);
      setSongs(items);
      const fromUrl = searchParams.get('song');
      setSongId((current) => {
        if (current && items.some((song) => song.id === current)) return current;
        if (fromUrl && items.some((song) => song.id === fromUrl)) return fromUrl;
        return items[0]?.id ?? '';
      });
    } catch (caught) {
      setError({ message: caught instanceof Error ? caught.message : 'Could not load songs for alignment.' });
    } finally {
      setLoadingSongs(false);
    }
  }, [projectId, searchParams]);

  const loadSongAssets = useCallback(async () => {
    if (!songId) {
      setDetailAssets([]);
      setAlignAssetId('');
      return;
    }
    setVocalAssetId('');
    setVocalDuration(0);
    setJobId('');
    setJobStatus('');
    setJobMockClone(false);
    setReferenceAssetId(null);
    setReferenceConsented(false);
    setGenerating(false);
    setExportMessage('');
    try {
      const detail = await getSong(songId);
      setDetailAssets(detail.assets);
      const audio = detail.assets.filter((asset) => asset.kind === 'audio');
      const succeeded = detail.versions.find((version) => version.status === 'succeeded');
      const primary = succeeded ? generationAsset(succeeded, detail.assets) : audio[0];
      setAlignAssetId(primary?.id ?? '');

      const restored = detail.vocal_jobs?.find(
        (job) => job.status === 'succeeded' && job.asset_id,
      );
      if (restored?.asset_id) {
        setJobId(restored.job_id);
        setJobStatus(restored.status);
        setJobMockClone(restored.mock_clone_preview);
        setJobMockVocal(restored.mock_vocal);
        setVocalAssetId(restored.asset_id);
        const vocalAsset = detail.assets.find((asset) => asset.id === restored.asset_id)
          ?? await getAsset(restored.asset_id);
        setVocalDuration(vocalAsset.duration_s ?? 0);
      }
    } catch (caught) {
      setError({ message: caught instanceof Error ? caught.message : 'Could not load song assets.' });
    }
  }, [songId]);

  useEffect(() => { void loadVoices(); }, [loadVoices]);
  useEffect(() => { void loadSongs(); }, [loadSongs]);
  useEffect(() => { void loadSongAssets(); }, [loadSongAssets]);

  useEffect(() => {
    if (songId) setSearchParams({ song: songId }, { replace: true });
  }, [songId, setSearchParams]);

  useEffect(() => {
    if (!jobId) return;
    let stopped = false;
    const tick = () => {
      void getVocalJob(jobId).then((job) => {
        if (stopped) return;
        setJobStatus(job.status);
        setJobMockClone(job.mock_clone_preview);
        setJobMockVocal(job.mock_vocal);
        if (job.status === 'succeeded' && job.asset_id) {
          setVocalAssetId(job.asset_id);
          void getAsset(job.asset_id).then((asset) => {
            if (!stopped) setVocalDuration(asset.duration_s ?? 0);
          });
          setGenerating(false);
        }
        if (job.status === 'failed' || job.status === 'cancelled') {
          setGenerating(false);
          if (job.error) setError({ message: job.error });
        }
      }).catch((caught) => {
        if (!stopped) {
          setGenerating(false);
          setError({ message: caught instanceof Error ? caught.message : 'Could not read vocal job status.' });
        }
      });
    };
    tick();
    const timer = window.setInterval(tick, 500);
    return () => {
      stopped = true;
      window.clearInterval(timer);
    };
  }, [jobId]);

  useEffect(() => {
    if (!playing) {
      vocalRef.current?.pause();
      instrumentalRef.current?.pause();
      return;
    }
    const vocal = vocalRef.current;
    const instrumental = instrumentalRef.current;
    if (!vocal || !vocalAssetId) return;
    const seek = playSeekRef.current;
    vocal.currentTime = seek;
    void vocal.play().catch(() => setPlaying(false));
    if (withInstrumental && instrumental && alignAssetId) {
      instrumental.currentTime = seek;
      void instrumental.play().catch(() => undefined);
    }
  }, [playing, vocalAssetId, withInstrumental, alignAssetId]);

  const applyFlowLyrics = () => {
    if (!flowLyrics.trim() || !notes.length) return;
    const split = splitLyricsAcrossNotes(flowLyrics, notes.length);
  const next = notes.map((note, index) => ({ ...note, lyric: split[index] ?? note.lyric ?? null }));
    setNotes(next);
  };

  const updateSelectedLyric = (value: string) => {
    if (!selectedNote) return;
    setNotes((current) => current.map((note) => (
      note.clientId === selectedNote.clientId ? { ...note, lyric: value || null } : note
    )));
  };

  const updateOverride = (patch: Partial<VocalNoteOverride>) => {
    if (!selectedNote) return;
    setPerNote((current) => {
      const next = new Map(current);
      const existing = next.get(selectedNote.clientId) ?? { index: selectedIndex };
      next.set(selectedNote.clientId, { ...existing, ...patch, index: selectedIndex });
      return next;
    });
  };

  const selectedOverride = selectedNote ? perNote.get(selectedNote.clientId) : undefined;

  const seedFourBarLine = () => {
    const beat = 60 / bpm;
    const bar = beat * 4;
    const pattern: RollNote[] = [
      { clientId: uid(), start_s: 0, duration_s: beat, midi_pitch: 60, lyric: 'la' },
      { clientId: uid(), start_s: beat, duration_s: beat, midi_pitch: 62, lyric: 'la' },
      { clientId: uid(), start_s: bar, duration_s: beat, midi_pitch: 64, lyric: 'loo' },
      { clientId: uid(), start_s: bar + beat, duration_s: beat, midi_pitch: 65, lyric: 'loo' },
    ];
    setNotes(pattern);
    setSelectedId(pattern[0]?.clientId ?? null);
    setPerNote(new Map());
  };

  const onMidiPick = async (file: File | undefined) => {
    if (!file) return;
    setError(undefined);
    try {
      const imported = await importVocalMidi(file);
      setBpm(Math.min(300, Math.max(30, imported.bpm)));
      setNotes(imported.notes.map((note) => ({ ...note, clientId: uid() })));
      setSelectedId(null);
      setPerNote(new Map());
    } catch (caught) {
      const message = caught instanceof ApiError ? caught.message : 'MIDI import failed.';
      setError({ message, details: caught instanceof ApiError ? caught.copyText : undefined });
    }
  };

  const openReferenceConsent = (assetId: string) => {
    setPendingReferenceId(assetId);
    setConsentChecked(false);
    setConsentOpen(true);
  };

  const confirmConsent = () => {
    if (!consentChecked || !pendingReferenceId) return;
    setReferenceAssetId(pendingReferenceId);
    setReferenceConsented(true);
    setConsentOpen(false);
    setPendingReferenceId(null);
  };

  const cancelConsent = () => {
    setConsentOpen(false);
    setPendingReferenceId(null);
    setConsentChecked(false);
  };

  const clearReference = () => {
    setReferenceAssetId(null);
    setReferenceConsented(false);
  };

  const generateVocal = async () => {
    if (!songId) {
      setError({ message: 'Select a song to attach this mock vocal render.' });
      return;
    }
    const apiNotes = toApiNotes(notes);
    const validation = validateNoteCount(apiNotes);
    if (validation) {
      setError({ message: validation });
      return;
    }
    setError(undefined);
    setExportMessage('');
    if (soulxVoiceSelected) {
      if (!referenceConsented || !referenceAssetId) {
        setError({ message: 'Select a dry reference asset and confirm real-cloning consent before SoulX synthesis.' });
        return;
      }
      if (!referenceTranscript.trim()) {
        setError({ message: 'Enter the transcript that matches your dry reference audio for SoulX synthesis.' });
        return;
      }
      if (soulxStatus && !soulxStatus.available) {
        setError({
          message: VOCAL_SOULX_UNAVAILABLE_HINT,
          details: soulxStatus.detail ?? soulxStatus.install_hint,
        });
        return;
      }
    }
    setGenerating(true);
    setJobStatus('queued');
    setJobMockVocal(!soulxVoiceSelected);
    try {
      const response = await createVocalRender(songId, {
        notes: apiNotes,
        bpm,
        time_signature: '4/4',
        voice: voiceId,
        align_to_asset_id: alignAssetId || null,
        vibrato: 0.25,
        vibrato_rate: 5.5,
        gain: 1,
        per_note: buildPerNote(notes, perNote),
        reference_transcript: soulxVoiceSelected ? referenceTranscript.trim() : undefined,
        reference_language: soulxVoiceSelected ? referenceLanguage : undefined,
        reference:
          referenceConsented && referenceAssetId
            ? {
                asset_id: referenceAssetId,
                consent: { confirmed: true, statement: consentStatement },
                reference_transcript: soulxVoiceSelected ? referenceTranscript.trim() : undefined,
                reference_language: soulxVoiceSelected ? referenceLanguage : undefined,
              }
            : undefined,
      });
      setJobId(response.job_id);
      setJobStatus(response.status);
    } catch (caught) {
      setGenerating(false);
      const message = caught instanceof ApiError ? caught.message : 'Mock vocal render failed.';
      setError({ message, details: caught instanceof ApiError ? caught.copyText : undefined });
    }
  };

  const exportStem = async () => {
    if (!vocalAssetId) {
      setError({ message: 'Generate a mock vocal first, then export the stem.' });
      return;
    }
    setExporting(true);
    setExportMessage('');
    setError(undefined);
    try {
      const { export_id } = await exportAsset(vocalAssetId, 'wav');
      const response = await fetch(`/api/exports/${encodeURIComponent(export_id)}/file`);
      if (!response.ok) {
        const message = response.status === 202
          ? 'Export is still being prepared. Try again in a moment.'
          : `Export download failed (${response.status}).`;
        throw new Error(message);
      }
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = url;
      anchor.download = `vocal-stem-${vocalAssetId.slice(0, 8)}.wav`;
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
      URL.revokeObjectURL(url);
      setExportMessage('WAV vocal stem export started. Its experimental provenance sidecar is saved beside the export in your data directory.');
    } catch (caught) {
      setError({ message: caught instanceof ApiError ? caught.message : caught instanceof Error ? caught.message : 'Export failed.' });
    } finally {
      setExporting(false);
    }
  };

  const cancelActiveJob = async () => {
    if (!jobId || !['queued', 'running'].includes(jobStatus)) return;
    setCancellingJob(true);
    try {
      await cancelVocalJob(jobId);
      setJobStatus('cancelled');
      setGenerating(false);
    } catch (caught) {
      setError({ message: caught instanceof ApiError ? caught.message : 'Could not cancel vocal job.' });
    } finally {
      setCancellingJob(false);
    }
  };

  const togglePlay = () => {
    if (!vocalAssetId) return;
    if (playing) {
      setPlaying(false);
      return;
    }
    playSeekRef.current = vocalRef.current?.currentTime ?? playTime;
    setPlaying(true);
  };

  const stopPlay = () => {
    setPlaying(false);
    playSeekRef.current = 0;
    setPlayTime(0);
    if (vocalRef.current) vocalRef.current.currentTime = 0;
    if (instrumentalRef.current) instrumentalRef.current.currentTime = 0;
  };

  if (!projectId) {
    return (
      <div className="vocal-lab-page">
        <div className="vocal-experimental-banner" role="status">
          <span className="status-dot warning" aria-hidden="true" />
          <span>{VOCAL_EXPERIMENTAL_BANNER}</span>
        </div>
        <EmptyState icon="♪" title="Select a project" message="Create or choose a project before opening the Vocal Lab." />
      </div>
    );
  }

  return (
    <div className="vocal-lab-page">
      <div className="vocal-experimental-banner" role="status">
        <span className="status-dot warning" aria-hidden="true" />
        <span>{VOCAL_EXPERIMENTAL_BANNER}</span>
      </div>
      {error && <ErrorNotice message={error.message} details={error.details} onDismiss={() => setError(undefined)} />}
      <PageHeading
        eyebrow="EXPERIMENTAL VOCAL LAB"
        title="Vocal Lab"
        subtitle="Sketch syllables on a piano roll, preview mock formants, or — when SoulX is running locally — synthesize from your consented dry reference."
        actions={(
          <>
            <button type="button" className="button secondary" onClick={() => midiInputRef.current?.click()} aria-label="Import MIDI file">
              Import MIDI
            </button>
            <button type="button" className="button secondary" data-testid="vocal-four-bar-starter" onClick={seedFourBarLine} aria-label="Load four-bar starter notes">
              4-bar starter
            </button>
            <button type="button" className="button primary" disabled={generating || !songId} onClick={() => void generateVocal()}>
              {generating
                ? (soulxVoiceSelected ? 'Synthesizing with SoulX…' : 'Generating mock vocal…')
                : (soulxVoiceSelected ? 'Synthesize singing (SoulX)' : 'Generate vocal')}
            </button>
            <button type="button" className="button secondary" disabled={!vocalAssetId || exporting} onClick={() => void exportStem()}>
              {exporting ? 'Exporting…' : 'Export stem'}
            </button>
          </>
        )}
      />
      <input
        ref={midiInputRef}
        type="file"
        accept=".mid,.midi,audio/midi,audio/x-midi"
        hidden
        aria-hidden="true"
        onChange={(event) => void onMidiPick(event.target.files?.[0])}
      />
      {exportMessage && <p className="vocal-export-note" role="status">{exportMessage}</p>}
      <p className="vocal-regenerate-hint">{soulxVoiceSelected ? VOCAL_REAL_SYNTHESIS_HINT : VOCAL_REGENERATE_HINT}</p>
      {soulxStatus && !soulxStatus.available && (
        <p className="vocal-muted" role="status">{VOCAL_SOULX_UNAVAILABLE_HINT}</p>
      )}

      <div className="vocal-lab-layout">
        <aside className="vocal-voice-sidebar" aria-label="Mock voice library">
          <h2 className="vocal-panel-title">Voice library</h2>
          <ul className="vocal-voice-list">
            {voices.map((voice) => (
              <li key={voice.id}>
                <button
                  type="button"
                  className={`vocal-voice-card ${voiceId === voice.id ? 'active' : ''}`}
                  aria-pressed={voiceId === voice.id}
                  onClick={() => setVoiceId(voice.id)}
                >
                  <strong>{voice.name}</strong>
                  <span className="vocal-mock-badge">
                    {voice.kind === 'reference' ? 'your reference · SoulX' : VOCAL_MOCK_VOICE_BADGE}
                  </span>
                  <small>{voice.description}</small>
                </button>
              </li>
            ))}
          </ul>
          <div className="vocal-song-picker">
            <label className="field-label" htmlFor="vocal-song">Song for alignment</label>
            <select
              id="vocal-song"
              aria-label="Song for vocal render"
              value={songId}
              disabled={loadingSongs}
              onChange={(event) => setSongId(event.target.value)}
            >
              {!songs.length && <option value="">No finished songs</option>}
              {songs.map((song) => <option key={song.id} value={song.id}>{song.title}</option>)}
            </select>
            {songId && (
              <Link className="text-button" to={`/songs/${songId}`}>Open song workspace ↗</Link>
            )}
          </div>
          <label className="field-label" htmlFor="vocal-align-asset">Align to instrumental</label>
          <select
            id="vocal-align-asset"
            aria-label="Instrumental asset for aligned playback"
            value={alignAssetId}
            onChange={(event) => setAlignAssetId(event.target.value)}
          >
            {!audioAssets.length && <option value="">No audio assets</option>}
            {audioAssets.map((asset) => <option key={asset.id} value={asset.id}>{asset.id.slice(0, 10)}… · {asset.duration_s ?? '?'}s</option>)}
          </select>
          <label className="field-label" htmlFor="vocal-reference">
            {soulxVoiceSelected ? 'Dry reference audio (SoulX)' : 'Reference audio (mock clone preview)'}
          </label>
          <select
            id="vocal-reference"
            aria-label="Reference audio for experimental mock clone"
            value={referenceAssetId ?? ''}
            onChange={(event) => {
              const value = event.target.value;
              if (!value) {
                clearReference();
                return;
              }
              openReferenceConsent(value);
            }}
          >
            <option value="">No reference</option>
            {audioAssets.map((asset) => <option key={asset.id} value={asset.id}>Reference · {asset.id.slice(0, 8)}</option>)}
          </select>
          {soulxVoiceSelected && (
            <>
              <label className="field-label" htmlFor="vocal-reference-language">Reference language</label>
              <select
                id="vocal-reference-language"
                aria-label="Reference transcript language"
                value={referenceLanguage}
                onChange={(event) => setReferenceLanguage(event.target.value)}
              >
                <option value="en">English</option>
                <option value="zh">Mandarin</option>
                <option value="yue">Cantonese</option>
              </select>
              <label className="field-label" htmlFor="vocal-reference-transcript">Dry reference transcript</label>
              <textarea
                id="vocal-reference-transcript"
                aria-label="Transcript matching the dry reference audio"
                rows={3}
                value={referenceTranscript}
                onChange={(event) => setReferenceTranscript(event.target.value)}
                placeholder="Exact transcript of the dry solo vocal in your reference WAV"
              />
              <p className="vocal-clone-note" role="status">{VOCAL_SOULX_REFERENCE_LABEL}</p>
            </>
          )}
          {referenceConsented && referenceAssetId && !soulxVoiceSelected && (
            <p className="vocal-clone-note" role="status">{VOCAL_MOCK_CLONE_LABEL}</p>
          )}
        </aside>

        <section className="vocal-main">
          <PianoRoll
            bpm={bpm}
            notes={notes}
            selectedId={selectedId}
            onChange={setNotes}
            onSelect={setSelectedId}
          />

          <div className="vocal-lyrics-lane">
            <SessionLyricsHeader />
            <textarea
              aria-label="Flowing lyrics to split across notes"
              placeholder="Type a line to split across notes with the basic splitter"
              value={flowLyrics}
              rows={2}
              onChange={(event) => setFlowLyrics(event.target.value)}
            />
            <button type="button" className="button secondary compact" onClick={applyFlowLyrics}>Split across notes</button>
            {selectedNote ? (
              <label className="vocal-selected-lyric">
                <span>Lyric for selected note</span>
                <input
                  aria-label="Lyric for selected note"
                  value={selectedNote.lyric ?? ''}
                  onChange={(event) => updateSelectedLyric(event.target.value)}
                />
              </label>
            ) : (
              <p className="vocal-muted">Select a note to edit its lyric syllable.</p>
            )}
          </div>

          <aside className="vocal-inspector" aria-label="Per-note inspector">
            <h2 className="vocal-panel-title">Per-note inspector</h2>
            {!selectedNote && <p className="vocal-muted">Select a note to nudge pitch, vibrato, and gain.</p>}
            {selectedNote && (
              <div className="vocal-inspector-fields">
                <label>
                  <span>Pitch shift (semitones)</span>
                  <input
                    type="number"
                    step="0.5"
                    min={-12}
                    max={12}
                    aria-label="Pitch shift semitones"
                    value={selectedOverride?.pitch_shift ?? 0}
                    onChange={(event) => updateOverride({ pitch_shift: Number(event.target.value) })}
                  />
                </label>
                <label>
                  <span>Vibrato 0–1</span>
                  <input
                    type="range"
                    min={0}
                    max={1}
                    step={0.05}
                    aria-label="Vibrato amount"
                    value={selectedOverride?.vibrato ?? 0}
                    onChange={(event) => updateOverride({ vibrato: Number(event.target.value) })}
                  />
                </label>
                <label>
                  <span>Gain 0–2</span>
                  <input
                    type="range"
                    min={0}
                    max={2}
                    step={0.05}
                    aria-label="Note gain"
                    value={selectedOverride?.gain ?? 1}
                    onChange={(event) => updateOverride({ gain: Number(event.target.value) })}
                  />
                </label>
                <p className="mono vocal-muted">{selectedNote.midi_pitch} · {selectedNote.start_s.toFixed(2)}s</p>
              </div>
            )}
          </aside>
        </section>
      </div>

      <div className="vocal-transport" aria-label="Vocal transport">
        <button type="button" className="button secondary" aria-label={playing ? 'Stop mock vocal playback' : 'Play mock vocal'} onClick={playing ? stopPlay : togglePlay} disabled={!vocalAssetId}>
          {playing ? 'Stop' : 'Play'}
        </button>
        <label className="vocal-transport-toggle">
          <input
            type="checkbox"
            checked={withInstrumental}
            onChange={(event) => setWithInstrumental(event.target.checked)}
            aria-label="Play with instrumental"
          />
          <span>With instrumental</span>
        </label>
        <span className="mono">{playTime.toFixed(1)}s / {vocalDuration ? vocalDuration.toFixed(1) : '—'}s</span>
        {vocalAssetId && (
          <span className="vocal-clip-label">
            {jobMockVocal
              ? (jobMockClone ? VOCAL_MOCK_CLONE_LABEL : VOCAL_MOCK_CLIP_LABEL)
              : VOCAL_SOULX_CLIP_LABEL}
          </span>
        )}
        {jobStatus && <span className="mono vocal-muted">Job {jobStatus}</span>}
        {jobId && (jobStatus === 'queued' || jobStatus === 'running') && (
          <button
            type="button"
            className="button secondary compact"
            disabled={cancellingJob}
            onClick={() => void cancelActiveJob()}
          >
            {cancellingJob ? 'Cancelling…' : 'Cancel job'}
          </button>
        )}
      </div>

      <audio
        ref={vocalRef}
        preload="metadata"
        aria-label="Mock vocal playback"
        src={vocalAssetId ? `/api/assets/${encodeURIComponent(vocalAssetId)}/file` : undefined}
        onTimeUpdate={(event) => setPlayTime(event.currentTarget.currentTime)}
        onEnded={() => setPlaying(false)}
      />
      <audio
        ref={instrumentalRef}
        preload="metadata"
        aria-label="Instrumental alignment playback"
        src={alignAssetId ? `/api/assets/${encodeURIComponent(alignAssetId)}/file` : undefined}
        onTimeUpdate={(event) => {
          if (withInstrumental && playing) setPlayTime(event.currentTarget.currentTime);
        }}
      />

      {consentOpen && (
        <div className="modal-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) cancelConsent(); }}>
          <div className="modal-card vocal-consent-card" role="dialog" aria-modal="true" aria-labelledby="vocal-consent-title">
            <h2 id="vocal-consent-title">Reference voice consent</h2>
            <p className="modal-copy">
              {soulxVoiceSelected
                ? 'Real local singing synthesis — confirm rights and AI disclosure obligations.'
                : 'Experimental mock preview only — not a real clone.'}
            </p>
            <blockquote className="vocal-consent-statement">{consentStatement}</blockquote>
            <label className="vocal-consent-check">
              <input type="checkbox" checked={consentChecked} onChange={(event) => setConsentChecked(event.target.checked)} />
              <span>I confirm this exact statement</span>
            </label>
            <div className="modal-actions">
              <button type="button" className="button secondary" onClick={cancelConsent}>Cancel</button>
              <button type="button" className="button primary" disabled={!consentChecked} onClick={confirmConsent}>Confirm consent</button>
            </div>
          </div>
        </div>
      )}

      {system?.ffmpeg?.found === false && (
        <p className="vocal-muted">FFmpeg isn't installed. WAV export still works for mock vocal stems; MP3 needs FFmpeg.</p>
      )}
    </div>
  );
}

function SessionLyricsHeader() {
  return (
    <div className="vocal-lyrics-head">
      <h2 className="vocal-panel-title">Lyrics lane</h2>
      <span className="vocal-splitter-tag">{VOCAL_SPLITTER_LABEL}</span>
    </div>
  );
}