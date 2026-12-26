const ffi = require("koffi");
const {
  windowsTyping,
  heldKeypadDigits,
  WindowsInputError,
} = require("./input-guard");
const mac = process.platform === "darwin";
const keys = {
  enter: [36, 13],
  tab: [48, 9],
  space: [49, 32],
  escape: [53, 27],
  backspace: [51, 8],
  delete: [117, 46],
  left: [123, 37],
  right: [124, 39],
  down: [125, 40],
  up: [126, 38],
  home: [115, 36],
  end: [119, 35],
  pageup: [116, 33],
  pagedown: [121, 34],
  primary: [55, 17],
  ctrl: [59, 17],
  shift: [56, 16],
  alt: [58, 18],
  meta: [55, 91],
  "-": [27, 189],
  "=": [24, 187],
  ",": [43, 188],
  ".": [47, 190],
  "/": [44, 191],
  "[": [33, 219],
  "]": [30, 221],
};
[
  0, 11, 8, 2, 14, 3, 5, 4, 34, 38, 40, 37, 46, 45, 31, 35, 12, 15, 1, 17, 32,
  9, 13, 7, 16, 6,
].forEach((code, i) => (keys[String.fromCharCode(97 + i)] = [code, 65 + i]));
[29, 18, 19, 20, 21, 23, 22, 26, 28, 25].forEach(
  (code, i) => (keys[i] = [code, 48 + i]),
);

function foregroundProcess() {
  const objc = ffi.load("/usr/lib/libobjc.A.dylib");
  const getClass = objc.func("void *objc_getClass(const char *)");
  const selector = objc.func("void *sel_registerName(const char *)");
  const object = objc.func("void *objc_msgSend(void *, void *)");
  const integer = objc.func("int objc_msgSend(void *, void *)");
  const workspace = object(
    getClass("NSWorkspace"),
    selector("sharedWorkspace"),
  );
  const front = selector("frontmostApplication");
  const pid = selector("processIdentifier");
  return () => {
    const app = object(workspace, front);
    const target = app && integer(app, pid);
    if (!(target > 0) || target === process.pid)
      throw Error("No foreground app to receive Escape.");
    return target;
  };
}

