import type {
  ApiErrorPayload,
  Asset,
  Generation,
  HealthInfo,
  LoraDatasetResult,
  LoraExportResponse,
  LoraPreprocessStatus,
  LoraTrainResponse,
  LoraTrainingStatus,
  MusicBackend,
  MusicModel,
  Preset,
  PresetKind,
  Project,
  Song,
  SongDetail,
  SongQuery,
  StemJob,
  SystemInfo,
  SfxCreateBody,
  SfxJob,
  SfxLibraryQuery,
  SfxModelsResponse,
  TtsClonePreviewBody,
  TtsCreateBody,
  TtsJob,
  TtsVoicesResponse,
  VideoComposeBody,
  VideoJob,
  VideoMediaItem,
  VocalJob,
  VocalMidiImport,
  VocalRenderBody,
  VocalVoicesResponse,
} from './types';

export class ApiError extends Error {
  code?: string;
  details?: string;
  status?: number;

  constructor(message: string, code?: string, details?: string, status?: number) {
    super(message);
    this.name = 'ApiError';
    this.code = code;
    this.details = details;
    this.status = status;
  }

  get copyText(): string {
    return [this.message, this.code && `Code: ${this.code}`, this.details]
      .filter(Boolean)
      .join('\n');
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, {
      ...init,
      headers: { 'Content-Type': 'application/json', ...init?.headers },
    });
  } catch {
    throw new ApiError("OpenMusic's local API isn't running. Start the backend, then retry.", 'api_unreachable');
  }
  if (!response.ok) {
    let payload: ApiErrorPayload = {};
    try {
      payload = (await response.json()) as ApiErrorPayload;
    } catch {
      // Some file and proxy errors are plain text.
    }
    const message = payload.error?.message ?? `The local API returned ${response.status}.`;
    throw new ApiError(message, payload.error?.code, payload.error?.details, response.status);
  }
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

export function getHealth(): Promise<HealthInfo> {
  return request('/api/health');
}

export function setMusicBackend(music: MusicBackend): Promise<HealthInfo> {
  return request('/api/backend', { method: 'POST', body: JSON.stringify({ music }) });
}

export function getSystem(): Promise<SystemInfo> {
  return request('/api/system');
}

export async function getProjects(): Promise<Project[]> {
  return (await request<{ items: Project[] }>('/api/projects')).items;
}

export function createProject(name: string): Promise<Project> {
  return request('/api/projects', { method: 'POST', body: JSON.stringify({ name }) });
}

export function updateProject(id: string, patch: { name?: string; settings?: Record<string, unknown> }): Promise<Project> {
  return request(`/api/projects/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(patch) });
}

export async function getModels(projectId?: string): Promise<MusicModel[]> {
  const query = projectId ? `?project_id=${encodeURIComponent(projectId)}` : '';
  return (await request<{ items: MusicModel[] }>(`/api/models${query}`)).items;
}

export function acceptModelLicense(
  modelId: string,
  licenseHash: string,
  projectId: string,
): Promise<{ accepted: boolean; license_hash?: string }> {
  return request(`/api/models/${encodeURIComponent(modelId)}/accept-license`, {
    method: 'POST',
    body: JSON.stringify({
      license_hash: licenseHash,
      project_id: projectId,
      confirmed: true,
    }),
  });
}

export async function getSongs(projectId: string, filters: SongQuery = {}): Promise<Song[]> {
  const query = new URLSearchParams({ project_id: projectId });
  if (filters.model) query.set('model', filters.model);
  if (filters.instrumental !== undefined) query.set('instrumental', String(filters.instrumental));
  if (filters.favorite !== undefined) query.set('favorite', String(filters.favorite));
  if (filters.q?.trim()) query.set('q', filters.q.trim());
  if (filters.since?.trim()) query.set('since', filters.since.trim());
  if (filters.until?.trim()) query.set('until', filters.until.trim());
  return (await request<{ items: Song[] }>(`/api/songs?${query.toString()}`)).items;
}

export function deleteSong(id: string): Promise<{ deleted: boolean }> {
  return request(`/api/songs/${id}`, { method: 'DELETE' });
}

export async function getSong(id: string): Promise<SongDetail> {
  const response = await request<SongDetail | (Song & { versions?: Generation[]; generations?: Generation[]; assets?: Asset[] })>(`/api/songs/${id}`);
  if ('song' in response && response.song) {
    return {
      song: response.song,
      versions: response.versions ?? response.song.versions ?? response.song.generations ?? [],
      assets: response.assets ?? response.song.assets ?? [],
      vocal_jobs: response.vocal_jobs,
    };
  }
  const flat = response as Song & { vocal_jobs?: SongDetail['vocal_jobs'] };
  return {
    song: flat,
    versions: flat.versions ?? flat.generations ?? [],
    assets: flat.assets ?? [],
    vocal_jobs: flat.vocal_jobs,
  };
}

export function createSong(body: {
  project_id: string;
  title: string;
  prompt: string;
  lyrics: string | null;
  instrumental: boolean;
  model_id: string;
  reference_asset_id?: string;
  params: { duration_s: number; bpm?: number; key?: string; seed?: number; variants: number; thinking: boolean };
}): Promise<{ song: Song; generation: Generation }> {
  return request('/api/songs', { method: 'POST', body: JSON.stringify(body) });
}

export function createVersion(songId: string, params: { seed?: number; duration_s: number; variants: number }): Promise<Generation> {
  return request(`/api/songs/${songId}/versions`, { method: 'POST', body: JSON.stringify({ params }) });
}

export function updateSong(id: string, patch: { title?: string; prompt?: string; lyrics?: string | null; instrumental?: boolean }): Promise<Song> {
  return request(`/api/songs/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(patch) });
}

