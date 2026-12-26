const { setTimeout: wait } = require("node:timers/promises");
const { controlMap, hints, hit, pointTarget, findLabel } = require("./map");

const { diffScore } = require("../freefall/change");
const uncertain =
  "No visible change. Inspect the next image. Do not repeat this input or assume it worked.";
const changed =
  "The screen changed. Check the result in the new image before continuing.";
const safeKey =
  /^(?:tab|shift\+tab|escape|left|right|up|down|home|end|pageup|pagedown|primary\+[lfta=\-1-9]|ctrl\+(?:shift\+)?tab)$/i;

function centerButton(step, item) {
  return (
    step.action === "click" &&
    item?.role === "button" &&
    Math.abs(step.x - item.x) <= 1 &&
    Math.abs(step.y - item.y) <= 1
  );
}
function needsReview(step) {
  if (step.action.includes("click")) return true;
  if (step.action === "press") return !safeKey.test(step.text);
  return ["record", "copy_region", "type"].includes(step.action);
}
const mutates = (s) =>
  s.action.includes("click") ||
  ["type", "press", "scroll", "open"].includes(s.action);
function signature({ action, x, y, dy, text }, item) {
  if (action.includes("click"))
    return JSON.stringify([
      action,
      ...(item
        ? [item.target.window, item.target.control.id]
        : [Math.round(x / 5), Math.round(y / 5)]),
    ]);
  if (action === "scroll") return JSON.stringify([action, dy]);
  return JSON.stringify([action, text]);
}
const stale = () => {
  throw Error("Paused · The target changed. Ask again.");
};

