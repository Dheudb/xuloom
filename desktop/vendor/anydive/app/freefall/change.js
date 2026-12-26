function thumbnail(nativeImage, frame) {
  return grayscale(nativeImage.createFromDataURL(frame));
}
function grayscale(image) {
  if (image.isEmpty()) throw Error("Cannot check the current screen.");
  const pixels = image
    .resize({ width: 96, height: 60, quality: "good" })
    .toBitmap();
  if (pixels.length !== 96 * 60 * 4) throw Error("Invalid screen thumbnail.");
  const gray = new Uint8Array(96 * 60);
  for (let i = 0, j = 0; i < gray.length; i++, j += 4)
    gray[i] = Math.round(
      (114 * pixels[j] + 587 * pixels[j + 1] + 299 * pixels[j + 2]) / 1000,
    );
  return gray;
}
function diffScore(a, b) {
  if (!a || a.length !== b.length) return 255;
  let sum = 0;
  for (let i = 0; i < b.length; i++) sum += Math.abs(a[i] - b[i]);
  return sum / b.length;
}
class ChangeGate {
  constructor(sample, threshold = 1.5, heartbeat = 2000) {
    this.sample = sample;
    this.threshold = threshold;
    this.heartbeat = heartbeat;
    this.lastAt = -Infinity;
  }
  check(frame, now = performance.now(), force = false) {
    const thumb = this.sample(frame);
    const score = diffScore(this.last, thumb);
    const changed = score >= this.threshold;
    const keep = force || changed || now - this.lastAt >= this.heartbeat;
    if (keep) {
      this.last = thumb;
      this.lastAt = now;
    }
    return { keep, changed, score };
  }
}
module.exports = { ChangeGate, thumbnail, grayscale, diffScore };
