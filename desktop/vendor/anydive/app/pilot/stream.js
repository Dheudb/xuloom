const { parse } = require("./dsl");
const { execute } = require("./execute");

const early = new Set([
  "move",
  "scroll",
  "label",
  "box",
  "line",
  "arrow",
  "circle",
  "highlight",
  "clear",
  "sleep",
]);
class CommandStream {
  constructor(pilot, signal, times, frame, revision) {
    this.revision = revision;
    this.pilot = pilot;
    this.seen = pilot.seen;
    this.earlySteps = [];
    this.abort = new AbortController();
    this.signal = AbortSignal.any([signal, this.abort.signal]);
    this.times = times;
    this.queue = Promise.resolve();
    this.prefix = "";
    this.receipt = { frame, batch: frame, completed: 0 };
  }
  get started() {
    return !!this.callId;
  }
  feed(id, input) {
    const { pilot, signal } = this;
    if (
      signal.aborted ||
      this.blocked ||
      pilot.env.holdingForCommand?.() ||
      pilot.env.preview() ||
      this.seen.has(id)
    )
      return;
    if (this.started && this.callId !== id)
      throw Error("Unexpected desktop call.");
    const prefix = input.slice(0, input.lastIndexOf("\n") + 1);
    if (!prefix.startsWith(this.prefix)) throw Error("Changed action stream.");
    const fresh = prefix.slice(this.prefix.length);
    for (const line of fresh.split("\n").slice(0, -1)) {
      if (!line.trim()) {
        this.prefix += line + "\n";
        continue;
      }
      let steps;
      try {
        steps = parse(this.prefix + line);
      } catch {
        this.blocked = true;
        break;
      }
      const step = steps.at(-1);
      this.times.commandAt ??= performance.now();
      if (!early.has(step.action) || step.deletion) {
        this.blocked = true;
        break;
      }
      if (!this.started) {
        this.callId = id;
        if (pilot.taskMemory)
          pilot.activeBatch = { receipt: this.receipt, callId: id };
        this.onEarly?.();
        pilot.log.push(this.receipt);
        pilot.log = pilot.log.slice(-12);
      }
      this.earlySteps.push(step);
      this.prefix += line + "\n";
      Object.assign(this.receipt, {
        requested: steps.length,
        commands: this.prefix.slice(0, 1400),
      });
      this.queue = this.queue.then(async () => {
        if (this.error || signal.aborted || pilot.env.holdingForCommand?.())
          return;
        const { env, c } = pilot;
        const start = performance.now();
        try {
          const inputWatch = env.disarm();
          await (env.execute || execute)(
            [step],
            pilot.controls(
              env.capture.display,
              inputWatch,
              this.revision,
              this.times,
            ),
            signal,
            this.receipt,
          );
          if (!signal.aborted) c.arm();
        } catch (e) {
          this.error = e;
          this.abort.abort(e);
        } finally {
          this.times.streamingMs =
            (this.times.streamingMs || 0) + performance.now() - start;
        }
      });
    }
  }
  async finish(call) {
    if (!this.started) return;
    if (call?.call_id !== this.callId || !call.input.startsWith(this.prefix))
      throw Error("Desktop stream did not match the final batch.");
    await this.queue;
    if (this.error) throw this.error;
    this.signal.throwIfAborted();
    this.times.streamed = this.receipt.completed;
  }
  async cancel() {
    this.abort.abort();
    await this.queue;
    if (this.started) {
      this.receipt.interrupted = true;
      this.receipt.remaining = this.receipt.requested - this.receipt.completed;
      // A superseded stream can settle after the next task has started.
      this.seen.add(this.callId);
      if (this.pilot.activeBatch?.receipt === this.receipt)
        this.pilot.activeBatch = undefined;
    }
  }
}
module.exports = { CommandStream };
