const { execFile } = require("node:child_process");

const helper = String.raw`
import dbus, hashlib, json, os, re, sys
from collections import deque
from Xlib import Xatom, display

ACCESSIBLE = 'org.a11y.atspi.Accessible'
COMPONENT = 'org.a11y.atspi.Component'
ACTION = 'org.a11y.atspi.Action'
REGISTRY = ('org.a11y.atspi.Registry', '/org/a11y/atspi/accessible/root')
ROLES = {7: 'checkbox', 35: 'menuitem', 37: 'tab', 43: 'button',
         44: 'radio', 88: 'link', 130: 'switch'}
WINDOWS = {16, 23, 69}
INPUTS = {11, 40, 51, 52, 61, 79}
ACTIVE = 1 << 1
VISIBLE = (1 << 25) | (1 << 30)
ENABLED = (1 << 8) | (1 << 24)
EXCLUDED = (1 << 6) | (1 << 7) | (1 << 15) | (1 << 27)
PRIVATE = re.compile(r'@|://|www\.|(?:\d[ -]?){6}|[\w+=/-]{24}|\b(?:sk-|gh[pousr]_|xox[baprs]-)|'
                     r'\b(?:bearer|otp|password|passcode|secret|token|api[ _-]?key|verification code)\b', re.I)

def identity(*parts):
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:32]

def xproperty(win, name, kind):
    prop = win.get_property(x.intern_atom(name, only_if_exists=True), kind, 0, 1)
    return prop.value[0]

def focused():
    wid = xproperty(root, '_NET_ACTIVE_WINDOW', Xatom.WINDOW)
    win = x.create_resource_object('window', wid)
    pid = xproperty(win, '_NET_WM_PID', Xatom.CARDINAL)
    if pid <= 1 or pid == os.getppid() or any('anydive' in s.casefold() for s in win.get_wm_class() or ()):
        return None
    focus = x.get_input_focus().focus
    for _ in range(8):
        if focus == win:
            return (wid, pid)
        if not focus or focus == root:
            break
        focus = focus.query_tree().parent
    return None

def unobstructed(wid, cx, cy):
    top = root
    for _ in range(8):
        top = top.translate_coords(root, cx, cy).child
        if not top:
            break
        if top.id == wid:
            return True
    return False

def call(obj, method, signature='', *args, interface=ACCESSIBLE):
    return bus.call_blocking(*obj, interface, method, signature, args, timeout=0.15)

def prop(obj, name, interface=ACCESSIBLE):
    return call(obj, 'Get', 'ss', interface, name, interface='org.freedesktop.DBus.Properties')

def state(obj):
    bits = call(obj, 'GetState')[0]
    return bits if bits & VISIBLE == VISIBLE and not bits & EXCLUDED else 0

def children(obj):
    items = call(obj, 'GetChildren')
    if len(items) > 512:
        raise ValueError()
    return items

def active_window(pid):
    windows = []
    for app in children(REGISTRY):
        if not app[0].startswith(':'):
            continue
        owner = bus.call_blocking('org.freedesktop.DBus', '/org/freedesktop/DBus',
                                  'org.freedesktop.DBus', 'GetConnectionUnixProcessID',
                                  's', (app[0],), timeout=0.15)
        if owner != pid:
            continue
        if 'anydive' in prop(app, 'Name').casefold():
            return None
        for win in children(app):
            if win[0] == app[0] and state(win) & ACTIVE and call(win, 'GetRole') in WINDOWS:
                windows.append(win)
    return windows[0] if len(windows) == 1 else None

def extents(obj):
    return call(obj, 'GetExtents', 'u', 0, interface=COMPONENT)

def hit(win, target):
    cx = target['x'] + target['width'] // 2
    cy = target['y'] + target['height'] // 2
    obj = win
    for _ in range(32):
        child = call(obj, 'GetAccessibleAtPoint', 'iiu', cx, cy, 0, interface=COMPONENT)
        if child[0] != win[0] or child == obj or child[1] == '/org/a11y/atspi/null':
            break
        if identity(child) == target['id']:
            return child
        if not state(child) or call(child, 'GetRole') in INPUTS | WINDOWS:
            break
        obj = child
    return None

def describe(obj, role, bits, frame, wid):
    if role not in ROLES or bits & ENABLED != ENABLED:
        return None
    left, top, width, height = extents(obj)
    fx, fy, fw, fh = frame
    if not (0 < width and 0 < height and max(0, fx) <= left and max(0, fy) <= top
            and left + width <= min(screen.width_in_pixels, fx + fw)
            and top + height <= min(screen.height_in_pixels, fy + fh)
            and unobstructed(wid, left + width // 2, top + height // 2)):
        return None
    name = prop(obj, 'Name')
    if not (0 < len(name) <= 96 and name.strip() and name.isprintable()) or PRIVATE.search(name):
        return None
    return dict(id=identity(obj), role=ROLES[role], name=name,
                x=left, y=top, width=width, height=height)

def snapshot(win, frame, wid):
    controls = []
    pending = deque([(win, 0)])
    seen = set()
    while pending and len(controls) < 64:
        obj, depth = pending.popleft()
        if obj in seen:
            continue
        seen.add(obj)
        bits = state(obj)
        if not bits:
            continue
        role = call(obj, 'GetRole')
        if role in INPUTS or (role in WINDOWS and obj != win):
            continue
        control = describe(obj, role, bits, frame, wid)
        if control and hit(win, control) == obj:
            controls.append(control)
        room = 256 - len(seen) - len(pending)
        if depth < 32 and room > 0:
            for child in children(obj)[:room]:
                if child[0] == win[0]:
                    pending.append((child, depth + 1))
    return controls

def verify(win, frame, owner, target, press):
    obj = hit(win, target)
    if not obj:
        return False
    role = call(obj, 'GetRole')
    if role == 43:
        if prop(obj, 'NActions', ACTION) != 1:
            return False
        if call(obj, 'GetName', 'i', 0, interface=ACTION).casefold() not in ('click', 'press', 'activate'):
            return False
    elif press:
        return False
    if describe(obj, role, state(obj), frame, owner[0]) != target:
        return False
    if not state(win) & ACTIVE or focused() != owner:
        return False
    return not press or bool(call(obj, 'DoAction', 'i', 0, interface=ACTION))

def main(request):
    global x, root, screen, bus
    x = display.Display()
    screen = x.screen()
    root = screen.root
    owner = focused()
    if not owner:
        return None
    address = dbus.SessionBus().call_blocking('org.a11y.Bus', '/org/a11y/bus',
              'org.a11y.Bus', 'GetAddress', '', (), timeout=0.15)
    bus = dbus.bus.BusConnection(address)
    win = active_window(owner[1])
    if not win:
        return None
    token, frame = identity(owner, win), extents(win)
    if request['op'] == 'snapshot':
        controls = snapshot(win, frame, owner[0])
        if state(win) & ACTIVE and focused() == owner:
            return dict(window=token, controls=controls)
        return None
    if token != request['window']:
        return False
    return verify(win, frame, owner, request['control'], request['op'] == 'press')

print(json.dumps(main(json.load(sys.stdin))))
`;

