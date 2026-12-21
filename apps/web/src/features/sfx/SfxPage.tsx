import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  ApiError,
  cancelSfxJob,
  createSfxJob,
  deleteSfxAsset,
  exportAsset,
  formatDuration,
  getSfxLibrary,
  getSfxModels,
  watchSfxJob,
} from '../../lib/api';
import type { Asset, SfxJob, SfxModel } from '../../lib/types';
import { EmptyState, ErrorNotice, GenerationNotice, LicenseBadge, PageHeading, useApp } from '../../app/App';

const FFMPEG_MISSING_MESSAGE = "FFmpeg isn't installed. Export to WAV still works; MP3 and FLAC need FFmpeg.";
const FFMPEG_PENDING_MESSAGE = 'Waiting for FFmpeg status from the local API.';

type SfxAsset = Asset & { metadata?: Record<string, unknown> };

export function SfxPage() {
  const { project, projectId, projects, setProjectId, system, allowRestricted } = useApp();
  const [modelsPayload, setModelsPayload] = useState<{ backend: string; mock: boolean; items: SfxModel[] }>();
  const [showRestricted, setShowRestricted] = useState(false);
  const [mockPreview, setMockPreview] = useState(false);
  const [prompt, setPrompt] = useState('');
  const [duration, setDuration] = useState(10);
  const [seed, setSeed] = useState('');
  const [variants, setVariants] = useState(1);
  const [modelId, setModelId] = useState('');
  const [job, setJob] = useState<SfxJob>();
  const [variantIndex, setVariantIndex] = useState(0);
  const [generating, setGenerating] = useState(false);
  const [cancelBusy, setCancelBusy] = useState(false);
  const [error, setError] = useState<{ message: string; details?: string }>();
  const [libraryScope, setLibraryScope] = useState<'project' | 'all'>(projectId ? 'project' : 'all');
  const [libraryQuery, setLibraryQuery] = useState('');
  const [libraryModel, setLibraryModel] = useState('all');
  const [libraryItems, setLibraryItems] = useState<SfxAsset[]>([]);
  const [libraryLoading, setLibraryLoading] = useState(false);
  const [libraryError, setLibraryError] = useState('');
  const [libraryRevision, setLibraryRevision] = useState(0);
  const [exportMenuAsset, setExportMenuAsset] = useState<string | null>(null);
  const [exporting, setExporting] = useState(false);
  const [playingId, setPlayingId] = useState<string | null>(null);
  const stopWatch = useRef<(() => void) | null>(null);
  const resultAudioRef = useRef<HTMLAudioElement | null>(null);
  const libraryAudioRef = useRef<HTMLAudioElement | null>(null);

  const scopedProjectId = projectId || (typeof window !== 'undefined' ? window.localStorage.getItem('openmusic-project') ?? '' : '');

  const refreshModels = useCallback(async () => {
    try {
      const response = await getSfxModels(scopedProjectId || undefined);
      setModelsPayload(response);
      setError(undefined);
    } catch (cause) {
      setError({ message: cause instanceof Error ? cause.message : 'Could not load SFX models.' });
    }
  }, [scopedProjectId]);

  useEffect(() => { void refreshModels(); }, [refreshModels, allowRestricted, project?.settings?.enable_restricted_models]);
  useEffect(() => {
    if (mockPreview && modelsPayload?.mock) setMockPreview(false);
  }, [mockPreview, modelsPayload?.mock]);

  const tierA = useMemo(() => (modelsPayload?.items ?? []).filter((item) => item.tier === 'A'), [modelsPayload]);
  const tierB = useMemo(() => (modelsPayload?.items ?? []).filter((item) => item.tier !== 'A'), [modelsPayload]);
  const selectable = useMemo(() => {
    const items = [...tierA, ...(showRestricted ? tierB : [])];
    return items.filter((item) => item.allowed || item.blocked_reason);
  }, [tierA, tierB, showRestricted]);

  useEffect(() => {
    if (!modelId && tierA[0]) setModelId(tierA[0].id);
    if (modelId && !selectable.some((item) => item.id === modelId)) {
      setModelId(selectable[0]?.id ?? tierA[0]?.id ?? '');
    }
  }, [modelId, selectable, tierA]);

  const selectedModel = (modelsPayload?.items ?? []).find((item) => item.id === modelId) ?? selectable.find((item) => item.id === modelId) ?? tierA[0];
  const modelsReady = modelsPayload !== undefined;
  const serverMock = modelsPayload?.mock ?? false;
  const mossModel = modelsPayload?.items.find((item) => item.backend === 'moss');
  const mossUnavailable = !serverMock && Boolean(mossModel && !mossModel.available);
  const effectiveMock = serverMock || mockPreview;
  const installHint = mossModel?.install_hint ?? undefined;

  const generateBlockedReason = useMemo(() => {
    if (!selectedModel) return 'Select an SFX model.';
    if (!selectedModel.allowed) return selectedModel.blocked_reason ?? 'This model is blocked by your license settings.';
    if (!prompt.trim()) return 'Describe the sound you want.';
    if (prompt.trim().length > 2000) return 'Prompt must be 2000 characters or fewer.';
    if (!effectiveMock && selectedModel.backend === 'moss' && !selectedModel.available) {
      return installHint ?? 'MOSS-SoundEffect is not available.';
    }
    if (!effectiveMock && !selectedModel.generation_available) {
      return installHint ?? 'This model cannot generate with the current SFX backend.';
    }
    return '';
  }, [selectedModel, prompt, effectiveMock, installHint]);

  const jobBusy = Boolean(job && (job.status === 'queued' || job.status === 'running'));
  const canGenerate = !generateBlockedReason && !generating && !jobBusy;

  useEffect(() => {
    if (!job?.job_id || job.status === 'succeeded' || job.status === 'failed' || job.status === 'cancelled') return;
    stopWatch.current?.();
    stopWatch.current = watchSfxJob(
      job.job_id,
      (update) => setJob((current) => current ? { ...current, ...update } : update),
      (done) => {
        setJob(done);
        setGenerating(false);
        setLibraryRevision((value) => value + 1);
      },
      (message) => {
        setGenerating(false);
        setError({ message });
        setJob((current) => current ? { ...current, status: 'failed', error: message } : current);
      },
    );
    return () => stopWatch.current?.();
  }, [job?.job_id, job?.status]);

  const submit = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!canGenerate || !selectedModel) return;
    setGenerating(true);
    setError(undefined);
    setJob(undefined);
    setVariantIndex(0);
  stopWatch.current?.();
    try {
      const body = {
        prompt: prompt.trim(),
        duration_s: duration,
        model_id: selectedModel.id,
        variants,
        ...(scopedProjectId ? { project_id: scopedProjectId } : {}),
        ...(seed.trim() ? { seed: Number(seed) } : {}),
        ...(mockPreview && !serverMock ? { backend: 'mock' as const } : {}),
      };
      const created = await createSfxJob(body);
      setJob({
        job_id: created.job_id,
        project_id: projectId || 'sfx-library',
        status: 'queued',
        progress: 0,
        stage: 'queued',
        asset_ids: [],
        model: selectedModel.id,
        backend: effectiveMock ? 'mock' : modelsPayload?.backend ?? 'mock',
        mock: effectiveMock,
        mock_sfx: effectiveMock,
        prompt: body.prompt,
        duration_s: body.duration_s,
        variants: body.variants,
      });
    } catch (cause) {
      setGenerating(false);
      if (cause instanceof ApiError) {
        setError({ message: cause.message, details: cause.details });
      } else {
        setError({ message: cause instanceof Error ? cause.message : 'Could not start SFX generation.' });
      }
    }
  };

  const cancel = async () => {
    if (!job?.job_id) return;
    setCancelBusy(true);
    try {
      await cancelSfxJob(job.job_id);
      stopWatch.current?.();
      setJob((current) => current ? { ...current, status: 'cancelled', stage: 'cancelled' } : current);
      setGenerating(false);
    } catch (cause) {
      setError({ message: cause instanceof Error ? cause.message : 'Could not cancel SFX job.' });
    } finally {
      setCancelBusy(false);
    }
  };

  const activeAssetId = job?.asset_ids[variantIndex] ?? job?.asset_id ?? null;
  const resultIsMock = job?.mock_sfx ?? job?.mock ?? effectiveMock;

  const backendChip = !modelsReady
    ? { label: 'Loading backend…', title: 'Loading SFX backend status', tone: 'neutral' as const }
    : serverMock
      ? { label: 'mock', title: 'Mock SFX engine', tone: 'mock' as const }
      : mossModel?.available
        ? { label: 'MOSS local service', title: 'MOSS-SoundEffect loopback service', tone: 'online' as const }
        : { label: 'MOSS unavailable — install instructions', title: installHint ?? 'MOSS unavailable', tone: 'danger' as const };

  useEffect(() => {
    let active = true;
    setLibraryLoading(true);
    setLibraryError('');
    const filters = {
      ...(libraryScope === 'project' && projectId ? { project_id: projectId } : {}),
      ...(libraryModel !== 'all' ? { model: libraryModel } : {}),
      ...(libraryQuery.trim() ? { q: libraryQuery.trim() } : {}),
    };
    const timer = window.setTimeout(() => {
      void getSfxLibrary(filters)
        .then((response) => { if (active) setLibraryItems(response.items as SfxAsset[]); })
        .catch((cause: unknown) => {
          if (active) setLibraryError(cause instanceof Error ? cause.message : 'Could not load the SFX library.');
        })
        .finally(() => { if (active) setLibraryLoading(false); });
    }, libraryQuery.trim() ? 200 : 0);
    return () => { active = false; window.clearTimeout(timer); };
  }, [libraryScope, projectId, libraryModel, libraryQuery, libraryRevision]);

  const ffmpegAvailable = system?.ffmpeg?.found === true;
  const ffmpegMissing = system?.ffmpeg?.found === false;

  const downloadAsset = async (assetId: string, format: 'wav' | 'mp3' | 'flac') => {
    setExporting(true);
    try {
      const { export_id } = await exportAsset(assetId, format);
      const response = await fetch(`/api/exports/${encodeURIComponent(export_id)}/file`);
      if (!response.ok) throw new Error(`Export failed (${response.status}).`);
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const anchor = document.createElement('a');
      anchor.href = url;
      anchor.download = `sfx-${assetId.slice(0, 8)}.${format}`;
      anchor.click();
      URL.revokeObjectURL(url);
    } catch (cause) {
      setLibraryError(cause instanceof Error ? cause.message : 'Could not export this clip.');
    } finally {
      setExporting(false);
      setExportMenuAsset(null);
    }
  };

  const removeAsset = async (asset: SfxAsset) => {
    const label = String(asset.metadata?.prompt ?? 'this sound effect');
    if (!window.confirm(`Delete “${label}”? This can’t be undone.`)) return;
    try {
      await deleteSfxAsset(asset.id);
      setLibraryItems((current) => current.filter((item) => item.id !== asset.id));
      if (playingId === asset.id) setPlayingId(null);
    } catch (cause) {
      setLibraryError(cause instanceof Error ? cause.message : 'Could not delete this clip.');
    }
  };

  const playAsset = (assetId: string) => {
    setPlayingId(assetId);
    const audio = libraryAudioRef.current;
    if (!audio) return;
    audio.src = `/api/assets/${encodeURIComponent(assetId)}/file`;
    void audio.play().catch(() => setPlayingId(null));
  };

  return (
    <div className="sfx-page">
      <PageHeading
        eyebrow="PROMPT TO SOUND"
        title="Sound effects"
        subtitle="Generate short clips locally with honest mock or MOSS backend labels."
        actions={
          <div className="sfx-backend-chip" title={backendChip.title} data-tone={backendChip.tone}>
            <span className={`status-dot ${backendChip.tone === 'danger' ? 'danger' : backendChip.tone === 'mock' ? 'neutral' : backendChip.tone === 'neutral' ? 'neutral' : 'online'}`} />
            <span>{backendChip.label}</span>
          </div>
        }
      />

      {error && <ErrorNotice message={error.message} details={error.details} onDismiss={() => setError(undefined)} />}

      {mossUnavailable && !mockPreview && (
        <section className="sfx-backend-unavailable backend-unavailable" role="alert" aria-labelledby="sfx-moss-unavailable-title">
          <span className="backend-unavailable-icon">!</span>
          <div className="backend-unavailable-copy">
            <strong id="sfx-moss-unavailable-title">MOSS-SoundEffect is selected, but the local service is unavailable.</strong>
            <p>OpenMusic will not switch to mock SFX automatically. Use mock preview explicitly or install the MOSS loopback service.</p>
            {installHint && <p className="sfx-install-hint">{installHint}</p>}
            <div className="backend-actions">
              <button type="button" className="button primary" onClick={() => setMockPreview(true)}>Use mock SFX preview</button>
            </div>
          </div>
        </section>
      )}

      {mockPreview && !serverMock && (
        <section className="backend-mock sfx-mock-preview" aria-labelledby="sfx-mock-preview-title">
          <div className="backend-mock-copy">
            <strong id="sfx-mock-preview-title">Mock SFX preview is selected.</strong>
            <p>Results will be clearly labeled mock sfx. Install MOSS-SoundEffect for real generation.</p>
          </div>
          <button type="button" className="button secondary" onClick={() => setMockPreview(false)}>Back to MOSS backend</button>
        </section>
      )}

      <form className="studio-card sfx-generate-card" onSubmit={(event) => void submit(event)}>
        <div className="studio-card-head">
          <div>
            <span className="section-index">01</span>
            <div>
              <p className="eyebrow">DESCRIBE THE SOUND</p>
              <h2>What should it sound like?</h2>
            </div>
          </div>
        </div>
        <label className="field-label" htmlFor="sfx-prompt">Sound prompt</label>
        <div className="prompt-wrap">
          <textarea
            id="sfx-prompt"
            aria-label="SFX prompt"
            value={prompt}
            onChange={(event) => setPrompt(event.target.value.slice(0, 2000))}
            placeholder="Crisp mechanical keyboard typing in a quiet room…"
            rows={4}
          />
          <div className="textarea-foot"><span>1–2000 characters</span><span className="mono">{prompt.length}/2000</span></div>
        </div>

        <div className="sfx-model-section">
          <div className="section-heading model-section-head">
            <div>
              <p className="eyebrow">SFX MODELS</p>
              <h2>Available locally <span className="subtle-count">{tierA.length}</span></h2>
            </div>
          </div>
          <div className="sfx-model-grid" role="radiogroup" aria-label="SFX model">
            {tierA.map((item) => (
              <SfxModelCard
                key={item.id}
                model={item}
                selected={modelId === item.id}
                onSelect={() => setModelId(item.id)}
              />
            ))}
          </div>
          {tierB.length > 0 && (
            <section className="restricted-section">
              <button type="button" className="restricted-header" aria-expanded={showRestricted} onClick={() => setShowRestricted((value) => !value)}>
                <span className={`chevron ${showRestricted ? 'open' : ''}`}>›</span>
                <div><strong>Restricted SFX models</strong><small>Review terms before enabling</small></div>
                <span className="tier-b-pill">TIER B · RESTRICTED</span>
                <span className="restricted-count">{tierB.length} models</span>
              </button>
              {showRestricted && (
                <>
                  <div className="restricted-warning"><span>!</span><p>Tier B models require restricted models in <Link to="/settings">Settings</Link>.</p></div>
                  <div className="sfx-model-grid">
                    {tierB.map((item) => (
                      <SfxModelCard
                        key={item.id}
                        model={item}
                        selected={modelId === item.id}
                        onSelect={() => setModelId(item.id)}
                        blocked={!item.allowed}
                      />
                    ))}
                  </div>
                </>
              )}
            </section>
          )}
        </div>

        <div className="advanced-panel sfx-params">
          <label className="duration-control">
            <span className="field-label">Duration <span className="duration-number">{duration}s</span></span>
            <input
              type="range"
              aria-label="Duration in seconds"
              min={1}
              max={30}
              value={duration}
              onChange={(event) => setDuration(Number(event.target.value))}
            />
            <span className="range-hints"><span>1s</span><span>30s</span></span>
          </label>
          <label className="form-control">
            <span>Seed <small>Optional</small></span>
            <input aria-label="Seed" inputMode="numeric" value={seed} onChange={(event) => setSeed(event.target.value.replace(/\D/g, '').slice(0, 10))} placeholder="Random" />
          </label>
          <label className="form-control">
            <span>Variants</span>
            <div className="stepper" aria-label="Variant count">
              <button type="button" aria-label="Fewer variants" disabled={variants <= 1} onClick={() => setVariants((value) => Math.max(1, value - 1))}>−</button>
              <strong>{variants}</strong>
              <button type="button" aria-label="More variants" disabled={variants >= 4} onClick={() => setVariants((value) => Math.min(4, value + 1))}>+</button>
            </div>
          </label>
        </div>

        <div className="generate-row">
          {generateBlockedReason && !jobBusy ? (
            <p className="sfx-generate-blocked" role="status">{generateBlockedReason}</p>
          ) : (
            <span className="generate-hint"><span className="shortcut-pill">⌘</span> Enter to generate</span>
          )}
          <button type="submit" className="button primary generate-button" disabled={!canGenerate} aria-disabled={!canGenerate}>
            {generating ? <span className="button-spinner" aria-hidden /> : null}
            {generating ? 'Generating…' : 'Generate SFX'}
            {!generating && <span className="generate-arrow">↗</span>}
          </button>
        </div>
      </form>

      {job && (job.status === 'queued' || job.status === 'running') && (
        <GenerationNotice
          status={job.status}
          stage={job.stage}
          progress={job.progress}
          onCancel={() => void cancel()}
          busy={cancelBusy}
          backend={job.backend}
        />
      )}

      {job?.status === 'succeeded' && activeAssetId && (
        <section className="sfx-results" aria-label="Generated SFX results">
          <div className="sfx-results-head">
            <h2>Latest result</h2>
            <span className={`sfx-origin-label ${resultIsMock ? 'mock' : 'real'}`}>
              {resultIsMock ? 'mock sfx' : 'MOSS SFX'}
            </span>
          </div>
          <p className="sfx-result-prompt">{job.prompt}</p>
          {(job.asset_ids.length > 1) && (
            <div className="sfx-variant-chips" role="tablist" aria-label="Variants">
              {job.asset_ids.map((assetId, index) => (
                <button
                  key={assetId}
                  type="button"
                  role="tab"
                  aria-selected={variantIndex === index}
                  className={variantIndex === index ? 'active' : ''}
                  onClick={() => setVariantIndex(index)}
                >
                  Variant {index + 1}
                </button>
              ))}
            </div>
          )}
          <div className="sfx-result-actions">
            <audio
              ref={resultAudioRef}
              src={`/api/assets/${encodeURIComponent(activeAssetId)}/file`}
              controls
              aria-label={`Play generated SFX: ${job.prompt}`}
            />
            <button type="button" className="button secondary" onClick={() => void downloadAsset(activeAssetId, 'wav')}>Download WAV</button>
            <button type="button" className="button secondary" onClick={() => setExportMenuAsset(activeAssetId)}>Export…</button>
            <span className="mono sfx-result-meta">{formatDuration(job.duration_s)} · {job.model}</span>
          </div>
        </section>
      )}

      <section className="sfx-library" aria-label="SFX library">
        <div className="library-toolbar">
          <label className="search-control">
            <span>⌕</span>
            <input aria-label="Search SFX library" value={libraryQuery} onChange={(event) => setLibraryQuery(event.target.value)} placeholder="Search prompts…" />
          </label>
          <div className="filter-group library-controls">
            <label className="select-filter">
              <span>Scope</span>
              <select aria-label="Library scope" value={libraryScope} onChange={(event) => setLibraryScope(event.target.value as 'project' | 'all')}>
                <option value="all">All projects</option>
                <option value="project" disabled={!projectId}>Current project</option>
              </select>
            </label>
            {libraryScope === 'project' && (
              <label className="select-filter">
                <span>Project</span>
                <select aria-label="Filter by project" value={projectId} onChange={(event) => setProjectId(event.target.value)}>
                  {projects.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
                </select>
              </label>
            )}
            <label className="select-filter">
              <span>Model</span>
              <select aria-label="Filter by SFX model" value={libraryModel} onChange={(event) => setLibraryModel(event.target.value)}>
                <option value="all">All models</option>
                {(modelsPayload?.items ?? []).map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
              </select>
            </label>
          </div>
        </div>
        {libraryError && <ErrorNotice message={libraryError} onDismiss={() => setLibraryError('')} />}
        {libraryLoading ? (
          <div className="skeleton-grid" aria-label="Loading SFX library"><div /><div /></div>
        ) : libraryItems.length === 0 ? (
          <EmptyState icon="∿" title="No sound effects yet" message="Generated clips appear here with their prompt and model." />
        ) : (
          <ul className="sfx-library-list">
            {libraryItems.map((asset) => {
              const meta = asset.metadata ?? {};
              const mockClip = meta.mock_sfx === true || meta.mock === true;
              return (
                <li key={asset.id} className="sfx-library-row">
                  <div className="sfx-library-main">
                    <strong>{String(meta.prompt ?? 'Sound effect')}</strong>
                    <span className={`sfx-origin-label ${mockClip ? 'mock' : 'real'}`}>{mockClip ? 'mock sfx' : 'MOSS SFX'}</span>
                    <span className="mono">{String(meta.model ?? '')} · {formatDuration(asset.duration_s ?? Number(meta.duration_s))}</span>
                  </div>
                  <div className="sfx-library-actions">
                    <button type="button" className="text-button" onClick={() => playAsset(asset.id)} aria-label={`Play ${String(meta.prompt ?? 'clip')}`}>Play</button>
                    <button type="button" className="text-button" onClick={() => void downloadAsset(asset.id, 'wav')}>Download</button>
                    <button type="button" className="text-button" onClick={() => setExportMenuAsset(asset.id)}>Export</button>
                    <button type="button" className="more-button" aria-label={`Delete ${String(meta.prompt ?? 'clip')}`} onClick={() => void removeAsset(asset)}>×</button>
                  </div>
                </li>
              );
            })}
          </ul>
        )}
        <audio ref={libraryAudioRef} className="sfx-library-audio" aria-hidden onEnded={() => setPlayingId(null)} />
      </section>

      {exportMenuAsset && (
        <div className="export-menu" role="menu">
          <div className="export-menu-title"><span>EXPORT SFX</span><button className="icon-button" aria-label="Close export menu" onClick={() => setExportMenuAsset(null)}>×</button></div>
          <button role="menuitem" onClick={() => void downloadAsset(exportMenuAsset, 'wav')} disabled={exporting}>
            ◉ <span><strong>WAV</strong><small>Uncompressed · best quality</small></span><kbd>Ready</kbd>
          </button>
          <button
            role="menuitem"
            onClick={() => void downloadAsset(exportMenuAsset, 'mp3')}
            disabled={!ffmpegAvailable || exporting}
            title={ffmpegAvailable ? undefined : ffmpegMissing ? FFMPEG_MISSING_MESSAGE : FFMPEG_PENDING_MESSAGE}
          >
            ◉ <span><strong>MP3</strong><small>Smaller file size</small></span><kbd>{ffmpegAvailable ? 'Ready' : 'FFmpeg'}</kbd>
          </button>
          <button
            role="menuitem"
            onClick={() => void downloadAsset(exportMenuAsset, 'flac')}
            disabled={!ffmpegAvailable || exporting}
            title={ffmpegAvailable ? undefined : ffmpegMissing ? FFMPEG_MISSING_MESSAGE : FFMPEG_PENDING_MESSAGE}
          >
            ◉ <span><strong>FLAC</strong><small>Lossless compressed</small></span><kbd>{ffmpegAvailable ? 'Ready' : 'FFmpeg'}</kbd>
          </button>
          {ffmpegMissing && <p className="export-ffmpeg-note" role="status">{FFMPEG_MISSING_MESSAGE}</p>}
        </div>
      )}
    </div>
  );
}

function SfxModelCard({ model, selected, onSelect, blocked }: { model: SfxModel; selected: boolean; onSelect: () => void; blocked?: boolean }) {
  return (
    <button
      type="button"
      className={`sfx-model-card ${selected ? 'selected' : ''} ${blocked ? 'blocked' : ''}`}
      aria-pressed={selected}
      onClick={onSelect}
    >
      <div className="sfx-model-card-top">
        <strong>{model.name}</strong>
        <LicenseBadge license={model.license.weights_license} tier={model.tier} />
      </div>
      {model.backend === 'moss' && (
        <span className="sfx-model-backend">{model.available ? 'MOSS service ready' : 'MOSS unavailable'}</span>
      )}
      {blocked && model.blocked_reason && (
        <p className="snapshot-warning" role="status">{model.blocked_reason} Enable restricted models in <Link to="/settings">Settings</Link>.</p>
      )}
      {model.install_hint && !model.available && <p className="sfx-install-hint">{model.install_hint}</p>}
    </button>
  );
}