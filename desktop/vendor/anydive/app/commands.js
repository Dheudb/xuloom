const { quickCommand } = require("./languages");
const { shortcut } = require("./shortcuts");
const folders = ["desktop", "downloads", "documents", "pictures", "videos"];
const { installed, normalize } = require("./applications");
const chordPattern =
  "(?:(?:primary|ctrl|alt|shift|meta)\\s*\\+\\s*){0,4}(?:[a-z0-9,./=[\\]-]|space|enter|tab|escape|backspace|delete|home|end|left|right|up|down|pageup|pagedown)";
const chordOnly = new RegExp("^" + chordPattern + "$", "i");

const keyAliases = new Map([
  ["cmd", "meta"],
  ["command", "meta"],
  ["control", "ctrl"],
  ["option", "alt"],
  ["opt", "alt"],
  ["return", "enter"],
  ["esc", "escape"],
  ["spacebar", "space"],
  ["↵", "enter"],
  ["⌘", "meta"],
  ["⇧", "shift"],
  ["⌥", "alt"],
  ["⌃", "ctrl"],
  ["↑", "up"],
  ["↓", "down"],
  ["←", "left"],
  ["→", "right"],
]);
function normalizeChord(value) {
  if (/[\p{Cc}\p{Cf}]/u.test(value)) return;
  const chord = value
    .trim()
    .toLowerCase()
    .replace(/([⌘⇧⌥⌃])(?=[^+\s])/gu, "$1+")
    .split("+")
    .map((part) => {
      const key = part
        .trim()
        .replace(/^arrow ?(up|down|left|right)$/, "$1")
        .replace(/^(up|down|left|right) arrow$/, "$1")
        .replace(/^page (up|down)$/, "page$1");
      return keyAliases.get(key) ?? key;
    })
    .join("+");
  if (chordOnly.test(chord)) return chord;
}

function spoken(input) {
  return input
    .trim()
    .toLowerCase()
    .replace(/[.!?]+$/, "")
    .trim()
    .replace(/\s+/g, " ")
    .replace(/^(?:hey,? )?any ?dive,? /, "")
    .replace(/^(?:can you |could you )/, "")
    .replace(/^please,? /, "")
    .replace(/,? please$/, "");
}
function local(input, language, platform = process.platform) {
  const literal = /^(type|label) ([\s\S]+)$/i.exec(input.trim());
  if (literal)
    return {
      action: literal[1].toLowerCase(),
      text: literal[2],
      ...(/^label$/i.test(literal[1]) ? { x: 500, y: 400 } : {}),
    };
  const text = spoken(input);
  const open = /^open (?:(?:my|the) )?(.+)$/.exec(text);
  const zh =
    ["auto", "zh", "zh-Hans", "zh-Hant", undefined].includes(language) &&
    /^(?:请|請)?(?:打开|打開|启动|啟動)\s*(.+?)。?$/.exec(text);
  if (open || zh) {
    const name = normalize((open || zh)[1]);
    const folder = name.replace(/ folder$/, "");
    if (folders.includes(folder)) return { action: "open", text: folder };
    if (installed.find(name)) return { action: "open", text: name };
  }
  const notches =
    /^scroll (up|down) (?:by )?([1-9]\d?) (?:notches|steps|times)$/.exec(text);
  if (notches && Number(notches[2]) <= 25)
    return {
      action: "scroll",
      dy: (notches[1] === "up" ? -120 : 120) * Number(notches[2]),
    };
  const step = shortcut(text, platform);
  if (step) return step;
  for (const phrase of [input.trim(), text]) {
    const key = /^press (.+)$/i.exec(phrase);
    const chord = key && normalizeChord(key[1]);
    if (chord) return { action: "press", text: chord };
  }
  if (text === "click") return { action: "click" };
  const record = /^record (\d+)(?: seconds?)?$/.exec(text);
  if (record) return { action: "record", seconds: +record[1] };
  return quickCommand(input, language);
}