function quartz() {
  const lib = ffi.load(
    "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices",
  );
  const point = ffi.struct("AnyDivePoint", { x: "double", y: "double" });
  const mouse = lib.func("CGEventCreateMouseEvent", "void *", [
    "void *",
    "int",
    point,
    "int",
  ]);
  // wheel1 is a fixed argument on arm64. A variadic declaration before
  // wheel1 puts the intended vertical delta into the horizontal slot.
  const wheel = lib.func(
    "void *CGEventCreateScrollWheelEvent2(void *, int, uint32_t, int32_t, int32_t, int32_t)",
  );
  function pilotScroll(dy, dx = 0) {
    // Pilot and Quartz both use positive Y for up. DX is positive right.
    const event = wheel(null, 0, 2, dy, -dx, 0);
    if (!event) throw Error("Could not create a scroll event.");
    emit(event);
  }
  const keyboard = lib.func(
    "void *CGEventCreateKeyboardEvent(void *, uint16_t, bool)",
  );
  const unicode = lib.func(
    "void CGEventKeyboardSetUnicodeString(void *, unsigned long, const void *)",
  );
  const flags = lib.func("void CGEventSetFlags(void *, uint64_t)");
  const field = lib.func(
    "void CGEventSetIntegerValueField(void *, int, int64_t)",
  );
  const post = lib.func("void CGEventPost(int, void *)");
  const postToPid = lib.func("void CGEventPostToPid(int, void *)");
  const release = lib.func("void CFRelease(void *)");
  const idle = lib.func(
    "double CGEventSourceSecondsSinceLastEventType(int, uint32_t)",
  );
  const count = lib.func(
    "uint32_t CGEventSourceCounterForEventType(int, uint32_t)",
  );
  const sessionTap = 1;
  const emit = (e, pid, tap = 0) => {
    try {
      if (pid === undefined) post(tap, e);
      else postToPid(pid, e);
    } finally {
      release(e);
    }
  };
  function pointer(type, p, button) {
    const e = mouse(null, type, p, button);
    flags(e, heldMask());
    return e;
  }
  return {
    requestScreen: () => lib.func("bool CGRequestScreenCaptureAccess(void)")(),
    // Observe HID independently from our session-level key events. Never
    // mask a real key merely because our own shortcut just finished.
    typing: () => idle(1, 10) < 0.032,
    keyCount: () => count(1, 10),
    keyAgeMs: () => Math.round(idle(1, 10) * 1000),
    // HID left/right button downs persist across polling gaps. Our generated
    // pointer events enter downstream at the session tap.
    clickCount: () => count(1, 1) + count(1, 3),
    physicalClick: () => Math.min(idle(1, 1), idle(1, 3)) < 0.035,
    move: (p, dragging = false) =>
      emit(pointer(dragging ? 6 : 5, p, 0), undefined, sessionTap),
    mouseButton: (p, down) =>
      emit(pointer(down ? 1 : 2, p, 0), undefined, sessionTap),
    click(p, button, count) {
      const right = button === "right";
      for (let i = 1; i <= count; i++)
        for (const type of right ? [3, 4] : [1, 2]) {
          const e = pointer(type, p, +right);
          field(e, 1, i);
          emit(e, undefined, sessionTap);
        }
    },
    pilotScroll,
    // Local shortcuts and the non-Pilot action API use positive Y for down.
    scroll: (dy, dx) => pilotScroll(-dy, dx),
    escapeTarget: foregroundProcess(),
    key(code, down, mask, pid) {
      const e = keyboard(null, code, down);
      flags(e, mask);
      emit(e, pid, sessionTap);
    },
    type(value) {
      for (const chunk of value.match(/.{1,12}/gsu) || []) {
        for (const down of [true, false]) {
          const e = keyboard(null, 0, down);
          flags(e, 0);
          unicode(e, chunk.length, Buffer.from(chunk, "utf16le"));
          emit(e, undefined, sessionTap);
        }
      }
    },
  };
}
function windows() {
  const lib = ffi.load("user32.dll");
  const kernel = ffi.load("kernel32.dll");
  const clearError = kernel.func("void SetLastError(uint32_t)");
  const lastError = kernel.func("uint32_t GetLastError(void)");
  const available = lib.func("int GetCursorPos(void *)");
  const cursor = Buffer.alloc(8);
  const inputAvailable = () => !!available(cursor);
  function requireDesktop() {
    clearError(0);
    if (!inputAvailable())
      throw new WindowsInputError(
        "Windows desktop input is unavailable. Return to the desktop and try again.",
        lastError(),
      );
  }
  const move = lib.func("int SetCursorPos(int, int)");
  const send = lib.func("uint32_t SendInput(uint32_t, const void *, int)");
  const metric = lib.func("int GetSystemMetrics(int)");
  const active = lib.func("void *GetForegroundWindow()");
  const focus = lib.func("int SetForegroundWindow(void *)");
  const held = lib.func("int16_t GetAsyncKeyState(int)");
  const injected = new Set();
  let carried;
  let dragging = false;
  const extended = new Set([33, 34, 35, 36, 37, 38, 39, 40, 46, 91]);
  // INPUT uses a pointer-aligned union on x64 and ARM64.
  const size = process.arch === "ia32" ? 28 : 40;
  const offset = size === 28 ? 4 : 8;
  function mouse(flags, data = 0) {
    const b = Buffer.alloc(size);
    b.writeUInt32LE(data >>> 0, offset + 8);
    b.writeUInt32LE(flags, offset + 12);
    if (!send(1, b, size))
      throw new WindowsInputError("Windows blocked input to this window.");
  }
  function absoluteMove(p) {
    const left = metric(76),
      top = metric(77),
      width = metric(78),
      height = metric(79);
    if (!(width > 1 && height > 1))
      return { sent: false, sendError: 0, left, top, width, height };
    const b = Buffer.alloc(size),
      x = Math.max(
        0,
        Math.min(65535, Math.round(((p.x - left) * 65535) / (width - 1))),
      ),
      y = Math.max(
        0,
        Math.min(65535, Math.round(((p.y - top) * 65535) / (height - 1))),
      );
    b.writeUInt32LE(0, 0);
    b.writeInt32LE(x, offset);
    b.writeInt32LE(y, offset + 4);
    b.writeUInt32LE(0x8001 | 0x4000, offset + 12);
    clearError(0);
    const count = send(1, b, size);
    return {
      sent: count === 1,
      sentCount: count,
      sendError: lastError(),
      left,
      top,
      width,
      height,
    };
  }
  function key(code, down, unicode = false) {
    if (down) requireDesktop();
    const b = Buffer.alloc(size);
    b.writeUInt32LE(1);
    b.writeUInt16LE(code, unicode ? offset + 2 : offset);
    b.writeUInt32LE(
      (unicode ? 4 : extended.has(code) ? 1 : 0) | (down ? 0 : 2),
      offset + 4,
    );
    if (!send(1, b, size))
      throw new WindowsInputError("Windows blocked input to this window.");
    if (!unicode) {
      // Windows reports both a generic and a side-specific modifier as down.
      const side = { 16: 160, 17: 162, 18: 164 }[code];
      for (const vk of side ? [code, side] : [code])
        if (down) injected.add(vk);
        else injected.delete(vk);
    }
  }
  return {
    active,
    focus,
    isForeground(handle) {
      // A focus transfer can briefly leave Windows without a foreground HWND.
      // Let the caller fall back to Electron if either handle is unavailable.
      if (!Buffer.isBuffer(handle) || ![4, 8].includes(handle.length)) return;
      const target =
        handle.length === 8
          ? handle.readBigUInt64LE()
          : BigInt(handle.readUInt32LE());
      const current = active();
      if (current && target) return BigInt(current) === target;
    },
    inputAvailable,
    cursorPosition() {
      requireDesktop();
      return { x: cursor.readInt32LE(0), y: cursor.readInt32LE(4) };
    },
    beginKeyboardWatch() {
      carried = heldKeypadDigits(held);
    },
    endKeyboardWatch() {
      carried = undefined;
    },
    typing: () => windowsTyping(held, injected, carried),
    physicalClick: () =>
      (!dragging && held(1) < 0) || held(2) < 0 || held(4) < 0,
    mouseButton(p, down) {
      if (down) requireDesktop();
      mouse(down ? 2 : 4);
      dragging = down;
    },
    move: (p) => {
      requireDesktop();
      const before = { x: cursor.readInt32LE(0), y: cursor.readInt32LE(4) };
      if (before.x === p.x && before.y === p.y) return;
      const foreground = active();
      const attempts = [];
      for (let attempt = 0; attempt < 3; attempt++) {
        clearError(0);
        const moved = move(p.x, p.y);
        const code = lastError();
        attempts.push({ moved: !!moved, error: code });
        if (moved) return;
      }
      // SetCursorPos can be rejected by a transient desktop hook even though
      // the same interactive desktop still accepts injected absolute input.
      // Verify the fallback landed before reporting a hard failure.
      const fallback = absoluteMove(p);
      const available = inputAvailable();
      const actual = available
        ? { x: cursor.readInt32LE(0), y: cursor.readInt32LE(4) }
        : undefined;
      if (fallback.sent && available && actual.x === p.x && actual.y === p.y)
        return;
      const code = attempts.find((a) => a.error)?.error || fallback.sendError;
      const error = new WindowsInputError(
        "Paused · Windows could not move the pointer. Return to the desktop, check the active window and resume.",
        code,
      );
      error.foreground = foreground;
      error.nativeDiagnostic = {
        before,
        sameForeground: !!foreground && active() === foreground,
        target: { x: p.x, y: p.y },
        setCursorPos: attempts,
        sendInput: {
          sent: fallback.sent,
          sentCount: fallback.sentCount,
          error: fallback.sendError,
        },
        virtualDesktop: {
          left: fallback.left,
          top: fallback.top,
          width: fallback.width,
          height: fallback.height,
        },
        cursorAvailable: available,
        actual,
      };
      throw error;
    },
    click(p, button, count) {
      requireDesktop();
      const flag = button === "right" ? 8 : 2;
      for (let i = 0; i < count; i++) {
        mouse(flag);
        mouse(flag * 2);
      }
    },
    scroll(dy, dx = 0) {
      requireDesktop();
      if (dy) mouse(2048, -dy);
      if (dx) mouse(4096, dx);
    },
    key: (code, down) => key(code, down),
    type(value) {
      for (let i = 0; i < value.length; i++)
        for (const down of [true, false]) key(value.charCodeAt(i), down, true);
    },
  };
}
const driver = mac ? quartz() : windows();
const modifiers = {
  primary: 1 << 20,
  meta: 1 << 20,
  shift: 1 << 17,
  ctrl: 1 << 18,
  alt: 1 << 19,
};
const pressed = new Set();
const heldMask = () =>
  [...pressed].reduce((mask, key) => mask | modifiers[key], 0);
