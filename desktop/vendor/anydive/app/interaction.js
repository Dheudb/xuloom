// The caller can explicitly withhold control for one turn. Only literal
// instructions count. Questions, requests to investigate and polite wording
// all use the normal model request, with no separate intent pass.
const prohibitions = new Set([
  "不要操作",
  "不操作",
  "别操作",
  "先别操作",
  "禁止操作",
  "请不要操作",
  "不要操作电脑",
  "不要操作屏幕",
  "只回答",
  "只回答不操作",
  "只回答不要操作",
  "只看不操作",
  "answer only",
  "just answer",
  "do not operate",
  "do not take any actions",
  "no actions",
  "don't take any actions",
]);
function forbidsControl(text) {
  if (typeof text !== "string") return false;
  return text
    .toLowerCase()
    .split(/[，,。！？.!?、：:；;\n]/u)
    .some((part) => prohibitions.has(part.trim()));
}
function resume(text) {
  return (
    typeof text === "string" &&
    /^(?:继续(?:[，,、\s]*继续){0,2}(?:吧|啊|执行|任务|刚才的任务)?|接着做|continue(?: task)?|resume|go on)[。.!！?？]*$/iu.test(
      text.trim(),
    )
  );
}
function replyKind(text, { readOnly = false, acted = false } = {}) {
  if (readOnly) return "answer";
  // A model reply is conversational speech unless it is a routine completion
  // notice or actions were actually executed for this turn. A clarification
  // round is still an answer when no follow-up action ran.
  const completion =
    /^(?:(?:已|已经|操作已|任务已|处理已)(?:完成|打开|关闭|保存|发送|删除|切换|点击|输入|执行)|(?:操作|任务|处理)(?:完成|结束)|(?:完成|打开|关闭|保存|发送|删除|切换|点击|输入|执行)(?:了|完毕|成功)|已结束|预览|已暂停|done\b|completed\b|opened\b|closed\b|saved\b|sent\b|deleted\b|switched\b|preview\b|paused\b|(?:I(?:'ve| have)?\s+)(?:opened|closed|saved|sent|deleted|completed)\b)/iu;
  const value =
    typeof text === "string" ? text.trim().replace(/^[*_]+/u, "") : "";
  const plain = value.replace(/[。.!！?？]+$/u, "");
  if (
    !value ||
    /^(?:完成|结束|搞定|done|completed|ok)$/iu.test(plain) ||
    completion.test(value) ||
    acted
  )
    return "result";
  return "answer";
}
const instructions =
  " Decide from the user's actual goal and the current screen whether to answer directly or operate. A polite question can request action. When asked to find, open, investigate or verify something, use the desktop to obtain missing evidence, including opening the source when necessary. If the user just wants an explanation or a shorter answer from available information, reply in plain text without acting. Respect explicit limits. Past replies about disabled tools or paused tasks are historical. Never resume completed work.";
const answerOnly =
  "The user explicitly forbids desktop actions for this turn. Answer from the current screenshot and conversation in the user's language. If evidence is missing say so. No desktop tools are available on this turn.";
module.exports = {
  forbidsControl,
  resume,
  replyKind,
  instructions,
  answerOnly,
};
