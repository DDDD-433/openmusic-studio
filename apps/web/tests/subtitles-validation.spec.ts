import { expect, test } from '@playwright/test';
import {
  buildSrt,
  buildVtt,
  cuesFromDurations,
  type SubtitleCue,
} from '../src/features/narrate/subtitles';

function lines(...rows: string[]): string {
  return rows.join('\n');
}

/** Parse every SRT/VTT timing pair in an output string into millisecond offsets. */
function timingPairs(output: string): Array<{ start: number; end: number }> {
  const pair = /^(\d{2,}):(\d{2}):(\d{2})[,.](\d{3}) --> (\d{2,}):(\d{2}):(\d{2})[,.](\d{3})$/gm;
  const toMs = (h: string, m: string, s: string, ms: string): number =>
    ((Number(h) * 60 + Number(m)) * 60 + Number(s)) * 1000 + Number(ms);
  return [...output.matchAll(pair)].map((match) => ({
    start: toMs(match[1], match[2], match[3], match[4]),
    end: toMs(match[5], match[6], match[7], match[8]),
  }));
}

test('buildSrt preserves valid formatting, ordering and millisecond rounding', () => {
  const cues: SubtitleCue[] = [
    { text: 'First', start_s: 0, duration_s: 1.5 },
    { text: 'Second', start_s: 1.5, duration_s: 2.25 },
    { text: 'Third', start_s: 3.75, duration_s: 0.005 },
  ];

  expect(buildSrt(cues)).toBe(lines(
    '1',
    '00:00:00,000 --> 00:00:01,500',
    'First',
    '',
    '2',
    '00:00:01,500 --> 00:00:03,750',
    'Second',
    '',
    '3',
    '00:00:03,750 --> 00:00:03,755',
    'Third',
    '',
  ));
});

test('buildVtt keeps WEBVTT header, dots and rounding for normal cues', () => {
  const cues: SubtitleCue[] = [
    { text: 'A', start_s: 0.0009, duration_s: 0.0006 },
    { text: 'B', start_s: 1.234, duration_s: 2.5 },
  ];

  expect(buildVtt(cues)).toBe(lines(
    'WEBVTT',
    '',
    '00:00:00.001 --> 00:00:00.002',
    'A',
    '',
    '00:00:01.234 --> 00:00:03.734',
    'B',
    '',
  ));
});

test('negative starts and durations are rejected clearly, not clamped', () => {
  expect(() => buildSrt([{ text: 'x', start_s: -5, duration_s: 3 }]))
    .toThrow(/start_s.*-5.*non-negative/);
  expect(() => buildVtt([{ text: 'x', start_s: 5, duration_s: -2 }]))
    .toThrow(/duration_s.*-2.*non-negative/);
  expect(() => cuesFromDurations([{ text: 'x', duration_s: -3 }]))
    .toThrow(/duration_s.*-3.*non-negative/);

  // The error identifies the offending cue so bad data is diagnosable.
  expect(() => buildVtt([
    { text: 'ok', start_s: 0, duration_s: 1 },
    { text: 'bad', start_s: 2, duration_s: -1 },
  ])).toThrow(/cue 1/);
});

test('NaN and infinite times are rejected clearly instead of leaking into output', () => {
  for (const bad of [Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY]) {
    expect(() => buildSrt([{ text: 'x', start_s: bad, duration_s: 1 }])).toThrow(/start_s/);
    expect(() => buildVtt([{ text: 'x', start_s: 0, duration_s: bad }])).toThrow(/duration_s/);
    expect(() => cuesFromDurations([{ text: 'x', duration_s: bad }])).toThrow(/duration_s/);
  }
});

test('a zero duration emits a minimal one-millisecond cue (end strictly after start)', () => {
  const cues: SubtitleCue[] = [{ text: 'zero', start_s: 2, duration_s: 0 }];

  expect(buildSrt(cues)).toBe(lines(
    '1',
    '00:00:02,000 --> 00:00:02,001',
    'zero',
    '',
  ));
  expect(buildVtt(cues)).toBe(lines(
    'WEBVTT',
    '',
    '00:00:02.000 --> 00:00:02.001',
    'zero',
    '',
  ));
});

test('sub-millisecond durations that round to the same millisecond get a 1ms floor', () => {
  const cues: SubtitleCue[] = [
    { text: 'tiny-a', start_s: 0, duration_s: 0.0004 },       // 0ms -> 0ms, floored to 1ms
    { text: 'tiny-b', start_s: 0.0006, duration_s: 0.0003 },  // 1ms -> 1ms, floored to 2ms
    { text: 'tiny-c', start_s: 0.0009, duration_s: 0.0006 },  // 1ms -> 2ms, already valid
  ];

  expect(buildVtt(cues)).toBe(lines(
    'WEBVTT',
    '',
    '00:00:00.000 --> 00:00:00.001',
    'tiny-a',
    '',
    '00:00:00.001 --> 00:00:00.002',
    'tiny-b',
    '',
    '00:00:00.001 --> 00:00:00.002',
    'tiny-c',
    '',
  ));
});

test('every emitted cue has finite times and an end strictly after its start', () => {
  const cues: SubtitleCue[] = [
    { text: 'ok', start_s: 2, duration_s: 1 },
    { text: 'zero', start_s: 0, duration_s: 0 },
    { text: 'sub-ms', start_s: 0.0006, duration_s: 0.0003 },
    { text: 'normal-sub-ms', start_s: 0.0009, duration_s: 0.0006 },
  ];

  for (const output of [buildSrt(cues), buildVtt(cues)]) {
    const pairs = timingPairs(output);
    expect(pairs).toHaveLength(cues.length);
    for (const { start, end } of pairs) {
      expect(Number.isFinite(start)).toBe(true);
      expect(Number.isFinite(end)).toBe(true);
      expect(end).toBeGreaterThan(start);
    }
    expect(output).not.toContain('NaN');
    expect(output).not.toContain('Infinity');
  }
});

test('cuesFromDurations rejects invalid durations and preserves the cursor for valid ones', () => {
  expect(() => cuesFromDurations([
    { text: 'ok', duration_s: 1 },
    { text: 'bad', duration_s: Number.NaN },
  ])).toThrow(/cue 1/);

  expect(cuesFromDurations([
    { text: 'a', duration_s: 1.5 },
    { text: 'b', duration_s: 2.25 },
    { text: 'c', duration_s: 0.005 },
  ])).toEqual([
    { text: 'a', start_s: 0, duration_s: 1.5 },
    { text: 'b', start_s: 1.5, duration_s: 2.25 },
    { text: 'c', start_s: 3.75, duration_s: 0.005 },
  ]);
});

test('UI subtitle flow (cuesFromDurations -> buildVtt) never emits zero-length cues', () => {
  // Mirrors NarratePage.downloadSubtitles: measured durations (which may be
  // zero or sub-millisecond) are accumulated into cues, then formatted.
  const cues = cuesFromDurations([
    { text: 'one', duration_s: 1 },
    { text: 'zero', duration_s: 0 },
    { text: 'tiny', duration_s: 0.0004 },
    { text: 'two', duration_s: 2 },
  ]);
  const vtt = buildVtt(cues);
  const pairs = timingPairs(vtt);
  expect(pairs).toHaveLength(4);
  for (const { start, end } of pairs) expect(end).toBeGreaterThan(start);
});
