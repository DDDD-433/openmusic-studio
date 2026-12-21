import { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useLocation, useNavigate, useParams } from 'react-router-dom';
import {
  ApiError, cancelGeneration, coverSong, createStemJob, createVersion, deleteGeneration, extendSong, exportAsset,
  generationAsset, generationLyrics, generationTakes, getSong, getSongs, getStemJob, patchGeneration, repaintSong,
  updateSong, watchGeneration,
} from '../../lib/api';
import type { Asset, Generation, SongDetail, StemJob } from '../../lib/types';
import { ErrorNotice, GenerationNotice, LicenseBadge, PageHeading, useApp } from '../../app/App';

const EXTEND_UNSUPPORTED_MESSAGE = "This model doesn't support extend. Try the base model or a new generation.";
const REPAINT_HINT = 'Select a region on the waveform first.';
const LYRICS_STUB_MESSAGE = "Lyrics generation isn't available yet — it's planned for a later phase.";
const FFMPEG_MISSING_MESSAGE = "FFmpeg isn't installed. Export to WAV still works; MP3 and stems need FFmpeg.";
const FFMPEG_PENDING_MESSAGE = 'Checking local FFmpeg availability…';
const DEMUCS_FALLBACK_HINT = "Demucs is not installed. Install it with 'pip install demucs' and put 'demucs' on PATH (or set OPENMUSIC_DEMUCS_PATH). OpenMusic Studio never bundles Demucs or its weights; the pretrained weights are research-only.";
const DEMUCS_FALLBACK_CAVEAT = 'Demucs code is MIT, but the pretrained weights are research-only: the author states their license is not clear and that they were provided only for scientific purposes. htdemucs was trained on MUSDB18-HQ (largely CC BY-NC-SA / educational-only) plus undocumented Meta data. Commercial stem use requires your own licensed separation model.';
const STEM_ORDER = ['vocals', 'drums', 'bass', 'other'];

interface CoverReference {
  asset: Asset;
  songTitle: string;
  version: number;
  take?: number;
}

