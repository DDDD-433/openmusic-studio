import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  ApiError,
  createLoraDataset,
  exportLora,
  getLoraPreprocess,
  getLoraTrainingStatus,
  getSong,
  getSongs,
  startLoraTraining,
  stopLoraTraining,
} from '../../lib/api';
import type { LoraPreprocessStatus, LoraTrainingStatus, Song, SongDetail } from '../../lib/types';
import { EmptyState, ErrorNotice, PageHeading, useApp } from '../../app/App';

export const LORA_UNAVAILABLE_MESSAGE = 'LoRA training requires the local ACE-Step server (start it and retry)';

type Availability = 'checking' | 'ready' | 'unavailable';

interface TrainingSong {
  song: Song;
  detail: SongDetail;
}

interface PreprocessRun {
  taskId: string;
  tensorDir: string;
  data?: LoraPreprocessStatus;
  error?: string;
}

const FINISHED_PREPROCESS = new Set(['completed', 'complete', 'succeeded', 'success', 'done', 'ready', 'finished']);
const FAILED_PREPROCESS = new Set(['failed', 'error', 'cancelled', 'canceled']);

const LORA_DEFAULT_LR = '0.0001';
const LORA_DEFAULT_EPOCHS = '10';
const LOKR_DEFAULT_LR = '0.03';
const LOKR_DEFAULT_EPOCHS = '500';

