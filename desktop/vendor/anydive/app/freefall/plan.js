const { validate } = require("../commands");
const visualDesktop = require("../vision-desktop");
const { needsReview } = require("../controls/guard");
const { inspect } = require("./safety");
const titles = {
  open: "Open",
  create_text: "Create text file",
  move: "Move pointer",
  click: "Click",
  double_click: "Double-click",
  right_click: "Right-click",
  scroll: "Scroll",
  press: "Press keys",
  type: "Type text",
  copy_region: "Copy screenshot",
  record: "Record screen",
  wait: "Wait",
  label: "Label",
  box: "Box",
  line: "Line",
};
const annotation = (s) => ["label", "box", "line"].includes(s.action);
function describe(step, tr) {
  const title = tr(titles[step.action]);
  switch (step.action) {
    case "open":
      return (
        title +
        " · " +
        step.text +
        (step.document ? " · " + tr("New document") : "")
      );
    case "click":
      return step.text ? title + " · " + step.text : title;
    case "press":
      return title + " · " + step.text;
    case "create_text":
    case "type":
      return (
        title +
        " · " +
        tr("{count} characters", { count: [...step.text].length })
      );
    case "scroll":
      return title + (step.dy < 0 ? " ↑ " : " ↓ ") + Math.abs(step.dy);
    case "record":
      return title + " · " + step.seconds + " s";
    default:
      return title;
  }
}
function plan(
  steps,
  { local = false, visual = false, autoInput = false, dryRun = true, tr },
) {
  if (visual) visualDesktop.validate(steps);
  else validate(steps);
  const decisions = inspect(steps);
  if (decisions.includes("deny"))
    throw Error(tr("Blocked unsafe shell input."));
  const direct = !visual && local && !decisions.includes("confirm");
  if (!dryRun) return { direct };
  const marks = [],
    lines = [];
  for (const [i, s] of steps.entries()) {
    const title = describe(s, tr);
    const number = i + 1 + ". ";
    const review =
      s.action === "create_text" ||
      (!direct && !(visual && autoInput) && needsReview(s));
    const position =
      s.x != null
        ? " (" + Math.round(s.x / 10) + "%, " + Math.round(s.y / 10) + "%)"
        : "";
    lines.push(
      number + title + position + (review ? " · " + tr("Needs review") : ""),
    );
    if (annotation(s)) marks.push(s);
    else if (s.action === "copy_region")
      marks.push({ ...s, action: "box", text: number + title });
    else if (
      s.x != null &&
      (s.action.includes("click") ||
        s.action === "move" ||
        s.action === "scroll")
    )
      marks.push({ action: "label", x: s.x, y: s.y, text: number + title });
  }
  const message = steps.every(annotation)
    ? tr("Marked")
    : [tr("Preview · No actions sent"), ...lines].join("\n");
  return { marks, message };
}
module.exports = { plan, describe };
