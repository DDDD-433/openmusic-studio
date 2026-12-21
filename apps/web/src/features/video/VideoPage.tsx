import { useCallback, useEffect, useMemo, useRef, useState, type ChangeEvent, type FormEvent } from 'react';
import {
  ApiError,
  cancelVideoJob,
  createVideoRender,
  deleteVideoMedia,
  exportAsset,
  forgetVideoRender,
  formatDuration,
  getSfxLibrary,
  getSong,
  getSongs,
  getSystem,
  getVideoMedia,
  listRememberedSpeechAssets,
  listRememberedVideoRenders,
  rememberVideoRender,
  uploadVideoMedia,
  watchVideoJob,
} from '../../lib/api';
import type { Asset, VideoJob, VideoMediaItem } from '../../lib/types';
import { EmptyState, ErrorNotice, PageHeading, useApp } from '../../app/App';
import {
  FFMPEG_MISSING_MESSAGE,
  VIDEO_ARTICLE_50_NOTE,
  VIDEO_FOOTAGE_MAX_BYTES,
  VIDEO_IMAGE_MAX_BYTES,
  VIDEO_MAX_FOOTAGE,
  VIDEO_MAX_IMAGES,
  VIDEO_PROGRESS_ESTIMATE_NOTE,
  VIDEO_PROVENANCE_NOTE,
} from './constants';
import { estimateTimelineSeconds } from './timeline';

type VisualMode = 'images' | 'footage';

function laneLabel(asset: Asset): string {
  const meta = asset.metadata ?? {};
  const name = meta.prompt ?? meta.original_filename ?? meta.title ?? asset.id.slice(0, 10);
  return String(name);
}

