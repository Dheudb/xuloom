const fs = require("node:fs");
const path = require("node:path");
class Silero {
  static async create() {
    const ort = require("onnxruntime-web/wasm");
    ort.env.wasm.numThreads = 1;
    ort.env.wasm.wasmBinary ??= fs.readFileSync(
      path.join(
        path.dirname(require.resolve("onnxruntime-web/wasm")),
        "ort-wasm-simd-threaded.wasm",
      ),
    );
    const session = await ort.InferenceSession.create(
      fs.readFileSync(path.join(__dirname, "../assets/silero_vad.onnx")),
    );
    return new Silero(ort, session);
  }
  constructor(ort, session) {
    this.ort = ort;
    this.session = session;
    this.samples = new Float32Array(512);
    this.n = 0;
    this.h = this.c = new ort.Tensor(
      "float32",
      new Float32Array(128),
      [2, 1, 64],
    );
  }
  async score(bytes) {
    let prob;
    for (let i = 0; i < 960; i += 6) {
      const a = bytes.readInt16LE(i),
        b = bytes.readInt16LE(i + 2),
        c = bytes.readInt16LE(i + 4);
      this.samples[this.n++] = (a * 2 + b) / 98304;
      this.samples[this.n++] = (b + c * 2) / 98304;
      if (this.n === 512) {
        const r = await this.session.run({
          x: new this.ort.Tensor("float32", this.samples, [1, 512]),
          h: this.h,
          c: this.c,
        });
        this.h = r.new_h;
        this.c = r.new_c;
        this.n = 0;
        prob = r.prob.data[0];
      }
    }
    return prob;
  }
  close() {
    return this.session.release();
  }
}
module.exports = { Silero };
