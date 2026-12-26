// Only publish known modifier + key combinations. Never pass preference
// strings, file paths, app lists or active-window metadata to the model.
const { execFileSync } = require("node:child_process");
const path = require("node:path");
const os = require("node:os");
const keys = {
  0: "a",
  1: "s",
  2: "d",
  3: "f",
  4: "h",
  5: "g",
  6: "z",
  7: "x",
  8: "c",
  9: "v",
  11: "b",
  12: "q",
  13: "w",
  14: "e",
  15: "r",
  16: "y",
  17: "t",
  18: "1",
  19: "2",
  20: "3",
  21: "4",
  22: "6",
  23: "5",
  25: "9",
  26: "7",
  28: "8",
  29: "0",
  31: "o",
  32: "u",
  34: "i",
  35: "p",
  36: "return",
  37: "l",
  38: "j",
  40: "k",
  45: "n",
  46: "m",
  48: "tab",
  49: "space",
  53: "esc",
};
const flags = { ctrl: 262144, alt: 524288, shift: 131072, cmd: 1048576 };
function systemKey(entry) {
  if (entry?.enabled === false || entry?.enabled === 0) return "disabled";
  if (!entry?.enabled || !Array.isArray(entry.value?.parameters)) return;
  const [, key, mask] = entry.value?.parameters || [];
  if (
    !Number.isSafeInteger(key) ||
    !keys[key] ||
    !Number.isSafeInteger(mask) ||
    mask <= 0 ||
    mask > 0x1e0000 ||
    mask & ~0x1e0000
  )
    return;
  return [...Object.keys(flags).filter((k) => mask & flags[k]), keys[key]].join(
    "+",
  );
}
function raycastKey(value) {
  if (
    typeof value !== "string" ||
    !/^(?:(?:Command|Option|Control|Shift)-){1,4}\d{1,3}$/.test(value)
  )
    return;
  const parts = value.split("-"),
    key = keys[Number(parts.pop())];
  if (!key || new Set(parts).size !== parts.length) return;
  const map = {
    Command: "cmd",
    Option: "alt",
    Control: "ctrl",
    Shift: "shift",
  };
  return [...parts.map((x) => map[x]), key].join("+");
}
function shortcutHint(symbolic, raycast, registered) {
  const values = {
    Spotlight: systemKey(symbolic?.[64]),
    Raycast: raycastKey(raycast),
    "input source": systemKey(symbolic?.[60]),
    AnyDive:
      registered === "Ctrl + Space"
        ? "ctrl+space"
        : registered === "Alt + Space"
          ? "alt+space"
          : undefined,
  };
  if (values.AnyDive === values["input source"]) delete values["input source"];
  const items = Object.entries(values)
    .filter(([, v]) => v)
    .map(([k, v]) => k + "=" + v + (k === "AnyDive" ? " (reserved)" : ""));
  return items.length
    ? "Configured Mac shortcuts (alt = Option): " + items.join(", ") + "."
    : "";
}
function readPreference(domain, key) {
  try {
    const raw = domain === "com.raycast.macos";
    const answer = execFileSync(
      "/usr/bin/plutil",
      [
        "-extract",
        key,
        raw ? "raw" : "json",
        "-o",
        "-",
        path.join(os.homedir(), "Library/Preferences", domain + ".plist"),
      ],
      { encoding: "utf8", timeout: 500, stdio: ["ignore", "pipe", "ignore"] },
    );
    return raw ? answer.trim() : JSON.parse(answer);
  } catch {
    return undefined;
  }
}
function macShortcuts(registered) {
  return shortcutHint(
    readPreference("com.apple.symbolichotkeys", "AppleSymbolicHotKeys"),
    readPreference("com.raycast.macos", "raycastGlobalHotkey"),
    registered,
  );
}
module.exports = { macShortcuts, shortcutHint };