driver.modifier = (name, down) => {
  if (!Object.hasOwn(modifiers, name)) throw Error("Unsupported modifier");
  if (down) pressed.add(name);
  else pressed.delete(name);
  driver.key(keys[name][mac ? 0 : 1], down, heldMask());
};
driver.press = (value) => {
  const chord = value
    .toLowerCase()
    .split("+")
    .map((s) => s.trim());
  if (
    chord.length > 5 ||
    chord.some(
      (k, i) =>
        !Object.hasOwn(keys, k) ||
        (i < chord.length - 1 && !Object.hasOwn(modifiers, k)),
    )
  )
    throw Error("Unsupported shortcut");
  const pid =
    mac && chord.length === 1 && chord[0] === "escape"
      ? driver.escapeTarget()
      : undefined;
  let mask = heldMask();
  const held = [];
  try {
    for (const k of chord) {
      if (pressed.has(k) || (k === "primary" && pressed.has("meta"))) continue;
      mask |= modifiers[k] || 0;
      driver.key(keys[k][mac ? 0 : 1], true, mask, pid);
      held.unshift(k);
    }
  } finally {
    for (const k of held) {
      mask &= ~(modifiers[k] || 0);
      driver.key(keys[k][mac ? 0 : 1], false, mask, pid);
    }
  }
};
module.exports = driver;
