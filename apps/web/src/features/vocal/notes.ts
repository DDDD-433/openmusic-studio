import type { VocalNote, VocalNoteOverride } from '../../lib/types';
import { VOCAL_MAX_NOTES } from './constants';

export interface RollNote extends VocalNote {
  clientId: string;
}

export function uid(): string {
  return `n_${Math.random().toString(36).slice(2, 10)}`;
}

export function sortNotes(notes: RollNote[]): RollNote[] {
  return [...notes].sort((a, b) => a.start_s - b.start_s || a.midi_pitch - b.midi_pitch);
}

export function notesOverlap(notes: VocalNote[]): boolean {
  const sorted = [...notes].sort((a, b) => a.start_s - b.start_s);
  for (let index = 1; index < sorted.length; index += 1) {
    const prev = sorted[index - 1];
    const current = sorted[index];
    if (prev.start_s + prev.duration_s > current.start_s + 1e-6) return true;
  }
  return false;
}

export function validateNoteCount(notes: VocalNote[]): string | null {
  if (!notes.length) return 'Add at least one note before generating.';
  if (notes.length > VOCAL_MAX_NOTES) {
    return `The piano roll supports up to ${VOCAL_MAX_NOTES} notes. Remove ${notes.length - VOCAL_MAX_NOTES} note(s) to continue.`;
  }
  if (notesOverlap(notes)) return 'Notes overlap; move or shorten them so only one note plays at a time.';
  return null;
}

export function toApiNotes(notes: RollNote[]): VocalNote[] {
  return sortNotes(notes).map(({ start_s, duration_s, midi_pitch, lyric }) => ({
    start_s,
    duration_s,
    midi_pitch,
    lyric: lyric?.trim() ? lyric.trim() : null,
  }));
}

export function buildPerNote(
  notes: RollNote[],
  overrides: Map<string, VocalNoteOverride>,
): VocalNoteOverride[] | undefined {
  const sorted = sortNotes(notes);
  const list: VocalNoteOverride[] = [];
  sorted.forEach((note, index) => {
    const item = overrides.get(note.clientId);
    if (!item) return;
    const hasValue =
      item.pitch_shift != null || item.vibrato != null || item.vibrato_rate != null || item.gain != null;
    if (hasValue) list.push({ ...item, index });
  });
  return list.length ? list : undefined;
}

export function midiLabel(pitch: number): string {
  const names = ['C', 'C#', 'D', 'D#', 'E', 'F', 'F#', 'G', 'G#', 'A', 'A#', 'B'];
  const octave = Math.floor(pitch / 12) - 1;
  return `${names[pitch % 12]}${octave}`;
}

export function beatDuration(bpm: number): number {
  return 60 / Math.max(30, bpm);
}

export function barDuration(bpm: number, beatsPerBar = 4): number {
  return beatDuration(bpm) * beatsPerBar;
}