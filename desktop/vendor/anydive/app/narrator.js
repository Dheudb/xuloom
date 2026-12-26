class Narrator {
  constructor(
    spawn = require("node:child_process").spawn,
    platform = "darwin",
    playback,
    windowsSpeech,
  ) {
    this.windows = platform === "win32";
    this.windowsSpeech = windowsSpeech;
    this.spawn = spawn;
    this.playback = playback;
  }
  get speaking() {
    return !!this.child || !!this.synthesis;
  }
  get directOutput() {
    return !this.playback;
  }
  get blocksMicrophone() {
    return !!this.child;
  }
  stop() {
    const synthesis = this.synthesis;
    this.synthesis = null;
    synthesis?.abort();
    const old = this.child;
    this.child = null;
    if (old && old.exitCode === null) old.kill();
    this.complete?.();
  }
  say(text, rate, options = {}) {
    this.stop();
    if (typeof text !== "string" || !text.trim()) return;
    if (this.windows) return this.sayWindows(text, rate, options);
    if (!this.directOutput) return this.sayThroughPlayback(text, rate, options);
    const executable = "/usr/bin/say";
    const args = [];
    const child = (this.child = this.spawn(executable, args, {
      windowsHide: true,
      stdio: ["pipe", "ignore", "ignore"],
    }));
    let complete, fail;
    const finished = new Promise((resolve, reject) => {
      complete = resolve;
      fail = reject;
    });
    this.complete = complete;
    const clear = () => {
      if (this.child === child) this.child = null;
    };
    child.once("error", () => {
      clear();
      fail(Error("Speech playback failed."));
    });
    child.once("exit", (code) => {
      clear();
      if (code && !child.killed) fail(Error("Speech playback failed."));
      else complete();
    });
    child.stdin.on("error", () => {});
    child.stdin.end(text.slice(0, 3000).replace(/[\[\]]/g, " "));
    return finished;
  }
  async sayWindows(text, rate, options) {
    const controller = (this.synthesis = new AbortController());
    try {
      const {
        chunks,
        narrationLanguage,
        speechRate,
      } = require("./mac-narration");
      const language = narrationLanguage(text, options.language);
      const synthesize =
        this.windowsSpeech || require("./windows/narration").synthesize;
      for (const part of chunks(text.slice(0, 3000))) {
        const audio = await synthesize(
          part,
          speechRate(rate ?? 1),
          language,
          controller.signal,
        );
        controller.signal.throwIfAborted();
        options.onVoice?.({ locale: language, supported: true });
        await this.playback(audio, controller.signal);
      }
    } catch (error) {
      if (!controller.signal.aborted) throw error;
    } finally {
      if (this.synthesis === controller) this.synthesis = null;
    }
  }
  async sayThroughPlayback(text, rate, options) {
    const {
      chunks,
      synthesize,
      narrationLanguage,
      selectVoice,
      listVoices,
    } = require("./mac-narration");
    const controller = (this.synthesis = new AbortController());
    const { signal } = controller;
    const parts = chunks(text.slice(0, 3000));
    let voice;
    const prepare = (part) => {
      const attempt = (retry) =>
        synthesize(part, rate, signal, this.spawn, voice).catch((error) => {
          if (signal.aborted || !retry) throw error;
          return attempt(false);
        });
      const pending = attempt(true);
      // Prefetch the next sentence while the current one is playing.
      pending.catch(() => {});
      return pending;
    };
    try {
      const language = narrationLanguage(text, options.language);
      if (!this.voices || Date.now() - this.voicesAt > 600000) {
        try {
          const voices = await listVoices(signal, this.spawn);
          signal.throwIfAborted();
          if (voices.length || !this.voices) this.voices = voices;
        } catch (error) {
          // A transient discovery failure must not silence a reply while a
          // previously discovered voice list is still available.
          if (signal.aborted || !this.voices) throw error;
        }
        this.voicesAt = Date.now();
      }
      voice = selectVoice(this.voices, language);
      options.onVoice?.({
        locale: voice?.locale || language,
        supported: !!voice,
      });
      if (!voice) {
        // Refresh on the next attempt so a newly downloaded voice works at once.
        this.voices = null;
        const error = Error("No installed system voice matches this reply.");
        error.code = "SPEECH_VOICE_MISSING";
        error.locale = language;
        throw error;
      }
      signal.throwIfAborted();
      let next = parts.length ? prepare(parts[0]) : null;
      for (let i = 0; i < parts.length; i++) {
        const audio = await next;
        signal.throwIfAborted();
        next = i + 1 < parts.length ? prepare(parts[i + 1]) : null;
        await this.playback(audio, signal);
      }
    } catch (error) {
      if (!signal.aborted) throw error;
    } finally {
      controller.abort();
      if (this.synthesis === controller) this.synthesis = null;
    }
  }
}
module.exports = { Narrator };
