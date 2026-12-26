const $ = (id) => document.getElementById(id);
const input = $("prompt");
const defaultPrompt = input.placeholder;
let commandDone;
function applyLanguage(settings) {
  showMode(settings.dryRun);
  if (settings.platform === "win32") {
    windowsBar.init();
    $("pilotInputNotice").textContent = tr(
      "Screen capture runs during tasks. Keyboard and mouse actions run automatically. Sending and deleting can happen without a confirmation prompt. Press Esc to pause or open the command bar to add instructions.",
    );
  }
  const entry = settings.languages.find((l) => l.id === settings.language);
  commandDone = entry?.status?.done;
  input.lang = $("answer").lang = entry?.id || "";
  input.placeholder =
    entry?.examples && entry.id !== "en"
      ? "“" + entry.examples[0] + "”"
      : tr(defaultPrompt);
  refresh();
}
let voice = false,
  busy = false,
  stream,
  context,
  recorder,
  display,
  opening,
  version = 0;
const video = document.createElement("video");
video.muted = true;
const panel = document.querySelector("main");
function resizeBar() {
  const style = getComputedStyle(panel);
  const height =
    panel.offsetHeight +
    parseFloat(style.marginTop) +
    parseFloat(style.marginBottom);
  anydive.send("resize", height, !$("settings").hidden, panel.dataset.mode);
}
new ResizeObserver(resizeBar).observe(panel);

const voicePlayback = new VoicePlayback(
  (value) => anydive.send("narrationState", value),
  () => stream?.getAudioTracks()[0],
);
let narrating = false,
  waiting = false,
  activeQuestion;
