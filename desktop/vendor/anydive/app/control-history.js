const fs = require("node:fs");
const { redact } = require("./freefall/redact");
const { traceEntry } = require("./windows/trace");
const limit = 50;
function clean(value, key) {
  return redact(value ?? "", key)
    .replace(/data:[^\s"'<>]+/gi, "[data]")
    .replace(/https?:\/\/[^\s"'<>]+/gi, "[url]")
    .replace(
      /((?:password|passwd|api[_ -]?key|secret|token|密码|密钥|验证码)\s*(?:is|是|为|[:=：])?\s*)[^\s,;，。]+/gi,
      "$1[redacted]",
    )
    .slice(0, 2000);
}
function commands(value, key) {
  // Rejected batches can contain inline commands or literal backslash-newlines.
  // Never try to infer a safe trailing command from malformed text.
  return clean(value, key).replace(
    /(\\[rn]|\b)(type|paste)\b[^\r\n]*/gi,
    "$1$2 [redacted]",
  );
}
// Strict allow-list: raw packets, image data, URLs and provider headers
// must never hitch a ride into history as diagnostics.
function metrics(raw) {
  if (!raw) return;
  const data = {};
  for (const key of "round attempt revision capture encode settle firstPacket firstCommand modelMs execution overlap firstInput firstEffect keyAgeMs sinceAutoKeyMs bytes attempts retryMs afterFrame changeScore similarClicks overlappingCrops repeatedCycles stalledScrolls pastImages visualFacts taskItems pendingFrames unreadFrames recalledFrames motionFrames reviews stalledOutcomes".split(
    " ",
  )) {
    if (Number.isFinite(raw[key]) && raw[key] >= 0) data[key] = raw[key];
  }
  if (typeof raw.screenChanged === "boolean")
    data.screenChanged = raw.screenChanged;
  if (["WS", "SSE", "HTTPS"].includes(raw.transport))
    data.transport = raw.transport;
  if (
    ["delta", "checkpoint", "changed", "expired", "periodic", "http"].includes(
      raw.chain,
    )
  )
    data.chain = raw.chain;
  if (["sent", "unknown", "none"].includes(raw.dispatch))
    data.dispatch = raw.dispatch;
  return data;
}
class ControlHistory {
  constructor(file, storage, enabled = true) {
    this.file = file;
    this.storage = storage;
    this.enabled = enabled;
    this.rows = [];
    this.durable = false;
    this.version = 0;
    this.ready = this.load();
  }
  async load() {
    const prior = this.rows;
    let migrate = false;
    try {
      if (!(await this.storage.isAsyncEncryptionAvailable())) return;
      if (fs.existsSync(this.file) && prior === this.rows) {
        const { result, shouldReEncrypt } =
          await this.storage.decryptStringAsync(fs.readFileSync(this.file));
        if (prior === this.rows) {
          const stored = JSON.parse(result);
          if (!Array.isArray(stored)) return;
          for (const row of stored) {
            if (row.state === "running") row.state = "interrupted";
            for (const key of ["references", "summary", "visual"]) {
              const job = row.memory?.[key];
              if (["queued", "running"].includes(job?.status))
                job.status = "interrupted";
            }
            for (const event of row.events ?? []) {
              event.commands = commands(event.commands);
              event.discarded = commands(event.discarded);
            }
          }
          this.rows = [...this.rows, ...stored].slice(0, limit);
          migrate = shouldReEncrypt;
        }
      }
      this.durable = true;
      if (migrate && this.rows.length) await this.flush();
      else if (prior.length) this.changed();
    } catch {}
  }
  snapshot() {
    return {
      enabled: this.enabled,
      durable: this.durable,
      rows: this.rows.map(({ recovery, ...row }) => ({
        ...row,
        ...(recovery && { resumable: true }),
      })),
    };
  }
  forget() {
    for (const row of this.rows) delete row.recovery;
    this.changed();
  }
  remember(row, state, route, key) {
    if (!this.enabled || !row || this.current !== row || !route) return;
    this.forget();
    // Never recover a truncated or redacted instruction. No screenshot,
    // typed payload, pending DSL or coordinate is part of a checkpoint.
    if (
      !state.updates.length ||
      state.updates.some((u) => !u.text || clean(u.text, key) !== u.text)
    )
      return;
    row.recovery = {
      v: 1,
      route,
      id: state.id,
      revision: state.revision,
      progress: state.progress,
      frame: state.frame,
      round: state.round,
      uncertain: state.uncertain,
      updates: state.updates.map(({ revision, text }) => ({ revision, text })),
      milestones: state.milestones.map(
        ({ frame, actions, partialCharacters, effect }) => ({
          frame,
          actions: actions.filter((a) =>
            /^(click|double|right|press|hotkey|drag|type|paste|scroll|down|up|keydown|keyup|release)$/.test(
              a,
            ),
          ),
          ...(effect === "unknown" && { effect }),
          ...(Number.isSafeInteger(partialCharacters) && { partialCharacters }),
        }),
      ),
    };
  }
  recovery(route) {
    if (!this.enabled) return;
    const row = this.rows.find((r) => r.recovery);
    const saved = row?.recovery;
    if (
      saved?.v !== 1 ||
      saved.route !== route ||
      !["paused", "failed", "interrupted", "rejected", "unverified"].includes(
        row.state,
      )
    )
      return;
    if (
      !Array.isArray(saved.updates) ||
      !saved.updates.length ||
      !Array.isArray(saved.milestones) ||
      saved.updates.some((u) => !u.text || clean(u.text) !== u.text)
    )
      return;
    return structuredClone(saved);
  }
  changed() {
    if (!this.durable || this.timer) return;
    this.timer = setTimeout(() => this.flush(), 400);
    this.timer.unref?.();
  }
  async flush() {
    clearTimeout(this.timer);
    this.timer = null;
    if (!this.durable || !this.rows.length) return;
    try {
      const max = 2 * 1024 * 1024;
      let used = 2;
      for (let i = 0; i < this.rows.length; i++) {
        used += Buffer.byteLength(JSON.stringify(this.rows[i])) + (i ? 1 : 0);
        if (i && used > max) {
          this.rows.length = i;
          break;
        }
      }
      const version = ++this.version;
      const blob = await this.storage.encryptStringAsync(
        JSON.stringify(this.rows),
      );
      if (version !== this.version) return;
      fs.writeFileSync(this.file + ".tmp", blob, { mode: 0o600 });
      fs.renameSync(this.file + ".tmp", this.file);
    } catch {
      this.durable = false;
    }
  }
  clear() {
    this.version++;
    clearTimeout(this.timer);
    this.timer = null;
    for (const name of [this.file, this.file + ".tmp"])
      if (fs.existsSync(name)) fs.unlinkSync(name);
    this.rows = [];
    this.current = null;
  }
  start(input, model, source = "text", key = "", voiceModel = "") {
    if (!this.enabled) return;
    this.finish("interrupted");
    const row = {
      time: Date.now(),
      source,
      model: clean(model, key),
      voiceModel: clean(voiceModel, key),
      input: clean(input, key),
      state: "running",
      events: [],
    };
    this.current = row;
    this.rows.unshift(row);
    this.rows.length = Math.min(this.rows.length, limit);
    this.changed();
    return row;
  }
  // A background request can finish after the next row was opened. Only
  // update its original row and never recreate a cleared or evicted record.
  memory(row, kind, stats) {
    if (!row || !this.enabled || !this.rows.includes(row)) return;
    const count = (n) => Number.isSafeInteger(n) && n >= 0;
    if (kind === "context") {
      if (!count(stats.references) || !count(stats.notes)) return;
      row.memory ??= {};
      row.memory.context = { references: stats.references, notes: stats.notes };
    } else {
      if (
        !["summary", "references", "visual"].includes(kind) ||
        ![
          "queued",
          "running",
          "preempted",
          "cancelled",
          "timeout",
          "failed",
          "invalid",
          "success",
        ].includes(stats.status)
      )
        return;
      const job = { status: stats.status };
      for (const key of ["elapsed", "tokens", "count"])
        if (count(stats[key])) job[key] = stats[key];
      if (job.tokens && stats.estimated === true) job.estimated = true;
      row.memory ??= {};
      if (kind === "visual") {
        const previous = row.memory.visual;
        job.tokens = (previous?.tokens ?? 0) + (job.tokens ?? 0);
        if (previous?.estimated) job.estimated = true;
        if (previous?.count != null) job.count ??= previous.count;
      }
      row.memory[kind] = job;
    }
    this.changed();
  }
  voice(row, text, metrics, key = "") {
    if (!row || !metrics) return;
    row.input = clean(text, key);
    row.voice = {
      segments: metrics.segments,
      reconnects: metrics.reconnects,
      retries: metrics.retries || [],
      total: Math.round(metrics.totalMs),
      caption: Math.round(metrics.firstCaptionMs),
    };
    this.changed();
  }
  event(row, raw, key = "") {
    if (!row || !this.enabled || !this.rows.includes(row)) return;
    const item = traceEntry(raw, key);
    const e = {
      ...item,
      time: Date.now(),
      commands: commands(item.commands, key),
      discarded: commands(item.discarded, key),
      detail: clean(item.detail, key),
      answer: clean(item.answer, key),
      tokens: Number(raw.tokens) || 0,
      estimated: !!raw.estimated,
      ...(raw.timing && { timing: metrics(raw.timing) }),
      ...(["stream", "fallback"].includes(raw.inklingMode) && {
        inklingMode: raw.inklingMode,
      }),
      ...((raw.timing || ["stream", "fallback"].includes(raw.inklingMode)) && {
        cachedTokens:
          Number.isSafeInteger(raw.cachedTokens) &&
          raw.cachedTokens >= 0 &&
          raw.cachedTokens <= raw.inputTokens
            ? raw.cachedTokens
            : undefined,
        writtenTokens:
          Number.isSafeInteger(raw.writtenTokens) &&
          raw.writtenTokens >= 0 &&
          raw.writtenTokens <= raw.inputTokens
            ? raw.writtenTokens
            : undefined,
        inputTokens: Number.isSafeInteger(raw.inputTokens)
          ? raw.inputTokens
          : undefined,
        reasoningTokens:
          Number.isSafeInteger(raw.reasoningTokens) &&
          raw.reasoningTokens >= 0 &&
          raw.reasoningTokens <= (raw.outputTokens ?? raw.tokens)
            ? raw.reasoningTokens
            : undefined,
        outputTokens: Number.isSafeInteger(raw.outputTokens)
          ? raw.outputTokens
          : undefined,
      }),
    };
    // Replace in-flight entries only within the same task and frame.
    const last = row.events.at(-1);
    if (last?.state === "running" && last.frame === e.frame) row.events.pop();
    row.events.push(e);
    if (row.events.length > 80) {
      row.events.shift();
      row.truncated = true;
    }
    this.changed();
  }
  finish(state, result = "", row = this.current, key = "") {
    if (!row || row !== this.current) return;
    row.state = state;
    row.result = clean(result, key);
    row.elapsed = Date.now() - row.time;
    this.current = null;
    this.changed();
  }
}
module.exports = { ControlHistory, clean };
