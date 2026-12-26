const { execFile } = require("node:child_process");

function run(file, args, stdin) {
  return new Promise((resolve, reject) => {
    const child = execFile(
      file,
      args,
      { encoding: "buffer", timeout: 6000, maxBuffer: 48 * 1024 * 1024 },
      (error, out) => {
        if (error)
          return reject(
            Error(
              error.code === "ENOENT"
                ? "Install " + file + " to use this command."
                : file + " failed. Check your desktop session and permissions.",
            ),
          );
        resolve(out);
      },
    );
    child.stdin.on("error", () => {});
    child.stdin.end(stdin);
  });
}
const symbols = {
  enter: "Return",
  tab: "Tab",
  backspace: "BackSpace",
  space: "space",
  escape: "Escape",
  delete: "Delete",
  home: "Home",
  end: "End",
  left: "Left",
  up: "Up",
  down: "Down",
  right: "Right",
  pageup: "Prior",
  pagedown: "Next",
  "-": "minus",
  "=": "equal",
  ",": "comma",
  ".": "period",
  "/": "slash",
  "[": "bracketleft",
  "]": "bracketright",
};
const modifiers = {
  ctrl: "ctrl",
  primary: "ctrl",
  alt: "alt",
  shift: "shift",
  meta: "super",
};
function chord(value) {
  const parts = value
    .toLowerCase()
    .split("+")
    .map((s) => s.trim());
  const key = parts.pop();
  if (
    parts.length > 4 ||
    parts.some((k) => !Object.hasOwn(modifiers, k)) ||
    (!/^[a-z0-9]$/.test(key) && !Object.hasOwn(symbols, key))
  )
    throw Error("Unsupported shortcut");
  return { mods: parts.map((k) => modifiers[k]), key: symbols[key] || key };
}
function linux(env = process.env, exec = run) {
  const hypr = Boolean(env.HYPRLAND_INSTANCE_SIGNATURE);
  function supported() {
    if (!hypr && env.WAYLAND_DISPLAY)
      throw Error("Input requires Hyprland or an X11 session.");
  }
  async function dispatch(expr) {
    const output = await exec("hyprctl", ["dispatch", expr]);
    if (output.toString().trim() !== "ok")
      throw Error("Hyprland rejected the action. Check your Hyprland version.");
  }
  return {
    hypr,
    typing: () => false,
    async release() {
      if (hypr) await dispatch("hl.dsp.focus({ last = true })");
    },
    async cursor() {
      const { x, y } = JSON.parse(await exec("hyprctl", ["-j", "cursorpos"]));
      if (!Number.isFinite(x) || !Number.isFinite(y))
        throw Error("Cannot read the Hyprland pointer.");
      return { x, y };
    },
    async monitor() {
      const monitors = JSON.parse(await exec("hyprctl", ["-j", "monitors"]));
      if (monitors.length !== 1)
        throw Error(
          "Hyprland control currently requires a single active output.",
        );
      const { x, y, width, height, scale, transform, name } = monitors[0];
      const rotated = transform % 2 === 1;
      return {
        name,
        x,
        y,
        width: Math.round((rotated ? height : width) / scale),
        height: Math.round((rotated ? width : height) / scale),
      };
    },
    async screenshot(output) {
      return exec("grim", ["-o", output, "-t", "png", "-l", "1", "-"]);
    },
    async move({ x, y }) {
      supported();
      if (!Number.isSafeInteger(x) || !Number.isSafeInteger(y))
        throw Error("Invalid pointer coordinates.");
      if (hypr)
        return dispatch("hl.dsp.cursor.move({ x = " + x + ", y = " + y + " })");
      await exec("xdotool", ["mousemove", String(x), String(y)]);
    },
    async click(_, button, count) {
      supported();
      if (hypr) {
        for (let i = 0; i < count; i++)
          await exec("wlrctl", ["pointer", "click", button]);
      } else
        await exec("xdotool", [
          "click",
          "--repeat",
          String(count),
          button === "right" ? "3" : "1",
        ]);
    },
    async scroll(dy) {
      supported();
      if (!dy) return;
      const steps = Math.sign(dy) * Math.max(1, Math.round(Math.abs(dy) / 100));
      if (hypr) await exec("wlrctl", ["pointer", "scroll", String(steps), "0"]);
      else
        await exec("xdotool", [
          "click",
          "--repeat",
          String(Math.abs(steps)),
          "--delay",
          "12",
          dy > 0 ? "5" : "4",
        ]);
    },
    async press(value) {
      supported();
      const { mods, key } = chord(value);
      if (hypr) {
        const wtypeMods = mods.map((m) => (m === "super" ? "logo" : m));
        await exec("wtype", [
          ...wtypeMods.flatMap((m) => ["-M", m]),
          "-k",
          key,
          ...wtypeMods.reverse().flatMap((m) => ["-m", m]),
        ]);
      } else
        await exec("xdotool", [
          "key",
          "--clearmodifiers",
          [...mods, key].join("+"),
        ]);
    },
    async type(text) {
      supported();
      if (hypr) await exec("wtype", ["-"], text);
      else await exec("xdotool", ["type", "--delay", "0", "--file", "-"], text);
    },
  };
}
module.exports = { linux, chord };
