import { useCallback, useEffect, useMemo, useRef, useState, type PointerEvent as ReactPointerEvent } from 'react';
import type { RollNote } from './notes';
import { barDuration, midiLabel, sortNotes, uid } from './notes';

const PX_PER_SECOND = 96;
const ROW_HEIGHT = 15;
const PITCH_TOP = 84;
const PITCH_BOTTOM = 48;
const MIN_DURATION = 0.12;

interface PianoRollProps {
  bpm: number;
  notes: RollNote[];
  selectedId: string | null;
  onChange: (notes: RollNote[]) => void;
  onSelect: (id: string | null) => void;
}

type DragMode = 'draw' | 'move' | 'resize' | null;

export function PianoRoll({ bpm, notes, selectedId, onChange, onSelect }: PianoRollProps) {
  const surfaceRef = useRef<HTMLDivElement>(null);
  const [drag, setDrag] = useState<{
    mode: DragMode;
    noteId: string;
    originX: number;
    originStart: number;
    originDuration: number;
    originPitch: number;
    drawPitch?: number;
  } | null>(null);

  const rows = useMemo(() => {
    const list: number[] = [];
    for (let pitch = PITCH_TOP; pitch >= PITCH_BOTTOM; pitch -= 1) list.push(pitch);
    return list;
  }, []);

  const spanSeconds = useMemo(() => Math.max(barDuration(bpm) * 4, ...notes.map((n) => n.start_s + n.duration_s), 4), [bpm, notes]);
  const width = spanSeconds * PX_PER_SECOND;

  const pitchFromY = useCallback((clientY: number): number | null => {
    const surface = surfaceRef.current;
    if (!surface) return null;
    const rect = surface.getBoundingClientRect();
    const y = clientY - rect.top + surface.scrollTop;
    const index = Math.floor(y / ROW_HEIGHT);
    if (index < 0 || index >= rows.length) return null;
    return rows[index] ?? null;
  }, [rows]);

  const timeFromX = useCallback((clientX: number): number => {
    const surface = surfaceRef.current;
    if (!surface) return 0;
    const rect = surface.getBoundingClientRect();
    const x = clientX - rect.left + surface.scrollLeft;
    return Math.max(0, Math.round((x / PX_PER_SECOND) * 1000) / 1000);
  }, []);

  const commit = (next: RollNote[]) => onChange(sortNotes(next));

  const onGridPointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (event.button !== 0) return;
  const pitch = pitchFromY(event.clientY);
    if (pitch == null) return;
    const start = timeFromX(event.clientX);
    setDrag({
      mode: 'draw',
      noteId: uid(),
      originX: event.clientX,
      originStart: start,
      originDuration: MIN_DURATION,
      originPitch: pitch,
      drawPitch: pitch,
    });
    onSelect(null);
    event.currentTarget.setPointerCapture(event.pointerId);
  };

  useEffect(() => {
    if (!drag) return;
    const onMove = (event: PointerEvent) => {
      if (drag.mode === 'draw') {
        const end = timeFromX(event.clientX);
        const duration = Math.max(MIN_DURATION, end - drag.originStart);
        const draft: RollNote = {
          clientId: drag.noteId,
          start_s: drag.originStart,
          duration_s: duration,
          midi_pitch: drag.drawPitch ?? drag.originPitch,
          lyric: null,
        };
        const others = notes.filter((note) => note.clientId !== drag.noteId);
        commit([...others, draft]);
        onSelect(drag.noteId);
        return;
      }
      if (drag.mode === 'move') {
        const delta = (event.clientX - drag.originX) / PX_PER_SECOND;
        commit(notes.map((note) => (
          note.clientId === drag.noteId
            ? {
                ...note,
                start_s: Math.max(0, Math.round((drag.originStart + delta) * 1000) / 1000),
                midi_pitch: drag.originPitch,
              }
            : note
        )));
        return;
      }
      if (drag.mode === 'resize') {
        const delta = (event.clientX - drag.originX) / PX_PER_SECOND;
        commit(notes.map((note) => (
          note.clientId === drag.noteId
            ? { ...note, duration_s: Math.max(MIN_DURATION, Math.round((drag.originDuration + delta) * 1000) / 1000) }
            : note
        )));
      }
    };
    const onUp = () => setDrag(null);
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    return () => {
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
    };
  }, [drag, notes, onSelect, timeFromX]);

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.key !== 'Delete' && event.key !== 'Backspace') return;
      const target = event.target as HTMLElement | null;
      if (target && ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName)) return;
      if (!selectedId) return;
      commit(notes.filter((note) => note.clientId !== selectedId));
      onSelect(null);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [notes, onSelect, selectedId]);

  return (
    <div className="vocal-roll-shell">
      <div className="vocal-roll-head">
        <span className="mono">Piano roll</span>
        <span className="vocal-roll-hint">Click-drag to draw · drag note to move · drag right edge to resize · Delete removes the selected note</span>
      </div>
      <div className="vocal-roll" aria-label="Vocal piano roll">
        <div className="vocal-roll-keys" aria-hidden="true">
          {rows.map((pitch) => (
            <div key={pitch} className="vocal-roll-key">
              <span className="mono">{midiLabel(pitch)}</span>
            </div>
          ))}
        </div>
        <div
          className="vocal-roll-grid-wrap"
          ref={surfaceRef}
          onPointerDown={onGridPointerDown}
        >
          <div className="vocal-roll-grid" style={{ width, height: rows.length * ROW_HEIGHT }}>
            {rows.map((pitch, row) => (
              <div
                key={pitch}
                className="vocal-roll-row"
                style={{ top: row * ROW_HEIGHT, height: ROW_HEIGHT }}
              />
            ))}
            {Array.from({ length: Math.ceil(spanSeconds / barDuration(bpm)) + 1 }).map((_, bar) => (
              <div
                key={bar}
                className="vocal-roll-bar"
                style={{ left: bar * barDuration(bpm) * PX_PER_SECOND }}
              />
            ))}
            {notes.map((note) => {
              const top = (PITCH_TOP - note.midi_pitch) * ROW_HEIGHT;
              const left = note.start_s * PX_PER_SECOND;
              const noteWidth = Math.max(note.duration_s * PX_PER_SECOND, 6);
              const selected = note.clientId === selectedId;
              return (
                <div
                  key={note.clientId}
                  className={`vocal-note ${selected ? 'selected' : ''}`}
                  style={{ top, left, width: noteWidth, height: ROW_HEIGHT - 2 }}
                  role="button"
                  tabIndex={0}
                  aria-label={`Note ${midiLabel(note.midi_pitch)} at ${note.start_s.toFixed(2)}s`}
                  aria-pressed={selected}
                  onKeyDown={(event) => {
                    if (event.key !== 'Enter' && event.key !== ' ') return;
                    event.preventDefault();
                    onSelect(note.clientId);
                  }}
                  onPointerDown={(event) => {
                    event.stopPropagation();
                    if (event.button !== 0) return;
                    onSelect(note.clientId);
                    const rect = (event.currentTarget as HTMLDivElement).getBoundingClientRect();
                    const onResize = event.clientX > rect.right - 10;
                    setDrag({
                      mode: onResize ? 'resize' : 'move',
                      noteId: note.clientId,
                      originX: event.clientX,
                      originStart: note.start_s,
                      originDuration: note.duration_s,
                      originPitch: note.midi_pitch,
                    });
                    event.currentTarget.setPointerCapture(event.pointerId);
                  }}
                >
                  <span className="vocal-note-label mono">{note.lyric?.trim() || midiLabel(note.midi_pitch)}</span>
                </div>
              );
            })}
          </div>
        </div>
      </div>
    </div>
  );
}
