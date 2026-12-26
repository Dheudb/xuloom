// Only draw feedback for positions reached by the executor. This layer never sends input.
let fadePointer;
function showPointer({ x, y, effect, dy }) {
  let pointer = document.getElementById("pointer");
  if (!pointer) {
    pointer = document.createElement("div");
    pointer.id = "pointer";
    pointer.innerHTML =
      '<svg viewBox="-4 -4 42 42" width="40" height="40"><path fill="#131723" stroke="white" stroke-width="2.4" d="M0 5Q-2-2 5 0L29 9C34 11 33 17 28 18L22 20Q20 20 20 22L18 28C17 33 11 34 9 29Z"/></svg>';
    document.body.append(pointer);
  }
  pointer.style.transform = "translate(" + x + "px," + y + "px)";
  clearTimeout(fadePointer);
  fadePointer = setTimeout(() => pointer.remove(), 800);
  if (effect === "move") return;
  const pulse = document.createElement("div");
  pulse.className = "ripple";
  pulse.style.left = x + "px";
  pulse.style.top = y + "px";
  if (effect === "scroll") {
    pulse.textContent = dy > 0 ? "⌄" : "⌃";
    pulse.classList.add("scroll-cue");
  }
  pulse.onanimationend = () => pulse.remove();
  document.body.append(pulse);
}