function formatSize(bytes?: number): string {
  if (!bytes || !Number.isFinite(bytes)) return '—';
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MiB`;
}

function mapUploadError(message: string): string {
  const lower = message.toLowerCase();
  if (lower.includes('at most 20') || (lower.includes('20 mib') && lower.includes('image'))) {
    return 'Each image must be 20 MiB or smaller.';
  }
  if (lower.includes('200 mib') && lower.includes('footage')) {
    return 'Each footage clip must be 200 MiB or smaller.';
  }
  if (lower.includes('not both')) {
    return 'Choose either an image slideshow or one footage clip, not both.';
  }
  return message;
}

function VideoProgressCard({
  job,
  cancelBusy,
  onCancel,
}: {
  job: VideoJob;
  cancelBusy: boolean;
  onCancel: () => void;
}) {
  const timeline = job.video?.timeline_s;
  const estimated = job.status === 'running' && job.progress > 0 && timeline != null && timeline > 0;
  const progress = Math.max(0, Math.min(job.progress ?? 0, 100));
  const label = job.status === 'queued' ? 'Queued' : job.status === 'running' ? humanizeVideoStage(job.stage) : job.status;
  const statusCopy = estimated
    ? VIDEO_PROGRESS_ESTIMATE_NOTE
    : job.status === 'queued' || job.status === 'running'
      ? 'Composing and encoding your video'
      : job.status === 'succeeded'
        ? 'Render complete'
        : 'Render stopped';
  return (
    <div className="generation-card video-progress-card" aria-live="polite">
      <div className="generation-card-top">
        <span className="generation-icon">▶</span>
        <div className="generation-status">
          <strong>{label}</strong>
          <small>{statusCopy}</small>
        </div>
        {job.status === 'queued' || job.status === 'running' ? (
          <button type="button" className="button cancel-button" onClick={onCancel} disabled={cancelBusy}>
            {cancelBusy ? 'Cancelling…' : 'Cancel'}
          </button>
        ) : null}
      </div>
      <div
        className="progress-track"
        role="progressbar"
        aria-label={estimated ? 'Estimated video render progress' : 'Video render progress'}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={progress}
        aria-valuetext={estimated ? `Estimated ${progress}%` : `${progress}%`}
      >
        <span style={{ width: `${progress}%` }} />
      </div>
      <div className="generation-foot">
        <span>{humanizeVideoStage(job.stage)}</span>
        <span className="mono">{estimated ? `Est. ${progress}%` : `${progress}%`}</span>
      </div>
    </div>
  );
}

function humanizeVideoStage(stage?: string): string {
  const map: Record<string, string> = {
    queued: 'Queued',
    composing: 'Composing timeline',
    encoding: 'Encoding MP4',
    done: 'Done',
    cancelled: 'Cancelled',
    failed: 'Failed',
  };
  return stage ? map[stage] ?? stage : 'Preparing';
}

export function VideoPage() {
  const { projectId, projects, setProjectId, system } = useApp();
  const scopedProjectId = projectId || (typeof window !== 'undefined' ? window.localStorage.getItem('openmusic-project') ?? '' : '');

  const [localSystem, setLocalSystem] = useState(system);
  useEffect(() => { setLocalSystem(system); }, [system]);
  useEffect(() => {
    void getSystem().then(setLocalSystem).catch(() => undefined);
  }, []);

  const videoAvailable = localSystem?.video?.available === true || localSystem?.ffmpeg?.found === true;
  const videoHint = localSystem?.video?.hint ?? (localSystem?.ffmpeg?.found === false ? FFMPEG_MISSING_MESSAGE : '');
  const showUnavailableBanner = localSystem !== undefined && !videoAvailable;

  const [mediaItems, setMediaItems] = useState<VideoMediaItem[]>([]);
  const [mediaLoading, setMediaLoading] = useState(false);
  const [mediaError, setMediaError] = useState('');
  const [uploadMessage, setUploadMessage] = useState('');

  const [visualMode, setVisualMode] = useState<VisualMode>('images');
  const [selectedImageIds, setSelectedImageIds] = useState<string[]>([]);
  const [selectedFootageId, setSelectedFootageId] = useState('');
  const [imageDuration, setImageDuration] = useState(5);

  const [speechAssets, setSpeechAssets] = useState<Asset[]>([]);
  const [musicAssets, setMusicAssets] = useState<Asset[]>([]);
  const [sfxAssets, setSfxAssets] = useState<Asset[]>([]);
  const [lanesLoading, setLanesLoading] = useState(false);

  const [narrationIds, setNarrationIds] = useState<string[]>([]);
  const [musicIds, setMusicIds] = useState<string[]>([]);
  const [sfxIds, setSfxIds] = useState<string[]>([]);

  const [duckMusic, setDuckMusic] = useState(true);
  const [normalizeLoudness, setNormalizeLoudness] = useState(true);
  const [resolution, setResolution] = useState('1280x720');
  const [fps, setFps] = useState(24);
  const [title, setTitle] = useState('Untitled video');

  const [job, setJob] = useState<VideoJob>();
  const [rendering, setRendering] = useState(false);
  const [cancelBusy, setCancelBusy] = useState(false);
  const [resultAssetId, setResultAssetId] = useState<string | null>(null);
  const [successNote, setSuccessNote] = useState('');
  const [exporting, setExporting] = useState(false);

  const [renderLibrary, setRenderLibrary] = useState<Asset[]>([]);
  const [libraryLoading, setLibraryLoading] = useState(false);
  const [libraryRevision, setLibraryRevision] = useState(0);
  const [playingId, setPlayingId] = useState<string | null>(null);

  const [error, setError] = useState<{ message: string; details?: string }>();

  const stopWatch = useRef<(() => void) | null>(null);
  const uploadInputRef = useRef<HTMLInputElement | null>(null);
  const libraryVideoRef = useRef<HTMLVideoElement | null>(null);

  const imageMedia = useMemo(() => mediaItems.filter((item) => item.kind === 'image'), [mediaItems]);
  const footageMedia = useMemo(() => mediaItems.filter((item) => item.kind === 'footage'), [mediaItems]);

  const assetById = useMemo(() => {
    const map = new Map<string, Asset>();
    for (const item of [...speechAssets, ...musicAssets, ...sfxAssets, ...mediaItems, ...renderLibrary]) {
      map.set(item.id, item);
    }
    return map;
  }, [speechAssets, musicAssets, sfxAssets, mediaItems, renderLibrary]);

  const refreshMedia = useCallback(async () => {
    if (!scopedProjectId || !videoAvailable) {
      setMediaItems([]);
      return;
    }
    setMediaLoading(true);
    setMediaError('');
    try {
      const response = await getVideoMedia(scopedProjectId);
      setMediaItems(response.items);
    } catch (cause) {
      setMediaError(cause instanceof Error ? cause.message : 'Could not load uploaded media.');
    } finally {
      setMediaLoading(false);
    }
  }, [scopedProjectId, videoAvailable]);

  const refreshLanes = useCallback(async () => {
    if (!scopedProjectId) {
      setSpeechAssets([]);
      setMusicAssets([]);
      setSfxAssets([]);
      return;
    }
    setLanesLoading(true);
    try {
      const [speech, sfxLib, songs] = await Promise.all([
        listRememberedSpeechAssets(scopedProjectId),
        getSfxLibrary({ project_id: scopedProjectId }),
        getSongs(scopedProjectId),
      ]);
      setSpeechAssets(speech);
      setSfxAssets(sfxLib.items.filter((item) => item.kind === 'sfx'));
      const audio: Asset[] = [];
      const slice = [...songs]
        .sort((a, b) => Date.parse(b.created_at ?? '') - Date.parse(a.created_at ?? ''))
        .slice(0, 12);
      await Promise.all(slice.map(async (song) => {
        try {
          const detail = await getSong(song.id);
          for (const asset of detail.assets) {
            if (asset.kind === 'audio' && asset.duration_s) audio.push(asset);
          }
        } catch {
          // skip broken songs
        }
      }));
      setMusicAssets(audio);
    } catch (cause) {
      setError({ message: cause instanceof Error ? cause.message : 'Could not load project audio lanes.' });
    } finally {
      setLanesLoading(false);
    }
  }, [scopedProjectId]);

  const refreshRenderLibrary = useCallback(async () => {
    if (!scopedProjectId) {
      setRenderLibrary([]);
      return;
    }
    setLibraryLoading(true);
    try {
      const items = await listRememberedVideoRenders(scopedProjectId);
      setRenderLibrary(items);
    } finally {
      setLibraryLoading(false);
    }
  }, [scopedProjectId]);

  useEffect(() => { void refreshMedia(); }, [refreshMedia]);
  useEffect(() => { void refreshLanes(); }, [refreshLanes]);
  useEffect(() => { void refreshRenderLibrary(); }, [refreshRenderLibrary, libraryRevision]);

  useEffect(() => {
    if (!job?.job_id || job.status === 'succeeded' || job.status === 'failed' || job.status === 'cancelled') return;
    stopWatch.current?.();
    stopWatch.current = watchVideoJob(
      job.job_id,
      (update) => setJob((current) => (current ? { ...current, ...update } : update)),
      (done) => {
        setJob(done);
        setRendering(false);
        if (done.asset_id) {
          setResultAssetId(done.asset_id);
          rememberVideoRender(scopedProjectId, done.asset_id);
          setLibraryRevision((value) => value + 1);
          const speechUsed = narrationIds.length > 0;
          setSuccessNote(speechUsed ? `${VIDEO_PROVENANCE_NOTE} ${VIDEO_ARTICLE_50_NOTE}` : VIDEO_PROVENANCE_NOTE);
        }
      },
      (message) => {
        setRendering(false);
        setError({ message });
        setJob((current) => (current ? { ...current, status: 'failed', error: message } : current));
      },
    );
    return () => stopWatch.current?.();
  }, [job?.job_id, job?.status, narrationIds.length, scopedProjectId]);

  useEffect(() => {
    if (visualMode === 'images' && selectedFootageId) setSelectedFootageId('');
    if (visualMode === 'footage' && selectedImageIds.length) setSelectedImageIds([]);
  }, [visualMode, selectedFootageId, selectedImageIds.length]);

  const durationForIds = (ids: string[]) =>
    ids.map((id) => assetById.get(id)?.duration_s ?? 0);

  const footageDuration = selectedFootageId ? assetById.get(selectedFootageId)?.duration_s : undefined;

  const timeline = estimateTimelineSeconds({
    imageCount: visualMode === 'images' ? selectedImageIds.length : 0,
    imageDurationS: imageDuration,
    footageDurationS: footageDuration,
    narrationDurations: durationForIds(narrationIds),
    musicDurations: durationForIds(musicIds),
    sfxDurations: durationForIds(sfxIds),
    hasFootageVisual: visualMode === 'footage' && Boolean(selectedFootageId),
  });

  const renderBlockedReason = useMemo(() => {
    if (!videoAvailable) return videoHint || FFMPEG_MISSING_MESSAGE;
    if (!scopedProjectId) return 'Select a project first.';
    if (visualMode === 'images' && !selectedImageIds.length) return 'Pick at least one image for the slideshow.';
    if (visualMode === 'footage' && !selectedFootageId) return 'Pick one footage clip as the visual source.';
    if (!title.trim()) return 'Enter a title for this render.';
    if (job && (job.status === 'queued' || job.status === 'running')) return 'A render is already in progress.';
    return '';
  }, [videoAvailable, videoHint, scopedProjectId, visualMode, selectedImageIds.length, selectedFootageId, title, job]);

  const jobBusy = Boolean(job && (job.status === 'queued' || job.status === 'running'));
  const canRender = !renderBlockedReason && !rendering && !jobBusy;

  const onUploadPick = () => uploadInputRef.current?.click();

  const validateClientFiles = (files: File[]): string | null => {
    const images = mediaItems.filter((item) => item.kind === 'image').length;
    const footage = mediaItems.filter((item) => item.kind === 'footage').length;
    let nextImages = images;
    let nextFootage = footage;
    for (const file of files) {
      const isVideo = file.type.startsWith('video/') || /\.(mp4|webm)$/i.test(file.name);
      const limit = isVideo ? VIDEO_FOOTAGE_MAX_BYTES : VIDEO_IMAGE_MAX_BYTES;
      if (file.size > limit) {
        return isVideo
          ? `“${file.name}” is over 200 MiB. Each footage clip must be 200 MiB or smaller.`
          : `“${file.name}” is over 20 MiB. Each image must be 20 MiB or smaller.`;
      }
      if (isVideo) {
        nextFootage += 1;
        if (nextFootage > VIDEO_MAX_FOOTAGE) return `This project can have at most ${VIDEO_MAX_FOOTAGE} footage clips.`;
      } else {
        nextImages += 1;
        if (nextImages > VIDEO_MAX_IMAGES) return `This project can have at most ${VIDEO_MAX_IMAGES} images.`;
      }
    }
    return null;
  };

  const onUpload = async (event: ChangeEvent<HTMLInputElement>) => {
    const files = [...(event.target.files ?? [])];
    event.target.value = '';
    if (!files.length || !scopedProjectId || !videoAvailable) return;
    const clientError = validateClientFiles(files);
    if (clientError) {
      setUploadMessage(clientError);
      return;
    }
    setUploadMessage('');
    setMediaError('');
    try {
      const response = await uploadVideoMedia(scopedProjectId, files);
      setMediaItems((current) => [...response.items, ...current]);
      setUploadMessage(`${response.total} file${response.total === 1 ? '' : 's'} uploaded.`);
    } catch (cause) {
      const message = cause instanceof ApiError ? mapUploadError(cause.message) : (cause instanceof Error ? cause.message : 'Upload failed.');
      setUploadMessage(message);
    }
  };

  const removeMedia = async (item: VideoMediaItem) => {
    const label = String(item.metadata?.original_filename ?? item.id.slice(0, 8));
    if (!window.confirm(`Delete “${label}” from your media library? This can’t be undone.`)) return;
    try {
      await deleteVideoMedia(item.id);
      setMediaItems((current) => current.filter((row) => row.id !== item.id));
      setSelectedImageIds((current) => current.filter((id) => id !== item.id));
      if (selectedFootageId === item.id) setSelectedFootageId('');
    } catch (cause) {
      setMediaError(cause instanceof Error ? cause.message : 'Could not delete this media file.');
    }
  };

  const toggleLaneId = (lane: 'narration' | 'music' | 'sfx', id: string) => {
    const apply = (current: string[]) => (current.includes(id) ? current.filter((value) => value !== id) : [...current, id]);
    if (lane === 'narration') setNarrationIds(apply);
    if (lane === 'music') setMusicIds(apply);
    if (lane === 'sfx') setSfxIds(apply);
  };

  const moveLaneId = (lane: 'narration' | 'music' | 'sfx', id: string, direction: -1 | 1) => {
    const update = (current: string[]) => {
      const index = current.indexOf(id);
      if (index < 0) return current;
      const next = index + direction;
      if (next < 0 || next >= current.length) return current;
      const copy = [...current];
      const [item] = copy.splice(index, 1);
      copy.splice(next, 0, item);
      return copy;
    };
    if (lane === 'narration') setNarrationIds(update);
    if (lane === 'music') setMusicIds(update);
    if (lane === 'sfx') setSfxIds(update);
  };

  const submitRender = async (event: FormEvent) => {
    event.preventDefault();
    if (!canRender || !scopedProjectId) return;
    setRendering(true);
    setError(undefined);
    setSuccessNote('');
    setResultAssetId(null);
    stopWatch.current?.();
    setJob(undefined);
    try {
      const body = {
        project_id: scopedProjectId,
        title: title.trim(),
        duck_music: duckMusic,
        normalize_loudness: normalizeLoudness,
        resolution,
        fps,
        image_duration_s: imageDuration,
        narration_asset_ids: narrationIds,
        music_asset_ids: musicIds,
        sfx_asset_ids: sfxIds,
        ...(visualMode === 'images'
          ? { image_asset_ids: selectedImageIds, footage_asset_id: null }
          : { image_asset_ids: [], footage_asset_id: selectedFootageId }),
      };
      const created = await createVideoRender(body);
      setJob({
        job_id: created.job_id,
        project_id: scopedProjectId,
        title: body.title,
        status: 'queued',
        progress: 0,
        stage: 'queued',
      });
    } catch (cause) {
      setRendering(false);
      if (cause instanceof ApiError) {
        setError({ message: mapUploadError(cause.message), details: cause.details });
      } else {
        setError({ message: cause instanceof Error ? cause.message : 'Could not start the video render.' });
      }
    }
  };

  const cancelRender = async () => {
    if (!job?.job_id) return;
    setCancelBusy(true);
    try {
      await cancelVideoJob(job.job_id);
      stopWatch.current?.();
      setJob((current) => (current ? { ...current, status: 'cancelled', stage: 'cancelled' } : current));
      setRendering(false);
    } catch (cause) {
      setError({ message: cause instanceof Error ? cause.message : 'Could not cancel render.' });
    } finally {
      setCancelBusy(false);
    }
  };

  const downloadMp4 = async (assetId: string) => {
    setExporting(true);
    try {
      const { export_id } = await exportAsset(assetId, 'mp4');
      const response = await fetch(`/api/exports/${encodeURIComponent(export_id)}/file`);
      if (!response.ok) throw new Error(`Export failed (${response.status}).`);
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = url;
      anchor.download = `video-${assetId.slice(0, 8)}.mp4`;
      anchor.click();
      URL.revokeObjectURL(url);
    } catch (cause) {
      setError({ message: cause instanceof Error ? cause.message : 'Could not download this render.' });
    } finally {
      setExporting(false);
    }
  };

  const removeRender = async (asset: Asset) => {
    const label = String(asset.metadata?.title ?? title ?? asset.id.slice(0, 8));
    if (!window.confirm(`Remove “${label}” from your renders list? The file stays on disk until you delete the project.`)) return;
    forgetVideoRender(scopedProjectId, asset.id);
    setRenderLibrary((current) => current.filter((item) => item.id !== asset.id));
    if (playingId === asset.id) setPlayingId(null);
  };

  const switchVisualMode = (mode: VisualMode) => {
    setVisualMode(mode);
    if (mode === 'images') setSelectedFootageId('');
    else setSelectedImageIds([]);
  };

  return (
    <div className="video-page" data-system-ready={localSystem ? 'true' : 'false'}>
      <PageHeading
        eyebrow="ASSEMBLY"
        title="Video composer"
        subtitle="Combine uploaded visuals with narration, music, and SFX into an honest local MP4 render."
        actions={(
          <div className="video-capacity-note" role="status">
            Images ≤20 MiB (max {VIDEO_MAX_IMAGES}) · Footage ≤200 MiB (max {VIDEO_MAX_FOOTAGE})
          </div>
        )}
      />

      {showUnavailableBanner && (
        <div className="video-ffmpeg-banner" role="alert">
          <strong>Video assembly unavailable</strong>
          <p>{videoHint || FFMPEG_MISSING_MESSAGE}</p>
        </div>
      )}

      {error && <ErrorNotice message={error.message} details={error.details} onDismiss={() => setError(undefined)} />}

      <section className="panel video-media-card" aria-labelledby="video-media-title">
        <div className="panel-head">
          <h2 id="video-media-title">Media uploads</h2>
          <button type="button" className="button secondary" onClick={onUploadPick} disabled={!videoAvailable || !scopedProjectId}>
            Upload files
          </button>
          <input
            ref={uploadInputRef}
            type="file"
            className="video-upload-input"
            multiple
            disabled={!videoAvailable || !scopedProjectId}
            accept="image/jpeg,image/png,image/webp,video/mp4,video/webm"
            aria-label="Upload video media files"
            onChange={(event) => void onUpload(event)}
          />
        </div>
        {uploadMessage && <p className="video-inline-note" role="status">{uploadMessage}</p>}
        {mediaError && <p className="inline-error" role="alert">{mediaError}</p>}
        {mediaLoading ? <p className="video-muted">Loading media…</p> : null}
        {!mediaLoading && !mediaItems.length ? (
          <EmptyState icon="▣" title="No media yet" message="Upload images for a slideshow or short MP4/WebM footage clips." />
        ) : (
          <ul className="video-media-list">
            {mediaItems.map((item) => (
              <li key={item.id} className="video-media-row">
                <span className={`video-media-badge ${item.kind === 'footage' ? 'footage' : 'image'}`}>{item.kind}</span>
                <div className="video-media-main">
                  <strong>{String(item.metadata?.original_filename ?? item.id)}</strong>
                  <small>{formatSize(Number(item.metadata?.size_bytes))}</small>
                </div>
                <button type="button" className="button secondary compact" disabled={!videoAvailable} onClick={() => void removeMedia(item)}>
                  Delete
                </button>
              </li>
            ))}
          </ul>
        )}
      </section>

      <form className="panel video-compose-card" onSubmit={(event) => void submitRender(event)}>
        <h2>Composer</h2>
        <fieldset className="video-fieldset" disabled={!videoAvailable}>
          <legend className="field-label">Visual source (pick one mode)</legend>
          <div className="video-mode-toggle" role="radiogroup" aria-label="Visual source mode">
            <label>
              <input type="radio" name="visual-mode" checked={visualMode === 'images'} onChange={() => switchVisualMode('images')} />
              Image slideshow
            </label>
            <label>
              <input type="radio" name="visual-mode" checked={visualMode === 'footage'} onChange={() => switchVisualMode('footage')} />
              One footage clip
            </label>
          </div>
          {visualMode === 'images' ? (
            <div className="video-visual-picker">
              <label className="field-label" htmlFor="image-duration">Seconds per image (1–30)</label>
              <div className="video-stepper">
                <button type="button" aria-label="Decrease image duration" onClick={() => setImageDuration((value) => Math.max(1, value - 1))}>−</button>
                <input
                  id="image-duration"
                  type="number"
                  min={1}
                  max={30}
                  value={imageDuration}
                  onChange={(event) => setImageDuration(Math.max(1, Math.min(30, Number(event.target.value) || 5)))}
                />
                <button type="button" aria-label="Increase image duration" onClick={() => setImageDuration((value) => Math.min(30, value + 1))}>+</button>
              </div>
              <p className="video-muted">Pick images in order:</p>
              <ul className="video-pick-list">
                {imageMedia.map((item) => (
                  <li key={item.id}>
                    <label>
                      <input
                        type="checkbox"
                        checked={selectedImageIds.includes(item.id)}
                        onChange={() => {
                          setSelectedImageIds((current) =>
                            current.includes(item.id) ? current.filter((id) => id !== item.id) : [...current, item.id],
                          );
                        }}
                      />
                      <span>{String(item.metadata?.original_filename ?? item.id)}</span>
                    </label>
                  </li>
                ))}
              </ul>
            </div>
          ) : (
            <div className="video-visual-picker" aria-label="Footage clip picker">
              <p className="video-muted">Select exactly one footage clip:</p>
              <ul className="video-pick-list">
                {footageMedia.map((item) => (
                  <li key={item.id}>
                    <label>
                      <input
                        type="radio"
                        name="footage-clip"
                        checked={selectedFootageId === item.id}
                        onChange={() => setSelectedFootageId(item.id)}
                      />
                      <span>{String(item.metadata?.original_filename ?? item.id)}</span>
                      <small className="mono">{formatDuration(item.duration_s)}</small>
                    </label>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </fieldset>

        <div className="video-lanes" aria-busy={lanesLoading}>
          <LanePicker
            title="Narration (speech)"
            empty="Generate speech on the Narration screen first."
            assets={speechAssets}
            selected={narrationIds}
            onToggle={(id) => toggleLaneId('narration', id)}
            onMove={(id, direction) => moveLaneId('narration', id, direction)}
            disabled={!videoAvailable}
          />
          <LanePicker
            title="Music"
            empty="Generate songs in Studio, then pick audio assets here."
            assets={musicAssets}
            selected={musicIds}
            onToggle={(id) => toggleLaneId('music', id)}
            onMove={(id, direction) => moveLaneId('music', id, direction)}
            disabled={!videoAvailable}
          />
          <LanePicker
            title="Sound effects"
            empty="Generate SFX on the Sound screen first."
            assets={sfxAssets}
            selected={sfxIds}
            onToggle={(id) => toggleLaneId('sfx', id)}
            onMove={(id, direction) => moveLaneId('sfx', id, direction)}
            disabled={!videoAvailable}
          />
        </div>

        <div className="video-options-grid">
          <label className="video-toggle">
            <input type="checkbox" checked={duckMusic} disabled={!videoAvailable} onChange={(event) => setDuckMusic(event.target.checked)} />
            Duck music under narration + SFX
          </label>
          <label className="video-toggle">
            <input type="checkbox" checked={normalizeLoudness} disabled={!videoAvailable} onChange={(event) => setNormalizeLoudness(event.target.checked)} />
            Normalize loudness on the final mix
          </label>
          <label className="field-label" htmlFor="video-resolution">Resolution</label>
          <select id="video-resolution" value={resolution} disabled={!videoAvailable} onChange={(event) => setResolution(event.target.value)}>
            <option value="1280x720">1280×720</option>
            <option value="1920x1080">1920×1080</option>
          </select>
          <label className="field-label" htmlFor="video-fps">Frame rate</label>
          <select id="video-fps" value={fps} disabled={!videoAvailable} onChange={(event) => setFps(Number(event.target.value))}>
            <option value={24}>24 fps</option>
            <option value={30}>30 fps</option>
          </select>
        </div>

        <p className="video-timeline-estimate" role="status">
          <strong>{timeline.label}:</strong> {timeline.seconds > 0 ? formatDuration(timeline.seconds) : '—'}
        </p>

        <label className="field-label" htmlFor="video-title">Render title</label>
        <input id="video-title" value={title} maxLength={200} disabled={!videoAvailable} onChange={(event) => setTitle(event.target.value)} />

        <div className="video-render-actions">
          <button type="submit" className="button primary" disabled={!canRender}>
            {rendering || jobBusy ? 'Rendering…' : 'Render video'}
          </button>
          {renderBlockedReason ? <p className="video-generate-blocked" role="status">{renderBlockedReason}</p> : null}
        </div>

        {job && (job.status === 'queued' || job.status === 'running' || job.status === 'cancelled' || job.status === 'failed') ? (
          <VideoProgressCard job={job} cancelBusy={cancelBusy} onCancel={() => void cancelRender()} />
        ) : null}
      </form>

      {resultAssetId && (
        <section className="panel video-result-card" aria-labelledby="video-result-title">
          <h2 id="video-result-title">Latest render</h2>
          {successNote && <p className="video-success-note" role="status">{successNote}</p>}
          <video
            className="video-result-player"
            controls
            preload="metadata"
            src={`/api/assets/${encodeURIComponent(resultAssetId)}/file`}
          />
          <div className="video-result-actions">
            <button type="button" className="button secondary" disabled={exporting} onClick={() => void downloadMp4(resultAssetId)}>
              Download MP4
            </button>
          </div>
        </section>
      )}

      <section className="panel video-library-card" aria-labelledby="video-library-title">
        <h2 id="video-library-title">Renders library</h2>
        <p className="video-muted">Tracks completed renders for this project (indexed locally; assets persist on disk).</p>
        {libraryLoading ? <p className="video-muted">Loading renders…</p> : null}
        {!libraryLoading && !renderLibrary.length ? (
          <EmptyState icon="▶" title="No renders yet" message="Finished MP4s appear here after a successful render." />
        ) : (
          <ul className="video-library-list">
            {renderLibrary.map((asset) => (
              <li key={asset.id} className="video-library-row" data-render-id={asset.id}>
                <div>
                  <strong>{asset.id.slice(0, 10)}</strong>
                  <small className="mono">{formatDuration(asset.duration_s)}</small>
                </div>
                <div className="video-library-actions">
                  <button type="button" className="button secondary compact" onClick={() => setPlayingId(asset.id)}>Play</button>
                  <button type="button" className="button secondary compact" disabled={exporting} onClick={() => void downloadMp4(asset.id)}>Download</button>
                  <button type="button" className="button secondary compact" onClick={() => void removeRender(asset)}>Delete</button>
                </div>
              </li>
            ))}
          </ul>
        )}
        <video
          ref={libraryVideoRef}
          className="video-library-player"
          controls={Boolean(playingId)}
          preload="metadata"
          src={playingId ? `/api/assets/${encodeURIComponent(playingId)}/file` : undefined}
        />
      </section>

      {!projects.length && (
        <p className="video-muted">
          No project selected.{' '}
          <button type="button" className="text-button" onClick={() => setProjectId(projects[0]?.id ?? '')}>
            Choose a project
          </button>
        </p>
      )}
    </div>
  );
}

function LanePicker({
  title,
  empty,
  assets,
  selected,
  onToggle,
  onMove,
  disabled,
}: {
  title: string;
  empty: string;
  assets: Asset[];
  selected: string[];
  onToggle: (id: string) => void;
  onMove: (id: string, direction: -1 | 1) => void;
  disabled: boolean;
}) {
  return (
    <fieldset className="video-lane" disabled={disabled}>
      <legend>{title}</legend>
      {!assets.length ? <p className="video-muted">{empty}</p> : null}
      <ul className="video-lane-options">
        {assets.map((asset) => (
          <li key={asset.id}>
            <label>
              <input type="checkbox" data-asset-id={asset.id} checked={selected.includes(asset.id)} onChange={() => onToggle(asset.id)} />
              <span>{laneLabel(asset)}</span>
              <span className="mono" data-duration-s={asset.duration_s ?? 0}>{formatDuration(asset.duration_s)}</span>
            </label>
          </li>
        ))}
      </ul>
      {selected.length > 1 ? (
        <ol className="video-lane-order" aria-label={`${title} order`}>
          {selected.map((id) => {
            const asset = assets.find((item) => item.id === id);
            if (!asset) return null;
            return (
              <li key={id}>
                <span>{laneLabel(asset)}</span>
                <span className="mono">{formatDuration(asset.duration_s)}</span>
                <button type="button" aria-label="Move up" onClick={() => onMove(id, -1)}>↑</button>
                <button type="button" aria-label="Move down" onClick={() => onMove(id, 1)}>↓</button>
              </li>
            );
          })}
        </ol>
      ) : null}
    </fieldset>
  );
}