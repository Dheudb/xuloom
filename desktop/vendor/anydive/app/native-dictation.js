// A PCM speech adapter with the same begin/caption/final lifecycle as Dictation.
// Partial results are replaceable snapshots, never executable instructions.
class NativeDictation {
  constructor(speech, vad, callbacks) {
    this.speech = speech;
    this.vad = vad;
    this.cb = callbacks;
    this.tr = callbacks.translate || ((s) => s);
    this.sequence = this.generation = this.depth = 0;
    this.audioFrames = this.vadFrames = 0;
    this.serial = Promise.resolve();
    this.reset();
    speech.onEvent = (event) => this.receive(event);
    speech.onWritable = () => {
      try {
        this.pump();
      } catch (error) {
        this.fail(error.message);
      }
    };
  }
  reset() {
    clearTimeout(this.mergeTimer);
    for (const part of this.parts || []) clearTimeout(part.timer);
    this.parts = [];
    this.roll = [];
    this.on = this.quiet = this.frames = 0;
    this.active = false;
    this.group = null;
  }
  get committed() {
    return this.parts.some((p) => p.ended && !p.done);
  }
  get pending() {
    return !!this.group;
  }
  snapshot() {
    return {
      speechPhase: this.active
        ? "recording"
        : this.parts.some((p) => !p.done)
          ? "awaiting-final"
          : this.group
            ? "settling"
            : "idle",
      audioFrames: this.audioFrames,
      vadFrames: this.vadFrames,
      quietMs: this.quiet * 32,
      count: this.parts.length,
      completedCount: this.parts.filter((p) => p.done).length,
      hasCaption: this.parts.some((p) => !!p.text),
    };
  }
  invalidate(clearCaption = true) {
    if (this.closed) return;
    this.generation++;
    if (this.active || this.on) this.suppress = true;
    this.speech.cancel();
    this.reset();
    if (clearCaption) this.cb.clear?.();
  }
  close() {
    if (this.closed) return;
    this.closed = true;
    this.generation++;
    this.speech.close();
    this.reset();
    return this.serial.then(() => this.vad.close()).catch(() => {});
  }
  fail(message) {
    if (this.closed) return;
    this.close();
    this.cb.error(this.tr(message));
  }
  audio(data) {
    if (this.closed) return;
    if (data?.byteLength !== 960 || this.depth >= 25)
      return this.fail("Audio processing fell behind. Microphone stopped.");
    const chunk = Buffer.from(data);
    const generation = this.generation;
    this.depth++;
    this.serial = this.serial
      .then(async () => {
        if (this.closed || generation !== this.generation) return;
        const probability = await this.vad.score(chunk);
        if (!this.closed && generation === this.generation)
          this.process(chunk, probability);
      })
      .catch((error) =>
        this.fail(error.message || "Local speech detection failed."),
      )
      .finally(() => {
        this.depth--;
      });
  }
  process(chunk, probability) {
    this.audioFrames++;
    if (probability !== undefined) {
      this.vadFrames++;
      this.on = probability >= 0.6 ? this.on + 1 : 0;
      this.quiet = probability < 0.35 ? this.quiet + 1 : 0;
      if (this.on === 1) this.candidate = performance.now();
      this.cb.level?.(probability);
    }
    if (this.suppress) {
      if (this.quiet >= 18) {
        this.suppress = false;
        this.reset();
      }
      return;
    }
    if (!this.active) {
      this.roll.push(chunk);
      if (this.roll.length > 15) this.roll.shift();
      if (this.on < (this.cb.onsetFrames?.() ?? 2)) return;
      clearTimeout(this.mergeTimer);
      const first = !this.group;
      this.group ??= {
        start: performance.now(),
        frames: 0,
        settleMs: this.cb.settleMs?.() ?? 0,
        onsetMs: Math.max(
          0,
          performance.now() - (this.candidate ?? performance.now()),
        ),
      };
      this.active = true;
      const generation = this.generation;
      this.cb.begin({ first, time: performance.now() });
      if (this.closed || generation !== this.generation) return;
      this.parts.push({
        id: ++this.sequence,
        pcm: this.roll,
        text: "",
        frames: 0,
      });
      this.roll = [];
    } else this.parts.at(-1).pcm.push(chunk);
    const part = this.parts.at(-1);
    part.frames++;
    if (++this.group.frames > 6000 || this.parts.length > 128)
      return this.fail(
        "Speech is too long. Please pause between instructions.",
      );
    if (this.quiet >= 18 || part.frames >= 2250) {
      part.ended = true;
      this.active = false;
      this.group.end = performance.now();
      this.group.endpointMs = this.quiet * 32;
    }
    this.pump();
  }
  pump() {
    if (this.closed) return;
    const part = this.parts.find((p) => !p.done);
    if (!part) return this.flush();
    if (!part.started) {
      this.speech.begin(part.id);
      part.started = true;
      part.timer = setTimeout(
        () =>
          this.fail(
            this.speech.timeoutMessage ||
              "Apple speech recognition timed out. Please restart voice input.",
          ),
        55000,
      );
    }
    let sent = 0;
    for (const chunk of part.pcm) {
      if (this.speech.audio(part.id, chunk) === false) break;
      sent++;
    }
    part.pcm.splice(0, sent);
    if (part.ended && !part.sentEnd && !part.pcm.length) {
      part.sentEnd = true;
      this.speech.end(part.id);
      clearTimeout(part.timer);
      part.timer = setTimeout(
        () =>
          this.fail(
            this.speech.timeoutMessage ||
              "Apple speech recognition timed out. Please restart voice input.",
          ),
        this.speech.finalTimeout || 8000,
      );
    }
  }
  receive(event) {
    if (this.closed) return;
    if (event.type === "error") return this.fail(event.message);
    if (
      !["partial", "final"].includes(event.type) ||
      typeof event.text !== "string"
    )
      return;
    const part = this.parts.find((p) => p.id === event.id);
    if (!part || part.done || !part.started) return;
    part.text = event.text.slice(0, 8000).trim();
    this.group.firstCaption ??= performance.now();
    this.cb.caption(
      this.parts
        .map((p) => p.text)
        .filter(Boolean)
        .join(" "),
    );
    if (event.type === "final") {
      clearTimeout(part.timer);
      part.done = true;
      if (part.pcm.length) {
        const following = this.parts[this.parts.indexOf(part) + 1];
        if (following) following.pcm.unshift(...part.pcm);
        else this.roll.unshift(...part.pcm);
        part.pcm = [];
      }
      if (!part.ended) {
        part.ended = true;
        this.active = false;
        this.group.end = performance.now();
        this.group.endpointMs = this.quiet * 32;
      }
      this.group.final = performance.now();
      try {
        this.pump();
      } catch (error) {
        this.fail(error.message);
      }
    }
  }
  flush() {
    if (
      this.closed ||
      this.active ||
      !this.parts.length ||
      this.parts.some((p) => !p.done)
    )
      return;
    clearTimeout(this.mergeTimer);
    const remaining = Math.max(
      (this.cb.mergeMs ?? 230) - (performance.now() - this.group.end),
      this.group.settleMs - this.quiet * 32,
    );
    if (remaining > 0 || this.on === 1) {
      this.mergeTimer = setTimeout(() => this.flush(), Math.max(35, remaining));
      return;
    }
    let text = this.parts
      .map((p) => p.text)
      .filter(Boolean)
      .join(" ");
    const control =
      /^(停|暂停|停一下|等一下|先别动|取消|取消任务|停止|停止任务|stop|cancel|cancel task|pause|wait|hold on)[.。!！?？]*$/i;
    const stop = this.parts.find((part) => control.test(part.text));
    if (stop) text = stop.text;
    const g = this.group;
    const metrics = {
      start: g.start,
      end: g.end,
      segments: this.parts.length,
      speechMs: g.end - g.start,
      endpointMs: g.endpointMs ?? 0,
      onsetMs: g.onsetMs,
      firstCaptionMs: (g.firstCaption ?? g.final) - g.start,
      finalMs: Math.max(0, g.final - g.end),
      totalMs: performance.now() - g.start,
      source: this.speech.source || "macos",
    };
    const { roll, on, quiet } = this;
    this.reset();
    Object.assign(this, { roll, on, quiet });
    if (text) this.cb.final(text, metrics);
    else this.cb.status?.(this.tr("No clear transcript. Please repeat."));
  }
}
module.exports = { NativeDictation };
