export interface Project {
  id: string;
  name: string;
  created_at?: string;
  updated_at?: string;
  settings?: Record<string, unknown>;
}

export interface LicenseInfo {
  weights_license: string;
  commercial_ok: boolean;
  revenue_cap_usd?: number | null;
  mau_cap?: number | null;
  territory_exclusions?: string[];
  attribution_required?: boolean;
  watermark_required?: boolean;
}

export interface MusicModel {
  id: string;
  name: string;
  task: string;
  backend?: string;
  tier: 'A' | 'B' | string;
  installed: boolean;
  license_snapshot_incomplete: boolean;
  license_snapshot_hash?: string | null;
  license_accepted?: boolean;
  restriction?: string;
  license: LicenseInfo;
  size_gb?: number | null;
  source_url?: string;
  notes?: string;
}

export interface Asset {
  id: string;
  kind: string;
  mime?: string;
  duration_s?: number;
  generation_id?: string;
  metadata?: Record<string, unknown>;
}

export interface Generation {
  id: string;
  song_id?: string;
  generation_id?: string;
  version: number;
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'cancelled' | string;
  progress?: number;
  stage?: string;
  seed?: number | null;
  model_id?: string;
  model?: string;
  duration_s?: number;
  error?: string | null;
  label?: string | null;
  favorite?: boolean;
  asset_id?: string;
  asset?: Asset;
  assets?: Asset[];
  input?: Record<string, unknown>;
  input_json?: string;
  params?: Record<string, unknown>;
  created_at?: string;
  completed_at?: string | null;
}

export interface Song {
  id: string;
  project_id?: string;
  title: string;
  prompt?: string;
  lyrics?: string | null;
  instrumental?: boolean;
  model_id?: string;
  created_at?: string;
  updated_at?: string;
  versions?: Generation[];
  generations?: Generation[];
  assets?: Asset[];
}

export interface VocalNote {
  start_s: number;
  duration_s: number;
  midi_pitch: number;
  lyric?: string | null;
}

export interface VocalNoteOverride {
  index: number;
  pitch_shift?: number | null;
  vibrato?: number | null;
  vibrato_rate?: number | null;
  gain?: number | null;
}

export interface VocalVoice {
  id: string;
  name: string;
  kind: string;
  experimental: boolean;
  description: string;
  range_midi: [number, number];
  default_pitch_hz: number;
  requires_reference?: boolean;
  requires_transcript?: boolean;
}

export interface VocalSoulxStatus {
  available: boolean;
  status: string;
  busy?: boolean;
  install_hint?: string;
  detail?: string | null;
  voice_id?: string;
}

export interface VocalVoicesResponse {
  items: VocalVoice[];
  total: number;
  soulx?: VocalSoulxStatus;
}

export interface VocalMidiImport {
  notes: VocalNote[];
  bpm: number;
  time_signature: string;
  note_count: number;
}

export interface VocalJob {
  job_id: string;
  song_id: string;
  status: string;
  progress: number;
  stage: string;
  asset_id?: string | null;
  error?: string | null;
  experimental: boolean;
  backend?: string;
  mock_vocal: boolean;
  mock_clone_preview: boolean;
  voice: string;
  align_to_asset_id?: string | null;
  reference_asset_id?: string | null;
  reference_transcript?: string | null;
  consent_recorded_at?: string | null;
  seed?: number | null;
}

export interface VocalRenderBody {
  notes: VocalNote[];
  bpm?: number;
  time_signature?: string;
  voice?: string;
  align_to_asset_id?: string | null;
  vibrato?: number;
  vibrato_rate?: number;
  gain?: number;
  seed?: number | null;
  per_note?: VocalNoteOverride[] | null;
  reference?: {
    asset_id: string;
    consent: { confirmed: boolean; statement: string };
    reference_transcript?: string;
    reference_language?: string;
  } | null;
  reference_transcript?: string | null;
  reference_language?: string;
}

export interface SongDetail {
  song: Song;
  versions: Generation[];
  assets: Asset[];
  vocal_jobs?: VocalJob[];
}

export interface SystemInfo {
  platform?: string;
  python?: string;
  gpu?: { vendor?: string; name?: string; vram_gb?: number } | null;
  ffmpeg?: { found: boolean; path?: string | null };
  video?: { available: boolean; hint?: string | null };
  demucs?: { found: boolean; path?: string | null; hint?: string };
  disk_free_gb?: number;
  data_dir?: string;
}

export type PresetKind = 'style' | 'persona' | 'lyrics';

export interface PresetParams {
  duration_s?: number;
  bpm?: number | null;
  key?: string | null;
  seed?: number | null;
  variants?: number | null;
  thinking?: boolean | null;
}

export interface StylePresetData {
  prompt: string;
  params?: PresetParams;
}

export interface LyricsPresetData {
  lyrics: string;
}

export interface PersonaPresetData {
  model_id: string;
  prompt: string;
  seed?: number | null;
  params?: PresetParams;
  reference_asset_id?: string | null;
}

export interface Preset {
  id: string;
  name: string;
  kind: PresetKind;
  data: Record<string, unknown>;
  created_at?: string;
}

export interface StemRecord {
  name: string;
  asset_id: string;
}

export interface StemJob {
  status: 'queued' | 'running' | 'succeeded' | 'failed' | string;
  progress: number;
  stage: string;
  error?: string;
  stems: StemRecord[];
}

