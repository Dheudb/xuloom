const { accessSync, constants } = require("node:fs");
const path = require("node:path");
function available(file) {
  return (process.env.PATH || "").split(path.delimiter).some((dir) => {
    if (!dir) return false;
    try {
      accessSync(path.join(dir, file), constants.X_OK);
      return true;
    } catch {
      return false;
    }
  });
}
function permissions(
  platform,
  system,
  hypr,
  env = process.env,
  has = available,
) {
  if (platform === "darwin") {
    const mic = system.getMediaAccessStatus("microphone");
    const screen = system.getMediaAccessStatus("screen");
    return {
      input: system.isTrustedAccessibilityClient(false) ? "ready" : "allow",
      screen:
        screen === "granted"
          ? "ready"
          : screen === "restricted"
            ? "restricted"
            : screen === "denied"
              ? "settings"
              : "allow",
      mic:
        mic === "granted"
          ? "ready"
          : mic === "denied"
            ? "settings"
            : mic === "restricted"
              ? "restricted"
              : "allow",
      detail: "Allow Accessibility to click and type.",
    };
  }
  if (platform === "win32")
    return {
      input: "ready",
      screen: "test",
      mic: "test",
      detail: "Standard apps only. Windows protects elevated windows.",
    };
  const missing = (hypr ? ["hyprctl", "wtype", "wlrctl"] : ["xdotool"]).filter(
    (bin) => !has(bin),
  );
  const unsupported = env.WAYLAND_DISPLAY && !hypr;
  return {
    input: unsupported || missing.length ? "help" : "ready",
    screen: hypr && !has("grim") ? "help" : "test",
    mic: "test",
    detail: unsupported
      ? "Use Hyprland or an X11 session."
      : missing.length
        ? "Install " + missing.join(", ") + " and recheck."
        : hypr
          ? "Hyprland tools found. Use one display."
          : "X11 input via xdotool.",
    screenDetail:
      hypr && !has("grim") ? "Install grim to capture your display." : null,
  };
}
async function requestMicrophone(system, openSettings) {
  const status = system.getMediaAccessStatus("microphone");
  if (status === "granted") return;
  if (status === "restricted")
    throw Error("Microphone access is restricted by this Mac’s policy.");
  if (status !== "denied" && (await system.askForMediaAccess("microphone")))
    return;
  if (status === "denied" && openSettings) await openSettings();
  throw Error(
    "Turn on AnyDive in System Settings → Privacy & Security → Microphone. Then quit and reopen AnyDive.",
  );
}
async function requestMacDesktop(action, system, requestScreen, openSettings) {
  const input = action === "input" || action === "desktop";
  const screen = action === "screen" || action === "desktop";
  if (!input && !screen) throw Error("Unknown desktop permission.");
  if (input && !system.isTrustedAccessibilityClient(false)) {
    system.isTrustedAccessibilityClient(true);
  }
  if (screen) {
    const state = system.getMediaAccessStatus("screen");
    if (state !== "granted" && state !== "restricted") requestScreen();
  }
  if (input && !system.isTrustedAccessibilityClient(false)) {
    await openSettings(
      "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility",
    );
  } else if (
    screen &&
    !["granted", "restricted"].includes(system.getMediaAccessStatus("screen"))
  ) {
    await openSettings(
      "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture",
    );
  }
}
module.exports = { permissions, requestMicrophone, requestMacDesktop };
