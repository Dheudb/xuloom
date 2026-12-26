const { diffScore } = require("../freefall/change");

// Compare the screens *before* each click. Reusing a button to page through
// changing content is progress. Returning to the same two screens can be a loop.
function contentChanged(a, b) {
  const left = a.view,
    right = b.view;
  if (left.length !== 96 * 60 || right.length !== left.length) return false;
  // A new page number or heading barely affects the whole-screen mean.
  // Require a cluster of changes outside the button's hover/focus area.
  const x = Math.round((a.x * 96) / 1000);
  const y = Math.round((a.y * 60) / 1000);
  for (let top = 0; top < 60; top += 4) {
    for (let col = 0; col < 96; col += 6) {
      if (Math.abs(col + 3 - x) < 14 && Math.abs(top + 2 - y) < 6) continue;
      let changed = 0,
        delta = 0;
      for (let row = top; row < top + 4; row++) {
        for (let j = col; j < col + 6; j++) {
          const i = row * 96 + j;
          const d = Math.abs(left[i] - right[i]);
          if (d >= 12) {
            changed++;
            delta += d;
          }
        }
      }
      if (changed >= 4 && delta >= 95) return true;
    }
  }
  return false;
}
function clickLoop(sample) {
  const recent = [];
  let checked;
  const near = (a, b) =>
    a && b && Math.abs(a.x - b.x) <= 12 && Math.abs(a.y - b.y) <= 10;
  const same = (a, b) =>
    near(a, b) && diffScore(a.view, b.view) < 1.5 && !contentChanged(a, b);
  return (steps, frame) => {
    const actions = steps.filter(
      (s) => !["observe", "inspect", "sleep", "wait"].includes(s.action),
    );
    if (!actions.length) return;
    const [step] = actions;
    if (
      actions.length !== 1 ||
      !["click", "double", "right"].includes(step.action) ||
      step.x == null ||
      step.deletion
    ) {
      recent.length = 0;
      checked = undefined;
      return;
    }
    const { x, y } = step;
    const next = { x, y, view: sample(frame) };
    if (same(next, checked)) return { pause: true };
    const [a, b, c] = recent;
    if ((same(next, a) && near(next, b)) || (same(next, b) && same(a, c))) {
      checked = next;
      return {
        region: {
          x: Math.min(750, Math.max(0, x - 125)),
          y: Math.min(750, Math.max(0, y - 125)),
          w: 250,
          h: 250,
        },
      };
    }
    // Commit only after the executor has dispatched the click.
    return {
      commit() {
        checked = undefined;
        recent.unshift(next);
        recent.length = Math.min(3, recent.length);
      },
    };
  };
}
module.exports = { clickLoop };
