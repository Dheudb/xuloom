// Suggest geometry only. A rectangle in a screenshot does not establish
// clickability, a label or the identity of a control.
function visualCenters(bgra, width, height) {
  if (
    !Buffer.isBuffer(bgra) ||
    !Number.isSafeInteger(width) ||
    !Number.isSafeInteger(height) ||
    width < 24 ||
    height < 16 ||
    width > 4096 ||
    height > 4096 ||
    width * height > 4096 * 2160 ||
    bgra.length !== 4 * width * height
  )
    return [];
  const stride = width * 4;
  // Use all color channels. Some accent colors have similar luminance to
  // their surroundings. Ignore alpha on the already composited screen.
  const distance = (a, b) =>
    Math.max(
      Math.abs(bgra[a] - bgra[b]),
      Math.abs(bgra[a + 1] - bgra[b + 1]),
      Math.abs(bgra[a + 2] - bgra[b + 2]),
    );
  // Search a little beyond each horizontal edge for rounded corners.
  // Require sustained contrast, including for one-pixel input outlines.
  function side(x, top, h) {
    const reach = Math.min(14, Math.ceil(h / 3));
    let best = 0,
      pos;
    for (
      let i = Math.max(1, x - reach);
      i <= Math.min(width - 1, x + reach);
      i++
    ) {
      let count = 0;
      for (let j = 2; j <= 8; j++) {
        const p = (top + Math.floor((h * j) / 10)) * stride + i * 4;
        if (distance(p, p - 4) >= 13) count++;
      }
      if (
        count > best ||
        (count === best && Math.abs(i - x) < Math.abs(pos - x))
      ) {
        best = count;
        pos = i;
      }
    }
    return best >= 6 ? pos : undefined;
  }

  const boxes = [];
  // Match horizontal boundaries by center. Keep only recent edges and
  // cap work on dense tables or images with many repeating stripes.
  const buckets = new Map();
  let budget = 20000;
  function edge(l, r, y, contrast) {
    const mid = (l + r) / 2;
    const key = Math.floor(mid / 12);
    // Never pair across intervening borders in a stack of similar rows.
    let nearest;
    for (let k = key - 1; k <= key + 1; k++) {
      const group = buckets.get(k);
      if (!group) continue;
      for (let i = group.length - 1; i >= 0; i--) {
        const other = group[i];
        const h = y - other.y;
        if (h > 112) break;
        if (--budget <= 0) return;
        if (h <= 4 || Math.abs(other.l - l) > 10 || Math.abs(other.r - r) > 10)
          continue;
        if (!nearest || other.y > nearest.y) nearest = other;
        break;
      }
    }
    if (!buckets.has(key)) buckets.set(key, []);
    const group = buckets.get(key);
    group.push({ l, r, y, contrast });
    if (group.length > 32) group.shift();
    if (!nearest) return;
    const h = y - nearest.y;
    if (h < 14 || r - l < h || r - l > 42 * h || r - l > width * 0.96) return;
    const x = side(l, nearest.y, h);
    if (x === undefined) return;
    const end = side(r, nearest.y, h);
    if (end === undefined || end - x < Math.max(24, 1.2 * h)) return;
    // Text can break up the middle of a button. Check its padding,
    // away from the text, to suppress busy photos and nested boxes.
    const pad = Math.min(4, Math.floor(h / 6));
    const top = (nearest.y + pad) * stride;
    const bottom = (y - pad - 1) * stride;
    const ref = top + Math.round(x + (end - x) / 4) * 4;
    let flat = 0;
    for (let j = 1; j <= 9; j++) {
      const px = 4 * Math.round(x + ((end - x) * j) / 10);
      if (distance(top + px, ref) <= 28) flat++;
      if (distance(bottom + px, ref) <= 28) flat++;
    }
    if (flat < 14) return;
    boxes.push({
      x: (x + end) / 2,
      y: y - h / 2,
      score: flat + Math.min(contrast, nearest.contrast, 96) / 20,
    });
  }

  for (let y = 1; y < height && boxes.length < 128 && budget > 0; y++) {
    // A two-pixel horizontal stride still visits every scan line. Permit
    // one bad sample inside an otherwise solid JPEG-compressed edge.
    for (let x = 0; x < width && budget > 0; x += 2) {
      const start = y * stride + 4 * x;
      const contrast = distance(start, start - stride);
      if (contrast < 10) continue;
      const left = x;
      let right = x;
      while (x + 2 < width) {
        const p = y * stride + (x + 2) * 4;
        if (
          distance(p, start) <= 22 &&
          distance(p - stride, start - stride) <= 22 &&
          distance(p, p - stride) >= 9
        )
          right = x + 2;
        else if (right < x) break;
        x += 2;
      }
      if (right - left >= 18) edge(left, right + 2, y, contrast);
    }
  }
  const chosen = [];
  for (const box of boxes.sort((a, b) => b.score - a.score)) {
    if (
      chosen.some(
        (other) =>
          Math.abs(other.x - box.x) < 6 && Math.abs(other.y - box.y) < 6,
      )
    )
      continue;
    chosen.push(box);
    if (chosen.length === 24) break;
  }
  return chosen
    .sort((a, b) => a.y - b.y || a.x - b.x)
    .map(({ x, y }) => [
      Math.round((1000 * x) / width),
      Math.round((1000 * y) / height),
    ]);
}
// Keep the comparison sample only for the lifetime of this decision. No
// local pixel data is serialized into the prompt, diagnostic log or receipt.
function analyzeView(image) {
  const { width, height } = image.getSize();
  const centers = visualCenters(image.toBitmap(), width, height);
  const sample = image
    .resize({ width: 320, height: 200, quality: "good" })
    .toBitmap();
  return { centers, sample };
}
function changedAt(before, after, x, y) {
  const near = ([cx, cy]) => Math.abs(cx - x) <= 3 && Math.abs(cy - y) <= 3;
  if (
    before.centers.some(([cx, cy]) => x === cx && y === cy) &&
    !after.centers.some(near)
  )
    return true;
  // Catch replacement at the same point as well as unboxed visual targets.
  // Ignore unrelated updates elsewhere on the screen and tiny caret changes.
  const a = before.sample,
    b = after.sample;
  if (a.length !== 320 * 200 * 4 || b.length !== a.length) return true;
  const sx = Math.min(319, Math.round((x * 320) / 1000));
  const sy = Math.min(199, Math.round((y * 200) / 1000));
  let count = 0,
    changed = 0;
  for (let j = Math.max(0, sy - 4); j <= Math.min(199, sy + 4); j++) {
    for (let i = Math.max(0, sx - 7); i <= Math.min(319, sx + 7); i++) {
      const p = (j * 320 + i) * 4;
      if (
        Math.max(
          Math.abs(a[p] - b[p]),
          Math.abs(a[p + 1] - b[p + 1]),
          Math.abs(a[p + 2] - b[p + 2]),
        ) > 32
      )
        changed++;
      count++;
    }
  }
  return changed > count * 0.15;
}
module.exports = { visualCenters, analyzeView, changedAt };
