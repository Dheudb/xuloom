const { setTimeout: delay } = require("node:timers/promises");
// Pointer takeover is for a clear human handoff. Small cursor bumps and
// settling noise should not interrupt an otherwise valid visual action.
const takeoverDistance = 120;
// Smart uses the original strict distance during drags and held modifiers.
const limits = {
  autonomous: 5,
  smart: 5,
  sensitive: 5,
  standard: 10,
  controller: 16,
};
function pointerMode(value) {
  if (value === undefined) return "autonomous";
  if (typeof value === "string" && Object.hasOwn(limits, value)) return value;
  return "smart";
}

// Autonomous and Smart share the same input policy. They still differ in
// task continuation and how they handle focus on the command bar.
function usesSmartMovement(mode) {
  const selected = pointerMode(mode);
  return selected === "smart" || selected === "autonomous";
}

const distance = (a, b) => Math.hypot(a.x - b.x, a.y - b.y);

function movedDuringAction(mode, expected, current) {
  return distance(expected, current) > limits[pointerMode(mode)];
}

// Keep the original target across the model wait and execution. Settling a
// bump must never turn the new cursor position into the intended click.
function smartMovement() {
  let previous, started, changed;
  function sample(point, now = performance.now()) {
    if (!previous) {
      previous = sample.origin = point;
      return false;
    }
    const offset = distance(sample.origin, point);
    if (offset >= takeoverDistance) return true;
    if (process.platform === "win32") return false;
    if (sample.pending && now - changed >= 225) {
      sample.pending = false;
      started = undefined;
    }
    // Count the return once. Noise around the starting point must neither
    // extend the quiet period nor join two separate bumps into a takeover.
    if (offset <= limits.smart) {
      if (previous !== sample.origin && sample.pending) changed = now;
      previous = sample.origin;
      started = undefined;
      return false;
    }
    // Keep the last significant sample so slow, deliberate travel adds up.
    if (distance(previous, point) > 2) {
      previous = point;
      started ??= now;
      sample.pending = true;
      changed = now;
      if (now - started >= 300) return true;
    }
    return false;
  }
  sample.pending = false;
  return sample;
}

function watchMovement(mode) {
  if (usesSmartMovement(mode)) return smartMovement();
  const limit = Math.max(6, limits[pointerMode(mode)]);
  let origin, anchor, previous;
  return (point, now = performance.now()) => {
    if (!origin) {
      origin = anchor = point;
      previous = now;
      return false;
    }
    const offset = distance(anchor, point);
    if (offset > limit) return true;
    if (mode === "controller") {
      if (distance(origin, point) > 64) return true;
      const allowance = Math.min(150, Math.max(0, now - previous)) / 40;
      previous = now;
      const fraction = offset ? Math.min(1, allowance / offset) : 0;
      anchor = {
        x: anchor.x + (point.x - anchor.x) * fraction,
        y: anchor.y + (point.y - anchor.y) * fraction,
      };
    }
    return false;
  };
}

const movementPause = "Paused · Pointer moved";
class Takeover extends Error {}

// An unavailable input desktop is recoverable by the user, not by replaying
// a batch against whatever window becomes active next.
class WindowsInputError extends Error {
  constructor(message, win32Error) {
    super(message);
    this.win32Error = win32Error || undefined;
  }
}

class WindowsPointerStalled extends WindowsInputError {
  constructor(cause) {
    super(
      "Paused · The pointer stayed in place. No click was sent. Navigate to the target manually, then resume.",
    );
    this.cause = cause;
    this.recovery =
      "The pointer stayed in place. No click or following input was sent. Inspect the new screenshot. Prefer a visible, focused keyboard navigation path if safe. Do not repeat the failed move or bypass input restrictions. If manual navigation is needed, explain the specific step.";
  }
}

// SendInput can accept an absolute move without the cursor ever following it.
// Wait only for that move, never inject another input while it is pending.
async function settleWindowsMove(error, driver, signal, check) {
  const info = error.nativeDiagnostic;
  if (
    !(error instanceof WindowsInputError) ||
    error.win32Error ||
    !info?.sameForeground ||
    !info.sendInput?.sent ||
    !info.cursorAvailable ||
    !info.before ||
    !info.actual ||
    !info.target
  )
    throw error;
  const same = (a, b) => a.x === b.x && a.y === b.y;
  if (!same(info.before, info.actual)) throw error;
  const deadline = performance.now() + 180;
  for (;;) {
    await delay(15, null, { signal });
    const current = driver.cursorPosition();
    if (driver.active() !== error.foreground) throw error;
    if (same(info.target, current)) {
      return;
    }
    if (!same(info.before, current)) throw new Takeover(movementPause);
    await check();
    if (performance.now() >= deadline) {
      throw new WindowsPointerStalled(error);
    }
  }
}

// Discard the obsolete part of a visual plan, keeping the task and its history.
class Reobserve extends Error {
  constructor(reason = "Display changed") {
    super(
      reason +
        ". Remaining steps skipped. Check the new screenshot and continue without repeating completed input.",
    );
  }
}

const clickPause = "Paused · Mouse click detected";

function watchClicks(driver) {
  if (!driver?.clickCount) return;
  let initial = driver.clickCount();
  return {
    changed: () => driver.clickCount() !== initial,
    acknowledge: () => {
      initial = driver.clickCount();
    },
  };
}

const keyboardPause = "Paused · Keyboard input detected";
function watchKeyboard(driver) {
  if (!driver?.keyCount) return;
  const initial = driver.keyCount();
  return () => driver.keyCount() !== initial && keyboardPause;
}

