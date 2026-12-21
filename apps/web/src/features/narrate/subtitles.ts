export interface SubtitleCue {
  text: string;
  start_s: number;
  duration_s: number;
}

const MS_PER_SECOND = 1000;

// WebVTT/SRT require a cue's end time to be strictly greater than its start
// time. A cue whose duration vanishes during millisecond rounding (zero,
// sub-millisecond, or an otherwise valid but tiny duration) is emitted with a
// one-millisecond floor instead of as a zero-length cue, which players ignore
// or reject.
const MIN_CUE_MS = 1;

/**
 * Reject a time that cannot be expressed as a valid subtitle timestamp.
 * Non-finite, negative and unrepresentably large values throw a descriptive
 * error instead of being silently clamped (which would hide bad data).
 */
function assertValidTime(value: number, field: string, cueIndex: number): void {
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0) {
    throw new TypeError(
      `Invalid ${field} for subtitle cue ${cueIndex}: ${String(value)} ` +
        '(expected a finite, non-negative number of seconds).',
    );
  }
  if (!Number.isSafeInteger(Math.round(value * MS_PER_SECOND))) {
    throw new RangeError(
      `${field} for subtitle cue ${cueIndex} is outside the representable ` +
        `millisecond range: ${String(value)} seconds.`,
    );
  }
}

interface NormalizedCue {
  text: string;
  startMs: number;
  endMs: number;
}

/**
 * Validate a cue and resolve it to integer millisecond offsets. Invalid data
 * is rejected, and the end offset is forced to be strictly after the start
 * offset so no emitted cue is zero-length after rounding.
 */
function normalizeCue(cue: SubtitleCue, index: number): NormalizedCue {
  assertValidTime(cue.start_s, 'start_s', index);
  assertValidTime(cue.duration_s, 'duration_s', index);
  const endSeconds = cue.start_s + cue.duration_s;
  assertValidTime(endSeconds, 'end time', index);

  const startMs = Math.round(cue.start_s * MS_PER_SECOND);
  let endMs = Math.round(endSeconds * MS_PER_SECOND);
  if (endMs <= startMs) endMs = startMs + MIN_CUE_MS;
  return { text: cue.text, startMs, endMs };
}

function pad(value: number, size = 2): string {
  return String(value).padStart(size, '0');
}

function formatTimestamp(totalMs: number, separator: ',' | '.'): string {
  const ms = totalMs % 1000;
  const totalS = Math.floor(totalMs / 1000);
  const s = totalS % 60;
  const totalM = Math.floor(totalS / 60);
  const m = totalM % 60;
  const h = Math.floor(totalM / 60);
  return `${pad(h)}:${pad(m)}:${pad(s)}${separator}${pad(ms, 3)}`;
}

export function buildSrt(cues: SubtitleCue[]): string {
  return cues
    .map((cue, index) => {
      const { text, startMs, endMs } = normalizeCue(cue, index);
      return `${index + 1}\n${formatTimestamp(startMs, ',')} --> ${formatTimestamp(endMs, ',')}\n${text}\n`;
    })
    .join('\n');
}

export function buildVtt(cues: SubtitleCue[]): string {
  const body = cues
    .map((cue, index) => {
      const { text, startMs, endMs } = normalizeCue(cue, index);
      return `${formatTimestamp(startMs, '.')} --> ${formatTimestamp(endMs, '.')}\n${text}\n`;
    })
    .join('\n');
  return `WEBVTT\n\n${body}`;
}

export function cuesFromDurations(sentences: { text: string; duration_s: number }[]): SubtitleCue[] {
  let cursor = 0;
  return sentences.map((row, index) => {
    assertValidTime(cursor, 'start_s', index);
    assertValidTime(row.duration_s, 'duration_s', index);
    const cue: SubtitleCue = { text: row.text, start_s: cursor, duration_s: row.duration_s };
    cursor += row.duration_s;
    return cue;
  });
}