export function SongWorkspace() {
  const { songId = '' } = useParams();
  const { models, health, system, project, allowRestricted, allowNoncommercial, chooseTrack, playerTrack, playerTime, isPlaying, togglePlayback, seekPlayback } = useApp();
  const [detail, setDetail] = useState<SongDetail>();
  const [selectedId, setSelectedId] = useState('');
  const [takeIndex, setTakeIndex] = useState(0);
  const [loading, setLoading] = useState(true);
  const [creating, setCreating] = useState(false);
  const [pending, setPending] = useState<Generation>();
  const [cancelBusy, setCancelBusy] = useState(false);
  const [exporting, setExporting] = useState(false);
  const [exportMenu, setExportMenu] = useState(false);
  const [stemDialog, setStemDialog] = useState(false);
  const [stemBusy, setStemBusy] = useState(false);
  const [stemJobId, setStemJobId] = useState('');
  const [stemJob, setStemJob] = useState<StemJob>();
  const [stemSourceId, setStemSourceId] = useState('');
  const [stemError, setStemError] = useState('');
  const [stemNotice, setStemNotice] = useState('');
  const [downloadingStem, setDownloadingStem] = useState('');
  const [error, setError] = useState<{ message: string; details?: string }>();
  const [exportMessage, setExportMessage] = useState('');
  const [range, setRange] = useState<{ start: number; end: number }>();
  const [dragStart, setDragStart] = useState<number | null>(null);
  const [extendOpen, setExtendOpen] = useState(false);
  const [extendSeconds, setExtendSeconds] = useState(30);
  const [extendPrompt, setExtendPrompt] = useState('');
  const [coverOpen, setCoverOpen] = useState(false);
  const [coverLoading, setCoverLoading] = useState(false);
  const [coverBusy, setCoverBusy] = useState(false);
  const [coverReferences, setCoverReferences] = useState<CoverReference[]>([]);
  const [coverRefId, setCoverRefId] = useState('');
  const [coverStrength, setCoverStrength] = useState(1);
  const [coverPrompt, setCoverPrompt] = useState('');
  const [coverError, setCoverError] = useState('');
  const [renaming, setRenaming] = useState(false);
  const [renameValue, setRenameValue] = useState('');
  const [renameBusy, setRenameBusy] = useState(false);
  const [renameError, setRenameError] = useState('');
  const [favoriteBusy, setFavoriteBusy] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [deleteBusy, setDeleteBusy] = useState(false);
  const [deleteError, setDeleteError] = useState('');
  const [lyricsEditing, setLyricsEditing] = useState(false);
  const [lyricsDraft, setLyricsDraft] = useState('');
  const [lyricsSaving, setLyricsSaving] = useState(false);
  const [lyricsSaved, setLyricsSaved] = useState(false);
  const [lyricsStubNote, setLyricsStubNote] = useState(false);
  const waveformRef = useRef<HTMLDivElement>(null);
  const stopWatching = useRef<(() => void) | null>(null);
  const navigate = useNavigate();
  const location = useLocation();

  const refresh = async (autoplay = false, targetId?: string) => {
    const value = await getSong(songId);
    setDetail(value);
    const versions = value.versions.slice().sort((a, b) => a.version - b.version);
    const target = targetId ? versions.find((item) => item.id === targetId) : undefined;
    const selected = target ?? versions.find((item) => item.status === 'succeeded' && item.version === Math.max(...versions.filter((v) => v.status === 'succeeded').map((v) => v.version))) ?? versions.at(-1);
    if (selected) {
      setSelectedId(selected.id);
      const asset = generationAsset(selected, value.assets);
      if (asset && (autoplay || playerTrack?.asset.id !== asset.id)) chooseTrack({ asset, title: value.song.title, version: selected.version }, autoplay);
    }
    return value;
  };

  const applyGenerationUpdate = (updated: Generation) => {
    setDetail((current) => current ? { ...current, versions: current.versions.map((version) => version.id === updated.id ? { ...version, ...updated } : version) } : current);
    setPending((current) => current && current.id === updated.id ? { ...current, ...updated } : current);
  };

  useEffect(() => {
    let active = true;
    setLoading(true);
    void getSong(songId).then((value) => {
      if (!active) return;
      setDetail(value);
      const versions = value.versions.slice().sort((a, b) => a.version - b.version);
      const latest = [...versions].reverse().find((item) => item.status === 'succeeded') ?? versions.at(-1);
      if (latest) {
        setSelectedId(latest.id);
        setTakeIndex(0);
        const asset = generationAsset(latest, value.assets);
        const autoplay = Boolean((location.state as { autoplay?: boolean } | null)?.autoplay);
        if (asset) chooseTrack({ asset, title: value.song.title, version: latest.version }, autoplay);
      }
    }).catch((cause: unknown) => {
      setError(describeError(cause, 'Could not load this song.'));
    }).finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [songId]);

  const versions = useMemo(() => detail?.versions.slice().sort((a, b) => a.version - b.version) ?? [], [detail]);
  const selected = versions.find((item) => item.id === selectedId) ?? versions.at(-1);
  const takes = useMemo(() => selected && detail ? generationTakes(selected, detail.assets) : [], [selected, detail]);
  const activeTake = takes.length ? takes[Math.min(takeIndex, takes.length - 1)] : undefined;
  const activeAsset = activeTake ?? (selected && detail ? generationAsset(selected, detail.assets) : undefined);
  const modelId = selected?.model_id ?? selected?.model ?? detail?.song.model_id;
  const model = models.find((item) => item.id === modelId);
  const duration = activeAsset?.duration_s ?? selected?.duration_s;
  const songLyrics = detail?.song.lyrics ?? '';
  const versionLyrics = selected ? generationLyrics(selected) : '';
  const versionDiffers = Boolean(versionLyrics) && versionLyrics !== songLyrics;
  const isTrackPlaying = Boolean(isPlaying && playerTrack?.asset.id === activeAsset?.id);
  const capabilities = health?.backends?.music_capabilities;
  const extendSupported = capabilities?.extend !== false;
  const repaintSupported = capabilities?.repaint !== false;
  const coverSupported = capabilities?.cover !== false;
  const hasSelection = Boolean(range && range.end - range.start > 0);
  const status = pending && ['queued', 'running'].includes(pending.status) ? pending : undefined;
  const actionBusy = creating || Boolean(status);
  const notice = status ?? (pending?.status === 'cancelled' ? pending : undefined);
  const demucsModel = models.find((item) => item.id === 'demucs-htdemucs');
  const demucsFound = system?.demucs?.found === true;
  const demucsStatusKnown = system?.demucs !== undefined;
  const demucsHint = system?.demucs?.hint ?? DEMUCS_FALLBACK_HINT;
  const demucsCaveat = demucsModel?.restriction ?? DEMUCS_FALLBACK_CAVEAT;
  const demucsLicense = demucsModel?.license.weights_license ?? 'research-only (code MIT; weights not commercially cleared)';
  const ffmpegAvailable = system?.ffmpeg?.found === true;
  const ffmpegMissing = system?.ffmpeg?.found === false;
  const commercialMode = project?.settings?.commercial_mode !== false;
  const stemGateReady = allowRestricted && Boolean(demucsModel) && (demucsModel?.license.commercial_ok === true || (!commercialMode && allowNoncommercial));
  const stemAssets = detail?.assets.filter((asset) => asset.kind === 'stem' && activeAsset && asset.metadata?.source_asset_id === activeAsset.id) ?? [];
  const jobStemSourceMatches = Boolean(activeAsset) && stemSourceId === activeAsset?.id;
  const stemRows = (stemAssets.length
    ? stemAssets.map((asset) => ({ name: String(asset.metadata?.stem ?? 'stem'), assetId: asset.id, duration: asset.duration_s }))
    : (jobStemSourceMatches && stemJob?.status === 'succeeded' ? stemJob.stems : []).map((stem) => ({ name: stem.name, assetId: stem.asset_id, duration: undefined as number | undefined })))
    .sort((a, b) => stemRank(a.name) - stemRank(b.name));
  const stemRunning = Boolean(stemJobId) || stemJob?.status === 'queued' || stemJob?.status === 'running';

  const switchVersion = (version: Generation) => {
    setSelectedId(version.id);
    setTakeIndex(0);
    setRange(undefined);
    if (!detail) return;
    const asset = generationAsset(version, detail.assets);
    if (asset) chooseTrack({ asset, title: detail.song.title, version: version.version }, false);
  };

  const switchTake = (index: number) => {
    if (!detail || !selected) return;
    const asset = takes[index];
    if (!asset) return;
    setTakeIndex(index);
    chooseTrack({ asset, title: detail.song.title, version: selected.version }, false);
  };

  const startEditGeneration = async (action: () => Promise<Generation>, fallback: string) => {
    if (!detail || actionBusy) return;
    setCreating(true);
    setError(undefined);
    setExportMessage('');
    setExtendOpen(false);
    try {
      const generation = await action();
      setPending(generation);
      setSelectedId(generation.id);
      setTakeIndex(0);
      setRange(undefined);
      if (generation.status === 'succeeded') await refresh(false, generation.id);
    } catch (cause) {
      setError(describeError(cause, fallback));
    } finally {
      setCreating(false);
    }
  };

  const makeVersion = () => {
    if (!detail) return;
    let nextSeed = ((selected?.seed ?? 0) + 1) % 2147483648;
    while (versions.some((item) => item.seed === nextSeed)) nextSeed = (nextSeed + 1) % 2147483648;
    void startEditGeneration(() => createVersion(detail.song.id, { seed: nextSeed, duration_s: Math.floor(duration ?? 30), variants: 1 }), 'Could not create another version.');
  };

  const runRepaint = () => {
    if (!detail || !range || range.end <= range.start || !activeAsset) return;
    void startEditGeneration(() => repaintSong(detail.song.id, { start_s: range.start, end_s: range.end, source_asset_id: activeAsset.id }), 'Could not repaint the selected region.');
  };

  const runExtend = () => {
    if (!detail) return;
    const body = { extra_s: extendSeconds, ...(extendPrompt.trim() ? { prompt: extendPrompt.trim() } : {}) };
    void startEditGeneration(() => extendSong(detail.song.id, body), 'Could not extend this version.');
  };

  const openCoverDialog = async () => {
    if (!detail?.song.project_id) return;
    setCoverOpen(true);
    setCoverLoading(true);
    setCoverError('');
    setCoverPrompt('');
    setCoverStrength(1);
    setCoverReferences([]);
    setCoverRefId('');
    try {
      const songs = await getSongs(detail.song.project_id);
      const found: CoverReference[] = [];
      for (const other of songs.filter((item) => item.id !== detail.song.id)) {
        const otherDetail = await getSong(other.id);
        for (const version of otherDetail.versions.filter((item) => item.status === 'succeeded')) {
          const versionTakes = generationTakes(version, otherDetail.assets);
          versionTakes.forEach((asset, index) => {
            found.push({ asset, songTitle: other.title, version: version.version, take: versionTakes.length > 1 ? index + 1 : undefined });
          });
        }
      }
      found.sort((a, b) => a.songTitle.localeCompare(b.songTitle) || a.version - b.version);
      setCoverReferences(found);
      setCoverRefId(found[0]?.asset.id ?? '');
    } catch (cause) {
      setCoverOpen(false);
      setError(describeError(cause, 'Could not load the reference tracks for this project.'));
    } finally {
      setCoverLoading(false);
    }
  };

  const confirmCover = async () => {
    if (!detail || !coverRefId || coverBusy) return;
    setCoverBusy(true);
    setCoverError('');
    try {
      const generation = await coverSong(detail.song.id, {
        reference_asset_id: coverRefId,
        cover_strength: coverStrength,
        ...(coverPrompt.trim() ? { prompt: coverPrompt.trim() } : {}),
      });
      setCoverOpen(false);
      setPending(generation);
      setSelectedId(generation.id);
      setTakeIndex(0);
      setRange(undefined);
      if (generation.status === 'succeeded') await refresh(false, generation.id);
    } catch (cause) {
      setCoverError(describeError(cause, 'Could not create the cover version.').message);
    } finally {
      setCoverBusy(false);
    }
  };

  const startRename = () => {
    if (!selected) return;
    setRenaming(true);
    setRenameValue(selected.label ?? '');
    setRenameError('');
  };

  const saveRename = async () => {
    if (!selected || renameBusy) return;
    setRenameBusy(true);
    setRenameError('');
    try {
      const updated = await patchGeneration(selected.id, { label: renameValue.trim() || null });
      applyGenerationUpdate(updated);
      setRenaming(false);
    } catch (cause) {
      setRenameError(describeError(cause, 'Could not rename this version.').message);
    } finally {
      setRenameBusy(false);
    }
  };

  const toggleFavorite = async () => {
    if (!selected || favoriteBusy) return;
    setFavoriteBusy(true);
    try {
      const updated = await patchGeneration(selected.id, { favorite: !selected.favorite });
      applyGenerationUpdate(updated);
    } catch (cause) {
      setError(describeError(cause, 'Could not update this version.'));
    } finally {
      setFavoriteBusy(false);
    }
  };

  const confirmDelete = async () => {
    if (!detail || !selected || deleteBusy) return;
    setDeleteBusy(true);
    setDeleteError('');
    try {
      await deleteGeneration(selected.id);
      if (pending?.id === selected.id) {
        stopWatching.current?.();
        setPending(undefined);
      }
      const remainingVersions = detail.versions.filter((version) => version.id !== selected.id);
      const remainingAssets = detail.assets.filter((asset) => asset.generation_id !== selected.id);
      setDetail({ ...detail, versions: remainingVersions, assets: remainingAssets });
      setDeleting(false);
      const next = nearestVersion(remainingVersions, selected.version);
      if (next) {
        setSelectedId(next.id);
        setTakeIndex(0);
        setRange(undefined);
        const asset = generationAsset(next, remainingAssets);
        if (asset) chooseTrack({ asset, title: detail.song.title, version: next.version }, false);
      } else {
        setSelectedId('');
        setRange(undefined);
      }
    } catch (cause) {
      setDeleteError(describeError(cause, 'Could not delete this version.').message);
    } finally {
      setDeleteBusy(false);
    }
  };

  const startLyricsEdit = () => {
    setLyricsDraft(songLyrics);
    setLyricsEditing(true);
    setLyricsSaved(false);
    setLyricsStubNote(false);
  };

  const saveLyrics = async () => {
    if (!detail || lyricsSaving) return;
    setLyricsSaving(true);
    try {
      const updated = await updateSong(detail.song.id, { lyrics: lyricsDraft.trim() ? lyricsDraft : null });
      setDetail((current) => current ? { ...current, song: { ...current.song, ...updated } } : current);
      setLyricsEditing(false);
      setLyricsSaved(true);
    } catch (cause) {
      setError(describeError(cause, 'Could not save the lyrics.'));
    } finally {
      setLyricsSaving(false);
    }
  };

  useEffect(() => {
    if (!pending?.id || !['queued', 'running'].includes(pending.status)) return;
    stopWatching.current?.();
    stopWatching.current = watchGeneration(pending.id, (update) => setPending((current) => current ? { ...current, ...update } : current), async (done) => {
      setPending((current) => current ? { ...current, ...done, status: 'succeeded', progress: 100 } : current);
      try { await refresh(false, done.generation_id ?? pending.id); } catch (cause) { setError({ message: cause instanceof Error ? cause.message : 'The new version finished, but the song could not refresh.' }); }
    }, (message) => {
      setPending((current) => current ? { ...current, status: 'failed', error: message } : current);
      setError({ message });
    });
    return () => stopWatching.current?.();
  }, [pending?.id, pending?.status]);

  useEffect(() => () => stopWatching.current?.(), []);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        if (coverOpen) setCoverOpen(false);
        else if (extendOpen) setExtendOpen(false);
        else if (deleting) setDeleting(false);
        return;
      }
      if (event.ctrlKey || event.metaKey || event.altKey) return;
      if (coverOpen || extendOpen || deleting) return;
      const node = event.target as HTMLElement | null;
      if (node && (node.tagName === 'INPUT' || node.tagName === 'TEXTAREA' || node.tagName === 'SELECT' || node.isContentEditable)) return;
      const index = Number(event.key) - 1;
      if (!Number.isInteger(index) || index < 0 || index > 8) return;
      const version = versions[index];
      if (!version) return;
      event.preventDefault();
      switchVersion(version);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [versions, detail, coverOpen, extendOpen, deleting]);

  const cancel = async () => {
    if (!pending?.id) return;
    setCancelBusy(true);
    try {
      await cancelGeneration(pending.id);
      stopWatching.current?.();
      setPending((current) => current ? { ...current, status: 'cancelled', stage: 'cancelled' } : current);
    } catch (cause) {
      setError(describeError(cause, 'Could not cancel generation.'));
    } finally {
      setCancelBusy(false);
    }
  };

  const download = async (format: 'wav' | 'mp3' | 'flac') => {
    if (!activeAsset) return;
    setExporting(true);
    setExportMessage('');
    setError(undefined);
    try {
      const { export_id } = await exportAsset(activeAsset.id, format);
      const response = await fetch(`/api/exports/${encodeURIComponent(export_id)}/file`);
      if (!response.ok) {
        const message = response.status === 202 ? 'Export is still being prepared. Try again in a moment.' : `Export download failed (${response.status}).`;
        throw new Error(message);
      }
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = url;
      anchor.download = `${safeFilename(detail?.song.title ?? 'OpenMusic song')}-v${selected?.version ?? 0}${takes.length > 1 ? `-take${Math.min(takeIndex, takes.length - 1) + 1}` : ''}.${format}`;
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
      URL.revokeObjectURL(url);
      setExportMessage(`${format.toUpperCase()} export started. Its provenance sidecar is saved beside the export in your data directory.`);
      setExportMenu(false);
    } catch (cause) {
      setError(describeError(cause, 'Could not export this song.'));
    } finally {
      setExporting(false);
    }
  };

  const openStemDialog = () => {
    setStemError('');
    setStemNotice('');
    setStemDialog(true);
  };

  const runStems = async () => {
    if (!activeAsset || stemBusy) return;
    setStemBusy(true);
    setStemError('');
    setStemNotice('');
    setStemJob(undefined);
    try {
      const { job_id } = await createStemJob(activeAsset.id);
      setStemJobId(job_id);
      setStemSourceId(activeAsset.id);
      setStemJob({ status: 'queued', progress: 0, stage: 'queued', stems: [] });
      setStemDialog(false);
    } catch (cause) {
      setStemError(describeError(cause, 'Could not start stem separation.').message);
    } finally {
      setStemBusy(false);
    }
  };

  useEffect(() => {
    if (!stemJobId) return;
    let active = true;
    const tick = async () => {
      try {
        const job = await getStemJob(stemJobId);
        if (!active) return;
        setStemJob(job);
        if (job.status === 'succeeded') {
          setStemJobId('');
          setStemNotice('Stems are ready. Play or download each file below.');
          try {
            const updated = await getSong(songId);
            if (active) setDetail(updated);
          } catch {
            // The job result is still usable if the song refresh fails.
          }
        } else if (job.status === 'failed') {
          setStemJobId('');
          setStemError(job.error || 'Stem separation failed.');
        }
      } catch (cause) {
        if (!active) return;
        setStemJobId('');
        setStemError(cause instanceof Error ? cause.message : 'Could not read stem progress.');
      }
    };
    void tick();
    const timer = window.setInterval(() => void tick(), 900);
    return () => { active = false; window.clearInterval(timer); };
  }, [stemJobId, songId]);

  const playStem = (name: string, assetId: string, stemDuration?: number) => {
    if (!detail) return;
    chooseTrack({
      asset: { id: assetId, kind: 'stem', mime: 'audio/wav', duration_s: stemDuration, metadata: { stem: name } },
      title: `${detail.song.title} · ${name} stem`,
      version: selected?.version,
    }, true);
  };

  const downloadStem = async (name: string, assetId: string) => {
    setDownloadingStem(name);
    setStemError('');
    try {
      const { export_id } = await exportAsset(assetId, 'wav');
      const response = await fetch(`/api/exports/${encodeURIComponent(export_id)}/file`);
      if (!response.ok) throw new Error(`Stem download failed (${response.status}).`);
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = url;
      anchor.download = `${safeFilename(detail?.song.title ?? 'OpenMusic song')}-${name}.wav`;
      document.body.append(anchor);
      anchor.click();
      anchor.remove();
      URL.revokeObjectURL(url);
    } catch (cause) {
      setStemError(cause instanceof Error ? cause.message : 'Could not download this stem.');
    } finally {
      setDownloadingStem('');
    }
  };

  const beginSelection = (event: React.PointerEvent<HTMLDivElement>) => {    if (!duration || !waveformRef.current) return;
    const rect = waveformRef.current.getBoundingClientRect();
    const time = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width)) * duration;
    setDragStart(time);
    setRange({ start: time, end: time });
    event.currentTarget.setPointerCapture(event.pointerId);
  };
  const updateSelection = (event: React.PointerEvent<HTMLDivElement>) => {
    if (dragStart === null || !duration || !waveformRef.current) return;
    const rect = waveformRef.current.getBoundingClientRect();
    const time = Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width)) * duration;
    setRange({ start: Math.min(dragStart, time), end: Math.max(dragStart, time) });
  };
  const endSelection = (event: React.PointerEvent<HTMLDivElement>) => {
    if (dragStart === null || !duration || !waveformRef.current) return;
    updateSelection(event);
    setDragStart(null);
  };
  const seekFromWaveform = (event: React.MouseEvent<HTMLDivElement>) => {
    if (!duration || !waveformRef.current || range) return;
    const rect = waveformRef.current.getBoundingClientRect();
    seekPlayback(Math.max(0, Math.min(1, (event.clientX - rect.left) / rect.width)) * duration);
  };

  if (loading) return <div className="song-loading"><span className="button-spinner" />Loading song workspace…</div>;
  if (!detail) return <div className="song-missing"><ErrorNotice message={error?.message ?? 'This song could not be found.'} details={error?.details} /><button className="button secondary" onClick={() => navigate('/library')}>← Back to Library</button></div>;

  return (
    <div className="song-workspace">
      <div className="song-breadcrumb"><Link to="/library">← Library</Link><span>/</span><span>{detail.song.title}</span><span className="breadcrumb-saved"><span className="status-dot online" /> Saved locally</span></div>
      <PageHeading eyebrow={`SONG WORKSPACE · ${detail.song.instrumental ? 'INSTRUMENTAL' : 'MUSIC'}`} title={detail.song.title} subtitle="Listen, compare versions, and take your favorite with you." actions={<div className="song-header-actions"><button className="button secondary" onClick={() => setExportMenu((current) => !current)} disabled={!activeAsset || exporting}>↧ Export</button><button className="button primary" onClick={() => makeVersion()} disabled={actionBusy}>＋ New version</button></div>} />
      <div className="song-meta-row"><span className="meta-chip"><span>MODEL</span><strong>{model?.name ?? modelId ?? 'Local music model'}</strong>{model && <LicenseBadge license={model.license.weights_license} />}</span><span className="meta-separator" /><span className="meta-chip"><span>SEED</span><strong className="mono">{selected?.seed ?? 'Random'}</strong></span><span className="meta-separator" /><span className="meta-chip"><span>DURATION</span><strong className="mono">{formatDuration(duration)}</strong></span><span className="meta-separator" /><span className="meta-chip"><span>VERSIONS</span><strong className="mono">{versions.length.toString().padStart(2, '0')}</strong></span></div>

      {exportMenu && <div className="export-menu" role="menu"><div className="export-menu-title"><span>EXPORT AUDIO</span><button className="icon-button" aria-label="Close export menu" onClick={() => setExportMenu(false)}>×</button></div><button role="menuitem" onClick={() => void download('wav')} disabled={exporting}>◉ <span><strong>WAV</strong><small>Uncompressed · best quality</small></span><kbd>Ready</kbd></button><button role="menuitem" onClick={() => void download('mp3')} disabled={!ffmpegAvailable || exporting} title={ffmpegAvailable ? undefined : ffmpegMissing ? FFMPEG_MISSING_MESSAGE : FFMPEG_PENDING_MESSAGE}>◉ <span><strong>MP3</strong><small>Smaller file size</small></span><kbd>{ffmpegAvailable ? 'Ready' : 'FFmpeg'}</kbd></button><button role="menuitem" onClick={() => void download('flac')} disabled={!ffmpegAvailable || exporting} title={ffmpegAvailable ? undefined : ffmpegMissing ? FFMPEG_MISSING_MESSAGE : FFMPEG_PENDING_MESSAGE}>◉ <span><strong>FLAC</strong><small>Lossless compression</small></span><kbd>{ffmpegAvailable ? 'Ready' : 'FFmpeg'}</kbd></button><button role="menuitem" onClick={() => { setExportMenu(false); openStemDialog(); }} disabled={!activeAsset || stemRunning}>⌁ <span><strong>Stems</strong><small>Demucs · research-only weights</small></span><kbd>{demucsFound ? 'Ready' : 'Install'}</kbd></button>{!ffmpegAvailable && <p className="export-ffmpeg-note" role="status">{ffmpegMissing ? FFMPEG_MISSING_MESSAGE : FFMPEG_PENDING_MESSAGE}</p>}<p>Provenance sidecar is saved beside the export in your data directory.</p></div>}
      {exportMessage && <div className="export-success"><span>✓</span>{exportMessage}<button className="icon-button" aria-label="Dismiss export message" onClick={() => setExportMessage('')}>×</button></div>}
      {error && <ErrorNotice message={error.message} details={error.details} onDismiss={() => setError(undefined)} />}
      {notice && <GenerationNotice status={notice.status} stage={notice.stage} progress={notice.progress} backend={health?.backends?.music} busy={cancelBusy} onCancel={() => void cancel()} />}

      <section className="versions-section">
        <div className="versions-heading"><div><p className="eyebrow">YOUR TAKES</p><h2>Versions <span className="subtle-count">{versions.length}</span></h2></div><span className="version-help">Switch between generations to compare the details. Keys 1–9 jump to a version.</span></div>
        {versions.length > 0 ? <div className="version-tabs" role="tablist" aria-label="Song versions">{versions.map((version) => <button key={version.id} role="tab" aria-selected={version.id === selected?.id} aria-label={versionTabName(version)} className={`version-tab ${version.id === selected?.id ? 'active' : ''}`} onClick={() => switchVersion(version)}><span className="version-tab-title">V{version.version}{version.label ? ` · ${version.label}` : ''}{version.favorite && <span className="version-tab-favorite" title="Favorite">★</span>}</span><span className={`version-status-dot ${version.status === 'succeeded' ? 'done' : version.status === 'failed' ? 'failed' : ''}`} /><span className="version-seed">{version.seed ? `seed ${version.seed}` : version.status}</span></button>)}<button className="new-version-tab" onClick={() => makeVersion()} disabled={actionBusy}>＋ New version</button></div> : <div className="version-empty">No generated versions have been saved yet.</div>}
      </section>

      <section className="audio-panel">
        <div className="audio-panel-top"><div><p className="eyebrow">VERSION {selected?.version ?? '—'}{selected?.label ? ` · ${selected.label}` : ''}</p><h2>{detail.song.title}</h2></div><div className="audio-panel-top-side">{selected?.favorite && <span className="favorite-flag" title="Favorite version">★</span>}<span className="audio-ready"><span className="status-dot online" />{selected?.status ?? 'No audio'}</span></div></div>
        {activeAsset ? <>
          <div className="waveform-container">
      <div className="waveform-time-row"><span className="mono">{formatDuration(playerTrack?.asset.id === activeAsset.id ? playerTime : 0)}</span><span className="waveform-instruction">Decorative timeline · drag to mark a region</span><span className="mono">{formatDuration(duration)}</span></div>
            <Waveform assetId={activeAsset.id} progress={playerTrack?.asset.id === activeAsset.id && duration ? playerTime / duration : 0} refElement={waveformRef} onPointerDown={beginSelection} onPointerMove={updateSelection} onPointerUp={endSelection} onClick={seekFromWaveform} range={range} duration={duration ?? 0} />
            <div className="waveform-region-row"><span>{range ? `Selection · ${formatDuration(range.start)} – ${formatDuration(range.end)}` : 'Click to seek · drag to select a region'}</span><span className="mono">{activeAsset.mime ?? 'audio/wav'}</span></div>
          </div>
          {takes.length > 1 && (
            <div className="takes-row" role="group" aria-label={`Takes for version ${selected?.version ?? ''}`}>
              <span className="takes-label">TAKES</span>
              {takes.map((asset, index) => <button key={asset.id} type="button" className={`take-chip ${asset.id === activeAsset.id ? 'active' : ''}`} aria-pressed={asset.id === activeAsset.id} aria-label={`Take ${index + 1}`} title={`Play take ${index + 1} of this version`} onClick={() => switchTake(index)}>Take {index + 1}</button>)}
            </div>
          )}
          <div className="version-actions">
            <button type="button" className="subtle-action" onClick={startRename}>✎ Rename</button>
            <button type="button" className={`subtle-action ${selected?.favorite ? 'is-favorite' : ''}`} aria-pressed={Boolean(selected?.favorite)} disabled={favoriteBusy} onClick={() => void toggleFavorite()} title={selected?.favorite ? 'Remove this version from favorites' : 'Mark this version as a favorite'}>{selected?.favorite ? '★ Favorite' : '☆ Favorite'}</button>
            <button type="button" className="subtle-action danger-action" onClick={() => { setDeleteError(''); setDeleting(true); }}>✕ Delete</button>
            {renaming && selected && (
              <form className="rename-form" onSubmit={(event) => { event.preventDefault(); void saveRename(); }}>
                <input autoFocus value={renameValue} maxLength={200} aria-label="Version label" placeholder="e.g. Chorus take" onChange={(event) => setRenameValue(event.target.value)} />
                <button type="submit" className="button subtle-button" disabled={renameBusy}>{renameBusy ? 'Saving…' : 'Save label'}</button>
                <button type="button" className="text-button" onClick={() => setRenaming(false)}>Cancel</button>
                {renameError && <span className="rename-error" role="alert">{renameError}</span>}
              </form>
            )}
          </div>
          <div className="audio-actions">
            <button className="button primary play-large" aria-label={isTrackPlaying ? 'Pause song' : 'Play song'} onClick={() => { if (playerTrack?.asset.id !== activeAsset.id) chooseTrack({ asset: activeAsset, title: detail.song.title, version: selected?.version }, true); else togglePlayback(); }}>{isTrackPlaying ? 'Ⅱ Pause' : '▶ Play'}</button>
            <div className="edit-actions">
              <button type="button" className="button secondary" disabled={!hasSelection || actionBusy || !repaintSupported} title={!repaintSupported ? "This model doesn't support repaint." : hasSelection && range ? `Repaint ${formatDuration(range.start)} – ${formatDuration(range.end)} into a new version` : REPAINT_HINT} onClick={runRepaint}>◧ Repaint selection</button>
              {!hasSelection && repaintSupported && <span className="edit-action-hint">{REPAINT_HINT}</span>}
              {!repaintSupported && <span className="edit-action-hint">This model doesn't support repaint.</span>}
              <span className="edit-action extend-anchor">
                <button type="button" className="button secondary" aria-haspopup="dialog" aria-expanded={extendOpen} disabled={!extendSupported || actionBusy} title={extendSupported ? 'Extend this version with new material' : EXTEND_UNSUPPORTED_MESSAGE} onClick={() => setExtendOpen((current) => !current)}>↗ Extend</button>
                {!extendSupported && <span className="edit-action-hint">{EXTEND_UNSUPPORTED_MESSAGE}</span>}
                {extendOpen && (
                  <div className="extend-popover" role="dialog" aria-labelledby="extend-popover-title">
                    <p className="popover-title" id="extend-popover-title">EXTEND THIS VERSION</p>
                    <span className="field-label" id="extend-seconds-label">Additional seconds</span>
                    <div className="stepper" role="group" aria-labelledby="extend-seconds-label">
                      <button type="button" aria-label="Decrease seconds" onClick={() => setExtendSeconds((current) => Math.max(5, current - 5))} disabled={extendSeconds <= 5}>−</button>
                      <strong>{extendSeconds}s</strong>
                      <button type="button" aria-label="Increase seconds" onClick={() => setExtendSeconds((current) => Math.min(300, current + 5))} disabled={extendSeconds >= 300}>＋</button>
                    </div>
                    <label className="field-label" htmlFor="extend-prompt">Prompt <span className="optional-label">Optional</span></label>
                    <input id="extend-prompt" value={extendPrompt} maxLength={10000} placeholder="e.g. continue with a bigger chorus" onChange={(event) => setExtendPrompt(event.target.value)} />
                    <div className="popover-actions">
                      <button type="button" className="text-button" onClick={() => setExtendOpen(false)}>Cancel</button>
                      <button type="button" className="button primary" disabled={actionBusy} onClick={runExtend}>Extend ↗</button>
                    </div>
                  </div>
                )}
              </span>
              <button type="button" className="button secondary" disabled={!coverSupported || actionBusy} title={coverSupported ? 'Create a new version from a reference track' : "This model doesn't support cover."} onClick={() => void openCoverDialog()}>◑ Cover</button>
              <button type="button" className="button secondary" disabled={!activeAsset || actionBusy || stemRunning} title={demucsFound ? 'Separate this take into vocals, drums, bass, and other with Demucs' : 'Demucs is not installed; open the dialog for install instructions and the weights caveat'} onClick={openStemDialog}>⌁ Separate stems</button>
              <button type="button" className="button secondary" disabled={actionBusy} title="Generate a new variation of this song" onClick={makeVersion}>✦ Variation</button>
            </div>
            <div className="audio-actions-right"><span className="section-muted">Saved with original prompt and license details</span><button className="button secondary" onClick={() => setExportMenu(true)}>↧ Export version</button></div>
          </div>
        </> : <div className="no-audio"><span>◌</span><strong>{versions.length ? 'Audio is being prepared' : 'No versions yet'}</strong><p>{versions.length ? 'This version will be playable as soon as its audio asset is available.' : 'Generate a version to hear this song.'}</p></div>}
      </section>

      {(stemJob || stemRows.length > 0 || stemError || stemNotice) && (
        <section className="stems-panel" aria-labelledby="stems-title">
          <div className="section-heading">
            <div><p className="eyebrow">DEMUCS · HTDEMUCS</p><h2 id="stems-title">Stems</h2></div>
            <span className="stem-model-badge">TIER B · RESEARCH-ONLY WEIGHTS</span>
          </div>
          {stemError && <div className="inline-error" role="alert">{stemError}</div>}
          {stemNotice && <div className="stem-notice" role="status">{stemNotice}</div>}
          {stemJob && stemRunning && (
            <div className="stem-progress" aria-live="polite">
              <div className="stem-progress-head"><strong>{stemJob.status === 'queued' ? 'Queued' : humanizeStemStage(stemJob.stage)}</strong><span className="mono">{stemJob.progress}%</span></div>
              <div className="progress-track" role="progressbar" aria-label="Stem separation progress" aria-valuemin={0} aria-valuemax={100} aria-valuenow={stemJob.progress} aria-valuetext={`${stemJob.progress}%`}><span style={{ width: `${Math.max(0, Math.min(100, stemJob.progress))}%` }} /></div>
            </div>
          )}
          {stemRows.length > 0 && <div className="stem-list">
            {stemRows.map((row) => <div className="stem-row" key={`${row.name}-${row.assetId}`}>
              <span className="stem-name">{row.name}</span>
              <span className="stem-duration mono">{row.duration ? formatDuration(row.duration) : '—'}</span>
              <button type="button" className="button secondary stem-action" aria-label={`Play ${row.name} stem`} onClick={() => playStem(row.name, row.assetId, row.duration)}>▶ Play</button>
              <button type="button" className="button secondary stem-action" aria-label={`Download ${row.name} stem`} disabled={downloadingStem === row.name} onClick={() => void downloadStem(row.name, row.assetId)}>{downloadingStem === row.name ? 'Downloading…' : '↧ Download'}</button>
            </div>)}
          </div>}
        </section>
      )}

      <div className="song-details-grid">
        <section className="lyrics-panel">
          <div className="section-heading">
            <div><p className="eyebrow">WORDS & DIRECTION</p><h2>{detail.song.instrumental ? 'Creative brief' : 'Lyrics'}</h2></div>
            {!lyricsEditing && <div className="lyrics-heading-actions"><button type="button" className="subtle-action" onClick={() => setLyricsStubNote(true)}>↻ Regenerate lyrics</button><button type="button" className="subtle-action" onClick={startLyricsEdit}>✎ Edit lyrics</button></div>}
          </div>
          {lyricsStubNote && <div className="lyrics-stub-note" role="status">{LYRICS_STUB_MESSAGE}<button type="button" className="icon-button" aria-label="Dismiss lyrics note" onClick={() => setLyricsStubNote(false)}>×</button></div>}
          {lyricsEditing ? (
            <div className="lyrics-editor">
              <label className="field-label" htmlFor="song-lyrics">Song lyrics</label>
              <textarea id="song-lyrics" value={lyricsDraft} maxLength={50000} rows={8} placeholder={detail.song.instrumental ? 'Add lyrics for future vocal generations.' : 'Edit the lyrics for this song.'} onChange={(event) => setLyricsDraft(event.target.value)} />
              <p className="lyrics-editor-note">Edits apply to future generations of this song.</p>
              <div className="lyrics-editor-actions">
                <button type="button" className="text-button" onClick={() => setLyricsEditing(false)} disabled={lyricsSaving}>Cancel</button>
                <button type="button" className="button primary" onClick={() => void saveLyrics()} disabled={lyricsSaving}>{lyricsSaving ? 'Saving…' : 'Save lyrics'}</button>
              </div>
            </div>
          ) : <>
            {songLyrics ? <div className="lyrics-view">{renderLyrics(songLyrics)}</div> : <div className="lyrics-empty">{detail.song.instrumental ? 'This track was generated as an instrumental.' : 'No lyrics have been added to this song yet.'}</div>}
            {versionDiffers && <p className="lyrics-version-note">Version {selected?.version ?? '—'} was generated with different lyrics.</p>}
            {lyricsSaved && <div className="lyrics-save-note" role="status">Lyrics saved ✓ Future generations will use them.</div>}
          </>}
          <div className="prompt-details"><span>ORIGINAL PROMPT</span><p>{detail.song.prompt || 'No prompt recorded.'}</p></div>
        </section>
        <section className="history-panel">
          <div className="section-heading"><div><p className="eyebrow">EVERY ITERATION</p><h2>Generation history</h2></div><span className="history-count">{versions.length.toString().padStart(2, '0')}</span></div>
          <div className="history-list">{versions.length ? [...versions].reverse().map((version) => <button key={version.id} className={`history-row ${selected?.id === version.id ? 'selected' : ''}`} onClick={() => switchVersion(version)}><span className={`history-icon ${version.status === 'succeeded' ? 'complete' : ''}`}>{version.status === 'succeeded' ? '✓' : '◌'}</span><span className="history-copy"><strong>Version {version.version}{version.label ? ` · ${version.label}` : ''}{version.favorite && <span className="history-star" title="Favorite"> ★</span>}</strong><small>{version.status}{version.created_at ? ` · ${new Date(version.created_at).toLocaleString()}` : ''}</small></span><span className="history-meta"><strong>{formatDuration(version.duration_s ?? generationAsset(version, detail.assets)?.duration_s)}</strong><small>{version.seed ? `seed ${version.seed}` : modelId ?? '—'}</small></span></button>) : <div className="lyrics-empty">No generations yet.</div>}</div>
          <button className="history-new" onClick={makeVersion} disabled={actionBusy}>＋ Generate another version</button>
        </section>
      </div>

      {deleting && selected && (
        <div className="modal-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) setDeleting(false); }}>
          <div className="modal-card" role="dialog" aria-modal="true" aria-labelledby="delete-version-title">
            <div className="modal-icon danger">✕</div>
            <button type="button" className="modal-close icon-button" aria-label="Close delete dialog" onClick={() => setDeleting(false)}>×</button>
            <p className="eyebrow">DESTRUCTIVE ACTION</p>
            <h2 id="delete-version-title">Delete Version {selected.version}?</h2>
            <p className="modal-copy">This permanently deletes Version {selected.version}{selected.label ? ` “${selected.label}”` : ''} — its audio, takes, and export history are removed from your data directory. This can't be undone.</p>
            {deleteError && <div className="inline-error" role="alert">{deleteError}</div>}
            <div className="modal-actions">
              <button type="button" className="button secondary" autoFocus onClick={() => setDeleting(false)}>Cancel</button>
              <button type="button" className="button danger-solid" disabled={deleteBusy} onClick={() => void confirmDelete()}>{deleteBusy ? 'Deleting…' : 'Delete version'}</button>
            </div>
          </div>
        </div>
      )}

      {stemDialog && (
        <div className="modal-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) setStemDialog(false); }}>
          <div className="modal-card stem-modal" role="dialog" aria-modal="true" aria-labelledby="stem-dialog-title">
            <div className="modal-icon">⌁</div>
            <button type="button" className="modal-close icon-button" aria-label="Close stems dialog" onClick={() => setStemDialog(false)}>×</button>
            <p className="eyebrow">OPTIONAL EXTERNAL TOOL · TIER B</p>
            <h2 id="stem-dialog-title">Separate stems with Demucs</h2>
            <p className="modal-copy">Demucs splits one finished take into vocals, drums, bass, and other as four WAV files. OpenMusic only runs the external tool; it never bundles Demucs or its weights.</p>
            <div className="stem-license-caveat">
              <strong>Weights caveat · research-only</strong>
              <p>{demucsCaveat}</p>
              <p className="stem-license-line">Weights license: {demucsLicense}</p>
              <a href="/api/licenses/demucs-htdemucs" target="_blank" rel="noreferrer">View archived license <span>↗</span></a>
            </div>
            {!demucsStatusKnown ? (
              <div className="stem-tool-missing" role="status">
                <strong>Checking for Demucs…</strong>
                <p>The local tool status hasn't loaded yet. Close this dialog and try again once the local API responds.</p>
              </div>
            ) : !demucsFound ? (
              <div className="stem-tool-missing" role="status">
                <strong>Demucs isn't installed on this computer.</strong>
                <p>{demucsHint}</p>
                <p>OpenMusic Studio never bundles Demucs or its weights and makes no downloads itself; external Demucs downloads ~84 MB weights on first run unless cached offline (HF_HOME + HF_HUB_OFFLINE=1). After installing it, restart the app so this status refreshes.</p>
              </div>
            ) : (
              <>
                <div className="stem-source"><span>SOURCE</span><strong>{detail.song.title} · Version {selected?.version ?? '—'}</strong></div>
                {!stemGateReady && <p className="stem-gate-note">Your project blocks restricted or non-commercial models. Enable restricted models, turn off commercial mode, and allow non-commercial licenses in Settings, or the backend will refuse this job.</p>}
                <p className="stem-limits">One stems job runs at a time. Progress comes from the local Demucs process; nothing is simulated.</p>
              </>
            )}
            {stemError && <div className="inline-error" role="alert">{stemError}</div>}
            <div className="modal-actions">
              <button type="button" className="button secondary" onClick={() => setStemDialog(false)} disabled={stemBusy}>Cancel</button>
              {demucsFound
                ? <button type="button" className="button primary" disabled={stemBusy || !activeAsset} onClick={() => void runStems()}>{stemBusy ? 'Starting…' : 'Separate stems'}</button>
                : <button type="button" className="button primary" disabled>{demucsStatusKnown ? 'Install Demucs to continue' : 'Checking Demucs…'}</button>}
            </div>
          </div>
        </div>
      )}

      {coverOpen && (
        <div className="modal-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) setCoverOpen(false); }}>
          <form className="modal-card cover-modal" role="dialog" aria-modal="true" aria-labelledby="cover-title" onSubmit={(event) => { event.preventDefault(); void confirmCover(); }}>
            <div className="modal-icon">◑</div>
            <button type="button" className="modal-close icon-button" aria-label="Close cover dialog" onClick={() => setCoverOpen(false)}>×</button>
            <p className="eyebrow">NEW VERSION FROM A REFERENCE</p>
            <h2 id="cover-title">Cover a reference track</h2>
            <p className="modal-copy">Pick a finished song from this project as the arrangement reference. A new version of this song is generated from it.</p>
            <label className="field-label" htmlFor="cover-reference-list">Reference track</label>
            {coverLoading ? <div className="reference-loading"><span className="button-spinner" />Loading songs in this project…</div> : coverReferences.length ? (
              <div className="reference-list" id="cover-reference-list" role="radiogroup" aria-label="Reference tracks">
                {coverReferences.map((reference, index) => (
                  <label key={reference.asset.id} className={`reference-option ${coverRefId === reference.asset.id ? 'selected' : ''}`}>
                    <input type="radio" name="cover-reference" value={reference.asset.id} checked={coverRefId === reference.asset.id} autoFocus={index === 0} onChange={() => setCoverRefId(reference.asset.id)} />
                    <span className="reference-title">{reference.songTitle}</span>
                    <span className="reference-meta">V{reference.version}{reference.take ? ` · Take ${reference.take}` : ''} · {formatDuration(reference.asset.duration_s)}</span>
                  </label>
                ))}
              </div>
            ) : <div className="lyrics-empty">No other songs with finished audio in this project yet. Generate another song first.</div>}
            <div className="cover-strength-row"><label className="field-label" htmlFor="cover-strength">Cover strength</label><span className="mono">{coverStrength.toFixed(2)}</span></div>
            <input id="cover-strength" type="range" min="0" max="1" step="0.05" value={coverStrength} onChange={(event) => setCoverStrength(Number(event.target.value))} />
            <label className="field-label" htmlFor="cover-prompt">Prompt <span className="optional-label">Optional</span></label>
            <input id="cover-prompt" value={coverPrompt} maxLength={10000} placeholder="e.g. jazz trio arrangement" onChange={(event) => setCoverPrompt(event.target.value)} />
            {coverError && <div className="inline-error" role="alert">{coverError}</div>}
            <div className="modal-actions">
              <button type="button" className="button secondary" onClick={() => setCoverOpen(false)}>Cancel</button>
              <button type="submit" className="button primary" disabled={!coverRefId || coverBusy}>{coverBusy ? 'Creating…' : 'Create cover version'} <span>↗</span></button>
            </div>
          </form>
        </div>
      )}

      <footer className="song-workspace-footer"><span>OPENMUSIC · LOCAL SONG WORKSPACE</span><Link to="/library">Back to Library <span>↗</span></Link></footer>
    </div>
  );
}

