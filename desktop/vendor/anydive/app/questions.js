const tool = {
  name: "ask_user",
  description:
    "Ask one concise question when a missing user preference or ambiguous target blocks the task. This pauses actions until the user answers. Preserve the task and completed actions; continue from them after the answer. Do not ask for routine confirmation. Use the user's language. Never request passwords or API keys.",
  parameters: {
    type: "object",
    properties: {
      question: { type: "string" },
      options: { type: "array", items: { type: "string" } },
    },
    required: ["question", "options"],
    additionalProperties: false,
  },
};
const instructions =
  " When a missing user choice prevents safe progress, call ask_user with one clear question and zero to four short options. Include enough context to choose in the spoken question. The app shows options as buttons. Never put a question awaiting the user's answer in a final answer or desktop done command. Wait for the actual answer before any further action. A question is not task completion. After the answer, inspect the current screen and continue the original task without repeating completed actions. Spoken answers may include self-corrections: use the user's final explicit choice (for example 'A, no, B' means B). Ask again if the final choice remains unclear.";

// Some compatible models ignore ask_user and finish with a direct question.
// Inspect only the completed assistant reply, never screen text, tool output
// or streaming status. A question mark alone (e.g. an article title) is not
// enough. Keep the explanation and choices together for display and speech.
function fromReply(value) {
  if (typeof value !== "string") return;
  const text = value.trim();
  if (!text || text.length > 1200) return;
  const last = text
    .split(/\n\s*\n/u)
    .at(-1)
    .trim();
  if (/^(?:>|```|~~~)/u.test(last)) return;
  const plain = last.replace(/[*_]/gu, "").trim();
  const sentence =
    plain
      .split(/[。！？.!?\n]/u)
      .filter(Boolean)
      .at(-1)
      ?.trim() || "";
  if (
    /(?:^|[，,]\s*)(?:请(?:您|你)?(?:确认(?:$|是否|后|一下|继续|执行|打开)|回复[“「"]?确认[”」"]?(?:后)?继续)|please confirm\b)/iu.test(
      sentence,
    )
  )
    return { question: text, options: [] };
  if (!/[?？]$/u.test(plain)) return;
  if (/[“”「」『』"`]/u.test(sentence)) return;
  const directed =
    /(?:^|[，,]\s*)(?:请问)?(?:(?:是否|可以|能否)?确认|是否(?:现在|直接|为您|帮你|帮您)?(?:打开|执行|进入)|需要我|要继续吗|继续执行吗|confirm\b)/iu.test(
      sentence,
    ) ||
    /(?:你|您).{0,80}(?:想|希望|需要|选择|选|倾向|要|用|确认|打算|方便|愿意|指的是|说的是|提到的是)|(?:要不要|是否需要|是否继续|可以继续|选.{1,40}还是|保存到哪|使用哪|用哪种)/u.test(
      sentence,
    ) ||
    /\b(?:(?:would|could|can|will|do|did|are) you\b|(?:should|shall|may|can) (?:I|we)\b|which\b.{0,80}\b(?:prefer|choose|want|use)\b|where\b.{0,60}\b(?:save|put|store)\b)/iu.test(
      sentence,
    );
  if (directed) return { question: text, options: [] };
}
function spoken(value) {
  const { question, options } = validate(value);
  const missing = options.filter((option) => !question.includes(option));
  return question + (missing.length ? "\n" + missing.join("；") + "。" : "");
}
function validate(value) {
  if (
    !value ||
    Object.keys(value).some((k) => !["question", "options"].includes(k)) ||
    typeof value.question !== "string" ||
    !value.question.trim() ||
    value.question.length > 1200 ||
    !Array.isArray(value.options) ||
    value.options.length > 4 ||
    value.options.some(
      (v) => typeof v !== "string" || !v.trim() || v.length > 120,
    )
  )
    throw Error("Invalid question from model.");
  return {
    question: value.question.trim(),
    options: [...new Set(value.options.map((s) => s.trim()))],
  };
}
class Questions {
  constructor(changed) {
    this.changed = changed;
  }
  ask(value, signal) {
    const question = validate(value);
    if (this.pending) return Promise.reject(Error("Question already pending."));
    if (signal?.aborted) return Promise.reject(signal.reason);
    return new Promise((resolve, reject) => {
      const abort = () => this.cancel();
      this.pending = {
        ...question,
        settle: (error, answer) => {
          signal?.removeEventListener("abort", abort);
          this.pending = null;
          this.changed(null, error ? "cancelled" : "answered");
          if (error) reject(error);
          else resolve(answer);
        },
      };
      signal?.addEventListener("abort", abort, { once: true });
      this.changed(question, "waiting");
    });
  }
  answer(text) {
    if (!this.pending || typeof text !== "string" || !text.trim()) return false;
    this.pending.settle(null, text.trim().slice(0, 12000));
    return true;
  }
  cancel() {
    this.pending?.settle(new DOMException("Question cancelled", "AbortError"));
  }
}
module.exports = { Questions, tool, instructions, validate, spoken, fromReply };
