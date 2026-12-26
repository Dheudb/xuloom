const { diffScore } = require("../freefall/change");

// Read only the active native stream. This observer never starts a capture,
// advances a foreground fence, waits for an image on shutdown or dispatches input.
function observeMotion(cap, signal, view, sample, ready, save, interval = 900) {
  if (!cap.peek || !view || !sample || signal.aborted) return;
  const controller = new AbortController();
  let previous = view,
    timer,
    probes = 0;
  const monitor = {
    count: 0,
    changed: false,
    stop() {
      clearTimeout(timer);
      signal.removeEventListener("abort", monitor.stop);
      controller.abort();
    },
  };
  const schedule = () => {
    timer = setTimeout(probe, interval);
    timer.unref?.();
  };
  async function probe() {
    if (controller.signal.aborted || !ready()) return;
    try {
      const url = await cap.peek(controller.signal);
      if (controller.signal.aborted || !ready()) return;
      if (url) {
        const current = sample(url);
        if (current?.length === 5760 && diffScore(previous, current) >= 2.5) {
          monitor.changed = diffScore(view, current) >= 8;
          previous = current;
          save(url, current);
          monitor.count++;
        }
      }
    } catch {
      /* Optional stream sampling never blocks the main capture. */
    }
    if (!controller.signal.aborted && ++probes < 6 && monitor.count < 3)
      schedule();
  }
  signal.addEventListener("abort", monitor.stop, { once: true });
  schedule();
  return monitor;
}
module.exports = { observeMotion };