function questionCard(data) {
  activeQuestion = data?.id;
  waiting = !!data;
  $("clarify").hidden = !waiting;
  $("clarifyOptions").replaceChildren();
  $("clarifyText").textContent = data?.question || "";
  if (data) {
    $("clarifyTitle").textContent = tr("Waiting for reply");
    $("clarifyHint").textContent = tr(
      voice ? "Reply by voice or type above" : "Type your reply above",
    );
    for (const option of data.options) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = option;
      btn.onclick = () => {
        if (!waiting || activeQuestion !== data.id) return;
        for (const button of $("clarifyOptions").children)
          button.disabled = true;
        anydive.send("command", option, data.id);
      };
      $("clarifyOptions").append(btn);
    }
  }
  refresh();
}
let listeningMessage = false;
function syncResponse() {
  $("response").hidden =
    !$("answer").textContent ||
    (listeningMessage && voice && !$("identity").hidden);
}
function showReplyMode() {
  const button = $("replyAudio");
  button.hidden = !prefs?.replyControl;
  if (button.hidden) return;
  const on = prefs.speakReplies === true;
  button.setAttribute("aria-pressed", String(on));
  button.setAttribute("aria-label", tr("Spoken replies"));
  button.title = tr(
    on
      ? "Spoken replies on · Click to mute"
      : "Spoken replies off · Click to unmute",
  );
}
$("replyAudio").onclick = async () => {
  const button = $("replyAudio");
  button.disabled = true;
  try {
    const on = await anydive.invoke("replyAudio", !prefs.speakReplies);
    prefs.speakReplies = on;
    $("pilotSpeak").checked = $("speakReplies").checked = on;
    showReplyMode();
  } catch (error) {
    fail(error);
  } finally {
    button.disabled = false;
  }
};
function showTaskStatus() {
  const button = $("taskStatus");
  button.hidden = prefs?.platform !== "darwin";
  if (button.hidden) return;
  const on = prefs.showTaskStatus !== false;
  button.setAttribute("aria-pressed", String(on));
  button.setAttribute("aria-label", tr("Show task status in menu bar"));
  button.title = tr(
    on ? "Hide task status in menu bar" : "Show task status in menu bar",
  );
}
$("taskStatus").onclick = async () => {
  const button = $("taskStatus");
  button.disabled = true;
  try {
    prefs.showTaskStatus = await anydive.invoke(
      "taskStatus",
      !prefs.showTaskStatus,
    );
    showTaskStatus();
  } catch (error) {
    fail(error);
  } finally {
    button.disabled = false;
  }
};
function refresh() {
  showTaskStatus();
  showReplyMode();
  const text = !!input.value.trim();
  const textOnly =
    (prefs?.provider === "deepseek" && !prefs.deepseekRealtime) ||
    (prefs?.platform === "win32" &&
      (prefs.provider === "vercel" ||
        (prefs.provider === "custom" && !prefs.replyControl)));
  const vision = $("vision");
  if (vision) {
    vision.hidden = !prefs?.visionProvider;
    vision.disabled = busy;
    vision.setAttribute("aria-pressed", String(!!prefs?.visionEnabled));
    vision.textContent = tr(
      prefs?.autoInput
        ? "Auto vision"
        : prefs?.visionEnabled
          ? "Vision on"
          : "Vision",
    );
    vision.title = tr(
      prefs?.visionEnabled
        ? "Turn off screen sharing"
        : "Share the main display with {provider}?",
      { provider: prefs?.visionProvider },
    );
  }
  $("go").disabled = textOnly && !text;
  $("go").classList.toggle("text", text || textOnly);
  $("go").classList.toggle("voice", voice);
  $("go").title =
    text || textOnly
      ? tr("Run command")
      : voice
        ? tr("End voice")
        : tr("Start voice");
  $("go").setAttribute("aria-label", $("go").title);
  $("stop").hidden = !busy && !voice;
  $("state").textContent = narrating
    ? tr("Speaking")
    : waiting
      ? tr("Waiting for reply")
      : voice
        ? prefs?.liveModels?.[prefs.provider] || prefs?.provider === "minicpm"
          ? tr("Sharing mic + screen")
          : tr("Listening")
        : busy
          ? tr("Working")
          : "";
  $("identity").classList.toggle("listening", voice);
  if (prefs?.platform === "win32") windowsBar.update();
  syncResponse();
}
function status(text) {
  listeningMessage = text === "Listening…" || text === tr("Listening…");
  $("answer").textContent =
    text === "Done"
      ? commandDone || tr(text)
      : text === "Listening…"
        ? tr(text)
        : text;
  syncResponse();
  if (prefs?.platform === "win32") windowsBar.status(text);
  $("answer").scrollTop = $("answer").scrollHeight;
}
function fail(e) {
  status(
    tr(e.message.replace(/^Error invoking remote method '[^']+': Error: /, "")),
  );
}
input.oninput = (event) => {
  refresh();
  if (
    $("settings").hidden &&
    input.value &&
    (input.value.length === 1 || input.value === event?.data)
  )
    anydive.send("warm");
};
$("dismiss").onclick = () => {
  status("");
  if (prefs?.platform === "win32") traceView.clear();
};
function release() {
  version++;
  if (recorder?.state === "recording") recorder.stop();
  display?.getTracks().forEach((t) => t.stop());
  display = null;
  video.srcObject = null;
  frameCanvas.width = 0;
  opening = null;
}
function caption(data) {
  const history = $("spoken"),
    draft = $("draft"),
    panel = $("captions");
  if (!data) history.textContent = draft.textContent = "";
  else if (data.final) {
    history.textContent = (history.textContent + data.text + "\n").slice(-4000);
    draft.textContent = "";
  } else draft.textContent = data.text;
  panel.hidden = !history.textContent.trim() && !draft.textContent.trim();
  panel.scrollTop = panel.scrollHeight;
}
function reset() {
  voicePlayback.close();
  narrating = false;
  $("speechError").hidden = true;
  questionCard(null);
  caption(null);
  release();
  context?.close();
  context = null;
  stream?.getTracks().forEach((t) => t.stop());
  stream = null;
  voice = busy = false;
  refresh();
}
async function startVoice(automatic) {
  const v = version;
  const session = await anydive.invoke("voice", automatic);
  if (v !== version || !session) return;
  voice = true;
  refresh();
  const mic = await navigator.mediaDevices.getUserMedia({
    audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
  });
  if (v !== version) {
    mic.getTracks().forEach((t) => t.stop());
    return;
  }
  stream = mic;
  stream.getAudioTracks()[0].onended = () => {
    if (stream === mic) anydive.send("stop");
  };
  context = new AudioContext({ sampleRate: session.rate || 24000 });
  await context.audioWorklet.addModule("audio.js");
  if (v !== version) return;
  const processor = new AudioWorkletNode(context, "pcm");
  processor.port.onmessage = (e) => {
    if (voice && v === version) anydive.send("audio", e.data);
  };
  context
    .createMediaStreamSource(stream)
    .connect(processor)
    .connect(context.destination);
  await context.resume();
  if (v === version && session.capture) await capture();
}
$("command").onsubmit = async (e) => {
  e.preventDefault();
  if (!$("settings").hidden) return;
  if (input.value.trim()) {
    anydive.send("command", input.value, activeQuestion);
    input.value = "";
    refresh();
  } else if (voice) anydive.send("stop");
  else if (!$("go").disabled) await beginVoice();
};
async function beginVoice(automatic = false) {
  const requested = version;
  try {
    if (!prefs?.onboarded) {
      await openSettings();
      return;
    }
    await startVoice(automatic);
  } catch (e) {
    if (requested !== version) return;
    anydive.send("stop");
    setTimeout(() => fail(e), 60);
  }
}
$("vision").onclick = async () => {
  const button = $("vision");
  button.disabled = true;
  try {
    Object.assign(prefs, await anydive.invoke("vision", !prefs.visionEnabled));
  } catch (e) {
    fail(e);
  } finally {
    refresh();
    input.focus();
  }
};
$("stop").onclick = () => anydive.send("stop");
document.onkeydown = (e) => {
  if (e.isComposing) return;
  if (e.key === "Escape") {
    if (!$("settings").hidden) $("back").click();
    else anydive.send("hide");
  }
};
function capture() {
  if (opening) return opening;
  const v = version;
  opening = (async () => {
    const s = await navigator.mediaDevices.getDisplayMedia({
      video: { frameRate: 24 },
      audio: false,
    });
    if (v !== version) {
      s.getTracks().forEach((t) => t.stop());
      throw Error("Cancelled");
    }
    display = s;
    s.getVideoTracks()[0].onended = () => {
      if (s === display) anydive.send("stop");
    };
    video.srcObject = s;
    await video.play();
  })();
  return opening;
}
const frameCanvas = document.createElement("canvas");
async function media(kind, arg) {
  await capture();
  if (kind === "record") {
    const parts = [];
    const blob = await new Promise((resolve, reject) => {
      recorder = new MediaRecorder(display, { mimeType: "video/webm" });
      const current = recorder;
      current.ondataavailable = (e) => parts.push(e.data);
      current.onerror = () => reject(Error("Recording failed"));
      current.onstop = () => resolve(new Blob(parts));
      current.start();
      setTimeout(() => {
        if (current.state === "recording") current.stop();
      }, arg * 1000);
    });
    return blob.arrayBuffer();
  }
  const { videoWidth: w, videoHeight: h } = video;
  const c = kind === "crop" ? document.createElement("canvas") : frameCanvas;
  const r = kind === "crop" ? arg : { x: 0, y: 0, w: 1000, h: 1000 };
  const scale = kind === "crop" ? 1 : Math.min(1, 1440 / Math.max(w, h));
  const width = Math.max(1, Math.round(((w * r.w) / 1000) * scale));
  const height = Math.max(1, Math.round(((h * r.h) / 1000) * scale));
  if (c.width !== width) c.width = width;
  if (c.height !== height) c.height = height;
  c.getContext("2d").drawImage(
    video,
    (w * r.x) / 1000,
    (h * r.y) / 1000,
    (w * r.w) / 1000,
    (h * r.h) / 1000,
    0,
    0,
    c.width,
    c.height,
  );
  return kind === "crop" ? c.toDataURL() : c.toDataURL("image/jpeg", 0.78);
}
anydive.on("ui", async (name, data) => {
  switch (name) {
    case "taskStatus":
      if (prefs) {
        prefs.showTaskStatus = data;
        showTaskStatus();
      }
      break;
    case "desktopPermissions":
      await desktopPermissions(data === true);
      break;
    case "xuloomDraft": {
      const text = data.replace(/[\r\n]+/g, " ");
      const accepted = !input.value || input.value === text;
      if (accepted) {
        input.value = text;
        refresh();
        if ($("settings").hidden) input.focus();
      }
      anydive.send("draftReceived", accepted && input.value === text);
      break;
    }
    case "setup":
      input.value = data;
      refresh();
      if ($("settings").hidden) $("gear").click();
      break;
    case "reconnect":
      if ($("settings").hidden) openSettings(null, true);
      break;
    case "model":
      displayModel(prefs.provider, data);
      break;
    case "focus":
      if (data && !matchMedia("(prefers-reduced-motion: reduce)").matches)
        panel.animate(
          [
            { opacity: 0.4, translate: "0 -5px" },
            { opacity: 1, translate: "0 0" },
          ],
          { duration: 260, easing: "ease-out" },
        );
      if ($("settings").hidden) input.focus();
      break;
    case "question":
      questionCard(data);
      break;
    case "playback":
      void voicePlayback.receive(data);
      break;
    case "narrating":
      narrating = data;
      if (data) $("speechError").hidden = true;
      refresh();
      break;
    case "speechError":
      $("speechError").textContent = data;
      $("speechError").hidden = false;
      break;
    case "level":
      if (voice && !narrating && !waiting)
        $("state").textContent =
          tr("Listening") +
          " " +
          "▮".repeat(Math.min(5, Math.max(1, Math.round(data * 5))));
      break;
    case "caption":
      caption(data);
      break;
    case "status":
      status(data);
      break;
    case "resumable":
      windowsBar.setResumable(data);
      break;
    case "trace":
      if (data) traceView.add(data);
      else traceView.clear();
      break;
    case "action":
      windowsBar.action(data);
      break;
    case "busy":
      busy = data;
      refresh();
      break;
    case "reset":
      reset();
      break;
    case "release":
      release();
      break;
    case "cancel":
      if (recorder?.state === "recording") recorder.stop();
      break;
    case "media":
      try {
        anydive.send("result", data.id, await media(data.kind, data.arg));
      } catch (e) {
        anydive.send("result", data.id, null, e.message);
      }
  }
});
input.focus();
