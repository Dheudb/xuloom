const { primarySource } = require("../screen-frame");
const path = require("node:path");
function bridge() {
  if (process.platform !== "darwin") return null;
  try {
    const lib = require("koffi").load(
      path.join(process.resourcesPath, "Screen.dylib"),
    );
    return {
      start: lib.func("void anydive_start(uint32_t)"),
      stop: lib.func("void anydive_stop(void)"),
      time: lib.func("double anydive_time(void)"),
      pair: lib.func(
        "int anydive_pair(uint32_t, double, int, int, int, int, void *, int)",
      ),
      read: lib.func(
        "int anydive_read(uint32_t, double, int, int, int, int, void *, int)",
      ),
    };
  } catch {
    return null;
  }
}
const jpeg = (buffer) => "data:image/jpeg;base64," + buffer.toString("base64");
// Reuse the decode already needed for the 96x60 change check. Only the
// settled full view is eligible for a compact historical image.
function pilotSampler(nativeImage) {
  const { grayscale } = require("../freefall/change");
  const decoded = new WeakMap();
  return {
    sample(url) {
      const image = nativeImage.createFromDataURL(url);
      const view = grayscale(image);
      decoded.set(view, image);
      return view;
    },
    compactFrame(view) {
      const image = decoded.get(view);
      decoded.delete(view);
      if (!image) return;
      const { width, height } = image.getSize();
      const resize = (source, side) =>
        Math.max(width, height) <= side
          ? source
          : source.resize({
              ...(width > height ? { width: side } : { height: side }),
              quality: "good",
            });
      const recent = resize(image, 1120);
      return {
        recent: jpeg(recent.toJPEG(80)),
        older: jpeg(resize(recent, 560).toJPEG(55)),
      };
    },
  };
}
class Capture {
  constructor({ screen, capturer, api = bridge() }) {
    this.screen = screen;
    this.capturer = capturer;
    this.api = api;
  }
  displays() {
    const p = this.screen.getPrimaryDisplay();
    return [p, ...this.screen.getAllDisplays().filter((d) => d.id !== p.id)];
  }
  select(index = 1) {
    const d = this.displays()[index - 1];
    if (!d) throw Error("Display not available.");
    if (this.display?.id !== d.id) {
      this.stop();
      this.display = d;
      this.index = index;
      this.api?.start(d.id);
      this.fence();
    }
  }
  fence() {
    this.after = this.api?.time() ?? performance.now();
  }
  stop() {
    if (this.display) this.api?.stop();
    this.display = null;
  }
  async peek(signal) {
    if (!this.api || !this.display) return;
    const result = await this.image(null, signal, null, null, true);
    return result?.url;
  }
  async image(region, signal, detail, analyze, streamOnly = false) {
    signal.throwIfAborted();
    const d = this.display,
      started = performance.now();
    const pair = !!detail?.w && !!this.api?.pair;
    const { x = 0, y = 0, w = 0, h = 0 } = (pair ? detail : region) || {};
    if (this.api) {
      const data = Buffer.allocUnsafe((w ? 24 : 4) * 1024 * 1024);
      const fence = this.after;
      const count = await new Promise((resolve, reject) =>
        (pair ? this.api.pair : this.api.read).async(
          d.id,
          fence,
          x,
          y,
          w,
          h,
          data,
          data.length,
          (error, n) => (error ? reject(error) : resolve(n)),
        ),
      );
      signal.throwIfAborted();
      const offset = pair ? 20 : 16;
      const split = pair && count > 0 ? data.readUInt32LE(16) : count;
      if (
        count > 0 &&
        count <= data.length - offset &&
        split > 0 &&
        (!pair || split < count)
      ) {
        const age = this.api.time() - data.readDoubleLE(0);
        return {
          url: jpeg(data.subarray(offset, offset + split)),
          ...(pair && {
            cropUrl: jpeg(data.subarray(offset + split, offset + count)),
          }),
          age,
          encode: data.readDoubleLE(8),
          source: "stream",
        };
      }
    }
    if (streamOnly) return;
    const image = await this.snapshot(!!w || !!detail?.w, signal);
    return this.encode(image, region, detail, analyze, started, "snapshot");
  }
  async snapshot(high, signal) {
    const d = this.display;
    const scale = high
      ? d.scaleFactor
      : Math.min(
          d.scaleFactor,
          1440 / Math.max(d.bounds.width, d.bounds.height),
        );
    const sources = await this.capturer.getSources({
      types: ["screen"],
      thumbnailSize: {
        width: Math.round(d.bounds.width * scale),
        height: Math.round(d.bounds.height * scale),
      },
    });
    signal.throwIfAborted();
    const image = primarySource(sources, d)?.thumbnail;
    if (!image || image.isEmpty())
      throw Error("Could not capture the main display.");
    return image;
  }
  // Encode the overview and optional detail from one snapshot. Only pass
  // uncompressed overview pixels to the local visual analyzer.
  encode(image, region, detail, analyze, started, source) {
    const t = performance.now();
    const crop = ({ x, y, w, h }) => {
      const size = image.getSize();
      return image.crop({
        x: Math.floor((x * size.width) / 1000),
        y: Math.floor((y * size.height) / 1000),
        width: Math.max(1, Math.floor((w * size.width) / 1000)),
        height: Math.max(1, Math.floor((h * size.height) / 1000)),
      });
    };
    let view = region?.w ? crop(region) : image;
    let cropUrl;
    if (detail?.w) {
      const { width, height } = image.getSize();
      if (Math.max(width, height) > 1440)
        view = image.resize(
          width > height ? { width: 1440 } : { height: 1440 },
        );
      cropUrl = jpeg(crop(detail).toJPEG(93));
    }
    const analysis = analyze?.(view);
    const url = jpeg(
      view.toJPEG(region?.w ? 93 : source === "window" ? 88 : 78),
    );
    return {
      url,
      cropUrl,
      analysis,
      age: performance.now() - started,
      encode: performance.now() - t,
      source,
    };
  }
  async frame(region, signal, analyze) {
    const t = performance.now();
    const full = await this.image(
      null,
      signal,
      this.api && !this.api.pair ? null : region,
      analyze,
    );
    const images = [full.url];
    if (full.cropUrl) images.push(full.cropUrl);
    else if (region?.w) {
      const before = performance.now();
      const crop = await this.image(region, signal);
      images.push(crop.url);
      full.age += performance.now() - before;
      full.encode += crop.encode;
    }
    const point = this.screen.getCursorScreenPoint(),
      b = this.display.bounds;
    const time = Math.round(performance.now());
    // Do not report coordinates from a different display or outside a scoped window.
    const dx = point.x - b.x,
      dy = point.y - b.y;
    const cursor =
      dx >= 0 && dy >= 0 && dx < b.width && dy < b.height
        ? [
            Math.round((1000 * dx) / b.width),
            Math.round((1000 * dy) / b.height),
          ]
        : null;
    const displayIds = this.displays().map((_, i) => i + 1);
    return {
      images,
      ...(full.analysis && { analysis: full.analysis }),
      meta: {
        time,
        frameTime: Math.round(time - full.age),
        display: this.index,
        displays: displayIds,
        coordinate_system: "normalized_1000",
        cursor,
        crop: region?.w ? [region.x, region.y, region.w, region.h] : undefined,
      },
      metrics: {
        source: full.source,
        age: full.age,
        encode: full.encode,
        capture: performance.now() - t,
      },
    };
  }
}
module.exports = { Capture, pilotSampler };
