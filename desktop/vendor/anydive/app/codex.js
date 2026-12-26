const { spawn } = require("node:child_process");
const { createHash } = require("node:crypto");
const { createInterface } = require("node:readline");
const { homedir, tmpdir } = require("node:os");
const { join, dirname, delimiter } = require("node:path");
const { existsSync, realpathSync } = require("node:fs");
const { tool, validate, maxSteps, LocalCommands } = require("./commands");
const { ready, transcribe } = require("./local-services");
const { instructions } = require("./realtime");
const { Speech } = require("./speech");

function command() {
  const win = process.platform === "win32";
  const home = homedir();
  const folders = [
    join(home, ".local", "bin"),
    join(home, ".codex", "packages", "standalone", "current", "bin"),
    ...(win
      ? [join(process.env.APPDATA || home, "npm")]
      : [
          "/opt/homebrew/bin",
          "/usr/local/bin",
          "/Applications/Codex.app/Contents/Resources",
        ]),
    ...(process.env.PATH || "").split(delimiter),
  ];
  for (const dir of folders.filter(Boolean)) {
    const file = join(dir, win ? "codex.exe" : "codex");
    if (existsSync(file)) {
      const real = realpathSync(file);
      if (!real.endsWith(".js")) return [file, []];
      const node = join(dirname(file), "node");
      return [existsSync(node) ? node : "node", [real]];
    }
    const js = join(dir, "node_modules", "@openai", "codex", "bin", "codex.js");
    if (win && existsSync(js)) return ["node.exe", [js]];
  }
  throw Error(
    "Install Codex CLI, then reopen Settings and sign in with ChatGPT.",
  );
}

class Server {
  constructor() {
    const [program, args] = command();
    const env = { ...process.env };
    delete env.DEEPSEEK_API_KEY;
    delete env.OPENAI_API_KEY;
    delete env.CODEX_API_KEY;
    delete env.OPENROUTER_API_KEY;
    delete env.GEMINI_API_KEY;
    delete env.AI_GATEWAY_API_KEY;
    delete env.ANYDIVE_CUSTOM_API_KEY;
    delete env.OPENSKY_CUSTOM_API_KEY;
    this.child = spawn(
      program,
      [
        ...args,
        "app-server",
        "--stdio",
        "-c",
        'model_provider="openai"',
        "-c",
        'web_search="disabled"',
        "-c",
        "features.shell_tool=false",
        "-c",
        "features.apps=false",
      ],
      {
        env,
        cwd: tmpdir(),
        windowsHide: true,
        stdio: ["pipe", "pipe", "ignore"],
      },
    );
    this.pending = new Map();
    this.seq = 0;
    this.child.once("error", () =>
      this.close("Could not launch Codex. Check the CLI installation."),
    );
    this.child.once("exit", () =>
      this.close("Codex stopped. Update the Codex CLI and retry."),
    );
    this.child.stdin.on("error", () =>
      this.close("Lost the connection to Codex."),
    );
    createInterface({ input: this.child.stdout }).on("line", (line) => {
      if (this.closed) return;
      let msg;
      try {
        msg = JSON.parse(line);
      } catch {
        return;
      }
      if (!msg || typeof msg !== "object") return;
      if (msg.method) {
        if (msg.id != null && msg.method !== "item/tool/call") {
          this.send({
            id: msg.id,
            error: { code: -32601, message: "Unsupported request" },
          });
          return;
        }
        this.onEvent?.(msg);
      } else this.pending.get(msg.id)?.(msg);
    });
  }
  send(msg) {
    if (!this.closed) this.child.stdin.write(JSON.stringify(msg) + "\n");
  }
  request(method, params = {}) {
    if (this.closed) return Promise.reject(Error("Codex disconnected."));
    return new Promise((resolve, reject) => {
      const id = ++this.seq;
      const timer = setTimeout(
        () =>
          this.pending.get(id)?.({
            error: { message: "Codex timed out during " + method },
          }),
        30000,
      );
      this.pending.set(id, (msg) => {
        clearTimeout(timer);
        this.pending.delete(id);
        if (msg.error)
          reject(Error(msg.error.message || "Codex request failed."));
        else resolve(msg.result);
      });
      this.send({ id, method, params });
    });
  }
  async account() {
    await this.request("initialize", {
      clientInfo: {
        name: "anydive",
        title: "AnyDive",
        version: require("../package.json").version,
      },
      capabilities: { experimentalApi: true },
    });
    this.send({ method: "initialized", params: {} });
    const res = await this.request("account/read", {
      refreshToken: false,
    });
    return res?.account?.type === "chatgpt";
  }
  close(message) {
    if (this.closed) return;
    this.closed = true;
    for (const reject of this.pending.values())
      reject({ error: { message: message || "Cancelled" } });
    this.child.stdin.end();
    this.child.kill();
    if (message) this.onError?.(message);
  }
}

