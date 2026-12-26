// Only fixed labels belong in the menu bar, which may appear in screenshots.
const phases = new Set(["Working", "Looking", "Thinking", "Executing"]);
class TaskStatus {
  constructor(tray, translate, enabled, clock = performance) {
    this.tray = tray;
    this.tr = translate;
    this.enabled = enabled;
    this.clock = clock;
  }
  start(phase) {
    this.started = this.clock.now();
    this.phase = phases.has(phase) ? phase : "Working";
    this.refresh();
  }
  update(phase) {
    if (this.started == null || !phases.has(phase) || this.phase === phase)
      return;
    this.phase = phase;
    this.render();
  }
  conversation(phase) {
    if (!["Speaking", "Waiting for reply"].includes(phase)) return;
    this.started = null;
    this.phase = phase;
    this.refresh();
  }
  finish(listening = false, paused = false) {
    this.started = null;
    this.phase = paused
      ? listening
        ? "Paused · Listening"
        : "Paused"
      : listening
        ? "Listening"
        : "";
    this.refresh();
  }
  refresh() {
    clearInterval(this.timer);
    this.timer = null;
    if (this.enabled && this.started != null) {
      this.timer = setInterval(() => this.render(), 1000);
      this.timer.unref?.();
    }
    this.render();
  }
  render() {
    if (this.tray.isDestroyed()) return;
    let title = this.enabled && this.phase ? this.tr(this.phase) : "";
    if (title && this.started != null) {
      const elapsed = Math.floor((this.clock.now() - this.started) / 1000);
      const pad = (n) => String(n).padStart(2, "0");
      title += " " + pad(Math.floor(elapsed / 60)) + ":" + pad(elapsed % 60);
    }
    if (title === this.last) return;
    this.tray.setTitle(title, { fontType: "monospacedDigit" });
    this.last = title;
  }
}
module.exports = { TaskStatus };
