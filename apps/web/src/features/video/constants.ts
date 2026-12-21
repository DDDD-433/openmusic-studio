export const VIDEO_IMAGE_MAX_BYTES = 20 * 1024 * 1024;
export const VIDEO_FOOTAGE_MAX_BYTES = 200 * 1024 * 1024;
export const VIDEO_MAX_IMAGES = 60;
export const VIDEO_MAX_FOOTAGE = 10;

export const FFMPEG_MISSING_MESSAGE =
  "FFmpeg isn't installed. Export to WAV still works; MP3 and stems need FFmpeg.";

export const VIDEO_PROVENANCE_NOTE =
  'Your MP4 is saved with a provenance sidecar and NOTICE.txt listing every contributing asset, model license, and composition settings.';

export const VIDEO_ARTICLE_50_NOTE =
  'Speech contributed to this render: the export NOTICE includes the EU AI Act Article 50 line ("This audio is machine-generated synthetic speech.").';

export const VIDEO_PROGRESS_ESTIMATE_NOTE =
  'Progress is estimated from FFmpeg encoding timing when a timeline duration is known.';