import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  ApiError,
  cancelTtsJob,
  createTtsClonePreview,
  createTtsJob,
  deleteSpeechAsset,
  exportAsset,
  forgetSpeechAsset,
  formatDuration,
  getSong,
  getSongs,
  getTtsVoices,
  listRememberedSpeechAssets,
  rememberSpeechAsset,
  watchTtsJob,
} from '../../lib/api';
import type { Asset, TtsJob, TtsVoice } from '../../lib/types';
import { EmptyState, ErrorNotice, PageHeading, useApp } from '../../app/App';
import {
  SPEECH_ARTICLE_50_EXPORT_NOTE,
  SPEECH_KOKORO_LABEL,
  SPEECH_MOCK_LABEL,
  TTS_CLONE_UNAVAILABLE_MESSAGE,
  VOCAL_CLONE_CONSENT_STATEMENT,
  VOCAL_MOCK_CLONE_LABEL,
  VOCAL_SPLITTER_LABEL,
} from './constants';
import { splitScriptSentences } from './sentences';
import { buildSrt, buildVtt, cuesFromDurations } from './subtitles';

const FFMPEG_MISSING_MESSAGE = "FFmpeg isn't installed. Export to WAV still works; MP3 and FLAC need FFmpeg.";
const FFMPEG_PENDING_MESSAGE = 'Waiting for FFmpeg status from the local API.';
const MAX_SCRIPT = 10_000;

interface SentenceRow {
  id: string;
  text: string;
  previewAssetId?: string;
  previewMock?: boolean;
  previewBusy?: boolean;
  narrationAssetId?: string;
  narrationDuration?: number;
  narrationStatus?: 'idle' | 'queued' | 'running' | 'done' | 'failed';
}

function originLabel(mock?: boolean, clonePreview?: boolean): string {
  if (clonePreview) return VOCAL_MOCK_CLONE_LABEL;
  return mock ? SPEECH_MOCK_LABEL : SPEECH_KOKORO_LABEL;
}

function uid(): string {
  return Math.random().toString(36).slice(2, 10);
}

