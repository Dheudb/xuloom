// Route local speech through a local WebRTC receiver. getUserMedia's echo
// cancellation includes remote WebRTC tracks; direct WebAudio/afplay output
// does not provide that guarantee. No signaling server or ICE server is used.
class VoicePlayback {
  constructor(report, microphone) {
    this.report = report;
    this.microphone = microphone;
    this.latest = 0;
  }
  async open() {
    if (this.opening) return this.opening;
    this.opening = this.connect();
    return this.opening;
  }
  async connect() {
    const context = (this.context = new AudioContext());
    const output = context.createMediaStreamDestination();
    const gain = (this.gain = context.createGain());
    gain.connect(output);
    const sender = (this.sender = new RTCPeerConnection({ iceServers: [] }));
    const receiver = (this.receiver = new RTCPeerConnection({
      iceServers: [],
    }));
    const audio = (this.audio = new Audio());
    audio.autoplay = true;
    audio.muted = true;
    this.output = output;
    let connectionFailed = false;
    for (const [from, to] of [
      [sender, receiver],
      [receiver, sender],
    ]) {
      const candidates = [];
      from.onicecandidate = ({ candidate }) => {
        if (!candidate) return;
        candidates.push(candidate);
        void flush();
      };
      const flush = async () => {
        if (!to.remoteDescription) return;
        while (candidates.length) {
          try {
            await to.addIceCandidate(candidates.shift());
          } catch {
            connectionFailed = true;
          }
        }
      };
      to.onsignalingstatechange = () => void flush();
    }
    let timer;
    const connected = new Promise((resolve, reject) => {
      this.connectionReject = reject;
      timer = this.connectionTimer = setTimeout(
        () => reject(Error("Audio connection timed out")),
        7000,
      );
      receiver.ontrack = ({ streams }) => {
        audio.srcObject = streams[0];
        void audio.play().catch(reject);
      };
      receiver.onconnectionstatechange = () => {
        if (receiver.connectionState === "connected") resolve();
        if (["failed", "closed"].includes(receiver.connectionState)) {
          reject(Error("Audio connection failed"));
          if (this.receiver === receiver && this.current != null) {
            const id = this.current;
            this.close();
            this.report({ id, state: "failed" });
          }
        }
      };
    });
    // Attach the rejection handler before awaiting negotiation.
    connected.catch(() => {});
    try {
      for (const track of output.stream.getTracks())
        sender.addTrack(track, output.stream);
      await sender.setLocalDescription(await sender.createOffer());
      await receiver.setRemoteDescription(sender.localDescription);
      await receiver.setLocalDescription(await receiver.createAnswer());
      await sender.setRemoteDescription(receiver.localDescription);
      await connected;
      await context.resume();
      if (connectionFailed) throw Error("Audio connection failed");
    } finally {
      clearTimeout(timer);
      if (this.receiver === receiver) this.connectionReject = null;
    }
  }
  stop(pause = false) {
    if (this.audio) {
      this.audio.muted = true;
      if (pause) {
        try {
          this.audio.pause();
        } catch {}
      }
    }
    if (this.gain) this.gain.gain.value = 0;
    clearTimeout(this.endTimer);
    const source = this.source;
    this.source = null;
    if (source) {
      source.onended = null;
      try {
        source.stop();
      } catch {
        // The source may still be waiting for audio.play() before start().
      }
      try {
        source.disconnect();
      } catch {}
    }
  }
  async receive(value) {
    const { id } = value || {};
    if (!Number.isSafeInteger(id) || id < this.latest) return;
    if (value.stop) {
      if (id === this.latest) {
        this.current = null;
        this.stop(true);
        if (this.microphone()?.readyState !== "live") this.close();
      }
      return;
    }
    if (id <= this.latest) return;
    this.latest = id;
    this.stop();
    this.current = id;
    try {
      await this.open();
      if (this.current !== id) return;
      const { samples, sampleRate } = value;
      if (
        !(samples instanceof Float32Array) ||
        !samples.length ||
        samples.length > sampleRate * 120
      )
        throw Error("Invalid speech audio");
      const buffer = this.context.createBuffer(1, samples.length, sampleRate);
      buffer.copyToChannel(samples, 0);
      const source = (this.source = this.context.createBufferSource());
      source.buffer = buffer;
      source.connect(this.gain);
      const mic = this.microphone();
      const echoControlled =
        mic?.readyState === "live" &&
        mic.getSettings().echoCancellation === true;
      this.report({ id, state: "playing", echoControlled });
      this.gain.gain.value = 1;
      this.audio.muted = false;
      await this.audio.play();
      if (this.current !== id) return;
      source.onended = () => {
        // Allow the receiver's jitter buffer to drain before acknowledging.
        this.endTimer = setTimeout(() => {
          if (this.current !== id) return;
          this.stop();
          this.current = null;
          this.report({ id, state: "ended" });
          if (this.microphone()?.readyState !== "live") this.close();
        }, 250);
      };
      source.start();
    } catch {
      if (this.current !== id) return;
      this.close();
      this.report({ id, state: "failed" });
    }
  }
  close() {
    this.current = null;
    this.stop(true);
    this.connectionReject?.(Error("Audio connection closed"));
    this.connectionReject = null;
    clearTimeout(this.connectionTimer);
    for (const peer of [this.sender, this.receiver]) {
      if (!peer) continue;
      peer.onicecandidate =
        peer.onsignalingstatechange =
        peer.onconnectionstatechange =
        peer.ontrack =
          null;
      peer.close();
    }
    this.audio?.pause();
    if (this.audio) this.audio.srcObject = null;
    this.output?.stream.getTracks().forEach((t) => t.stop());
    void this.context?.close().catch(() => {});
    this.opening = null;
    this.context = this.gain = this.audio = null;
    this.sender = this.receiver = null;
  }
}
if (typeof module !== "undefined") module.exports = { VoicePlayback };