function Waveform({ assetId, progress, refElement, onPointerDown, onPointerMove, onPointerUp, onClick, range, duration }: { assetId: string; progress: number; refElement: React.RefObject<HTMLDivElement>; onPointerDown: (event: React.PointerEvent<HTMLDivElement>) => void; onPointerMove: (event: React.PointerEvent<HTMLDivElement>) => void; onPointerUp: (event: React.PointerEvent<HTMLDivElement>) => void; onClick: (event: React.MouseEvent<HTMLDivElement>) => void; range?: { start: number; end: number }; duration: number }) {
  const bars = useMemo(() => {
    let seed = 0;
    for (let index = 0; index < assetId.length; index += 1) seed = (seed * 31 + assetId.charCodeAt(index)) >>> 0;
    return Array.from({ length: 84 }, (_, index) => {
      seed = (seed * 1664525 + 1013904223) >>> 0;
      const contour = 16 + Math.sin(index * 0.26) * 13 + Math.sin(index * 0.073) * 12;
      return Math.max(9, Math.min(68, contour + (seed % 33)));
    });
  }, [assetId]);
  const selectionStart = range && duration > 0 ? range.start / duration * 100 : 0;
  const selectionWidth = range && duration > 0 ? (range.end - range.start) / duration * 100 : 0;
  return (
    <div className="waveform" ref={refElement} role="slider" aria-label="Decorative audio timeline; bars are not waveform samples" aria-valuemin={0} aria-valuemax={Math.round(duration)} aria-valuenow={Math.round(progress * duration)} tabIndex={0} onPointerDown={onPointerDown} onPointerMove={onPointerMove} onPointerUp={onPointerUp} onClick={onClick}>
      <div className="waveform-bars">{bars.map((height, index) => <span key={index} className={index / bars.length <= progress ? 'played' : ''} style={{ height: `${height}%` }} />)}</div>
      {range && <span className="wave-selection" style={{ left: `${selectionStart}%`, width: `${selectionWidth}%` }} />}
      <span className="wave-cursor" style={{ left: `${Math.max(0, Math.min(100, progress * 100))}%` }} />
    </div>
  );
}