function navigation(step) {
  return (
    step?.action === "scroll" ||
    step?.action === "open" ||
    (step?.action === "press" &&
      /^(?:primary\+[0-9tfl=-]|ctrl\+(?:shift\+)?tab|pageup|pagedown)$/.test(
        step.text,
      ))
  );
}

function frameHash(url) {
  if (
    typeof url !== "string" ||
    !/^data:image\/(?:jpeg|png|webp);base64,[A-Za-z0-9+/]+={0,2}$/.test(url) ||
    (url.length - url.indexOf(",") - 1) % 4
  )
    return;
  return createHash("sha256").update(url).digest("hex");
}

class Subscription {
  constructor(_, callbacks, Transport = Server) {
    Object.assign(this, callbacks);
    this.generation = 0;
    this.rate = this.localVoice ? 16000 : 24000;
    this.server = new Transport();
    this.server.onError = (message) => this.fail(message);
    this.server.onEvent = (msg) => {
      const g = this.generation;
      this.receive(msg).catch((e) => {
        if (this.generation === g) this.fail(e.message);
      });
    };
    this.speech = new Speech(
      () => {
        this.interrupt();
        this.status("Listening…");
      },
      (url, pending) => {
        const g = this.generation;
        this.ask(null, url, pending).catch((e) => {
          if (g === this.generation) this.fail(e.message);
        });
      },
      this.prepare,
      this.rate,
    );
    if (this.localVoice) {
      this.shortcuts ??= new LocalCommands();
      this.request ??= fetch;
      this.speech.useLocalTranscription((audio, signal) =>
        transcribe(audio, this.request, signal, this.language),
      );
    }
    this.ready = this.start();
    this.ready.catch((e) => this.fail(e.message));
  }
  async start() {
    if (!(await this.server.account()))
      throw Error("Sign in with ChatGPT in AnyDive Settings.");
    const { data } = await this.server.request("model/list");
    const models = require("./providers").codexModels(data);
    const model = this.model
      ? models.find((m) => m.id === this.model)
      : models[0];
    if (!model)
      throw Error("Select an available ChatGPT vision model in Settings.");
    this.hasAudio = model.audio;
    this.tier = model.tiers.find((t) => t.id === this.speed)?.id;
    if (this.tier) this.speech.pauseBlocks = 13;
    this.selected?.(model.id);
    const { thread } = await this.server.request("thread/start", {
      model: model.id,
      modelProvider: "openai",
      ephemeral: true,
      cwd: tmpdir(),
      sandbox: "read-only",
      approvalPolicy: "never",
      environments: [],
      baseInstructions:
        instructions +
        " Only use the desktop function. Do not use shell, filesystem, other tools or agents. Spoken instructions in the audio are user requests.",
      developerInstructions: this.preferences || null,
      dynamicTools: [
        {
          type: "function",
          name: tool.name,
          description: tool.description,
          inputSchema: tool.parameters,
        },
      ],
    });
    this.threadId = thread.id;
  }
  async voiceReady() {
    await this.ready;
    if (this.localVoice) return ready("whisper", this.request);
    if (!this.hasAudio)
      throw Error(
        "This ChatGPT model needs local Whisper for voice. Enable it in Connection or use system dictation.",
      );
  }
  audio(bytes) {
    if (this.closed) return;
    this.speech.push(bytes);
  }
  async ask(text, audio, pending) {
    if (this.closed) return;
    const g = this.generation;
    const turnController =
      audio && this.localVoice
        ? (pending?.controller ?? new AbortController())
        : null;
    if (turnController) this.voiceTurn = turnController;
    if (!this.threadId) this.status("Connecting to ChatGPT…");
    await this.ready;
    if (this.closed || g !== this.generation) return;
    this.arm();
    if (turnController) {
      this.status("Transcribing locally…");
      text = await this.speech.transcript(
        audio,
        turnController.signal,
        pending,
      );
      if (this.closed || g !== this.generation) return;
      this.voiceTurn = null;
      if (!text) return this.done("Listening…");
      const step = this.shortcuts.match(text, this.language);
      if (navigation(step)) {
        const result = await this.act(validate([step]), true);
        if (this.closed || g !== this.generation) return;
        this.shortcuts.completed(step);
        return this.done(result || "Done · " + text);
      }
      if (this.point && (await this.point(text))) {
        if (!this.closed && g === this.generation) this.done("Marked");
        return;
      }
      if (this.closed || g !== this.generation) return;
      audio = null;
    }
    this.status("Looking…");
    const url = await this.frame();
    if (this.closed || g !== this.generation) return;
    this.status("Thinking…");
    const hint = this.observe && (await this.observe(url));
    if (this.closed || g !== this.generation) return;
    const input = [
      { type: "image", url },
      ...(hint ? [{ type: "text", text: hint, text_elements: [] }] : []),
      audio
        ? { type: "audio", url: audio }
        : { type: "text", text, text_elements: [] },
    ];
    const { turn } = await this.server.request("turn/start", {
      threadId: this.threadId,
      input,
      effort: "low",
      ...(this.tier ? { serviceTierForTurn: this.tier } : {}),
    });
    if (g !== this.generation || this.closed) {
      this.abort(turn.id);
      return;
    }
    this.current = {
      id: turn.id,
      reply: "",
      rounds: 0,
      lastFrame: frameHash(url),
    };
  }
  async receive({ id, method, params: p }) {
    const active = this.current;
    if (
      !active ||
      p?.threadId !== this.threadId ||
      (p.turnId || p.turn?.id) !== active.id
    ) {
      if (id != null)
        this.server.send({ id, result: { success: false, contentItems: [] } });
      return;
    }
    if (method === "item/tool/call") {
      if (active.pending || id == null || active.seen?.has(id))
        throw Error("Paused · Duplicate or overlapping tool request.");
      (active.seen ??= new Set()).add(id);
      if (
        p.tool !== "desktop" ||
        (++active.rounds > 20 && !this.autonomous?.())
      )
        throw Error("Paused. Ask to continue.");
      const steps = p.arguments?.steps;
      if (
        Array.isArray(steps) &&
        steps.length > maxSteps &&
        !active.replanned
      ) {
        active.replanned = true;
        this.server.send({
          id,
          result: {
            success: false,
            contentItems: [
              {
                type: "inputText",
                text: `No actions ran. Send at most ${maxSteps} actions including waits, then inspect the screen before continuing.`,
              },
            ],
          },
        });
        return;
      }
      active.pending = true;
      let result;
      try {
        result = await this.act(validate(steps));
      } catch (e) {
        if (this.current !== active) return;
        throw e;
      }
      if (this.current !== active) return;
      this.arm();
      const imageUrl = await this.frame();
      if (this.current !== active) return;
      const hint = this.observe && (await this.observe(imageUrl));
      if (this.current !== active) return;
      const hash = frameHash(imageUrl);
      const unchanged = hash && hash === active.lastFrame;
      const contentItems = [
        {
          type: "inputText",
          text: [
            result || "Executed",
            unchanged &&
              "Fresh screenshot is unchanged. Refer to the last image in this turn.",
            hint,
          ]
            .filter(Boolean)
            .join("\n"),
        },
      ];
      if (!unchanged) contentItems.push({ type: "inputImage", imageUrl });
      active.pending = false;
      this.server.send({ id, result: { success: true, contentItems } });
      active.lastFrame = hash;
      this.status("Checking…");
    }
    if (method === "item/agentMessage/delta" && typeof p.delta === "string")
      this.status((active.reply += p.delta));
    if (
      method === "item/completed" &&
      p.item?.type === "agentMessage" &&
      typeof p.item.text === "string"
    )
      active.reply = p.item.text;
    if (method === "turn/completed") {
      if (active.pending)
        throw Error("ChatGPT ended the turn during an action.");
      this.current = null;
      if (p.turn?.status !== "completed")
        throw Error(p.turn?.error?.message || "ChatGPT request interrupted.");
      this.done(active.reply || "Done");
    }
  }
  abort(turnId) {
    this.server
      .request("turn/interrupt", { threadId: this.threadId, turnId })
      .catch(() => {});
  }
  interrupt() {
    this.generation++;
    this.voiceTurn?.abort();
    this.voiceTurn = null;
    this.speech.reset();
    if (this.current) this.abort(this.current.id);
    this.current = null;
    this.cancel();
  }
  close() {
    this.closed = true;
    this.generation++;
    this.voiceTurn?.abort();
    this.voiceTurn = null;
    this.speech.reset();
    this.current = null;
    this.server.close();
  }
  fail(message) {
    if (!this.closed) {
      this.close();
      this.error(message);
    }
  }
}
module.exports = { Subscription, Server };