export function repaintSong(songId: string, body: { start_s: number; end_s: number; prompt?: string; source_asset_id?: string }): Promise<Generation> {
  return request(`/api/songs/${encodeURIComponent(songId)}/repaint`, { method: 'POST', body: JSON.stringify(body) });
}

export function extendSong(songId: string, body: { extra_s: number; prompt?: string }): Promise<Generation> {
  return request(`/api/songs/${encodeURIComponent(songId)}/extend`, { method: 'POST', body: JSON.stringify(body) });
}

export function coverSong(songId: string, body: { reference_asset_id: string; prompt?: string; cover_strength?: number }): Promise<Generation> {
  return request(`/api/songs/${encodeURIComponent(songId)}/cover`, { method: 'POST', body: JSON.stringify(body) });
}

export function patchGeneration(id: string, patch: { label?: string | null; favorite?: boolean }): Promise<Generation> {
  return request(`/api/generations/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(patch) });
}

export function deleteGeneration(id: string): Promise<{ deleted: boolean }> {
  return request(`/api/generations/${encodeURIComponent(id)}`, { method: 'DELETE' });
}

export function getGeneration(id: string): Promise<Generation> {
  return request(`/api/generations/${id}`);
}

export function cancelGeneration(id: string): Promise<{ cancelling: boolean }> {
  return request(`/api/generations/${id}/cancel`, { method: 'POST' });
}

export function exportAsset(assetId: string, format: 'wav' | 'mp3' | 'flac' | 'mp4'): Promise<{ export_id: string; status: string }> {
  return request('/api/exports', { method: 'POST', body: JSON.stringify({ asset_id: assetId, format }) });
}

export async function getVocalVoices(): Promise<VocalVoicesResponse> {
  return request<VocalVoicesResponse>('/api/vocal/voices');
}

export async function importVocalMidi(file: File): Promise<VocalMidiImport> {
  const body = new FormData();
  body.append('file', file, file.name);
  let response: Response;
  try {
    response = await fetch('/api/vocal/midi', { method: 'POST', body });
  } catch {
    throw new ApiError("OpenMusic's local API isn't running. Start the backend, then retry.", 'api_unreachable');
  }
  if (!response.ok) {
    let payload: { error?: { message?: string; code?: string; details?: string } } = {};
    try {
      payload = (await response.json()) as typeof payload;
    } catch {
      // plain text errors
    }
    const message = payload.error?.message ?? `The local API returned ${response.status}.`;
    throw new ApiError(message, payload.error?.code, payload.error?.details, response.status);
  }
  return (await response.json()) as VocalMidiImport;
}

export function createVocalRender(songId: string, body: VocalRenderBody): Promise<{ job_id: string; song_id: string; status: string }> {
  return request(`/api/songs/${encodeURIComponent(songId)}/vocal`, { method: 'POST', body: JSON.stringify(body) });
}

export function getVocalJob(jobId: string): Promise<VocalJob> {
  return request(`/api/vocal/jobs/${encodeURIComponent(jobId)}`);
}

export function cancelVocalJob(jobId: string): Promise<{ cancelling: boolean }> {
  return request(`/api/vocal/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST', body: JSON.stringify({}) });
}

export async function getSfxModels(projectId?: string): Promise<SfxModelsResponse> {
  const query = projectId ? `?project_id=${encodeURIComponent(projectId)}` : '';
  return request<SfxModelsResponse>(`/api/sfx/models${query}`);
}

export function createSfxJob(body: SfxCreateBody & { backend?: 'mock' }): Promise<{ job_id: string }> {
  return request('/api/sfx', { method: 'POST', body: JSON.stringify(body) });
}

export function getSfxJob(jobId: string): Promise<SfxJob> {
  return request(`/api/sfx/jobs/${encodeURIComponent(jobId)}`);
}

export function cancelSfxJob(jobId: string): Promise<{ cancelling: boolean }> {
  return request(`/api/sfx/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST', body: JSON.stringify({}) });
}

export async function getSfxLibrary(filters: SfxLibraryQuery = {}): Promise<{ items: Asset[]; total: number }> {
  const query = new URLSearchParams();
  if (filters.project_id) query.set('project_id', filters.project_id);
  if (filters.model) query.set('model', filters.model);
  if (filters.q?.trim()) query.set('q', filters.q.trim());
  if (filters.since?.trim()) query.set('since', filters.since.trim());
  if (filters.until?.trim()) query.set('until', filters.until.trim());
  const suffix = query.size ? `?${query.toString()}` : '';
  return request(`/api/sfx${suffix}`);
}

export function deleteSfxAsset(assetId: string): Promise<{ deleted: boolean }> {
  return request(`/api/sfx/${encodeURIComponent(assetId)}`, { method: 'DELETE' });
}

export function deleteSpeechAsset(assetId: string): Promise<{ deleted: boolean }> {
  return request(`/api/tts/${encodeURIComponent(assetId)}`, { method: 'DELETE' });
}

export async function getTtsVoices(): Promise<TtsVoicesResponse> {
  return request<TtsVoicesResponse>('/api/tts/voices');
}

export function createTtsJob(body: TtsCreateBody): Promise<{ job_id: string }> {
  return request('/api/tts', { method: 'POST', body: JSON.stringify(body) });
}

export function createTtsClonePreview(body: TtsClonePreviewBody): Promise<{ job_id: string }> {
  return request('/api/tts/clone-preview', { method: 'POST', body: JSON.stringify(body) });
}

export function getTtsJob(jobId: string): Promise<TtsJob> {
  return request(`/api/tts/jobs/${encodeURIComponent(jobId)}`);
}

export function cancelTtsJob(jobId: string): Promise<{ cancelling: boolean }> {
  return request(`/api/tts/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST', body: JSON.stringify({}) });
}

export function watchTtsJob(
  id: string,
  onUpdate: (job: TtsJob) => void,
  onDone: (job: TtsJob) => void,
  onError: (message: string) => void,
): () => void {
  let stopped = false;
  const tick = () => {
    if (stopped) return;
    void getTtsJob(id).then((job) => {
      if (stopped) return;
      onUpdate(job);
      if (job.status === 'succeeded') {
        stopped = true;
        onDone(job);
      } else if (job.status === 'failed' || job.status === 'cancelled') {
        stopped = true;
        onError(job.error || `TTS job ${job.status}.`);
      }
    }).catch((error: unknown) => {
      if (!stopped) {
        stopped = true;
        onError(error instanceof Error ? error.message : 'Could not read TTS job progress.');
      }
    });
  };
  tick();
  const poll = window.setInterval(tick, 500);
  return () => {
    stopped = true;
    window.clearInterval(poll);
  };
}

const speechLibraryKey = (projectId: string) => `openmusic-speech-assets-${projectId}`;

export function rememberSpeechAsset(projectId: string, assetId: string): void {
  if (!projectId || !assetId) return;
  try {
    const raw = window.localStorage.getItem(speechLibraryKey(projectId));
    const ids = raw ? (JSON.parse(raw) as string[]) : [];
    if (!ids.includes(assetId)) {
      window.localStorage.setItem(speechLibraryKey(projectId), JSON.stringify([assetId, ...ids].slice(0, 200)));
    }
  } catch {
  // ignore quota or JSON errors
  }
}

export function forgetSpeechAsset(projectId: string, assetId: string): void {
  try {
    const raw = window.localStorage.getItem(speechLibraryKey(projectId));
    const ids = raw ? (JSON.parse(raw) as string[]) : [];
    window.localStorage.setItem(speechLibraryKey(projectId), JSON.stringify(ids.filter((id) => id !== assetId)));
  } catch {
  // ignore
  }
}

export async function listRememberedSpeechAssets(projectId: string): Promise<Asset[]> {
  if (!projectId) return [];
  let ids: string[] = [];
  try {
    const raw = window.localStorage.getItem(speechLibraryKey(projectId));
    ids = raw ? (JSON.parse(raw) as string[]) : [];
  } catch {
    return [];
  }
  const items: Asset[] = [];
  for (const id of ids) {
    try {
      const asset = await getAsset(id);
      if (asset.kind === 'speech') items.push(asset);
    } catch {
    // asset removed server-side — drop silently on next refresh
    }
  }
  return items;
}

export function watchSfxJob(
  id: string,
  onUpdate: (job: SfxJob) => void,
  onDone: (job: SfxJob) => void,
  onError: (message: string) => void,
): () => void {
  let stopped = false;
  const tick = () => {
    if (stopped) return;
    void getSfxJob(id).then((job) => {
      if (stopped) return;
      onUpdate(job);
      if (job.status === 'succeeded') {
        stopped = true;
        onDone(job);
      } else if (job.status === 'failed' || job.status === 'cancelled') {
        stopped = true;
        onError(job.error || `SFX job ${job.status}.`);
      }
    }).catch((error: unknown) => {
      if (!stopped) {
        stopped = true;
        onError(error instanceof Error ? error.message : 'Could not read SFX job progress.');
      }
    });
  };
  tick();
  const poll = window.setInterval(tick, 500);
  return () => {
    stopped = true;
    window.clearInterval(poll);
  };
}

export async function getAsset(assetId: string): Promise<Asset> {
  return request(`/api/assets/${assetId}`);
}

export async function getLicenseText(modelId: string): Promise<string> {
  const response = await fetch(`/api/licenses/${encodeURIComponent(modelId)}`);
  if (!response.ok) throw new ApiError(`The license text could not be loaded (${response.status}).`, undefined, undefined, response.status);
  return response.text();
}

export async function getPresets(kind?: PresetKind): Promise<Preset[]> {
  const query = kind ? `?kind=${encodeURIComponent(kind)}` : '';
  return (await request<{ items: Preset[] }>(`/api/presets${query}`)).items;
}

export function createPreset(body: { name: string; kind: PresetKind; data: Record<string, unknown> }): Promise<Preset> {
  return request('/api/presets', { method: 'POST', body: JSON.stringify(body) });
}

export function updatePreset(id: string, patch: { name?: string; data?: Record<string, unknown> }): Promise<Preset> {
  return request(`/api/presets/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(patch) });
}

export function deletePreset(id: string): Promise<{ deleted: boolean }> {
  return request(`/api/presets/${encodeURIComponent(id)}`, { method: 'DELETE' });
}

export function createStemJob(assetId: string): Promise<{ job_id: string }> {
  return request('/api/stems', { method: 'POST', body: JSON.stringify({ asset_id: assetId, model: 'htdemucs' }) });
}

export function getStemJob(jobId: string): Promise<StemJob> {
  return request(`/api/stems/${encodeURIComponent(jobId)}`);
}

export function createLoraDataset(body: { name: string; song_ids: string[]; custom_tag?: string }): Promise<LoraDatasetResult> {
  return request('/api/lora/dataset', { method: 'POST', body: JSON.stringify(body) });
}

export function getLoraPreprocess(taskId: string): Promise<LoraPreprocessStatus> {
  return request(`/api/lora/preprocess/${encodeURIComponent(taskId)}`);
}

export function startLoraTraining(body: {
  tensor_dir: string;
  type: 'lora' | 'lokr';
  lora_rank?: number;
  lora_alpha?: number;
  learning_rate?: number;
  train_epochs?: number;
}): Promise<LoraTrainResponse> {
  return request('/api/lora/train', { method: 'POST', body: JSON.stringify(body) });
}

export function getLoraTrainingStatus(): Promise<LoraTrainingStatus> {
  return request('/api/lora/training/status');
}

export function stopLoraTraining(): Promise<Record<string, unknown>> {
  return request('/api/lora/training/stop', { method: 'POST', body: JSON.stringify({}) });
}

export function exportLora(outputDir: string): Promise<LoraExportResponse> {
  return request('/api/lora/export', { method: 'POST', body: JSON.stringify({ lora_output_dir: outputDir }) });
}

export function watchGeneration(
  id: string,
  onUpdate: (generation: Partial<Generation>) => void,
  onDone: (generation: Partial<Generation>) => void,
  onError: (message: string) => void,
): () => void {
  let stopped = false;
  let source: EventSource | undefined;
  let poll: number | undefined;
  let polling = false;
  const finish = (handler: (generation: Partial<Generation>) => void, generation: Partial<Generation>) => {
    if (stopped) return;
    stopped = true;
    source?.close();
    if (poll) window.clearInterval(poll);
    handler(generation);
  };
  const parse = (event: MessageEvent<string>): Partial<Generation> | null => {
    try {
      return JSON.parse(event.data) as Partial<Generation>;
    } catch {
      return null;
    }
  };
  const startPolling = () => {
    if (polling || stopped) return;
    polling = true;
    source?.close();
    poll = window.setInterval(() => {
      void getGeneration(id).then((generation) => {
        onUpdate(generation);
        if (generation.status === 'succeeded') finish(onDone, generation);
        if (generation.status === 'failed' || generation.status === 'cancelled') {
          finish((value) => onError(value.error || `Generation ${value.status}.`), generation);
        }
      }).catch((error: unknown) => {
        finish(() => onError(error instanceof Error ? error.message : 'Could not read generation progress.'), {});
      });
    }, 1000);
  };
  try {
    source = new EventSource(`/api/generations/${encodeURIComponent(id)}/events`);
    source.addEventListener('progress', (event) => {
      const value = parse(event as MessageEvent<string>);
      if (!value || stopped) return;
      onUpdate(value);
      if (value.status === 'succeeded') finish(onDone, value);
      if (value.status === 'failed' || value.status === 'cancelled') finish((item) => onError(item.error || `Generation ${item.status}.`), value);
    });
    source.addEventListener('done', (event) => finish(onDone, parse(event as MessageEvent<string>) ?? {}));
    source.addEventListener('error', (event) => {
      const value = parse(event as MessageEvent<string>);
      if (value?.status === 'failed') finish((item) => onError(item.error || 'Generation failed.'), value);
      else startPolling();
    });
    source.onerror = () => startPolling();
  } catch {
    startPolling();
  }
  return () => {
    stopped = true;
    source?.close();
    if (poll) window.clearInterval(poll);
  };
}

export function generationAsset(generation: Generation, assets: Asset[]): Asset | undefined {
  if (generation.asset) return generation.asset;
  if (generation.assets?.length) return generation.assets.find((asset) => asset.kind === 'audio') ?? generation.assets[0];
  const id = generation.asset_id;
  return assets.find((asset) => asset.id === id || asset.generation_id === generation.id);
}

/** Every audio asset a generation produced, primary take first. */
export function generationTakes(generation: Generation, assets: Asset[]): Asset[] {
  return assets
    .filter((asset) => asset.kind === 'audio' && asset.generation_id === generation.id)
    .sort((a, b) => takeIndex(a) - takeIndex(b));
}

function takeIndex(asset: Asset): number {
  const value = asset.metadata?.variant;
  return typeof value === 'number' && Number.isFinite(value) ? value : 0;
}

export function generationLyrics(generation: Generation, fallback?: string | null): string {
  const input = generation.input ?? parseInput(generation.input_json);
  const params = generation.params;
  const lyrics = input?.lyrics ?? params?.lyrics;
  return typeof lyrics === 'string' ? lyrics : fallback ?? '';
}

function parseInput(value?: string): Record<string, unknown> | undefined {
  if (!value) return undefined;
  try {
    return JSON.parse(value) as Record<string, unknown>;
  } catch {
    return undefined;
  }
}

export function formatDuration(seconds?: number): string {
  if (!seconds || !Number.isFinite(seconds)) return '—:—';
  const minutes = Math.floor(seconds / 60);
  const remainder = Math.floor(seconds % 60).toString().padStart(2, '0');
  return `${minutes}:${remainder}`;
}

export function humanizeStage(stage?: string): string {
  const stages: Record<string, string> = {
    queued: 'Queued',
    planning: 'Planning arrangement',
    diffusion: 'Generating audio',
    decoding: 'Decoding',
    downloading: 'Downloading result',
    composing: 'Composing timeline',
    encoding: 'Encoding video',
    done: 'Done',
  };
  return stage ? stages[stage] ?? stage.replaceAll('_', ' ') : 'Preparing';
}

export async function getVideoMedia(projectId: string): Promise<{ items: VideoMediaItem[]; total: number }> {
  return request(`/api/video/media?project_id=${encodeURIComponent(projectId)}`);
}

export async function uploadVideoMedia(projectId: string, files: File[]): Promise<{ items: VideoMediaItem[]; total: number; asset_ids: string[] }> {
  const body = new FormData();
  body.append('project_id', projectId);
  for (const file of files) {
    body.append('file', file, file.name);
  }
  let response: Response;
  try {
    response = await fetch(`/api/video/uploads?project_id=${encodeURIComponent(projectId)}`, { method: 'POST', body });
  } catch {
    throw new ApiError("OpenMusic's local API isn't running. Start the backend, then retry.", 'api_unreachable');
  }
  if (!response.ok) {
    let payload: { error?: { message?: string; code?: string; details?: string } } = {};
    try {
      payload = (await response.json()) as typeof payload;
    } catch {
      // plain-text errors
    }
    const message = payload.error?.message ?? `The local API returned ${response.status}.`;
    throw new ApiError(message, payload.error?.code, payload.error?.details, response.status);
  }
  return (await response.json()) as { items: VideoMediaItem[]; total: number; asset_ids: string[] };
}

export function deleteVideoMedia(assetId: string): Promise<{ deleted: boolean }> {
  return request(`/api/video/media/${encodeURIComponent(assetId)}`, { method: 'DELETE' });
}

export function createVideoRender(body: VideoComposeBody): Promise<{ job_id: string }> {
  return request('/api/video', { method: 'POST', body: JSON.stringify(body) });
}

export function getVideoJob(jobId: string): Promise<VideoJob> {
  return request(`/api/video/jobs/${encodeURIComponent(jobId)}`);
}

export function cancelVideoJob(jobId: string): Promise<{ cancelling: boolean }> {
  return request(`/api/video/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST', body: JSON.stringify({}) });
}

export function watchVideoJob(
  id: string,
  onUpdate: (job: VideoJob) => void,
  onDone: (job: VideoJob) => void,
  onError: (message: string) => void,
): () => void {
  let stopped = false;
  const tick = () => {
    if (stopped) return;
    void getVideoJob(id).then((job) => {
      if (stopped) return;
      onUpdate(job);
      if (job.status === 'succeeded') {
        stopped = true;
        onDone(job);
      } else if (job.status === 'failed' || job.status === 'cancelled') {
        stopped = true;
        onError(job.error || `Video job ${job.status}.`);
      }
    }).catch((error: unknown) => {
      if (!stopped) {
        stopped = true;
        onError(error instanceof Error ? error.message : 'Could not read video job progress.');
      }
    });
  };
  tick();
  const poll = window.setInterval(tick, 500);
  return () => {
    stopped = true;
    window.clearInterval(poll);
  };
}

const videoLibraryKey = (projectId: string) => `openmusic-video-renders-${projectId}`;

export function rememberVideoRender(projectId: string, assetId: string): void {
  if (!projectId || !assetId) return;
  try {
    const raw = window.localStorage.getItem(videoLibraryKey(projectId));
    const ids = raw ? (JSON.parse(raw) as string[]) : [];
    if (!ids.includes(assetId)) {
      window.localStorage.setItem(videoLibraryKey(projectId), JSON.stringify([assetId, ...ids].slice(0, 120)));
    }
  } catch {
    // ignore quota errors
  }
}

export function forgetVideoRender(projectId: string, assetId: string): void {
  try {
    const raw = window.localStorage.getItem(videoLibraryKey(projectId));
    const ids = raw ? (JSON.parse(raw) as string[]) : [];
    window.localStorage.setItem(videoLibraryKey(projectId), JSON.stringify(ids.filter((id) => id !== assetId)));
  } catch {
    // ignore
  }
}

export async function listRememberedVideoRenders(projectId: string): Promise<Asset[]> {
  if (!projectId) return [];
  let ids: string[] = [];
  try {
    const raw = window.localStorage.getItem(videoLibraryKey(projectId));
    ids = raw ? (JSON.parse(raw) as string[]) : [];
  } catch {
    return [];
  }
  const items: Asset[] = [];
  for (const id of ids) {
    try {
      const asset = await getAsset(id);
      if (asset.kind === 'video') items.push(asset);
    } catch {
      // drop stale ids lazily
    }
  }
  return items;
}