export function TrainingPage() {
  const { projectId, project } = useApp();
  const [availability, setAvailability] = useState<Availability>('checking');
  const [unavailableMessage, setUnavailableMessage] = useState(LORA_UNAVAILABLE_MESSAGE);
  const [status, setStatus] = useState<LoraTrainingStatus>();
  const [statusError, setStatusError] = useState('');
  const [songs, setSongs] = useState<TrainingSong[]>([]);
  const [songsLoading, setSongsLoading] = useState(false);
  const [songsError, setSongsError] = useState('');
  const [selected, setSelected] = useState<string[]>([]);
  const [datasetName, setDatasetName] = useState('My LoRA dataset');
  const [customTag, setCustomTag] = useState('');
  const [prepareBusy, setPrepareBusy] = useState(false);
  const [preprocess, setPreprocess] = useState<PreprocessRun>();
  const [adapterType, setAdapterType] = useState<'lora' | 'lokr'>('lora');
  const [rank, setRank] = useState('32');
  const [alpha, setAlpha] = useState('64');
  const [learningRate, setLearningRate] = useState(LORA_DEFAULT_LR);
  const [epochs, setEpochs] = useState(LORA_DEFAULT_EPOCHS);
  const [trainBusy, setTrainBusy] = useState(false);
  const [stopBusy, setStopBusy] = useState(false);
  const [outputDir, setOutputDir] = useState('');
  const [trainingMessage, setTrainingMessage] = useState('');
  const [exportBusy, setExportBusy] = useState(false);
  const [exportResult, setExportResult] = useState('');
  const [error, setError] = useState<{ message: string; details?: string }>();

  const probe = async () => {
    setAvailability('checking');
    setUnavailableMessage(LORA_UNAVAILABLE_MESSAGE);
    try {
      const latest = await getLoraTrainingStatus();
      setStatus(latest);
      setStatusError('');
      setAvailability('ready');
    } catch (cause) {
      if (isLoraUnavailable(cause)) {
        setAvailability('unavailable');
        setUnavailableMessage(cause instanceof Error ? cause.message : LORA_UNAVAILABLE_MESSAGE);
      } else {
        setAvailability('ready');
        setStatusError(cause instanceof Error ? cause.message : 'Could not read the training status.');
      }
    }
  };

  useEffect(() => {
    void probe();
  }, []);

  useEffect(() => {
    if (availability !== 'ready') return;
    let active = true;
    const read = async () => {
      try {
        const latest = await getLoraTrainingStatus();
        if (!active) return;
        setStatus(latest);
        setStatusError('');
        const configDir = configOutputDir(latest.config);
        if (configDir) setOutputDir((current) => current || configDir);
      } catch (cause) {
        if (!active) return;
        if (isLoraUnavailable(cause)) {
          setAvailability('unavailable');
          setUnavailableMessage(cause instanceof Error ? cause.message : LORA_UNAVAILABLE_MESSAGE);
        } else {
          setStatusError(cause instanceof Error ? cause.message : 'Could not read the training status.');
        }
      }
    };
    void read();
    const timer = window.setInterval(() => void read(), 1500);
    return () => { active = false; window.clearInterval(timer); };
  }, [availability]);

  useEffect(() => {
    if (!projectId) { setSongs([]); setSelected([]); return; }
    let active = true;
    setSongsLoading(true);
    setSongsError('');
    void getSongs(projectId)
      .then(async (list) => {
        const details = await Promise.allSettled(list.map(async (song) => ({ song, detail: await getSong(song.id) })));
        if (!active) return;
        const ready: TrainingSong[] = [];
        for (const result of details) {
          if (result.status !== 'fulfilled') continue;
          if (result.value.detail.versions.some((version) => version.status === 'succeeded')) ready.push(result.value);
        }
        setSongs(ready);
        setSelected((current) => current.filter((id) => ready.some((item) => item.song.id === id)));
      })
      .catch((cause: unknown) => { if (active) setSongsError(cause instanceof Error ? cause.message : 'Could not load the songs for this project.'); })
      .finally(() => { if (active) setSongsLoading(false); });
    return () => { active = false; };
  }, [projectId]);

  useEffect(() => {
    const taskId = preprocess?.taskId;
    if (!taskId) return;
    let active = true;
    let timer: number | undefined;
    const read = async () => {
      try {
        const data = await getLoraPreprocess(taskId);
        if (!active) return;
        setPreprocess((current) => current && current.taskId === taskId ? { ...current, data } : current);
        if (!isPreprocessFinished(data) && !isPreprocessFailed(data)) timer = window.setTimeout(() => void read(), 900);
      } catch (cause) {
        if (!active) return;
        setPreprocess((current) => current && current.taskId === taskId
          ? { ...current, error: cause instanceof Error ? cause.message : 'Could not read the preprocessing progress.' }
          : current);
      }
    };
    void read();
    return () => { active = false; if (timer) window.clearTimeout(timer); };
  }, [preprocess?.taskId]);

  const setAdapter = (next: 'lora' | 'lokr') => {
    if (next === adapterType) return;
    if (next === 'lokr') {
      setAdapterType('lokr');
      if (learningRate === LORA_DEFAULT_LR) setLearningRate(LOKR_DEFAULT_LR);
      if (epochs === LORA_DEFAULT_EPOCHS) setEpochs(LOKR_DEFAULT_EPOCHS);
      return;
    }
    setAdapterType('lora');
    if (learningRate === LOKR_DEFAULT_LR) setLearningRate(LORA_DEFAULT_LR);
    if (epochs === LOKR_DEFAULT_EPOCHS) setEpochs(LORA_DEFAULT_EPOCHS);
  };

  const applySmokePreset = () => {
    setAdapterType('lora');
    setRank('8');
    setAlpha('16');
    setLearningRate(LORA_DEFAULT_LR);
    setEpochs('1');
  };

  const toggleSong = (id: string) => {
    setSelected((current) => {
      if (current.includes(id)) return current.filter((item) => item !== id);
      if (current.length >= 20) return current;
      return [...current, id];
    });
  };

  const prepareDataset = async () => {
    if (prepareBusy || selected.length < 8 || selected.length > 20 || !datasetName.trim()) return;
    setPrepareBusy(true);
    setError(undefined);
    setExportResult('');
    setTrainingMessage('');
    setPreprocess(undefined);
    setOutputDir('');
    try {
      const result = await createLoraDataset({
        name: datasetName.trim(),
        song_ids: selected,
        ...(customTag.trim() ? { custom_tag: customTag.trim() } : {}),
      });
      setPreprocess({ taskId: result.task_id, tensorDir: result.tensor_dir });
    } catch (cause) {
      setError(describeError(cause, 'Could not prepare the training dataset.'));
    } finally {
      setPrepareBusy(false);
    }
  };

  const startTraining = async () => {
    if (trainBusy || !preprocess || !isPreprocessFinished(preprocess.data)) return;
    const values = {
      rank: Number(rank),
      alpha: Number(alpha),
      learningRate: Number(learningRate),
      epochs: Number(epochs),
    };
    if (!Number.isInteger(values.rank) || values.rank < 1 || values.rank > 256) {
      setError({ message: 'Rank must be a whole number between 1 and 256.' });
      return;
    }
    if (!Number.isInteger(values.alpha) || values.alpha < 1 || values.alpha > 512) {
      setError({ message: 'Alpha must be a whole number between 1 and 512.' });
      return;
    }
    if (!Number.isFinite(values.learningRate) || values.learningRate <= 0) {
      setError({ message: 'Learning rate must be greater than zero.' });
      return;
    }
    if (!Number.isInteger(values.epochs) || values.epochs < 1) {
      setError({ message: 'Epochs must be a whole number of at least 1.' });
      return;
    }
    setTrainBusy(true);
    setError(undefined);
    setExportResult('');
    try {
      const result = await startLoraTraining({
        tensor_dir: preprocess.tensorDir,
        type: adapterType,
        lora_rank: values.rank,
        lora_alpha: values.alpha,
        learning_rate: values.learningRate,
        train_epochs: values.epochs,
      });
      setTrainingMessage(result.message ?? 'Training started.');
      if (result.output_dir) setOutputDir(result.output_dir);
      const latest = await getLoraTrainingStatus();
      setStatus(latest);
    } catch (cause) {
      setError(describeError(cause, 'Could not start training.'));
    } finally {
      setTrainBusy(false);
    }
  };

  const stopTraining = async () => {
    if (stopBusy) return;
    setStopBusy(true);
    setError(undefined);
    try {
      await stopLoraTraining();
      const latest = await getLoraTrainingStatus();
      setStatus(latest);
    } catch (cause) {
      setError(describeError(cause, 'Could not stop training.'));
    } finally {
      setStopBusy(false);
    }
  };

  const exportAdapter = async () => {
    const directory = outputDir || configOutputDir(status?.config);
    if (!directory || exportBusy) return;
    setExportBusy(true);
    setError(undefined);
    setExportResult('');
    try {
      const result = await exportLora(directory);
      setExportResult(result.export_path ?? result.message ?? 'Export finished.');
    } catch (cause) {
      setError(describeError(cause, 'Could not export the adapter.'));
    } finally {
      setExportBusy(false);
    }
  };

  const preprocessFinished = Boolean(preprocess && isPreprocessFinished(preprocess.data));
  const preprocessFailed = Boolean(preprocess && isPreprocessFailed(preprocess.data));
  const preprocessPercent = preprocessPercentValue(preprocess?.data);
  const logTail = trainingLogTail(status?.loss_history);
  const exportDirectory = outputDir || configOutputDir(status?.config);

  return (
    <div className="training-page">
      <PageHeading
        eyebrow="TEACH A LOCAL ADAPTER"
        title="Training"
        subtitle={project ? `Train a LoRA or LoKr adapter from finished songs in ${project.name}.` : 'Choose a project to train an adapter.'}
        actions={<span className={`training-availability ${availability}`}><span className={`status-dot ${availability === 'ready' ? 'online' : availability === 'unavailable' ? 'danger' : ''}`} />{availability === 'ready' ? 'ACE-Step connected' : availability === 'unavailable' ? 'ACE-Step required' : 'Checking server…'}</span>}
      />

      {error && <ErrorNotice message={error.message} details={error.details} onDismiss={() => setError(undefined)} />}

      {availability === 'checking' && (
        <div className="training-checking" aria-live="polite"><span className="button-spinner" />Checking for the local ACE-Step training API…</div>
      )}

      {availability === 'unavailable' && (
        <section className="training-unavailable" role="alert" aria-labelledby="training-unavailable-title">
          <span className="training-unavailable-icon">!</span>
          <div>
            <h2 id="training-unavailable-title">LoRA training requires the local ACE-Step server</h2>
            <p className="training-unavailable-message">{unavailableMessage}</p>
            <p>ACE-Step trains LoRA and LoKr adapters itself. OpenMusic only proxies the dataset and training calls over loopback.</p>
            <div className="training-unavailable-steps">
              <strong>To enable training</strong>
              <ol>
                <li>Start the local server with <code>uv run acestep-api</code> (default <code>http://127.0.0.1:8001</code>).</li>
                <li>Switch the music backend to ACE-Step in Studio or Settings.</li>
                <li>Set <code>OPENMUSIC_ACESTEP_WORKDIR</code> to the ACE-Step directory (where <code>uv run acestep-api</code> runs) so dataset staging shares the same safe root.</li>
                <li>Come back here and check again. No progress is simulated while it is unavailable.</li>
              </ol>
            </div>
            <button type="button" className="button secondary" onClick={() => void probe()}>Check again</button>
          </div>
        </section>
      )}

      {availability === 'ready' && (
        <>
          <div className="training-preprocess" role="note" aria-label="LoRA VRAM requirements">
            <strong>VRAM guidance</strong>
            <p className="training-status-copy">
              ACE-Step&apos;s built-in LoRA trainer needs <strong>16 GB VRAM minimum (20 GB+ recommended)</strong> because it
              casts the 2B decoder to fp32 (~6 GiB weights alone). On a <strong>12 GB GPU</strong>, dataset preprocessing
              usually works, but full 4-minute LoRA runs are unsupported — only short (≤60 s) batch-1 smoke runs are
              experimental, or use Side-Step <code>training_v2</code> with ACE-Step stopped. LoKr speeds convergence, not peak VRAM.
            </p>
          </div>

          {!projectId ? (
            <EmptyState icon="⌁" title="Select a project" message="Choose a project from the top bar. Training datasets are built from that project's finished songs." action={<Link className="button secondary" to="/">Back to Studio <span>↗</span></Link>} />
          ) : (
            <>
              <section className="training-section" aria-labelledby="training-data-title">
                <div className="section-heading">
                  <div><p className="eyebrow">STEP 01 · DATASET</p><h2 id="training-data-title">Choose 8–20 finished songs</h2></div>
                  <span className="training-count">{selected.length.toString().padStart(2, '0')} SELECTED</span>
                </div>
                {songsError && <ErrorNotice message={songsError} onDismiss={() => setSongsError('')} />}
                {songsLoading ? <div className="skeleton-grid" aria-label="Loading songs"><div /><div /><div /></div> : songs.length === 0 ? (
                  <EmptyState icon="♫" title="No finished songs yet" message="LoRA training needs at least 8 songs with succeeded audio. Generate more songs in this project first." action={<Link className="button secondary" to="/">Make a song <span>↗</span></Link>} />
                ) : (
                  <>
                    <div className="training-song-toolbar">
                      <span>{songs.length} finished {songs.length === 1 ? 'song' : 'songs'} available{songs.length < 8 ? ' · at least 8 are required' : ''}</span>
                      <div>
                        <button type="button" className="text-button" onClick={() => setSelected(songs.slice(0, 20).map((item) => item.song.id))}>Select up to 20</button>
                        <button type="button" className="text-button" onClick={() => setSelected([])} disabled={!selected.length}>Clear</button>
                      </div>
                    </div>
                    <div className="training-song-grid" role="group" aria-label="Training songs">
                      {songs.map(({ song, detail }) => {
                        const checked = selected.includes(song.id);
                        return (
                          <label key={song.id} className={`training-song ${checked ? 'selected' : ''}`}>
                            <input
                              type="checkbox"
                              aria-label={`Select ${song.title}`}
                              checked={checked}
                              disabled={!checked && selected.length >= 20}
                              onChange={() => toggleSong(song.id)}
                            />
                            <span>
                              <strong>{song.title}</strong>
                              <small>{detail.versions.filter((version) => version.status === 'succeeded').length} finished {detail.versions.filter((version) => version.status === 'succeeded').length === 1 ? 'version' : 'versions'} · {song.model_id}</small>
                            </span>
                          </label>
                        );
                      })}
                    </div>
                    <div className="training-dataset-fields">
                      <label className="form-control"><span>Dataset name</span><input aria-label="Dataset name" value={datasetName} maxLength={200} onChange={(event) => setDatasetName(event.target.value)} /></label>
                      <label className="form-control"><span>Custom tag <small>Optional</small></span><input aria-label="Custom tag" value={customTag} maxLength={200} onChange={(event) => setCustomTag(event.target.value)} placeholder="e.g. mystyle" /></label>
                    </div>
                    <div className="training-prepare-row">
                      <button type="button" className="button primary" onClick={() => void prepareDataset()} disabled={prepareBusy || selected.length < 8 || selected.length > 20 || !datasetName.trim()}>
                        {prepareBusy ? <><span className="button-spinner" /> Preparing…</> : 'Prepare dataset'}
                      </button>
                      <span className="training-hint">The dataset is built from each song's newest succeeded audio and preprocessed by ACE-Step. If staging fails with a safe-root error, set <code>OPENMUSIC_ACESTEP_WORKDIR</code> to your ACE-Step checkout.</span>
                    </div>
                  </>
                )}

                {preprocess && (
                  <div className="training-preprocess" aria-live="polite">
                    <div className="training-preprocess-head">
                      <strong>{preprocessFinished ? 'Dataset ready' : preprocessFailed ? 'Preprocessing failed' : 'Preprocessing dataset'}</strong>
                      <span className="mono">{preprocess.data?.progress ?? (preprocessFinished ? 'Done' : 'Waiting for the server…')}</span>
                    </div>
                    {preprocessPercent !== null && !preprocessFinished && !preprocessFailed && (
                      <div className="progress-track" role="progressbar" aria-label="Preprocessing progress" aria-valuemin={0} aria-valuemax={100} aria-valuenow={preprocessPercent} aria-valuetext={`${preprocessPercent}%`}><span style={{ width: `${preprocessPercent}%` }} /></div>
                    )}
                    {preprocessFinished && <p className="training-status-copy">Tensor directory: <code>{preprocess.tensorDir}</code></p>}
                    {preprocess.error && <p className="inline-error" role="alert">{preprocess.error}</p>}
                  </div>
                )}
              </section>

              <section className="training-section" aria-labelledby="training-config-title">
                <div className="section-heading">
                  <div><p className="eyebrow">STEP 02 · CONFIG</p><h2 id="training-config-title">Adapter settings</h2></div>
                  <span className="training-count">{adapterType === 'lora' ? 'LORA' : 'LOKR'}</span>
                </div>
                <div className="training-config-grid">
                  <label className="form-control"><span>Adapter</span><select aria-label="Adapter type" value={adapterType} onChange={(event) => setAdapter(event.target.value === 'lokr' ? 'lokr' : 'lora')}><option value="lora">LoRA</option><option value="lokr">LoKr</option></select></label>
                  <label className="form-control"><span>Rank</span><input aria-label="Rank" type="number" min="1" max="256" value={rank} onChange={(event) => setRank(event.target.value)} /></label>
                  <label className="form-control"><span>Alpha</span><input aria-label="Alpha" type="number" min="1" max="512" value={alpha} onChange={(event) => setAlpha(event.target.value)} /></label>
                  <label className="form-control"><span>Learning rate</span><input aria-label="Learning rate" type="number" min="0" step="0.00001" value={learningRate} onChange={(event) => setLearningRate(event.target.value)} /></label>
                  <label className="form-control"><span>Epochs</span><input aria-label="Epochs" type="number" min="1" value={epochs} onChange={(event) => setEpochs(event.target.value)} /></label>
                </div>
                <div className="training-actions">
                  <button type="button" className="button secondary" onClick={applySmokePreset}>12 GB Safe Smoke Preset</button>
                  <button type="button" className="button primary" onClick={() => void startTraining()} disabled={!preprocessFinished || trainBusy}>{trainBusy ? <><span className="button-spinner" /> Starting…</> : 'Start training'}</button>
                  <button type="button" className="button secondary" onClick={() => void stopTraining()} disabled={!status?.is_training || stopBusy}>{stopBusy ? 'Stopping…' : 'Stop training'}</button>
                  {!preprocessFinished && <span className="training-hint">Prepare a dataset before starting training.</span>}
                  {trainingMessage && <span className="training-message" role="status">{trainingMessage}</span>}
                </div>
              </section>

              <section className="training-section training-live" aria-labelledby="training-live-title">
                <div className="section-heading">
                  <div><p className="eyebrow">STEP 03 · LIVE STATUS</p><h2 id="training-live-title">{status?.is_training ? 'Training in progress' : 'No active training run'}</h2></div>
                  <span className={`training-state ${status?.is_training ? 'running' : ''}`}><span className={`status-dot ${status?.is_training ? 'online' : ''}`} />{status?.status ?? 'Idle'}</span>
                </div>
                {statusError && <p className="inline-error" role="alert">{statusError}</p>}
                {status?.error && <p className="inline-error" role="alert">{status.error}</p>}
                <div className="training-stats">
                  <div><span>STEP</span><strong className="mono">{status?.current_step ?? '—'}</strong></div>
                  <div><span>LOSS</span><strong className="mono">{formatLoss(status?.current_loss)}</strong></div>
                  <div><span>ADAPTER</span><strong>{adapterType === 'lora' ? 'LoRA' : 'LoKr'}</strong></div>
                </div>
                {status?.is_training && logTail.length > 0 && <pre className="training-log" aria-label="Training log tail">{logTail.join('\n')}</pre>}
                {status?.is_training && logTail.length === 0 && <p className="training-idle">ACE-Step has not reported any loss entries yet. Nothing is simulated.</p>}
                {!status?.is_training && <p className="training-idle">Live progress appears only after a real training run reports it. No progress is simulated when idle.</p>}
                {status?.tensorboard_url && (
                  isLoopbackHttpUrl(status.tensorboard_url)
                    ? <a className="training-tensorboard" href={status.tensorboard_url} target="_blank" rel="noreferrer">Open TensorBoard <span>↗</span></a>
                    : <span className="training-tensorboard training-tensorboard-muted">{status.tensorboard_url}</span>
                )}
                <div className="training-export">
                  <div><strong>Export adapter</strong><p>Ask ACE-Step to export the trained weights, then keep the returned path.</p></div>
                  <button type="button" className="button secondary" onClick={() => void exportAdapter()} disabled={!exportDirectory || exportBusy}>{exportBusy ? 'Exporting…' : 'Export adapter'}</button>
                  {exportResult && <div className="training-export-result" role="status">Export ready: <code>{exportResult}</code></div>}
                  {!exportDirectory && <span className="training-hint">An output directory is reported when training starts.</span>}
                </div>
              </section>
            </>
          )}
        </>
      )}
    </div>
  );
}

function isLoopbackHttpUrl(value: string): boolean {
  try {
    const parsed = new URL(value);
    if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') return false;
    const host = parsed.hostname.toLowerCase();
    return host === 'localhost' || host === '127.0.0.1' || host === '::1';
  } catch {
    return false;
  }
}

function isLoraUnavailable(cause: unknown): boolean {
  return cause instanceof ApiError && (cause.status === 409 || cause.message === LORA_UNAVAILABLE_MESSAGE);
}

function isPreprocessFinished(data?: LoraPreprocessStatus): boolean {
  if (!data) return false;
  const value = String(data.status ?? '').toLowerCase();
  if (FINISHED_PREPROCESS.has(value)) return true;
  return typeof data.current === 'number' && typeof data.total === 'number' && data.total > 0 && data.current >= data.total && !value.includes('run');
}

function isPreprocessFailed(data?: LoraPreprocessStatus): boolean {
  if (!data) return false;
  return FAILED_PREPROCESS.has(String(data.status ?? '').toLowerCase());
}

function preprocessPercentValue(data?: LoraPreprocessStatus): number | null {
  if (!data) return null;
  const current = typeof data.current === 'number' ? data.current : Number(data.current);
  const total = typeof data.total === 'number' ? data.total : Number(data.total);
  if (Number.isFinite(current) && Number.isFinite(total) && total > 0) {
    return Math.max(0, Math.min(100, Math.round((current / total) * 100)));
  }
  if (typeof data.progress === 'string') {
    const match = data.progress.match(/(\d+)\s*\/\s*(\d+)/);
    if (match) {
      const done = Number(match[1]);
      const all = Number(match[2]);
      if (all > 0) return Math.max(0, Math.min(100, Math.round((done / all) * 100)));
    }
  }
  return null;
}

function trainingLogTail(history: LoraTrainingStatus['loss_history']): string[] {
  if (!Array.isArray(history)) return [];
  return history.slice(-8).map((entry) => {
    const step = entry.step ?? '?';
    const loss = typeof entry.loss === 'number' ? entry.loss.toFixed(4) : entry.loss ?? '?';
    return `step ${step} · loss ${loss}`;
  });
}

function formatLoss(value?: number | null): string {
  if (value == null || !Number.isFinite(value)) return '—';
  return value.toFixed(4);
}

function configOutputDir(config?: Record<string, unknown> | null): string {
  if (!config) return '';
  const value = config.lora_output_dir ?? config.output_dir;
  return typeof value === 'string' ? value : '';
}

function describeError(cause: unknown, fallback: string): { message: string; details?: string } {
  if (cause instanceof ApiError) return { message: cause.message, details: cause.copyText };
  if (cause instanceof Error) return { message: cause.message };
  return { message: fallback };
}
