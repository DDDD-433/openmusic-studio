/** Plain vowel-cluster syllable splitter (honest heuristic, not a language model). */
const VOWEL_RUN = /[aeiouyAEIOUYáéíóúàèìòùäëïöü]+/g;

export function splitSyllables(word: string): string[] {
  const trimmed = word.trim();
  if (!trimmed) return [];
  const parts: string[] = [];
  let last = 0;
  for (const match of trimmed.matchAll(VOWEL_RUN)) {
    const end = (match.index ?? 0) + match[0].length;
    const chunk = trimmed.slice(last, end).trim();
    if (chunk) parts.push(chunk);
    last = end;
  }
  const tail = trimmed.slice(last).trim();
  if (tail) parts.push(tail);
  if (!parts.length) parts.push(trimmed);
  return parts;
}

export function splitLyricsAcrossNotes(text: string, noteCount: number): string[] {
  if (noteCount <= 0) return [];
  const words = text.split(/\s+/).filter(Boolean);
  if (!words.length) return Array.from({ length: noteCount }, () => '');
  const syllables = words.flatMap((word) => splitSyllables(word));
  if (!syllables.length) return Array.from({ length: noteCount }, () => '');
  const out: string[] = [];
  for (let index = 0; index < noteCount; index += 1) {
    out.push(syllables[index % syllables.length] ?? '');
  }
  return out;
}