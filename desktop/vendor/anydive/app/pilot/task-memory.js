// Current Windows task only. A receipt proves dispatch, not application success.
// Keep important inputs independent of navigation churn and of the raw log.
const { sendsInput } = require("./execute");
const { excerpt } = require("./memory");
const navigation = new Set(["move", "scroll"]);
const separator = "\nUser update: ";
const choiceBytes = 6144;
function newTaskMemory() {
  return { edits: [], interactions: [], choices: [] };
}
function request(memory) {
  return memory.updates
    .filter((u) => !u.answered)
    .map((u) => u.text)
    .join(separator);
}
function recordUpdate(memory, goal, text, afterFrame) {
  // Keep the actual turn boundaries. A quoted "User update:" in user text
  // must never create a new correction. Number 0 is the original request.
  const rows = (memory.updates ??= [{ revision: 0, text: goal }]);
  rows.push({ revision: rows.at(-1).revision + 1, afterFrame, text });
  if (rows.length > 128) {
    const aside = rows.findIndex((u) => u.answered);
    rows.splice(aside === -1 ? 1 : aside, 1);
  }
  // Allocate short constraints in full before sharing the remaining budget
  // among long turns. Only the rendered request is in submission order.
  let room = 12000 - (rows.length - 1) * separator.length;
  const shortestFirst = rows.toSorted((a, b) => a.text.length - b.text.length);
  for (const [i, row] of shortestFirst.entries()) {
    const limit = Math.floor(room / (rows.length - i));
    if (row.text.length > limit) {
      row.text = excerpt(row.text, limit - 3);
      row.clipped = true;
    }
    room -= row.text.length;
  }
  return request(memory);
}
// Windows history only, after the model has already answered with no
// dispatch. This label never controls tool availability or execution.
function isWindowsAside(text) {
  if (typeof text !== "string") return false;
  let value = text
    .trim()
    .replace(/[。.!！?？]+$/gu, "")
    .trim();
  if (
    /(?:然后|并且|顺便|再|and then|then)\s*(?:帮我)?(?:打开|点击|搜索|排序|删除|输入|open\b|click\b|delete\b)/iu.test(
      value,
    )
  )
    return false;
  if (
    /^(?:为什么|如何|怎么|怎样|what\b|why\b|how\b|who\b|which\b|where\b|when\b)/iu.test(
      value,
    )
  )
    return true;
  for (let i = 0; i < 3; i++)
    value = value.replace(
      /^(?:请你?|麻烦你?|帮我|能不能|能否|可以|你能|你可以|please\s+|(?:can|could|would) you\s+)\s*/iu,
      "",
    );
  if (
    /^(?:(?:只|就|仅)?(?:说|念|读|告诉我)(?:一下|出)?(?:文章|页面|这篇文章的)?(?:标题|题目|名字|答案|结论|重点|摘要)(?:就行|即可|就好|就可以了)?|简短一点|再短点|只要标题|(?:(?:read|say|tell me) )?(?:just |only )?(?:the )?(?:title|headline|answer|summary)(?: only)?)$/iu.test(
      value,
    )
  )
    return true;
  if (
    /^(?:打开|进入|点击|双击|搜索|查找|筛选|排序|按.{0,20}排序|关闭|保存|发送|删除|输入|滚动|切换|继续|返回|刷新|open\b|go to\b|click\b|search\b|find\b|sort\b|filter\b|close\b|save\b|send\b|delete\b|type\b|scroll\b|switch\b|continue\b|resume\b)/iu.test(
      value,
    )
  )
    return false;
  return (
    /^(?:解释|介绍|说明|总结|分析|概括|评价|比较|告诉我|说说|explain\b|summari[sz]e\b|describe\b|tell me\b|compare\b)/iu.test(
      value,
    ) ||
    /(?:是什么|什么意思|做什么|研究什么|有哪些|有什么|哪一|哪年|多少|多久|区别|原因|为什么|如何|怎么样|谁|了吗|了么|有没有|是否|吗$|么$|呢$)/u.test(
      value,
    )
  );
}
function answeredAside(memory) {
  if (!isWindowsAside(memory.updates.at(-1).text)) return request(memory);
  // Keep even an answered side question available as evidence. It could
  // also include a correction to the paused task.
  memory.updates.at(-1).answered = true;
  return request(memory);
}
function remember(rows, row, limit) {
  rows.push(row);
  // Retain the initial milestone and the most recent ones.
  if (rows.length > limit) rows.splice(1, 1);
}
// Fixed vocabulary only. A shortcut can mean different things in each app.
// Never infer a clipboard value, destination or effect from these inputs.
const milestones = new Set([
  "ctrl+c",
  "ctrl+x",
  "ctrl+v",
  "ctrl+s",
  "ctrl+shift+s",
  "alt+tab",
  "enter",
  "type",
  "paste",
]);
function recordInputs(memory, steps, receipt) {
  if (
    !Number.isInteger(receipt.completed) ||
    receipt.completed < 0 ||
    receipt.completed > steps.length
  )
    return;
  const inputs = steps.slice(0, receipt.completed).filter(sendsInput);
  for (const step of inputs) {
    const key = ["press", "hotkey"].includes(step.action)
      ? step.text
      : step.action;
    if (!milestones.has(key)) continue;
    const notes = (memory.inputs ??= {});
    const note = (notes[key] ??= { firstFrame: receipt.frame, count: 0 });
    note.count++;
    note.lastFrame = receipt.frame;
  }
  const actions = inputs
    .filter((s) => !navigation.has(s.action))
    .map((s) => {
      if (s.deletion) return "deletion via " + s.action;
      if (s.action === "hotkey" || s.action === "press")
        return s.action + (s.text.length === 1 ? "" : " " + s.text);
      return s.action;
    });
  const row = { frame: receipt.frame, actions };
  if (receipt.partialCharacters)
    row.partialCharacters = receipt.partialCharacters;
  if (receipt.interrupted || receipt.error) row.interrupted = true;
  if (!actions.length && !row.partialCharacters) return;
  if (row.interrupted || row.partialCharacters) memory.lastInterrupted = row;
  const important =
    row.interrupted ||
    inputs.some(
      (s) =>
        s.deletion ||
        ["type", "paste", "hotkey"].includes(s.action) ||
        (s.action === "press" && s.text === "enter"),
    );
  remember(
    important ? memory.edits : memory.interactions,
    row,
    important ? 12 : 8,
  );
}
function recordChoice(memory, answer, frame) {
  const row = {
    frame,
    afterUpdate: memory.updates?.at(-1).revision ?? 0,
    question: answer.question,
    userAnswer: answer.userAnswer,
  };
  // Keep whole answers. Small choices should not compete with lengthy
  // explanations for a fixed number of slots. An oversized answer still
  // goes to the current clarification and recent history.
  const rows = memory.choices;
  if (Buffer.byteLength(JSON.stringify([row])) > choiceBytes) {
    memory.choicesOmitted = true;
    return row;
  }
  rows.push(row);
  while (
    rows.length > 24 ||
    Buffer.byteLength(JSON.stringify(rows)) > choiceBytes
  ) {
    rows.splice(rows.length > 2 ? 1 : 0, 1);
    memory.choicesOmitted = true;
  }
  return row;
}
function taskContext(memory, log, latest) {
  if (!memory) return {};
  const known = [...memory.edits, ...memory.interactions];
  if (
    memory.lastInterrupted &&
    !known.some((r) => r.frame === memory.lastInterrupted.frame)
  )
    known.push(memory.lastInterrupted);
  const actions = known
    .filter((a) => !log.some((r) => r.frame === a.frame))
    .sort((a, b) => a.frame - b.frame);
  const choices = memory.choices.filter(
    (a) => a.frame !== latest?.frame && !log.some((r) => a.frame === r.frame),
  );
  const updates = memory.updates ?? [];
  const answered = updates.filter((u) => u.answered);
  const omitted =
    memory.choicesOmitted ||
    updates.some((u, i) => u.clipped || u.revision !== i);
  const cumulative = Object.values(memory.inputs ?? {}).some(
    (note) => !log.some((r) => r.frame === note.firstFrame),
  );
  return {
    ...(actions.length && { earlierActions: actions }),
    ...(choices.length && { earlierChoices: choices }),
    ...(cumulative && { cumulativeInputs: memory.inputs }),
    ...(updates.length && {
      requestRevisions: updates
        .filter((u) => !u.answered)
        .map(({ revision, afterFrame, clipped }) => ({
          revision,
          afterFrame,
          clipped,
        })),
    }),
    ...(answered.length && { answeredUpdates: answered }),
    ...(omitted && { userContextIncomplete: true }),
    ...((actions.length ||
      choices.length ||
      updates.length ||
      omitted ||
      cumulative) && {
      memoryNote:
        "Partial task history only. Inputs were sent, outcomes are unverified. Check the current screen before continuing. Never repeat an uncertain submission or treat old answers as approval." +
        (cumulative ? " Cumulative input counts include recent history." : "") +
        (updates.length
          ? " requestRevisions lists the original (0) and each User update in order. A user answer follows its afterUpdate revision. Compare revisions first, then frames. Latest user corrections take precedence over older choices, including clarification. Keep constraints from answeredUpdates without repeating answered questions."
          : "") +
        (omitted
          ? " Some user details are missing. Ask before acting on unclear constraints."
          : ""),
    }),
  };
}
module.exports = {
  newTaskMemory,
  recordUpdate,
  answeredAside,
  recordInputs,
  recordChoice,
  taskContext,
};