class Guard {
  constructor({
    access,
    bounds,
    read,
    approve,
    patchMatches,
    showLabel,
    sample,
    delay = wait,
  }) {
    Object.assign(this, {
      access,
      bounds,
      read,
      approve,
      patchMatches,
      showLabel,
      sample,
      delay,
    });
    this.reset();
  }
  reset() {
    this.controller?.abort();
    this.controller = new AbortController();
    this.access.close();
    this.observation = this.retry = this.cached = this.attempt = null;
    this.unverified = false;
    this.repeated = null;
  }
  get signal() {
    return this.controller.signal;
  }
  map() {
    const bounds = this.bounds();
    if (!bounds) return Promise.resolve([]);
    return this.access.run("snapshot").then((s) => controlMap(s, bounds));
  }
  async namedClick(label) {
    const { signal } = this;
    const frame = await this.read();
    signal.throwIfAborted();
    if (!frame) stale();
    const items = await this.map();
    signal.throwIfAborted();
    const item = findLabel(items, { label });
    if (
      !item ||
      hit(items, item.x, item.y) !== item ||
      !(await this.access.run("matches", item.target))
    )
      stale();
    signal.throwIfAborted();
    this.observation = { frame, map: Promise.resolve(items) };
    return { action: "click", x: item.x, y: item.y };
  }
  async point(text, language) {
    const target = pointTarget(text, language);
    if (!target) return false;
    const { signal } = this;
    const item = findLabel(await this.map(), target);
    if (
      !item ||
      signal.aborted ||
      !(await this.access.run("matches", item.target)) ||
      signal.aborted
    )
      return false;
    this.showLabel({
      action: "label",
      text: target.label,
      x: item.x,
      y: item.y,
    });
    return true;
  }
  observePixels(frame, autoInput = false) {
    if (!frame) throw Error("No current screen. Paused.");
    this.cached = this.repeated = this.retry = this.attempt = null;
    this.unverified = false;
    this.observation = { frame, pixelsOnly: true, autoInput };
    return "";
  }
  async observe(frame, share = false) {
    if (!frame) {
      this.observation = null;
      this.access.close();
      return "";
    }
    const current = (this.observation = { frame, map: this.map() });
    if (!share) return "";
    const controls = await current.map;
    return this.observation === current ? hints(controls) : "";
  }
  takeFrame() {
    const cached = this.cached;
    this.cached = null;
    return cached && performance.now() - cached.at < 180 ? cached.frame : null;
  }
  async confirm(step, item, frame, signal, check) {
    if (!(await this.approve({ step, item, frame, signal })))
      throw Error("Action cancelled");
    signal.throwIfAborted();
    await this.delay(85);
    signal.throwIfAborted();
    await check(true);
    signal.throwIfAborted();
  }
  async before(step, check) {
    const { signal, observation } = this;
    this.cached = null;
    signal.throwIfAborted();
    if (observation?.pixelsOnly) {
      await check();
      signal.throwIfAborted();
      if (!observation.autoInput && needsReview(step))
        await this.confirm(step, null, observation.frame, signal, check);
      return { frame: observation.frame };
    }
    if (this.unverified && !observation?.map && mutates(step))
      throw Error("Paused · Waiting for a new screen.");
    const click = step.action.includes("click");
    const item =
      click && step.x != null && observation
        ? hit(await (observation.map ??= this.map()), step.x, step.y)
        : null;
    signal.throwIfAborted();
    if (mutates(step)) {
      this.attempt = signature(step, item);
      if (
        this.repeated?.action === this.attempt &&
        this.repeated.count >= 2 &&
        observation &&
        diffScore(this.repeated.thumb, this.sample(observation.frame)) < 1.5
      )
        throw Error("Paused · Repeated input without screen progress.");
      if (this.attempt === this.retry)
        throw Error("Paused · That action had no visible effect.");
    }
    const review = needsReview(step, item);
    if (!click && !review) return {};
    await check();
    const frame = observation?.frame ?? (await this.read());
    if (!observation) this.observation = { frame, map: null };
    signal.throwIfAborted();
    if (!frame) stale();
    if (review) await this.confirm(step, item, frame, signal, check);
    {
      const now = await this.read();
      signal.throwIfAborted();
      if (!this.patchMatches(frame, now, step)) stale();
    }
    await check();
    if (!item) return { frame };
    if (centerButton(step, item)) {
      let paused;
      const poll = setInterval(
        () =>
          Promise.resolve()
            .then(() => check())
            .catch((error) => {
              if (!signal.aborted && !paused) {
                paused = error;
                this.access.close();
              }
            }),
        35,
      );
      let ok;
      try {
        ok = await this.access.run("press", { ...item.target, check });
      } finally {
        clearInterval(poll);
      }
      if (paused) throw paused;
      signal.throwIfAborted();
      if (!ok)
        throw Error(
          "Paused · Couldn’t confirm this button. No second click was sent.",
        );
      return { pressed: true };
    }
    return { frame, target: item.target };
  }
  async recheck({ target, frame }, step) {
    const { signal } = this;
    signal.throwIfAborted();
    if (this.observation?.pixelsOnly) return;
    if (target && !(await this.access.run("matches", target))) stale();
    signal.throwIfAborted();
    const now = await this.read();
    signal.throwIfAborted();
    if (!this.patchMatches(frame, now, step)) stale();
  }
  async after(step, more) {
    if (!mutates(step)) return "";
    const { signal, observation } = this;
    if (!observation) return "";
    signal.throwIfAborted();
    if (observation.pixelsOnly)
      return "Input sent. Verify the result in the next screenshot.";
    const next = async () => {
      signal.throwIfAborted();
      const frame = await this.read();
      signal.throwIfAborted();
      if (!frame) throw Error("No current screen. Paused.");
      return frame;
    };
    let frame = await next();
    if (frame === observation.frame) {
      await this.delay(120);
      frame = await next();
    }
    if (this.sample) {
      const start = this.sample(observation.frame),
        end = this.sample(frame);
      const same =
        this.repeated?.action === this.attempt &&
        diffScore(this.repeated.thumb, start) < 1.5;
      this.repeated =
        diffScore(start, end) < 1.5
          ? {
              action: this.attempt,
              thumb: end,
              count: same ? this.repeated.count + 1 : 1,
            }
          : null;
    }
    this.unverified = frame === observation.frame;
    this.retry = this.unverified ? this.attempt : null;
    this.cached = { frame, at: performance.now() };
    this.observation = { frame, map: null };
    return this.unverified
      ? uncertain + (more ? " Remaining actions were skipped." : "")
      : changed;
  }
}
module.exports = { Guard, needsReview, mutates };
