const { setTimeout: delay } = require("node:timers/promises");
const {
  actionGuard,
  watchClicks,
  settleWindowsMove,
} = require("../input-guard");
const marks = ["box", "label", "highlight", "arrow", "line", "circle", "clear"];
function sendsInput({ action }) {
  return (
    !marks.includes(action) &&
    !["observe", "display", "inspect", "wait", "sleep"].includes(action)
  );
}
function duration(distance, speed) {
  const time = { fast: 80, balanced: 160, deliberate: 300 }[speed] ?? 160;
  return Math.round(
    Math.min(
      450,
      (time * Math.log2(1 + distance / 32)) / Math.log2(1 + 600 / 32),
    ),
  );
}
const inside = (point, b) =>
  point.x >= b.x &&
  point.y >= b.y &&
  point.x < b.x + b.width &&
  point.y < b.y + b.height;
function normalizedLocation(point, bounds) {
  return {
    x: Math.round((1000 * (point.x - bounds.x)) / bounds.width),
    y: Math.round((1000 * (point.y - bounds.y)) / bounds.height),
  };
}
function location(s, p, b) {
  const axis = (key, size) =>
    s.relative
      ? p[key] + Math.round((s[key] * b[size]) / 1000)
      : b[key] + Math.min(b[size] - 1, Math.round((s[key] * b[size]) / 1000));
  const to = { x: axis("x", "width"), y: axis("y", "height") };
  if (!inside(to, b)) throw Error("Pointer outside selected display.");
  return to;
}
async function execute(steps, ctx, signal, receipt) {
  ctx.validate?.(steps);
  const { driver, bounds, point, mark, approve } = ctx;
  let postedFrom,
    last = ctx.motion?.origin ?? point(),
    down = false;
  const held = new Set();
  const clicks = ctx.clicks ?? watchClicks(driver);
  const inspect = actionGuard({
    clicks,
    mode: ctx.mode,
    motion: ctx.motion,
    point,
    signal,
    alignPhysical: driver.alignPhysical,
    checkContext: () => ctx.checkTarget?.(),
    taken: () => ctx.taken(),
    move: (p) => driver.move(p, false),
  });
  async function check(align = false) {
    do {
      const current = await inspect(last, {
        strict: down || held.size > 0,
        align,
        postedFrom,
      });
      postedFrom = undefined;
      signal.throwIfAborted();
      if (!ctx.hesitating?.()) return current;
      await delay(8, null, { signal });
    } while (true);
  }
  function release() {
    if (down) {
      down = false;
      driver.mouseButton(point(), false);
    }
    for (const k of held) {
      driver.modifier(k, false);
      held.delete(k);
    }
  }
  async function wait(ms) {
    while (ms > 0) {
      const n = Math.min(ms, 40);
      await delay(n, null, { signal });
      await check();
      ms -= n;
    }
  }
  function dispatched(motion = false) {
    if (!ctx.visualTiming) return;
    const now = performance.now();
    ctx.visualTiming.firstInputAt ??= now;
    if (!motion) ctx.visualTiming.firstEffectAt ??= now;
  }
  function keySent() {
    if (ctx.visualTiming) ctx.visualTiming.lastAutoKey = performance.now();
    dispatched();
  }
  async function move(s, smooth) {
    const from = last,
      to = location(s, last, bounds);
    const ms = smooth
      ? duration(Math.hypot(to.x - from.x, to.y - from.y), s.speed || ctx.speed)
      : 0;
    const frames = Math.max(1, Math.ceil(ms / 10));
    for (let i = 1; i <= frames; i++) {
      const previous = await check();
      const u = i / frames,
        t = u * u * (3 - 2 * u);
      const next = {
        x: Math.round(from.x + (to.x - from.x) * t),
        y: Math.round(from.y + (to.y - from.y) * t),
      };
      try {
        driver.move(next, down);
      } catch (error) {
        if (down || held.size || s.deletion) throw error;
        await settleWindowsMove(error, driver, signal, check);
      }
      last = next;
      dispatched(true);
      if (ctx.postedMoves) postedFrom = previous;
      await delay(ms ? ms / frames : 8, null, { signal });
    }
    await check();
  }
  signal.addEventListener("abort", release, { once: true });
  try {
    for (const s of steps) {
      await check();
      ctx.progress?.(s);
      const started = performance.now();
      if (s.deletion) {
        const prior = last;
        if (!(await approve(s.deletion, clicks?.acknowledge)))
          throw Error("Deletion cancelled");
        signal.throwIfAborted();
        last = point();
        const previous = await check();
        if (
          (["click", "double", "right"].includes(s.action) &&
            s.x === undefined) ||
          s.action === "drag"
        ) {
          if (!inside(prior, bounds))
            throw Error("Move to the selected display first.");
          driver.move(prior, false);
          if (ctx.postedMoves) postedFrom = previous;
          last = prior;
          await delay(12, null, { signal });
          await check();
        }
      }

      if (marks.includes(s.action))
        mark({ ...s, endpoints: s.action === "line" });
      else
        switch (s.action) {
          case "move":
            await move(s, true);
            break;
          case "drag": {
            const own = !down;
            if (own) {
              if (!inside(last, bounds))
                throw Error("Move to the selected display first.");
              if (ctx.beforePointer?.(last)) await wait(35);
              await check(true);
              down = true;
              driver.mouseButton(last, true);
              dispatched();
            }
            await move(s, true);
            await check();
            if (own) {
              driver.mouseButton(last, false);
              down = false;
            }
            break;
          }
          case "click":
          case "right":
          case "double":
            if (s.x !== undefined) await move(s, !!ctx.smoothClicks);
            if (!inside(last, bounds))
              throw Error("Move to the selected display first.");
            if (ctx.recheckCenter && !s.relative) {
              await ctx.recheckCenter(
                s.x === undefined ? normalizedLocation(last, bounds) : s,
              );
              await check();
            }
            if (ctx.beforePointer?.(last)) await wait(35);
            await check(true);
            ctx.verifyClick?.();
            if (ctx.visualTiming)
              receipt.clickPoint = [
                Math.round(((last.x - bounds.x) * 1000) / bounds.width),
                Math.round(((last.y - bounds.y) * 1000) / bounds.height),
              ];
            driver.click(
              last,
              s.action === "right" ? "right" : "left",
              s.action === "double" ? 2 : 1,
            );
            dispatched();
            break;
          case "down":
          case "up":
            if (!inside(last, bounds))
              throw Error("Move to the selected display first.");
            if (ctx.beforePointer?.(last)) await wait(35);
            await check(s.action === "down");
            down = s.action === "down";
            driver.mouseButton(last, down);
            dispatched();
            break;
          case "keydown":
            held.add(s.text);
            driver.modifier(s.text, true);
            keySent();
            break;
          case "keyup":
            driver.modifier(s.text, false);
            keySent();
            held.delete(s.text);
            break;
          case "release":
            release();
            break;
          case "scroll":
            if (s.x !== undefined) await move(s, false);
            if (!inside(last, bounds))
              throw Error("Move to the selected display first.");
            if (ctx.beforePointer?.(last)) await wait(35);
            await check(true);
            if (driver.pilotScroll) driver.pilotScroll(s.dy, s.dx);
            else driver.scroll(s.dy, s.dx);
            dispatched();
            break;
          case "press":
          case "hotkey":
            driver.press(s.text);
            keySent();
            break;
          case "paste":
          case "type": {
            const chars = Array.from(s.text);
            for (let i = 0; i < chars.length; i += 60) {
              await check();
              driver.type(chars.slice(i, i + 60).join(""));
              keySent();
              receipt.partialCharacters = Math.min(i + 60, chars.length);
              await delay(36, null, { signal });
            }
            break;
          }
          case "sleep":
          case "observe":
            await wait(s.ms);
            break;
          case "wait": {
            const ms = s.ms - performance.now();
            if (ms > 5000) throw Error("Wait too long.");
            await wait(ms);
            break;
          }
          case "inspect":
          case "display":
            break;
          default:
            throw Error("Invalid desktop action");
        }
      delete receipt.partialCharacters;
      (receipt.durations ??= []).push(Math.round(performance.now() - started));
      receipt.completed++;
      receipt.at = Math.round(performance.now());
      if (
        [
          "click",
          "double",
          "right",
          "press",
          "hotkey",
          "up",
          "drag",
          "scroll",
        ].includes(s.action)
      )
        await wait(s.action === "press" && s.text === "meta" ? 250 : 40);
    }
  } finally {
    signal.removeEventListener("abort", release);
    release();
  }
}
module.exports = { execute, duration, location, sendsInput };