function inputReason(driver, focused) {
  if (driver.physicalClick?.()) return clickPause;
  if (driver.typing()) return keyboardPause;
  if (focused) return "Paused · Input bar focused";
}

// Both executors use this gate before dispatch. Never sleep while holding
// a button or modifier. An explicit takeover always preempts the grace period.
function actionGuard({
  mode,
  motion,
  point,
  taken,
  checkContext,
  move,
  alignPhysical,
  signal,
  clicks,
}) {
  const smart = usesSmartMovement(mode);
  const autonomous = pointerMode(mode) === "autonomous";
  return async function check(
    target,
    { strict = false, align = false, postedFrom } = {},
  ) {
    if (smart && (!motion?.origin || distance(motion.origin, target))) {
      motion = smartMovement();
      motion(target);
    }
    const landingDeadline = postedFrom && performance.now() + 300;
    let corrected = false,
      deadline;
    for (;;) {
      signal?.throwIfAborted();
      const current = await point();
      signal?.throwIfAborted();
      checkContext?.();
      const reason = taken() || (clicks?.changed() && clickPause);
      if (reason)
        throw new Takeover(
          typeof reason === "string" ? reason : "Paused · You took control",
        );
      // Quartz posts moves asynchronously. Only the unchanged pre-move
      // position can be stale. Always check takeover and cancellation above.
      if (
        !strict &&
        postedFrom &&
        postedFrom.x === current.x &&
        postedFrom.y === current.y &&
        movedDuringAction(mode, target, current)
      ) {
        if (performance.now() >= landingDeadline)
          throw new Takeover(movementPause);
        await delay(10, null, { signal });
        continue;
      }
      postedFrom = undefined;
      if (!smart || strict) {
        if (movedDuringAction(mode, target, current))
          throw new Takeover(movementPause);
        if (align) alignPhysical?.(target);
        return current;
      }
      if (motion(current)) throw new Takeover(movementPause);
      if (corrected) {
        if (distance(target, current)) {
          if (!autonomous)
            throw new Takeover("Paused · The pointer moved off target");
          // Poll for a delayed move without ignoring physical input.
          if (performance.now() >= deadline)
            throw new Reobserve("Pointer did not reach the target");
          await delay(10, null, { signal });
          continue;
        }
        motion = smartMovement();
        motion(target);
        return current;
      }
      if (motion.pending) {
        await delay(20, null, { signal });
        continue;
      }
      if (!align) return current;
      if (alignPhysical) {
        // A physical pixel can round to a neighbouring logical point on Windows.
        alignPhysical(target, current);
        return current;
      }
      if (!distance(target, current)) return current;
      // Wheel events and some platforms' clicks act at the physical pointer.
      // Retry once, then verify the actual position before dispatch.
      corrected = true;
      if (autonomous) deadline = performance.now() + 300;
      await move(target);
      await delay(autonomous ? 10 : 15, null, { signal });
    }
  };
}

class PointerAlignmentError extends Error {
  constructor() {
    super("Could not verify the pointer position.");
  }
}

function alignWindowsPointer(target, screen, driver, mode, settled) {
  // At fractional scaling Electron can report the neighbouring logical
  // coordinate even when GetCursorPos exactly matches SetCursorPos.
  const physical = screen.dipToScreenPoint(target);
  for (let attempt = 0; ; attempt++) {
    const actual = driver.cursorPosition();
    if (actual.x === physical.x && actual.y === physical.y) return;
    // Only the first correction may use a position already cleared by Smart.
    // New movement, including drift after the correction, uses the strict limit.
    const observed = screen.screenToDipPoint(actual);
    const cleared =
      attempt === 0 &&
      usesSmartMovement(mode) &&
      settled &&
      distance(target, settled) < 120 &&
      distance(target, observed) < 120 &&
      distance(observed, settled) < 1.5;
    if (
      driver.typing() ||
      driver.physicalClick() ||
      (!cleared &&
        movedDuringAction(mode, screen.screenToDipPoint(physical), observed))
    )
      throw new Takeover("Paused · You took control");
    if (attempt === 2) throw new PointerAlignmentError();
    driver.move(physical);
  }
}

// Some Windows input sources leave a keypad digit down indefinitely. Only
// carry those digits across an explicit submission, never shortcut modifiers,
// Enter, Esc or navigation keys. Do not re-baseline on each model turn.
function heldKeypadDigits(held) {
  const digits = new Set();
  for (let vk = 0x60; vk <= 0x69; vk++) if (held(vk) < 0) digits.add(vk);
  return digits;
}

function windowsTyping(held, ignored, carried) {
  for (let vk = 8; vk < 223; vk++) {
    if ((vk >= 0xc3 && vk <= 0xda) || ignored?.has(vk)) continue;
    const state = held(vk);
    if (carried?.has(vk)) {
      // A release ends the exception. A fresh press bit can also reveal a
      // release and re-press between polls, but is never required for other keys.
      if (state < 0 && !(state & 1)) continue;
      carried.delete(vk);
    }
    if (state < 0) return true;
  }
  return false;
}

module.exports = {
  WindowsInputError,
  WindowsPointerStalled,
  settleWindowsMove,
  watchKeyboard,
  keyboardPause,
  Reobserve,
  Takeover,
  inputReason,
  clickPause,
  watchClicks,
  movementPause,
  actionGuard,
  pointerMode,
  usesSmartMovement,
  movedDuringAction,
  watchMovement,
  PointerAlignmentError,
  alignWindowsPointer,
  windowsTyping,
  heldKeypadDigits,
};
