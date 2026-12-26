// A VAD onset during playback is only a candidate interruption. Do not
// execute a prefix, pause a pending question or stop TTS on an echo.
const normalized = (text) =>
  text
    .normalize("NFKC")
    .toLowerCase()
    .replace(/[^\p{L}\p{N}]/gu, "");
function echo(text, reply) {
  const value = normalized(text);
  if (!value) return true;
  if (/^(?:停|暂停|停一下|停止|取消|stop|wait|pause|cancel)$/u.test(value))
    return false;
  if (reply.includes(value)) return true;
  // Allow small recognition differences in longer pieces of our own speech.
  if (value.length < 5)
    return /^(?:hi|hithere|host|嗯|啊|好的|好|ok|okay)$/.test(value);
  let matches = 0;
  for (let i = 1; i < value.length; i++)
    if (reply.includes(value.slice(i - 1, i + 1))) matches++;
  return matches >= (value.length - 1) * 0.8;
}
class SpeechTurn {
  constructor(narrator, playback, changed, clock = performance) {
    this.narrator = narrator;
    this.playback = playback;
    this.changed = changed;
    this.clock = clock;
    this.until = 0;
  }
  get speaking() {
    return !!this.current;
  }
  get protected() {
    return this.speaking || this.clock.now() < this.until;
  }
  async say(text, rate, language) {
    this.stop();
    if (!text?.trim()) return;
    const run = (this.current = {});
    this.reply = normalized(text);
    this.changed(true);
    try {
      await this.narrator.say(text, rate, { language });
    } finally {
      if (this.current === run) this.end();
    }
  }
  end() {
    this.current = null;
    this.until = this.clock.now() + 500;
    this.changed(false);
  }
  stop() {
    this.narrator.stop();
    this.playback.stop();
    if (this.current) this.end();
  }
  clear() {
    this.stop();
    this.candidate = null;
    this.reply = "";
    this.until = 0;
  }
  begin() {
    this.candidate = this.protected ? { reply: this.reply } : null;
    return !!this.candidate;
  }
  caption(text) {
    const candidate = this.candidate;
    if (!candidate) return true;
    if (echo(text, candidate.reply)) return false;
    // Ignore an unstable first syllable. A final answer can still be one word.
    if (normalized(text).length >= 2) this.stop();
    return true;
  }
  final(text) {
    const candidate = this.candidate;
    this.candidate = null;
    if (!candidate) return true;
    if (echo(text, candidate.reply)) return false;
    this.stop();
    return true;
  }
}
module.exports = { SpeechTurn, echo };
