const WebSocket = require("ws");
const { endpoint, ready } = require("./local-services");

class MiniCPM {
  constructor(_, callbacks, Socket = WebSocket, request = fetch) {
    Object.assign(this, callbacks);
    this.rate = 16000;
    this.Socket = Socket;
    this.request = request;
    this.controller = new AbortController();
    this.parts = [];
  }
  async voiceReady() {
    const { signal } = this.controller;
    await ready("minicpm", this.request, signal);
    if (signal.aborted) return;
    return new Promise((resolve, reject) => {
      const ws = (this.ws = new this.Socket(
        endpoint("minicpm").replace("http:", "ws:") + "/backend",
        {
          perMessageDeflate: false,
          handshakeTimeout: 6000,
          followRedirects: false,
          maxPayload: 1024 * 1024,
        },
      ));
      const end = (message) => {
        if (signal.aborted) return;
        if (this.connected) this.fail(message);
        else {
          reject(Error(message));
          this.close();
        }
      };
      this.timer = setTimeout(
        () => end("MiniCPM took too long to load."),
        90000,
      );
      signal.addEventListener("abort", () => resolve(), { once: true });
      ws.on("error", () =>
        end("MiniCPM connection failed. Check the local server."),
      );
      ws.on("close", () => end("MiniCPM disconnected. Start listening again."));
      ws.on("open", () => {
        if (!signal.aborted)
          ws.send(
            JSON.stringify({
              type: "session.init",
              payload: { mode: "full_duplex", use_tts: false },
            }),
          );
      });
      ws.on("message", (raw) => {
        if (signal.aborted) return;
        let event;
        try {
          event = JSON.parse(raw);
        } catch {
          return end("Unexpected MiniCPM reply.");
        }
        if (!event || typeof event !== "object")
          return end("Unexpected MiniCPM reply.");
        if (event.type === "session.closed" || event.type === "error")
          return end(
            "MiniCPM session ended. Check the model files and close any other session.",
          );
        if (!this.connected) {
          if (event.type !== "session.created" || event.mode !== "full_duplex")
            return end("This server doesn’t support MiniCPM Live.");
          clearTimeout(this.timer);
          this.connected = true;
          resolve();
          return;
        }
        if (
          event.type !== "response.output.delta" &&
          event.type !== "response.done"
        )
          return;
        this.missed = 0;
        if (event.kind === "listen") {
          this.caption = "";
          this.emitted = false;
          this.response = null;
          return;
        }
        if (typeof event.text !== "string" || !event.text.trim()) return;
        if (
          event.type === "response.done" &&
          this.emitted &&
          this.response === event.response_id
        ) {
          this.emitted = false;
          return;
        }
        this.emitted = event.type === "response.output.delta";
        this.response = event.response_id;
        this.caption = ((this.caption || "") + event.text).slice(-3000);
        this.done(this.caption.trim());
      });
    });
  }
  audio(bytes) {
    if (!this.connected || bytes.byteLength !== 640) return;
    this.parts.push(Buffer.from(bytes));
    if (this.parts.length !== 50) return;
    const samples = Buffer.concat(this.parts);
    this.parts = [];
    if (
      this.capturing ||
      this.ws.bufferedAmount > 512 * 1024 ||
      (this.missed || 0) >= 10
    ) {
      this.fail("MiniCPM is falling behind. Close other models and try again.");
      return;
    }
    this.capturing = true;
    this.send(samples)
      .catch((e) => this.fail(e.message))
      .finally(() => {
        this.capturing = false;
      });
  }
  async send(samples) {
    const frame = await this.frame(true);
    if (!this.connected) return;
    if (!frame?.startsWith("data:image/jpeg;base64,"))
      throw Error("MiniCPM needs a screen image.");
    const audio = Buffer.allocUnsafe(this.rate * 4);
    for (let i = 0; i < this.rate; i++)
      audio.writeFloatLE(samples.readInt16LE(2 * i) / 32768, 4 * i);
    this.missed = (this.missed || 0) + 1;
    this.ws.send(
      JSON.stringify({
        type: "input.append",
        input: {
          audio: audio.toString("base64"),
          video_frames: [frame.split(",")[1]],
          max_slice_nums: 1,
        },
      }),
    );
  }
  async ask() {
    this.done(
      "Ask MiniCPM by voice. You can still type built-in commands like “scroll down”.",
    );
  }
  interrupt() {
    this.cancel();
  }
  close() {
    this.controller.abort();
    clearTimeout(this.timer);
    this.connected = false;
    this.parts = [];
    this.ws?.close();
  }
  fail(message) {
    if (this.controller.signal.aborted) return;
    this.close();
    this.error(message);
  }
}
module.exports = MiniCPM;