function renderLyrics(value: string) {
  return value.split('\n').map((line, index) => {
    const isTag = /^\[(.+)\]$/.test(line.trim()) && line.trim().startsWith('[');
    return isTag
      ? <span key={index} className="lyric-tag">{line}</span>
      : <span key={index} className="lyric-line">{line || '\u00A0'}</span>;
  });
}

function versionTabName(version: Generation): string {
  return `Version ${version.version}${version.label ? ` · ${version.label}` : ''}${version.favorite ? ' · favorite' : ''}`;
}

function nearestVersion(versions: Generation[], aroundVersion: number): Generation | undefined {
  return versions
    .slice()
    .sort((a, b) => Math.abs(a.version - aroundVersion) - Math.abs(b.version - aroundVersion))[0];
}

function describeError(cause: unknown, fallback: string): { message: string; details?: string } {
  if (cause instanceof ApiError) return { message: cause.message, details: cause.copyText };
  if (cause instanceof Error) return { message: cause.message };
  return { message: fallback };
}

function formatDuration(seconds?: number): string {
  if (!seconds || !Number.isFinite(seconds)) return '—:—';
  const minutes = Math.floor(seconds / 60);
  const remainder = Math.floor(seconds % 60).toString().padStart(2, '0');
  return `${minutes}:${remainder}`;
}

function safeFilename(value: string): string {
  return value.trim().replace(/[^\w -]+/g, '').replace(/\s+/g, '-').slice(0, 64) || 'OpenMusic-song';
}

function stemRank(name: string): number {
  const index = STEM_ORDER.indexOf(name);
  return index === -1 ? STEM_ORDER.length : index;
}

function humanizeStemStage(stage: string): string {
  const map: Record<string, string> = {
    queued: 'Queued',
    separating: 'Separating with Demucs',
    finalizing: 'Finalizing stems',
    done: 'Done',
    failed: 'Failed',
  };
  return map[stage] ?? stage.replaceAll('_', ' ');
}
