const path = require("node:path");
let binding,
  sequence = 0;
function nativeSpeech() {
  if (binding) return binding;
  const ffi = require("koffi");
  const lib = ffi.load(path.join(process.resourcesPath, "Speech.dylib"));
  binding = {
    info: lib.func(
      "int32_t anydive_speech_info(const char *, _Out_ void *, int32_t)",
    ),
    open: lib.func("void anydive_speech_open(uint32_t, const char *, bool)"),
    begin: lib.func("bool anydive_speech_begin(uint32_t, uint32_t)"),
    audio: lib.func(
      "bool anydive_speech_audio(uint32_t, uint32_t, const void *, int32_t)",
    ),
    end: lib.func("void anydive_speech_end(uint32_t, uint32_t)"),
    cancel: lib.func("void anydive_speech_cancel(uint32_t)"),
    context: lib.func("int32_t anydive_speech_context(uint32_t, const char *)"),
    romanize: lib.func(
      "int32_t anydive_speech_romanize(const char *, _Out_ void *, int32_t)",
    ),
    close: lib.func("void anydive_speech_close(uint32_t)"),
    read: lib.func(
      "int32_t anydive_speech_read(uint32_t, _Out_ void *, int32_t)",
    ),
  };
  return binding;
}
function speechLocale(language) {
  return (
    {
      zh: "zh-CN",
      "zh-Hans": "zh-CN",
      "zh-Hant": "zh-TW",
      yue: "zh-HK",
      en: "en-US",
      auto: "",
    }[language] ??
    language ??
    ""
  );
}
function macSpeechInfo(language, native = nativeSpeech()) {
  const buffer = Buffer.alloc(65536);
  const size = native.info(speechLocale(language), buffer, buffer.length);
  if (size <= 0 || size > buffer.length)
    throw Error("Could not check Apple Speech on this Mac.");
  return JSON.parse(buffer.toString("utf8", 0, size));
}
function macSpeechRomanize(text, native) {
  if (typeof text !== "string" || !text.trim()) return [];
  try {
    const api = native || nativeSpeech();
    if (typeof api.romanize !== "function") return [];
    const buffer = Buffer.alloc(2048);
    const size = api.romanize(text.trim().slice(0, 128), buffer, buffer.length);
    if (size <= 0 || size > buffer.length) return [];
    const value = JSON.parse(buffer.toString("utf8", 0, size));
    return Array.isArray(value)
      ? value.filter(
          (part) => typeof part === "string" && /^[a-z]{1,12}$/iu.test(part),
        )
      : [];
  } catch {
    return [];
  }
}
const errors = {
  permission:
    "Allow Speech Recognition for AnyDive in System Settings → Privacy & Security, then try again.",
  language:
    "Apple Speech does not support the selected language. Choose another language in Settings.",
  "on-device":
    "On-device recognition is unavailable for this language or Mac. Enable Dictation and download its language in System Settings.",
  unavailable:
    "Apple Speech is unavailable. Check Dictation and its language in System Settings, then try again.",
  overflow: "Audio processing fell behind. Microphone stopped.",
  recognition: "Apple speech recognition failed. Please restart voice input.",
};
function recognitionError(event, translate = (s) => s) {
  const detail = (Array.isArray(event.details) ? event.details : []).slice(
    0,
    4,
  );
  const has = (domain, codes) =>
    detail.some((e) => e.domain === domain && codes.includes(e.code));
  let message = errors[event.code] || errors.recognition;
  if (has("kLSRErrorDomain", [102])) message = errors["on-device"];
  else if (has("kLSRErrorDomain", [201]))
    message =
      "Turn on Dictation in System Settings → Keyboard, then download the selected dictation language.";
  else if (has("kAFAssistantErrorDomain", [1700])) message = errors.permission;
  else if (has("kAFAssistantErrorDomain", [1101, 1107]))
    message =
      "The Apple speech service disconnected. Check Dictation and its language in System Settings, then restart voice input.";
  else if (has("kAFAssistantErrorDomain", [1100]))
    message =
      "Apple Speech is still finishing the previous recording. Stop voice input, wait a moment and try again.";
  const codes = detail
    .filter((e) => typeof e.domain === "string" && Number.isSafeInteger(e.code))
    .map((e) => e.domain.replace(/[\p{Cc}]/gu, "").slice(0, 160) + " " + e.code)
    .join(" → ");
  const locale =
    typeof event.locale === "string" ? event.locale.slice(0, 80) : "";
  return (
    translate(message) +
    (codes ? " (" + [locale, codes].filter(Boolean).join(" · ") + ")" : "")
  );
}

class MacSpeech {
  constructor(
    language,
    allowOnline = false,
    translate = (s) => s,
    native = nativeSpeech(),
  ) {
    this.native = native;
    this.tr = translate;
    this.id = ++sequence;
    this.buffer = Buffer.alloc(65536);
    this.ready = new Promise((resolve, reject) => {
      this.resolve = resolve;
      this.reject = reject;
    });
    native.open(this.id, speechLocale(language), !allowOnline);
    this.poll = setInterval(() => this.drain(), 25);
    this.timeout = setTimeout(
      () =>
        this.fail(
          "Speech recognition permission timed out. Start voice input again.",
        ),
      120000,
    );
  }
  drain() {
    try {
      for (let i = 0; i < 128 && !this.closed; i++) {
        const size = this.native.read(this.id, this.buffer, this.buffer.length);
        if (size === 0) break;
        if (size < 0 || size > this.buffer.length) throw Error();
        const event = JSON.parse(this.buffer.toString("utf8", 0, size));
        if (event.type === "ready") {
          clearTimeout(this.timeout);
          this.resolved = true;
          this.resolve(event);
        } else if (event.type === "error") {
          this.fail(recognitionError(event, this.tr));
        } else this.onEvent?.(event);
      }
    } catch {
      this.fail(errors.recognition);
    }
  }
  fail(message) {
    if (this.closed) return;
    const error = new Error(this.tr(message));
    if (!this.resolved) this.reject(error);
    else this.onEvent?.({ type: "error", message: error.message });
    this.close();
  }
  begin(id) {
    if (!this.native.begin(this.id, id))
      throw Error(this.tr(errors.recognition));
  }
  setContext(terms) {
    if (this.closed || !Array.isArray(terms)) return 0;
    const safe = [];
    for (const value of new Set(terms)) {
      if (
        typeof value !== "string" ||
        value.length < 2 ||
        value.length > 64 ||
        /[\p{Cc}]/u.test(value)
      )
        continue;
      if (
        safe.length >= 96 ||
        Buffer.byteLength(JSON.stringify([...safe, value])) > 16000
      )
        break;
      safe.push(value);
    }
    return this.native.context?.(this.id, JSON.stringify(safe)) ?? 0;
  }
  audio(id, bytes) {
    // Speech can finish on its worker queue before the final event is polled.
    // Keep unaccepted PCM in the adapter until that event advances the task.
    return this.native.audio(this.id, id, bytes, bytes.length / 2);
  }
  end(id) {
    this.native.end(this.id, id);
  }
  cancel() {
    if (!this.resolved) this.close();
    else if (!this.closed) this.native.cancel(this.id);
  }
  close() {
    if (this.closed) return;
    this.closed = true;
    clearInterval(this.poll);
    clearTimeout(this.timeout);
    this.native.close(this.id);
    if (!this.resolved) this.reject(Error("Cancelled"));
  }
}
module.exports = {
  MacSpeech,
  speechLocale,
  recognitionError,
  macSpeechInfo,
  macSpeechRomanize,
};
