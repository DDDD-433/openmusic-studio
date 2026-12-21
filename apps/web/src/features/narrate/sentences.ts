/** Plain punctuation-based sentence splitter (honest heuristic, not NLP). */
export function splitScriptSentences(text: string): string[] {
  const trimmed = text.trim();
  if (!trimmed) return [];
  const chunks = trimmed.match(/[^.!?]+[.!?]+|[^.!?]+$/g);
  return (chunks ?? [trimmed]).map((part) => part.trim()).filter(Boolean);
}