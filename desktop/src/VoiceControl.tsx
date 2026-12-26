import { useEffect, useRef, useState, type RefObject } from "react";
import { LoaderCircle, Mic, Square } from "lucide-react";
import { getLanguage, t } from "./i18n";
import type { SessionView } from "./types";

export type VoiceController = { cancel: () => void };
type Phase = "idle" | "listening" | "transcribing";
type Recording = {
  id: string;
  session: string;
  generation: number;
  stream: MediaStream;
  context: AudioContext;
  source: MediaStreamAudioSourceNode;
  processor: ScriptProcessorNode;
  chunks: Float32Array[];
  startedAt: number;
  speechAt: number;
  speechMs: number;
  silentMs: number;
  loudFrames: number;
  speech: boolean;
  finishing: boolean;
  holdRequested: boolean;
  holdPromise?: Promise<void>;
  released: boolean;
  timers: ReturnType<typeof setTimeout>[];
};

export function encodeWav(chunks: Float32Array[], sampleRate: number, targetRate = 16000) {
  const length = chunks.reduce((sum, chunk) => sum + chunk.length, 0);
  const input = new Float32Array(length);
  let offset = 0;
  for (const chunk of chunks) { input.set(chunk, offset); offset += chunk.length; }
  const outputLength = Math.max(1, Math.floor(length * targetRate / sampleRate));
  const pcm = new DataView(new ArrayBuffer(outputLength * 2));
  for (let index = 0; index < outputLength; index++) {
    const position = index * sampleRate / targetRate;
    const left = Math.min(length - 1, Math.floor(position));
    const right = Math.min(length - 1, left + 1);
    const sample = input[left] + (input[right] - input[left]) * (position - left);
    const value = Math.max(-1, Math.min(1, sample || 0));
    pcm.setInt16(index * 2, value < 0 ? value * 0x8000 : value * 0x7fff, true);
  }
  const wav = new Uint8Array(44 + outputLength * 2);
  const view = new DataView(wav.buffer);
  const text = (at: number, value: string) => { for (let i = 0; i < value.length; i++) wav[at + i] = value.charCodeAt(i); };
  text(0, "RIFF"); view.setUint32(4, wav.length - 8, true); text(8, "WAVE"); text(12, "fmt ");
  view.setUint32(16, 16, true); view.setUint16(20, 1, true); view.setUint16(22, 1, true);
  view.setUint32(24, targetRate, true); view.setUint32(28, targetRate * 2, true);
  view.setUint16(32, 2, true); view.setUint16(34, 16, true); text(36, "data");
  view.setUint32(40, outputLength * 2, true); wav.set(new Uint8Array(pcm.buffer), 44);
  return wav;
}

function base64(bytes: Uint8Array) {
  let value = "";
  for (let offset = 0; offset < bytes.length; offset += 0x8000)
    value += String.fromCharCode(...bytes.subarray(offset, offset + 0x8000));
  return btoa(value);
}