export function NarratePage() {
  const { projectId, projects, setProjectId, system } = useApp();
  const scopedProjectId = projectId || (typeof window !== 'undefined' ? window.localStorage.getItem('openmusic-project') ?? '' : '');

  const [voicesPayload, setVoicesPayload] = useState<Awaited<ReturnType<typeof getTtsVoices>>>();
  const [mockPreview, setMockPreview] = useState(false);
  const [script, setScript] = useState('');
  const [speed, setSpeed] = useState(1);
  const [voiceId, setVoiceId] = useState('');
  const [sentences, setSentences] = useState<SentenceRow[]>([]);
  const [error, setError] = useState<{ message: string; details?: string }>();
  const [exportMessage, setExportMessage] = useState('');
  const [libraryItems, setLibraryItems] = useState<Asset[]>([]);
  const [libraryLoading, setLibraryLoading] = useState(false);
  const [libraryError, setLibraryError] = useState('');
  const [libraryRevision, setLibraryRevision] = useState(0);
  const [narrationBusy, setNarrationBusy] = useState(false);
  const [narrationProgress, setNarrationProgress] = useState('');
  const [activeJob, setActiveJob] = useState<TtsJob>();
  const [cloneOpen, setCloneOpen] = useState(false);
  const [cloneReferenceId, setCloneReferenceId] = useState('');
  const [cloneText, setCloneText] = useState('');
  const [cloneConsentOpen, setCloneConsentOpen] = useState(false);
  const [cloneConsentChecked, setCloneConsentChecked] = useState(false);
  const [cloneJob, setCloneJob] = useState<TtsJob>();
  const [cloneBusy, setCloneBusy] = useState(false);
  const [referenceAssets, setReferenceAssets] = useState<Asset[]>([]);
  const [exportMenuAsset, setExportMenuAsset] = useState<string | null>(null);
  const [exporting, setExporting] = useState(false);
  const [playingId, setPlayingId] = useState<string | null>(null);
  const stopWatch = useRef<(() => void) | null>(null);
  const playlistRef = useRef<HTMLAudioElement | null>(null);
  const libraryAudioRef = useRef<HTMLAudioElement | null>(null);
  const previewAudioRef = useRef<HTMLAudioElement | null>(null);
  const [playlistIndex, setPlaylistIndex] = useState<number | null>(null);

  const refreshVoices = useCallback(async () => {
    try {
      const payload = await getTtsVoices();
      setVoicesPayload(payload);
      setError(undefined);
    } catch (cause) {
      setError({ message: cause instanceof Error ? cause.message : 'Could not load TTS voices.' });
    }
  }, []);

  useEffect(() => { void refreshVoices(); }, [refreshVoices]);
  useEffect(() => {
    if (mockPreview && voicesPayload?.mock) setMockPreview(false);
  }, [mockPreview, voicesPayload?.mock]);

  const serverMock = voicesPayload?.mock ?? false;
  const kokoroUnavailable = !serverMock && voicesPayload && !voicesPayload.available;
  const kokoroLoading = !serverMock && voicesPayload?.status === 'loading';
  const effectiveMock = serverMock || mockPreview;
  const installHint = voicesPayload?.install_hint ?? undefined;

  const selectableVoices = useMemo((): TtsVoice[] => {
    if (!voicesPayload) return [];
    if (serverMock) return voicesPayload.items;
    if (effectiveMock) {
      const kokoroVoice = voicesPayload.items.find((item) => item.id === voiceId);
      const mocks = voicesPayload.mock_voices ?? [];
      if (kokoroVoice && mocks.some((m) => m.id === kokoroVoice.id)) {
        return mocks;
      }
      return mocks.length ? mocks : voicesPayload.items;
    }
    return voicesPayload.items;
  }, [voicesPayload, serverMock, effectiveMock, voiceId]);

  useEffect(() => {
    const list = selectableVoices.filter((item) => item.available);
    if (!list.length) return;
    if (!voiceId || !list.some((item) => item.id === voiceId)) {
      setVoiceId(list[0]?.id ?? 'mock-narrator');
    }
  }, [selectableVoices, voiceId]);

  useEffect(() => {
    const parts = splitScriptSentences(script);
    setSentences((current) => {
      const next: SentenceRow[] = parts.map((text, index) => {
        const existing = current.find((row) => row.text === text && row.id === current[index]?.id);
        return existing ?? { id: uid(), text, narrationStatus: 'idle' };
      });
      return next;
    });
  }, [script]);

  const backendChip = !voicesPayload
    ? { label: 'Loading backend…', title: 'Loading TTS backend status', tone: 'neutral' as const }
    : serverMock
      ? { label: 'mock', title: 'Mock TTS engine', tone: 'mock' as const }
      : voicesPayload.available
        ? { label: 'Kokoro local service', title: 'Kokoro-82M loopback service', tone: 'online' as const }
        : kokoroLoading
          ? { label: 'Kokoro loading…', title: installHint ?? 'Kokoro is starting', tone: 'neutral' as const }
          : { label: 'Kokoro unavailable — install instructions', title: installHint ?? 'Kokoro unavailable', tone: 'danger' as const };

  const canSynthesize = Boolean(voiceId) && (serverMock || voicesPayload?.available || effectiveMock);

  const ttsBody = (text: string) => ({
    text,
    voice: voiceId,
    speed,
    ...(scopedProjectId ? { project_id: scopedProjectId } : {}),
    ...(effectiveMock && !serverMock ? { backend: 'mock' as const } : {}),
  });

  const completeJob = useCallback(async (job: TtsJob) => {
    const assetId = job.asset_id ?? job.asset_ids[0];
    if (!assetId || !scopedProjectId) return { assetId: undefined as string | undefined, duration: 0, mock: job.mock_speech };
    rememberSpeechAsset(scopedProjectId, assetId);
    setLibraryRevision((v) => v + 1);
    const asset = await (await fetch(`/api/assets/${encodeURIComponent(assetId)}`)).json() as Asset;
    return { assetId, duration: asset.duration_s ?? 0, mock: job.mock_speech };
  }, [scopedProjectId]);

  const runTtsAndWait = (text: string, onUpdate?: (job: TtsJob) => void): Promise<TtsJob> => new Promise((resolve, reject) => {
    stopWatch.current?.();
    void createTtsJob(ttsBody(text))
      .then((created) => {
        stopWatch.current = watchTtsJob(
          created.job_id,
          (job) => {
            setActiveJob(job);
            onUpdate?.(job);
          },
          (job) => resolve(job),
          (message) => reject(new Error(message)),
        );
      })
      .catch(reject);
  });

  const previewSentence = async (rowId: string) => {
    const row = sentences.find((item) => item.id === rowId);
    if (!row || !canSynthesize) return;
    setError(undefined);
    setSentences((current) => current.map((item) => item.id === rowId ? { ...item, previewBusy: true } : item));
    try {
      const job = await runTtsAndWait(row.text);
      const result = await completeJob(job);
      setSentences((current) => current.map((item) => item.id === rowId
        ? { ...item, previewBusy: false, previewAssetId: result.assetId, previewMock: job.mock_speech }
        : item));
      const audio = previewAudioRef.current;
      if (audio && result.assetId) {
        audio.src = `/api/assets/${encodeURIComponent(result.assetId)}/file`;
        void audio.play();
      }
    } catch (cause) {
      const message = cause instanceof ApiError ? cause.message : cause instanceof Error ? cause.message : 'Preview failed.';
      setError({ message, details: cause instanceof ApiError ? cause.details : undefined });
      setSentences((current) => current.map((item) => item.id === rowId ? { ...item, previewBusy: false } : item));
    } finally {
      setActiveJob(undefined);
      stopWatch.current?.();
    }
  };

  const renderFullNarration = async () => {
    if (!sentences.length || !canSynthesize || narrationBusy) return;
    setNarrationBusy(true);
    setError(undefined);
    setNarrationProgress('Queuing narration…');
    setSentences((current) => current.map((item) => ({
      ...item,
      narrationStatus: 'queued',
      narrationAssetId: undefined,
      narrationDuration: undefined,
    })));
    const queue = [...sentences];
    try {
      for (let index = 0; index < queue.length; index += 1) {
        const row = queue[index];
        setNarrationProgress(`Rendering sentence ${index + 1} of ${queue.length}…`);
        setSentences((current) => current.map((item, i) => i === index ? { ...item, narrationStatus: 'running' } : item));
        const job = await runTtsAndWait(row.text);
        const result = await completeJob(job);
        setSentences((current) => current.map((item, i) => i === index
          ? {
            ...item,
            narrationStatus: 'done',
            narrationAssetId: result.assetId,
            narrationDuration: result.duration,
          }
          : item));
      }
      setNarrationProgress('Full narration ready.');
    } catch (cause) {
      const message = cause instanceof ApiError ? cause.message : cause instanceof Error ? cause.message : 'Narration failed.';
      setError({ message, details: cause instanceof ApiError ? cause.details : undefined });
      setNarrationProgress('');
    } finally {
      setNarrationBusy(false);
      setActiveJob(undefined);
      stopWatch.current?.();
    }
  };

  const cloneReferenceOptions = useMemo(() => {
    const merged = new Map<string, Asset>();
    for (const asset of [...referenceAssets, ...libraryItems]) merged.set(asset.id, asset);
    return [...merged.values()];
  }, [referenceAssets, libraryItems]);

  const playlistAssets = sentences
    .filter((row) => row.narrationAssetId)
    .map((row) => ({ id: row.narrationAssetId as string, text: row.text, duration_s: row.narrationDuration ?? 0 }));

  const playPlaylist = (start = 0) => {
    if (!playlistAssets.length) return;
    const audio = playlistRef.current;
    if (!audio) return;
    let cursor = start;
    const playAt = (index: number) => {
      const item = playlistAssets[index];
      if (!item) {
        setPlaylistIndex(null);
        return;
      }
      setPlaylistIndex(index);
      audio.src = `/api/assets/${encodeURIComponent(item.id)}/file`;
      void audio.play().catch(() => setPlaylistIndex(null));
    };
    audio.onended = () => {
      cursor += 1;
      if (cursor < playlistAssets.length) playAt(cursor);
      else setPlaylistIndex(null);
    };
    playAt(cursor);
  };

  const downloadSubtitles = (kind: 'srt' | 'vtt') => {
    const rows = sentences
      .filter((row) => row.narrationAssetId && row.narrationDuration && row.narrationDuration > 0)
      .map((row) => ({ text: row.text, duration_s: row.narrationDuration as number }));
    if (rows.length < 2) {
      setError({ message: 'Render full narration first so subtitle timings use measured durations.' });
      return;
    }
    let content: string;
    try {
      const cues = cuesFromDurations(rows);
      content = kind === 'srt' ? buildSrt(cues) : buildVtt(cues);
    } catch (cause) {
      setError({ message: cause instanceof Error ? cause.message : 'Could not build subtitles from the measured durations.' });
      return;
    }
    const blob = new Blob([content], { type: 'text/plain;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = `narration.${kind}`;
    anchor.click();
    URL.revokeObjectURL(url);
  };

  useEffect(() => {
    if (!scopedProjectId) {
      setLibraryItems([]);
      return;
    }
    let active = true;
    setLibraryLoading(true);
    void listRememberedSpeechAssets(scopedProjectId)
      .then((items) => { if (active) setLibraryItems(items); })
      .catch((cause: unknown) => {
        if (active) setLibraryError(cause instanceof Error ? cause.message : 'Could not load speech library.');
      })
      .finally(() => { if (active) setLibraryLoading(false); });
    return () => { active = false; };
  }, [scopedProjectId, libraryRevision]);

  useEffect(() => {
    if (!scopedProjectId) {
      setReferenceAssets([]);
      return;
    }
    let cancelled = false;
    void (async () => {
      try {
        const songs = await getSongs(scopedProjectId);
        const assets: Asset[] = [];
        for (const song of songs.slice(0, 25)) {
          const detail = await getSong(song.id);
          for (const asset of detail.assets ?? []) {
            if (asset.kind === 'audio' || asset.kind === 'vocal' || asset.kind === 'stem' || asset.kind === 'speech') {
              assets.push(asset);
            }
          }
        }
        if (!cancelled) setReferenceAssets(assets);
      } catch {
        if (!cancelled) setReferenceAssets([]);
      }
    })();
    return () => { cancelled = true; };
  }, [scopedProjectId]);

  const ffmpegAvailable = system?.ffmpeg?.found === true;
  const ffmpegMissing = system?.ffmpeg?.found === false;

  const downloadAsset = async (assetId: string, format: 'wav' | 'mp3' | 'flac') => {
    setExporting(true);
    setExportMessage('');
    try {
      const { export_id } = await exportAsset(assetId, format);
      setExportMessage(SPEECH_ARTICLE_50_EXPORT_NOTE);
      const response = await fetch(`/api/exports/${encodeURIComponent(export_id)}/file`);
      if (!response.ok) throw new Error(`Export failed (${response.status}).`);
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = url;
      anchor.download = `speech-${assetId.slice(0, 8)}.${format}`;
      anchor.click();
      URL.revokeObjectURL(url);
    } catch (cause) {
      setLibraryError(cause instanceof Error ? cause.message : 'Could not export this clip.');
    } finally {
      setExporting(false);
      setExportMenuAsset(null);
    }
  };

  const removeLibraryItem = async (asset: Asset) => {
    if (!scopedProjectId) return;
    const label = String(asset.metadata?.text ?? asset.id.slice(0, 8)).slice(0, 80);
    if (!window.confirm(`Delete "${label}"? This can't be undone.`)) return;
    try {
      await deleteSpeechAsset(asset.id);
      forgetSpeechAsset(scopedProjectId, asset.id);
      setLibraryItems((current) => current.filter((item) => item.id !== asset.id));
      if (playingId === asset.id) setPlayingId(null);
    } catch (cause) {
      setLibraryError(cause instanceof Error ? cause.message : 'Could not delete this clip.');
    }
  };

  const playLibraryAsset = (assetId: string) => {
    setPlayingId(assetId);
    const audio = libraryAudioRef.current;
    if (!audio) return;
    audio.src = `/api/assets/${encodeURIComponent(assetId)}/file`;
    void audio.play().catch(() => setPlayingId(null));
  };

  const openCloneFlow = () => {
    setCloneText(sentences[0]?.text ?? (script.trim().slice(0, 200) || 'Preview line.'));
    setCloneReferenceId(cloneReferenceOptions[0]?.id ?? '');
    setCloneConsentChecked(false);
    setCloneOpen(true);
  };

  const submitClonePreview = async (useMock: boolean) => {
    if (!cloneReferenceId || !cloneText.trim() || !cloneConsentChecked) return;
    setCloneBusy(true);
    setError(undefined);
    setCloneJob(undefined);
    stopWatch.current?.();
    try {
      const body = {
        text: cloneText.trim(),
        ...(scopedProjectId ? { project_id: scopedProjectId } : {}),
        ...(useMock ? { backend: 'mock' as const } : {}),
        reference: {
          asset_id: cloneReferenceId,
          consent: { confirmed: true, statement: VOCAL_CLONE_CONSENT_STATEMENT },
        },
      };
      const created = await createTtsClonePreview(body);
      stopWatch.current = watchTtsJob(
        created.job_id,
        (job) => setCloneJob(job),
        async (job) => {
          setCloneJob(job);
          setCloneBusy(false);
          if (job.asset_id && scopedProjectId) {
            rememberSpeechAsset(scopedProjectId, job.asset_id);
            setLibraryRevision((v) => v + 1);
          }
        },
        (message) => {
          setCloneBusy(false);
          setError({ message });
        },
      );
    } catch (cause) {
      setCloneBusy(false);
      const message = cause instanceof ApiError ? cause.message : cause instanceof Error ? cause.message : 'Clone preview failed.';
      setError({ message, details: cause instanceof ApiError ? cause.details : undefined });
    }
  };

  const cancelActiveJob = async () => {
    if (!activeJob?.job_id) return;
    try {
      await cancelTtsJob(activeJob.job_id);
      stopWatch.current?.();
    } catch (cause) {
      setError({ message: cause instanceof Error ? cause.message : 'Could not cancel TTS job.' });
    }
  };

  return (
    <div className="narrate-page">
      <PageHeading
        eyebrow="SCRIPT TO SPEECH"
        title="Narration"
        subtitle="Segment a script, preview sentences, and assemble subtitles from measured durations — with honest mock and Kokoro labels."
        actions={(
          <div className="narrate-backend-chip sfx-backend-chip" title={backendChip.title} data-tone={backendChip.tone}>
            <span className={`status-dot ${backendChip.tone === 'danger' ? 'danger' : backendChip.tone === 'mock' ? 'neutral' : backendChip.tone === 'neutral' ? 'neutral' : 'online'}`} />
            <span>{backendChip.label}</span>
          </div>
        )}
      />

      {error && <ErrorNotice message={error.message} details={error.details} onDismiss={() => setError(undefined)} />}
      {exportMessage && <p className="narrate-export-note" role="status">{exportMessage}</p>}

      {kokoroUnavailable && !mockPreview && (
        <section className="narrate-backend-unavailable backend-unavailable" role="alert" aria-labelledby="narrate-kokoro-unavailable-title">
          <span className="backend-unavailable-icon">!</span>
          <div className="backend-unavailable-copy">
            <strong id="narrate-kokoro-unavailable-title">Kokoro is selected, but the local TTS service is unavailable.</strong>
            <p>OpenMusic will not switch to mock speech automatically. Use mock preview explicitly or install Kokoro.</p>
            {installHint && <p className="narrate-install-hint" role="status">{installHint}</p>}
            <div className="backend-actions">
              <button type="button" className="button primary" onClick={() => setMockPreview(true)}>Use mock speech preview</button>
            </div>
          </div>
        </section>
      )}

      {mockPreview && !serverMock && (
        <section className="backend-mock narrate-mock-preview" aria-labelledby="narrate-mock-preview-title">
          <div className="backend-mock-copy">
            <strong id="narrate-mock-preview-title">Mock speech preview is selected.</strong>
            <p>Results will be clearly labeled mock speech. Install Kokoro for real synthesis.</p>
          </div>
          <button type="button" className="button secondary" onClick={() => setMockPreview(false)}>Back to Kokoro backend</button>
        </section>
      )}

      <div className="narrate-layout">
        <section className="studio-card narrate-script-card">
          <div className="studio-card-head">
            <div>
              <span className="section-index">01</span>
              <div>
                <p className="eyebrow">SCRIPT</p>
                <h2>Narration script</h2>
              </div>
            </div>
            <span className="vocal-splitter-tag">{VOCAL_SPLITTER_LABEL}</span>
          </div>
          <label className="field-label" htmlFor="narrate-script">Script text</label>
          <textarea
            id="narrate-script"
            aria-label="Narration script"
            value={script}
            onChange={(event) => setScript(event.target.value.slice(0, MAX_SCRIPT))}
            placeholder="Write your narration. Sentences split on . ? ! …"
            rows={8}
          />
          <div className="textarea-foot"><span>1–10,000 characters</span><span className="mono">{script.length}/{MAX_SCRIPT}</span></div>

          <div className="narrate-voice-row">
            <label className="field-label" htmlFor="narrate-voice">Voice</label>
            <select id="narrate-voice" aria-label="TTS voice" value={voiceId} onChange={(event) => setVoiceId(event.target.value)}>
              {selectableVoices.map((voice) => (
                <option key={voice.id} value={voice.id}>
                  {voice.name}
                  {voice.experimental ? ' · experimental mock voice' : voice.language ? ` · ${voice.language}` : ''}
                </option>
              ))}
            </select>
            <label className="field-label" htmlFor="narrate-speed">Speed {speed.toFixed(1)}×</label>
            <input
              id="narrate-speed"
              aria-label="Speech speed"
              type="range"
              min={0.5}
              max={2}
              step={0.1}
              value={speed}
              onChange={(event) => setSpeed(Number(event.target.value))}
            />
          </div>
        </section>

        <section className="studio-card narrate-sentences-card">
          <span className="section-index">02</span>
          <p className="eyebrow">SENTENCES</p>
          <h2>{sentences.length} sentence{sentences.length === 1 ? '' : 's'}</h2>
          {!sentences.length && <EmptyState icon="⏺" title="No sentences yet" message="Type a script to segment it with the basic splitter." />}
          <ul className="narrate-sentence-list">
            {sentences.map((row, index) => (
              <li key={row.id} className="narrate-sentence-chip" data-status={row.narrationStatus ?? 'idle'}>
                <span className="narrate-sentence-index">{index + 1}</span>
                <p className="narrate-sentence-text">{row.text}</p>
                <div className="narrate-sentence-actions">
                  <button
                    type="button"
                    className="button secondary"
                    aria-label={`Preview sentence ${index + 1}`}
                    disabled={!canSynthesize || row.previewBusy || narrationBusy}
                    onClick={() => void previewSentence(row.id)}
                  >
                    {row.previewBusy ? 'Rendering…' : 'Preview'}
                  </button>
                  {row.previewAssetId && (
                    <span className="narrate-origin-label" data-mock={row.previewMock ? 'true' : 'false'}>
                      {originLabel(row.previewMock)}
                    </span>
                  )}
                  {row.narrationStatus && row.narrationStatus !== 'idle' && (
                    <span className="narrate-sentence-status" role="status">{row.narrationStatus}</span>
                  )}
                </div>
              </li>
            ))}
          </ul>
          <div className="narrate-narration-actions">
            <button
              type="button"
              className="button primary"
              disabled={!sentences.length || !canSynthesize || narrationBusy}
              onClick={() => void renderFullNarration()}
            >
              {narrationBusy ? 'Rendering full narration…' : 'Render full narration'}
            </button>
            {activeJob && (activeJob.status === 'queued' || activeJob.status === 'running') && (
              <button type="button" className="button secondary" onClick={() => void cancelActiveJob()}>Cancel job</button>
            )}
            {narrationProgress && <p className="narrate-progress" role="status">{narrationProgress}</p>}
          </div>

          {playlistAssets.length > 0 && (
            <section className="narrate-playlist" aria-labelledby="narrate-playlist-title">
              <h3 id="narrate-playlist-title">Assembled narration</h3>
              <button type="button" className="button secondary" onClick={() => void playPlaylist(0)}>Play playlist in order</button>
              {playlistIndex !== null && <p className="narrate-playlist-now" role="status">Playing sentence {playlistIndex + 1}</p>}
              <audio ref={playlistRef} className="narrate-playlist-audio" controls aria-label="Assembled narration playlist" />
              <div className="narrate-subtitle-actions">
                <button type="button" className="button secondary" onClick={() => downloadSubtitles('srt')}>Download SRT</button>
                <button type="button" className="button secondary" onClick={() => downloadSubtitles('vtt')}>Download VTT</button>
              </div>
              <ol className="narrate-playlist-items">
                {playlistAssets.map((item, index) => (
                  <li key={item.id} data-asset-id={item.id} data-duration-s={item.duration_s}>
                    <span>{index + 1}. {item.text}</span>
                    <span className="mono">{formatDuration(item.duration_s)}</span>
                    <button type="button" className="button ghost" onClick={() => setExportMenuAsset(item.id)}>Export</button>
                  </li>
                ))}
              </ol>
              {ffmpegMissing && <p className="export-ffmpeg-note" role="status">{FFMPEG_MISSING_MESSAGE}</p>}
            </section>
          )}
        </section>
      </div>

      <section className="studio-card narrate-clone-card">
        <span className="section-index">03</span>
        <p className="eyebrow">EXPERIMENTAL</p>
        <h2>Try a reference voice (experimental)</h2>
        <p className="muted">Consent-gated mock clone preview only — not a real voice clone.</p>
        <button type="button" className="button secondary" onClick={openCloneFlow}>Open clone-preview flow</button>
        {cloneJob?.status === 'succeeded' && (
          <p className="narrate-clone-result" role="status">{VOCAL_MOCK_CLONE_LABEL}</p>
        )}
      </section>

      <section className="studio-card narrate-library-card">
        <span className="section-index">04</span>
        <p className="eyebrow">LIBRARY</p>
        <h2>Speech assets</h2>
        <div className="narrate-library-scope">
          <label className="field-label" htmlFor="narrate-project">Project</label>
          <select
            id="narrate-project"
            aria-label="Speech library project"
            value={scopedProjectId}
            onChange={(event) => setProjectId(event.target.value)}
          >
            {!projects.length && <option value="">No project</option>}
            {projects.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
          </select>
        </div>
        {libraryError && <p className="form-error" role="alert">{libraryError}</p>}
        {libraryLoading && <p role="status">Loading speech library…</p>}
        {!libraryLoading && !libraryItems.length && (
          <EmptyState icon="⏺" title="No speech clips yet" message="Preview sentences or render narration to populate this list for the current project." />
        )}
        <ul className="narrate-library-list">
          {libraryItems.map((asset) => {
            const meta = asset.metadata ?? {};
            const mock = Boolean(meta.mock_speech ?? meta.mock);
            const label = String(meta.text ?? asset.id.slice(0, 8));
            return (
              <li key={asset.id} className="narrate-library-row">
                <span className="narrate-origin-label" data-mock={mock ? 'true' : 'false'}>{originLabel(mock, Boolean(meta.mock_clone_preview))}</span>
                <span className="narrate-library-label">{label}</span>
                <span className="mono">{formatDuration(asset.duration_s)}</span>
                <button type="button" className="button secondary" onClick={() => playLibraryAsset(asset.id)}>Play</button>
                <button type="button" className="button secondary" onClick={() => setExportMenuAsset(asset.id)}>Export</button>
                <button type="button" className="button ghost" onClick={() => void removeLibraryItem(asset)}>Remove</button>
              </li>
            );
          })}
        </ul>
        <audio ref={libraryAudioRef} className="narrate-library-audio" aria-hidden={playingId === null} />
      </section>

      <audio ref={previewAudioRef} className="narrate-preview-audio" aria-label="Sentence preview audio" />

      {exportMenuAsset && (
        <div className="export-menu narrate-export-menu" role="menu">
          <div className="export-menu-title">
            <span>EXPORT SPEECH</span>
            <button className="icon-button" aria-label="Close export menu" type="button" onClick={() => setExportMenuAsset(null)}>×</button>
          </div>
          <button role="menuitem" type="button" onClick={() => void downloadAsset(exportMenuAsset, 'wav')} disabled={exporting}>◉ <span><strong>WAV</strong></span></button>
          <button
            role="menuitem"
            type="button"
            onClick={() => void downloadAsset(exportMenuAsset, 'mp3')}
            disabled={!ffmpegAvailable || exporting}
            title={ffmpegAvailable ? undefined : ffmpegMissing ? FFMPEG_MISSING_MESSAGE : FFMPEG_PENDING_MESSAGE}
          >
            ◉ <span><strong>MP3</strong></span><kbd>{ffmpegAvailable ? 'Ready' : 'FFmpeg'}</kbd>
          </button>
        </div>
      )}

      {cloneOpen && (
        <div className="modal-backdrop" role="presentation" onClick={() => setCloneOpen(false)}>
          <div className="modal-card narrate-clone-modal" role="dialog" aria-modal="true" aria-labelledby="narrate-clone-title" onClick={(event) => event.stopPropagation()}>
            <h2 id="narrate-clone-title">Reference voice clone preview</h2>
            <label className="field-label" htmlFor="narrate-clone-reference">Reference audio</label>
            <select
              id="narrate-clone-reference"
              aria-label="Reference audio asset"
              value={cloneReferenceId}
              onChange={(event) => {
                setCloneReferenceId(event.target.value);
                setCloneConsentChecked(false);
              }}
            >
              <option value="">Select reference</option>
              {cloneReferenceOptions.map((asset) => <option key={asset.id} value={asset.id}>{asset.id.slice(0, 10)}… · {asset.kind}</option>)}
            </select>
            <label className="field-label" htmlFor="narrate-clone-text">Preview text</label>
            <textarea id="narrate-clone-text" aria-label="Clone preview text" value={cloneText} onChange={(event) => setCloneText(event.target.value.slice(0, 500))} rows={3} />
            <div className="narrate-clone-buttons">
              <button type="button" className="button secondary" onClick={() => setCloneConsentOpen(true)} disabled={!cloneReferenceId}>Review consent</button>
              <button
                type="button"
                className="button primary"
                disabled={cloneBusy || !cloneReferenceId || !cloneConsentChecked}
                onClick={() => void submitClonePreview(effectiveMock)}
              >
                {cloneBusy ? 'Rendering…' : effectiveMock ? 'Run mock clone preview' : 'Run clone preview (no mock override)'}
              </button>
            </div>
            {!effectiveMock && (
              <p className="muted">Without mock preview selected, the API returns an honest 409 because no cloning backend is integrated.</p>
            )}
            <button type="button" className="button ghost" onClick={() => setCloneOpen(false)}>Close</button>
          </div>
        </div>
      )}

      {cloneConsentOpen && (
        <div className="modal-backdrop" role="presentation">
          <div className="modal-card vocal-consent-card" role="dialog" aria-modal="true" aria-labelledby="narrate-consent-title">
            <h2 id="narrate-consent-title">Reference voice consent</h2>
            <p>Voice cloning requires explicit consent:</p>
            <blockquote className="vocal-consent-statement">{VOCAL_CLONE_CONSENT_STATEMENT}</blockquote>
            <label className="vocal-consent-check">
              <input type="checkbox" checked={cloneConsentChecked} onChange={(event) => setCloneConsentChecked(event.target.checked)} />
              I confirm this statement
            </label>
            <div className="modal-actions">
              <button type="button" className="button secondary" onClick={() => { setCloneConsentOpen(false); setCloneConsentChecked(false); }}>Cancel</button>
              <button
                type="button"
                className="button primary"
                disabled={!cloneConsentChecked}
                onClick={() => {
                  setCloneConsentOpen(false);
                  if (!effectiveMock) {
                    void submitClonePreview(false);
                    return;
                  }
                  void submitClonePreview(true);
                }}
              >
                Confirm consent
              </button>
            </div>
          </div>
        </div>
      )}

      {error?.message.includes(TTS_CLONE_UNAVAILABLE_MESSAGE) && (
        <p className="narrate-clone-409" role="alert">{TTS_CLONE_UNAVAILABLE_MESSAGE}</p>
      )}
    </div>
  );
}