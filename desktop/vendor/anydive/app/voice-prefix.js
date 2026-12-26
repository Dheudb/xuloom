// Only finalized, ordered speech may match. Never resolve free-form names or URLs.
const opening =
  /^(?:(?:请|麻烦)?(?:帮我|给我)?(?:先)?打开\s*|(?:please )?open (?:my |the )?)/iu;
const targets = [
  [/^(?:默认浏览器|浏览器|(?:default )?browser\b)/iu, "default browser"],
  [/^safari(?:浏览器)?/iu, "Safari", "/Applications/Safari.app"],
  [
    /^(?:谷歌浏览器|(?:google )?chrome(?:浏览器)?)/iu,
    "Google Chrome",
    "/Applications/Google Chrome.app",
  ],
  [/^(?:日历|calendar\b)/iu, "Calendar", "/System/Applications/Calendar.app"],
  [/^(?:备忘录|notes\b)/iu, "Notes", "/System/Applications/Notes.app"],
  [
    /^(?:计算器|calculator\b)/iu,
    "Calculator",
    "/System/Applications/Calculator.app",
  ],
];
const nextClause =
  /^(?:搜索|搜一下|查一下|帮我|访问|输入|点击|打开|进入|查看|search\b|go to\b|find\b)/iu;
const next =
  /^(?:然后|接着|之后|再(?=[^见])|并且|并(?=[^不])|and then\b|then\b|and\b)[，,、。.!！\s]*/iu;
const undo =
  /(?:别|不[要用是对]|取消|停止|等一下|先停|算了|不要|撤销|改成|如果|能否|吗|？|\?|\b(?:no|don't|do not|instead|cancel|stop|wait|if|never)\b)/iu;
function openingClause(text, paused = false) {
  const s = text.trim();
  const m = opening.exec(s);
  if (!m || undo.test(s)) return;
  const subject = s.slice(m[0].length);
  const target = targets.find(([pattern]) => pattern.test(subject));
  if (!target) return;
  const [pattern, name, path] = target;
  const suffix = subject.replace(pattern, "");
  const rest = suffix.trim().replace(/^[，,、。.!！\s]+/u, "");
  if (
    rest &&
    !next.test(rest) &&
    !(nextClause.test(rest) && /^[，,、。.!！\s]/u.test(suffix))
  )
    return;
  if (!rest && !paused) return;
  return { name, path, rest: rest.replace(next, "").trim() };
}
module.exports = { openingClause };