export interface LoraPreprocessStatus {
  task_id?: string;
  status?: string;
  progress?: string | number;
  current?: number | null;
  total?: number | null;
  error?: string | null;
  [key: string]: unknown;
}

export interface LoraLossEntry {
  step?: number | string;
  loss?: number | string;
  [key: string]: unknown;
}

export interface LoraTrainingStatus {
  is_training?: boolean;
  current_step?: number | null;
  current_loss?: number | null;
  status?: string | null;
  loss_history?: LoraLossEntry[] | null;
  error?: string | null;
  config?: Record<string, unknown> | null;
  tensorboard_url?: string | null;
  [key: string]: unknown;
}

export interface LoraDatasetResult {
  task_id: string;
  tensor_dir: string;
}

export interface LoraTrainResponse {
  message?: string;
  tensor_dir?: string;
  output_dir?: string;
  [key: string]: unknown;
}

export interface LoraExportResponse {
  message?: string;
  export_path?: string;
  [key: string]: unknown;
}

export interface SongQuery {
  model?: string;
  instrumental?: boolean;
  favorite?: boolean;
  q?: string;
  since?: string;
  until?: string;
}

export interface MusicCapabilities {
  repaint: boolean;
  cover: boolean;
  extend: boolean;
  max_variants: number;
}

export interface HealthInfo {
  status: string;
  version?: string;
  backends?: {
    music?: string;
    music_available?: boolean;
    music_url?: string;
    music_error?: string | null;
    music_capabilities?: MusicCapabilities;
    [key: string]: string | boolean | null | undefined | MusicCapabilities;
  };
}

export type MusicBackend = 'mock' | 'acestep';

export interface ApiErrorPayload {
  error?: { code?: string; message?: string; details?: string };
}

export interface SfxModel {
  id: string;
  name: string;
  tier?: string;
  version?: string;
  backend?: string;
  active_backend?: string;
  available: boolean;
  generation_available: boolean;
  allowed: boolean;
  blocked_reason?: string | null;
  install_hint?: string | null;
  max_duration_s?: number | null;
  license: LicenseInfo;
  license_snapshot_incomplete?: boolean;
}

export interface SfxModelsResponse {
  items: SfxModel[];
  total: number;
  backend: string;
  mock: boolean;
}

export interface SfxJob {
  job_id: string;
  project_id: string;
  status: string;
  progress: number;
  stage: string;
  asset_id?: string | null;
  asset_ids: string[];
  error?: string | null;
  model: string;
  backend: string;
  mock: boolean;
  mock_sfx: boolean;
  prompt: string;
  duration_s: number;
  seed?: number | null;
  variants: number;
  created_at?: string;
  completed_at?: string | null;
}

export interface SfxLibraryQuery {
  project_id?: string;
  model?: string;
  q?: string;
  since?: string;
  until?: string;
}

export interface SfxCreateBody {
  prompt: string;
  duration_s: number;
  model_id: string;
  project_id?: string;
  seed?: number | null;
  variants?: number;
}

export interface TtsVoice {
  id: string;
  name: string;
  kind: string;
  language?: string;
  experimental: boolean;
  available: boolean;
  description?: string;
}

export interface TtsVoicesResponse {
  items: TtsVoice[];
  total: number;
  backend: string;
  mock: boolean;
  model: string;
  available: boolean;
  status: string;
  busy: boolean;
  install_hint?: string | null;
  detail?: string | null;
  mock_voices: TtsVoice[];
}

export interface TtsJob {
  job_id: string;
  project_id: string;
  status: string;
  progress: number;
  stage: string;
  asset_id?: string | null;
  asset_ids: string[];
  error?: string | null;
  model: string;
  backend: string;
  mock: boolean;
  mock_speech: boolean;
  mock_clone_preview: boolean;
  voice: string;
  text: string;
  speed: number;
  reference_asset_id?: string | null;
  consent_recorded_at?: string | null;
  created_at?: string;
  completed_at?: string | null;
}

export interface TtsCreateBody {
  text: string;
  voice: string;
  project_id?: string;
  speed?: number;
  model_id?: string;
  backend?: 'mock';
}

export interface TtsClonePreviewBody {
  text: string;
  project_id?: string;
  backend?: 'mock';
  reference: {
    asset_id: string;
    consent: { confirmed: boolean; statement: string };
  };
}

export interface VideoMediaItem extends Asset {
  metadata?: Record<string, unknown> & { media?: string; original_filename?: string };
}

export interface VideoComposeBody {
  project_id: string;
  title: string;
  image_asset_ids?: string[];
  footage_asset_id?: string | null;
  narration_asset_ids?: string[];
  music_asset_ids?: string[];
  sfx_asset_ids?: string[];
  duck_music?: boolean;
  normalize_loudness?: boolean;
  resolution?: string;
  fps?: number;
  image_duration_s?: number;
}

export interface VideoJob {
  job_id: string;
  project_id: string;
  title: string;
  status: string;
  progress: number;
  stage: string;
  stages?: string[];
  asset_id?: string | null;
  asset_ids?: string[];
  error?: string | null;
  request?: Record<string, unknown>;
  video?: {
    ducking?: boolean;
    loudness?: boolean;
    resolution?: string;
    fps?: number;
    timeline_s?: number | null;
    duration_source?: string;
  };
  created_at?: string;
  completed_at?: string | null;
}