const token = (value) =>
  typeof value === "string" && /^[0-9a-f]{32}$/.test(value);

function createAdapter({
  platform = process.platform,
  env = process.env,
  exec = execFile,
} = {}) {
  const {
    DISPLAY,
    XAUTHORITY,
    HOME,
    DBUS_SESSION_BUS_ADDRESS,
    XDG_RUNTIME_DIR,
  } = env;
  const supported =
    platform === "linux" &&
    DISPLAY &&
    DBUS_SESSION_BUS_ADDRESS &&
    !env.WAYLAND_DISPLAY &&
    !env.HYPRLAND_INSTANCE_SIGNATURE &&
    (!env.XDG_SESSION_TYPE || env.XDG_SESSION_TYPE === "x11");

  async function run(request, signal) {
    if (!supported || signal?.aborted) return null;
    try {
      const output = await new Promise((resolve, reject) => {
        const child = exec(
          "/usr/bin/python3",
          ["-I", "-B", "-c", helper],
          {
            env: {
              DISPLAY,
              XAUTHORITY,
              HOME,
              DBUS_SESSION_BUS_ADDRESS,
              XDG_RUNTIME_DIR,
            },
            timeout: 1000,
            killSignal: "SIGKILL",
            maxBuffer: 256 * 1024,
            signal,
          },
          (error, out) => (error ? reject(error) : resolve(out)),
        );
        child.stdin.on("error", () => {});
        child.stdin.end(JSON.stringify(request));
      });
      if (signal?.aborted) return null;
      const reply = JSON.parse(output);
      if (
        request.op === "snapshot" &&
        (!token(reply?.window) || !Array.isArray(reply.controls))
      )
        return null;
      return reply;
    } catch {
      return null;
    }
  }

  async function check(op, target) {
    const { window, control, signal } = target ?? {};
    if (!control || !token(window)) return false;
    const { id, role, name, x, y, width, height } = control;
    if (
      !token(id) ||
      typeof role !== "string" ||
      typeof name !== "string" ||
      name.length > 96 ||
      ![x, y, width, height].every(Number.isSafeInteger) ||
      width <= 0 ||
      height <= 0 ||
      (op === "press" && role !== "button")
    )
      return false;
    const expected = { id, role, name, x, y, width, height };
    return (await run({ op, window, control: expected }, signal)) === true;
  }

  return {
    snapshot: ({ signal } = {}) => run({ op: "snapshot" }, signal),
    matches: (target) => check("matches", target),
    press: (target) => check("press", target),
  };
}

module.exports = { createAdapter, ...createAdapter() };
