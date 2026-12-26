// Keep synchronous SAPI work off the UI thread. Only PCM reaches the renderer.
const {
  Worker,
  isMainThread,
  parentPort,
  workerData,
} = require("node:worker_threads");

function synthesize(text, rate, language, signal) {
  return new Promise((resolve, reject) => {
    signal.throwIfAborted();
    const worker = new Worker(__filename, {
      workerData: { text, rate, language },
    });
    const abort = () => finish(signal.reason);
    const timeout = setTimeout(
      () => finish(Error("Speech synthesis timed out.")),
      20000,
    );
    function finish(error, audio) {
      clearTimeout(timeout);
      signal.removeEventListener("abort", abort);
      if (error) reject(error);
      else resolve(audio);
    }
    // Let an in-flight native call finish and release its COM objects on this
    // thread. Aborting drops its result immediately, before playback.
    worker.unref();
    signal.addEventListener("abort", abort, { once: true });
    worker.once("message", (audio) => {
      if (audio.missing)
        return finish(
          Object.assign(
            Error("No installed system voice matches this reply."),
            { code: "SPEECH_VOICE_MISSING", locale: language },
          ),
        );
      finish(null, audio);
    });
    worker.once("error", finish);
    worker.once("exit", () => finish(Error("Speech worker stopped.")));
  });
}

function render({ text, rate, language }) {
  const ffi = require("koffi");
  const ole = ffi.load("ole32.dll");
  const init = ole.func("int32_t CoInitializeEx(void *, uint32_t)");
  const uninit = ole.func("void CoUninitialize()");
  const create = ole.func(
    "int32_t CoCreateInstance(void *, void *, uint32_t, void *, _Out_ void **)",
  );
  const parse = ole.func("int32_t CLSIDFromString(str16, void *)");
  const memory = ole.func(
    "int32_t CreateStreamOnHGlobal(void *, int, _Out_ void **)",
  );
  const locale = ffi
    .load("kernel32.dll")
    .func("uint32_t LocaleNameToLCID(str16, uint32_t)");
  function check(hr) {
    if (hr < 0)
      throw Error("Windows speech failed (0x" + (hr >>> 0).toString(16) + ").");
  }
  function guid(id) {
    const bytes = Buffer.alloc(16);
    check(parse("{" + id + "}", bytes));
    return bytes;
  }
  const refs = [];
  function acquire(fn) {
    const out = [null];
    check(fn(out));
    if (!out[0]) throw Error("Missing speech interface.");
    refs.push(out[0]);
    return out[0];
  }
  function instance(cls, iid) {
    return acquire((out) => create(guid(cls), null, 1, guid(iid), out));
  }
  // Slots follow the Windows SDK sapi.h and objidl.h vtables (including IUnknown).
  function call(obj, slot, types, ...args) {
    const table = ffi.decode(obj, "void *");
    const address = ffi.decode(table, slot * ffi.sizeof("void *"), "void *");
    const signature = ffi.proto("int32_t", ["void *", ...types]);
    return ffi.call(address, signature, obj, ...args);
  }
  check(init(null, 0));
  try {
    const category = instance(
      "A910187F-0C7A-45AC-92CC-59EDAFB77B53",
      "2D3D3845-39AF-4850-BBF9-40B49780011D",
    );
    check(
      call(
        category,
        15,
        ["str16", "int"],
        "HKEY_LOCAL_MACHINE\\SOFTWARE\\Microsoft\\Speech\\Voices",
        0,
      ),
    ); // SetId, read only
    const lcid = locale(language, 0);
    if (!lcid) return { missing: true };
    const tokens = acquire((out) =>
      call(
        category,
        18,
        ["str16", "str16", "_Out_ void **"],
        "Language=" + lcid.toString(16),
        null,
        out,
      ),
    ); // EnumTokens
    const count = [0];
    check(call(tokens, 8, ["_Out_ uint32_t *"], count)); // GetCount
    if (!count[0]) return { missing: true };
    const token = acquire((out) =>
      call(tokens, 7, ["uint32_t", "_Out_ void **"], 0, out),
    ); // Item
    const stream = acquire((out) => memory(null, 1, out));
    const output = instance(
      "715D9C59-4442-11D2-9605-00C04F8EE628",
      "12E3CCA9-7518-44C5-A5E7-BA5A79CB929E",
    );
    const sampleRate = 22050;
    const format = Buffer.alloc(18); // WAVEFORMATEX, mono signed 16-bit PCM
    format.writeUInt16LE(1, 0);
    format.writeUInt16LE(1, 2);
    format.writeUInt32LE(sampleRate, 4);
    format.writeUInt32LE(sampleRate * 2, 8);
    format.writeUInt16LE(2, 12);
    format.writeUInt16LE(16, 14);
    check(
      call(
        output,
        15,
        ["void *", "void *", "void *"],
        stream,
        guid("C31ADBAE-527F-4FF5-A230-F62BB61FF70C"),
        format,
      ),
    ); // SetBaseStream
    const voice = instance(
      "96749377-3391-11D2-9EE3-00C04F797396",
      "6C44DF74-72B9-4992-A1EC-EF996E0422D4",
    );
    check(call(voice, 13, ["void *", "int"], output, 0)); // SetOutput
    check(call(voice, 18, ["void *"], token)); // SetVoice
    check(call(voice, 28, ["int"], Math.round(10 * Math.log2(rate)))); // SetRate
    check(call(voice, 20, ["str16", "uint32_t", "void *"], text, 16, null)); // Speak, SPF_IS_NOT_XML
    const size = [0];
    check(
      call(stream, 5, ["int64_t", "uint32_t", "_Out_ uint64_t *"], 0, 2, size),
    ); // Seek to end
    const length = Number(size[0]);
    if (!length || length % 2 || length > sampleRate * 240)
      throw Error("Invalid speech length.");
    check(call(stream, 5, ["int64_t", "uint32_t", "void *"], 0, 0, null));
    const bytes = Buffer.alloc(length);
    const read = [0];
    check(
      call(
        stream,
        3,
        ["void *", "uint32_t", "_Out_ uint32_t *"],
        bytes,
        length,
        read,
      ),
    );
    if (read[0] !== length) throw Error("Incomplete speech audio.");
    const samples = Float32Array.from(
      new Int16Array(bytes.buffer, bytes.byteOffset, length / 2),
      (v) => v / 32768,
    );
    return { samples, sampleRate };
  } finally {
    for (const ref of refs.reverse()) call(ref, 2, []); // Release
    uninit();
  }
}
if (!isMainThread) {
  const audio = render(workerData);
  parentPort.postMessage(audio, audio.samples ? [audio.samples.buffer] : []);
}
module.exports = { synthesize };
