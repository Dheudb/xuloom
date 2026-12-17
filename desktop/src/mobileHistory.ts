export type Cursor = { index: number; offset?: number };
type Message = { role: string; text?: string; trace?: { pendingText?: string } };

// Work backwards from an exclusive character boundary. A single large answer
// can span several pages without dropping its prefix or splitting a surrogate pair.
export function mobileHistory(messages: Message[], before?: Cursor) {
  let budget = 32000, i = before?.index ?? messages.length - 1;
  const recent = [];
  if (i >= messages.length) return { messages: [], before: undefined };
  let start = 0;
  for (; i >= 0 && budget > 1 && recent.length < 36; i--) {
    const m = messages[i];
    const text = m.text || m.trace?.pendingText || "";
    const end = before?.index === i && before.offset !== undefined ? Math.min(text.length, before.offset) : text.length;
    if (!end) continue;
    start = Math.max(0, end - Math.min(10000, budget));
    if (start && /[\uDC00-\uDFFF]/.test(text[start])) start++;
    recent.push({ role: m.role, text: text.slice(start, end), continued: start > 0 });
    budget -= end - start;
    if (start) break;
  }
  return { messages: recent.reverse(), before: i >= 0 ? { index: i, offset: start || undefined } : undefined };
}