class LocalCommands {
  constructor(now = () => performance.now()) {
    this.now = now;
  }
  reset() {
    this.previous = null;
  }
  match(input, language = "auto") {
    const previous = this.previous;
    this.reset();
    if (previous && this.now() - previous.at < 15000) {
      const text = spoken(input);
      const chinese = ["auto", "zh", "zh-Hans", "zh-Hant"].includes(language);
      const phrase = input.trim().replace(/[。！？.!?]$/, "");
      if (
        /^(?:again|once more|one more time|keep scrolling|scroll more)$/.test(
          text,
        ) ||
        (chinese && /^(?:再滚一次|再滾一次|再捲動一次)$/.test(phrase))
      )
        return { action: "scroll", dy: previous.dy };
      if (
        /^(?:a little more|a bit more|scroll a little more)$/.test(text) ||
        (chinese && /^(?:再滚动一点|再滾動一點|再捲動一點)$/.test(phrase))
      )
        return { action: "scroll", dy: Math.sign(previous.dy) * 200 };
    }
    return local(input, language);
  }
  completed(step) {
    if (step.action === "scroll" && step.dy)
      this.previous = { at: this.now(), dy: step.dy };
  }
}
const actions = [
  "open",
  "create_text",
  "move",
  "click",
  "double_click",
  "right_click",
  "scroll",
  "press",
  "type",
  "label",
  "box",
  "line",
  "copy_region",
  "record",
  "wait",
];
const number = { type: "number", minimum: 0, maximum: 1000 };
const maxSteps = 8;
const tool = {
  type: "function",
  name: "desktop",
  description: `Perform 1–${maxSteps} ordered actions per call, including waits. All positions and dimensions use 0 to 1000 on each axis. Inspect the new screen before the next batch.`,
  parameters: {
    type: "object",
    required: ["steps"],
    properties: {
      steps: {
        type: "array",
        minItems: 1,
        maxItems: maxSteps,
        items: {
          type: "object",
          required: ["action"],
          properties: {
            action: { type: "string", enum: actions },
            x: number,
            y: number,
            w: number,
            h: number,
            text: {
              type: "string",
              description:
                "Literal text, shortcut, or exact installed application display name as supplied by the user. create_text saves a new private plain text file. No paths or URLs.",
            },
            document: {
              type: "boolean",
              description:
                "On open only: open the most recent file created earlier in this batch with the named application.",
            },
            dy: {
              type: "integer",
              description: "Scroll amount. Positive down.",
            },
            seconds: {
              type: "number",
              description: "Recording length, 1–15 seconds",
            },
          },
        },
      },
    },
  },
};
function validate(steps) {
  if (!Array.isArray(steps) || !steps.length || steps.length > maxSteps)
    throw Error(`Expected 1–${maxSteps} actions`);
  let created = false;
  for (const s of steps) {
    if (!s || !actions.includes(s.action)) throw Error("Unsupported action");
    const { action: a, x, y, w, h } = s;
    if (
      ["open", "create_text", "type", "press", "label"].includes(a) &&
      (typeof s.text !== "string" || !s.text || s.text.length > 5000)
    )
      throw Error("Invalid text");
    if (
      s.document !== undefined &&
      (typeof s.document !== "boolean" || a !== "open")
    )
      throw Error("Invalid document reference.");
    if (a === "create_text") {
      if (s.text.includes("\0")) throw Error("Expected plain text.");
      created = true;
    }
    if (a === "open") {
      const name = normalize(s.text);
      if (
        s.document &&
        (!created || folders.includes(name) || process.platform === "win32")
      )
        throw Error("Invalid document reference.");
      if (!folders.includes(name)) installed.require(name);
      s.text = name;
    }
    if (a === "press") {
      const chord = normalizeChord(s.text);
      if (!chord) throw Error("Unsupported shortcut");
      s.text = chord;
    }
    if (a === "scroll" && (!Number.isInteger(s.dy) || Math.abs(s.dy) > 3000))
      throw Error("Invalid scroll amount");
    if (
      a === "record" &&
      (!Number.isInteger(s.seconds) || s.seconds < 1 || s.seconds > 15)
    )
      throw Error("Record 1–15 seconds");
    if (
      ["move", "label", "line", "box", "copy_region"].includes(a) ||
      x != null ||
      y != null
    ) {
      if (![x, y].every((n) => Number.isFinite(n) && n >= 0 && n <= 1000))
        throw Error("Invalid position");
    }
    if (
      ["box", "line", "copy_region"].includes(a) &&
      (![w, h].every((n) => Number.isFinite(n) && n > 0) ||
        x + w > 1000 ||
        y + h > 1000)
    )
      throw Error("Invalid region");
  }
  return steps;
}
module.exports = {
  normalizeChord,
  local,
  LocalCommands,
  folders,
  validate,
  tool,
  maxSteps,
};