export default function VoiceControl({ active, disabled, submit, onError, controllerRef }: {
  active?: SessionView;
  disabled: boolean;
  submit: (text: string, requestId: string) => Promise<boolean>;
  onError: (error: unknown) => void;
  controllerRef: RefObject<VoiceController | null>;
}) {
  const [phase, setPhase] = useState<Phase>("idle");
  const run = useRef<Recording | null>(null);
  const pendingStart = useRef<(() => void) | null>(null);
  const generation = useRef(0);
  const activeRef = useRef(active);
  const submitRef = useRef(submit), errorRef = useRef(onError);
  activeRef.current = active; submitRef.current = submit; errorRef.current = onError;

  async function release(recording: Recording) {
    if (!recording.holdRequested || recording.released) return;
    recording.released = true;
    try { await recording.holdPromise; } catch { /* A failed begin has no gate to release. */ }
    try { await window.xuloom.invoke("voice.end", { session: recording.session, id: recording.id }); } catch { /* Session close and TTL are the backstop. */ }
  }

  function cancel() {
    const recording = run.current;
    generation.current++;
    pendingStart.current?.();
    pendingStart.current = null;
    run.current = null;
    setPhase("idle");
    if (!recording) return;
    for (const timer of recording.timers) clearTimeout(timer);
    recording.processor.onaudioprocess = null;
    try { recording.source.disconnect(); recording.processor.disconnect(); } catch { /* Already disconnected. */ }
    recording.stream.getTracks().forEach(track => track.stop());
    void recording.context.close().catch(() => {});
    void release(recording);
  }
  const cancelRef = useRef(cancel);
  cancelRef.current = cancel;
  useEffect(() => {
    controllerRef.current = { cancel: () => cancelRef.current() };
    return () => { controllerRef.current = null; cancelRef.current(); };
  }, []);

  useEffect(() => {
    if (disabled) cancelRef.current();
  }, [disabled]);

  function finish(recording: Recording) {
    if (run.current !== recording || recording.finishing) return;
    recording.finishing = true;
    for (const timer of recording.timers) clearTimeout(timer);
    recording.processor.onaudioprocess = null;
    try { recording.source.disconnect(); recording.processor.disconnect(); } catch { /* Already disconnected. */ }
    recording.stream.getTracks().forEach(track => track.stop());
    const sampleRate = recording.context.sampleRate;
    void recording.context.close().catch(() => {});
    const valid = recording.speech && recording.speechMs >= 250;
    setPhase(valid ? "transcribing" : "idle");
    if (!valid) {
      run.current = null;
      void release(recording);
      return;
    }
    void (async () => {
      try {
        const wav = encodeWav(recording.chunks, sampleRate);
        const result = await window.xuloom.invoke<{ text: string }>("voice.transcribe", {
          session: recording.session, id: recording.id, audio: base64(wav),
          language: getLanguage() === "zh" ? "zh" : "en",
        });
        if (run.current !== recording || generation.current !== recording.generation) return;
        const text = String(result?.text || "").trim();
        if (text) await submitRef.current(text, recording.id);
      } catch (error) {
        if (run.current === recording && generation.current === recording.generation) errorRef.current(error);
      } finally {
        await release(recording);
        if (run.current === recording) { run.current = null; setPhase("idle"); }
      }
    })();
  }

  function onset(recording: Recording) {
    const current = activeRef.current;
    if (!recording.holdRequested && current?.busy && current.steering && !current.stopping && !current.remote) {
      recording.holdRequested = true;
      recording.holdPromise = window.xuloom.invoke("voice.begin", { session: recording.session, id: recording.id })
        .then(() => undefined)
        .catch(error => {
          if (run.current === recording) errorRef.current(error);
        });
    }
  }

  async function start() {
    if (phase !== "idle" || disabled || !active || active.remote || active.controlledExecution || active.sideChat) return;
    const id = crypto.randomUUID(), currentGeneration = ++generation.current;
    let stream: MediaStream | undefined, context: AudioContext | undefined;
    const interrupted = () => {
      if (generation.current !== currentGeneration || run.current?.finishing) return;
      cancel();
      errorRef.current(t("麦克风不可用或已断开，本次语音未发送。"));
    };
    const startupTimer = setTimeout(interrupted, 20000);
    pendingStart.current = () => {
      clearTimeout(startupTimer);
      stream?.getTracks().forEach(track => track.stop());
      if (context) void context.close().catch(() => {});
    };
    setPhase("listening");
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
      if (generation.current !== currentGeneration) { stream.getTracks().forEach(track => track.stop()); return; }
      for (const track of stream.getTracks()) {
        if (track.readyState === "ended") { interrupted(); return; }
        track.addEventListener("ended", interrupted, { once: true });
      }
      context = new AudioContext();
      await context.resume();
      if (generation.current !== currentGeneration) return;
      clearTimeout(startupTimer);
      const source = context.createMediaStreamSource(stream);
      const processor = context.createScriptProcessor(4096, 1, 1);
      const recording: Recording = { id, session: active.id, generation: currentGeneration, stream, context, source, processor,
        chunks: [], startedAt: performance.now(), speechAt: 0, speechMs: 0, silentMs: 0, loudFrames: 0,
        speech: false, finishing: false, holdRequested: false, released: false, timers: [] };
      pendingStart.current = null;
      run.current = recording;
      processor.onaudioprocess = event => {
        if (run.current !== recording || recording.finishing) return;
        const input = event.inputBuffer.getChannelData(0);
        recording.chunks.push(new Float32Array(input));
        let energy = 0;
        for (let index = 0; index < input.length; index++) energy += input[index] * input[index];
        const loud = Math.sqrt(energy / Math.max(1, input.length)) > 0.015;
        const elapsed = event.inputBuffer.duration * 1000;
        recording.loudFrames = loud ? recording.loudFrames + 1 : 0;
        if (!recording.speech && recording.loudFrames >= 2) {
          recording.speech = true; recording.speechAt = performance.now(); onset(recording);
        }
        if (recording.speech) {
          recording.speechMs += elapsed;
          recording.silentMs = loud ? 0 : recording.silentMs + elapsed;
          if (recording.silentMs >= 1100 && recording.speechMs >= 250) finish(recording);
        }
      };
      source.connect(processor);
      const silent = context.createGain(); silent.gain.value = 0;
      processor.connect(silent); silent.connect(context.destination);
      recording.timers.push(setTimeout(() => finish(recording), 30000));
      recording.timers.push(setTimeout(() => { if (!recording.speech) finish(recording); }, 10000));
    } catch (error) {
      if (generation.current !== currentGeneration) return;
      cancel();
      errorRef.current(error);
    }
  }

  return <>
    <button type="button" className={"voice-button " + phase} aria-label={phase === "listening" ? t("停止并识别语音") : phase === "transcribing" ? t("正在识别语音") : t("语音输入")}
      title={phase === "listening" ? t("正在聆听；说完后自动识别，点击可立即结束") : phase === "transcribing" ? t("正在识别；输入文字可取消本次语音") : t("语音输入；仅最终识别文本会发送")}
      disabled={disabled || !active || phase === "transcribing"} onClick={() => { if (phase === "listening") { if (run.current) finish(run.current); else cancel(); } else void start(); }}>
      {phase === "transcribing" ? <LoaderCircle size={17} className="spin" /> : phase === "listening" ? <Square size={13} fill="currentColor" /> : <Mic size={17} />}
    </button>
    {phase !== "idle" && <span className={"voice-status " + phase} role="status">{phase === "listening" ? t("聆听中") : t("识别中")}</span>}
  </>;
}
