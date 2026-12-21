function laneTotal(durations: number[]): number {
  return durations.reduce((sum, value) => sum + (Number.isFinite(value) ? value : 0), 0);
}

export function estimateTimelineSeconds(options: {
  imageCount: number;
  imageDurationS: number;
  footageDurationS?: number;
  narrationDurations: number[];
  musicDurations: number[];
  sfxDurations: number[];
  hasFootageVisual: boolean;
}): { seconds: number; label: string } {
  const narrationTotal = laneTotal(options.narrationDurations);
  const musicTotal = laneTotal(options.musicDurations);
  const sfxTotal = laneTotal(options.sfxDurations);
  const hasAudio = narrationTotal > 0 || musicTotal > 0 || sfxTotal > 0;
  if (hasAudio) {
    const voiceTotal = Math.max(narrationTotal, sfxTotal);
    const audioTotal = Math.max(voiceTotal, musicTotal);
    return { seconds: audioTotal, label: 'Estimated audio timeline' };
  }
  if (options.hasFootageVisual) {
    const clip = options.footageDurationS ?? 0;
    return {
      seconds: clip,
      label: clip > 0 ? 'Footage clip duration (no audio bed)' : 'Footage duration unknown until the clip is probed',
    };
  }
  const slideshow = options.imageCount * options.imageDurationS;
  return { seconds: slideshow, label: 'Estimated slideshow timeline' };
}