// Speech to text that works in every browser. Chrome shows the words live through its own speech service. Other browsers either
// don't have one or have one that never answers (Safari, Edge, Brave, Arc…), so the voice is also recorded here, and where no
// words arrive the recording goes to /api/genie/transcribe. Nothing fails silently: every problem has a name.
import { getToken } from "./api";

export type VoicePhase = "asking" | "listening" | "writing";
export type VoiceProblem = "blocked" | "no-mic" | "in-use" | "silence" | "unsupported" | "failed";
type Handlers = {
  onPhase: (phase: VoicePhase) => void;
  onLevel: (level: number) => void;                       // 0 to 1, how loud it is right now
  onText: (words: string) => void;                        // what was heard so far; the last call has the final text
  onProblem: (problem: VoiceProblem, detail?: string) => void;
  onEnd: () => void;
};

const RATE = 16_000;            // Hz, plenty for speech
const QUIET_MS = 1_600;         // this long without speech after some speech: they have finished
const PATIENCE_MS = 8_000;      // nothing said at all
const MAX_MS = 40_000;

const TAP = `class Tap extends AudioWorkletProcessor {
  constructor() { super(); this.buf = new Float32Array(2048); this.n = 0; }
  process([input]) {
    const c = input[0];
    if (c) for (let i = 0; i < c.length; i++) { this.buf[this.n++] = c[i]; if (this.n === 2048) { this.port.postMessage(this.buf.slice(0)); this.n = 0; } }
    return true;
  }
}
registerProcessor("tap", Tap);`;

/** 16 kHz, 16 bit, mono WAV: the one format every speech model takes. */
function toWav(chunks: Float32Array[], rate: number): Blob {
  const all = new Float32Array(chunks.reduce((n, c) => n + c.length, 0));
  let at = 0;
  for (const c of chunks) { all.set(c, at); at += c.length; }
  const step = rate / RATE, n = Math.floor(all.length / step), v = new DataView(new ArrayBuffer(44 + n * 2));
  const word = (o: number, s: string) => [...s].forEach((ch, i) => v.setUint8(o + i, ch.charCodeAt(0)));
  word(0, "RIFF"); v.setUint32(4, 36 + n * 2, true); word(8, "WAVEfmt "); v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
  v.setUint32(24, RATE, true); v.setUint32(28, RATE * 2, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true); word(36, "data"); v.setUint32(40, n * 2, true);
  for (let i = 0; i < n; i++) {
    const from = Math.floor(i * step), to = Math.max(from + 1, Math.floor((i + 1) * step));
    let sum = 0;
    for (let k = from; k < to; k++) sum += all[k];
    v.setInt16(44 + i * 2, Math.max(-1, Math.min(1, sum / (to - from))) * 0x7fff, true);
  }
  return new Blob([v.buffer], { type: "audio/wav" });
}

const PROBLEMS: Record<string, VoiceProblem> = { NotAllowedError: "blocked", SecurityError: "blocked", NotFoundError: "no-mic", OverconstrainedError: "no-mic", NotReadableError: "in-use", AbortError: "in-use" };

/** Starts listening. Stops by itself after a pause; the returned function stops it at once. Either way the words follow. */
export function listen(h: Handlers): () => void {
  let finish = () => {};
  let cancelled = false;
  const Ctx: typeof AudioContext | undefined = window.AudioContext ?? (window as any).webkitAudioContext;
  if (!navigator.mediaDevices?.getUserMedia || !Ctx) {
    h.onProblem("unsupported");
    h.onEnd();
    return finish;
  }
  const ctx = new Ctx();                                  // made during the click: Safari refuses it later

  (async () => {
    h.onPhase("asking");
    const mic = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true } });
    const chunks: Float32Array[] = [];
    let words = "", spoke = false, floor = 0.02, peak = 0, rec: any = null;
    const start = Date.now();
    let heardAt = start;
    try {
      if (cancelled) return;
      await ctx.resume();
      const module = URL.createObjectURL(new Blob([TAP], { type: "application/javascript" }));
      await ctx.audioWorklet.addModule(module);
      URL.revokeObjectURL(module);
      const tap = new AudioWorkletNode(ctx, "tap"), mute = ctx.createGain();
      mute.gain.value = 0;
      ctx.createMediaStreamSource(mic).connect(tap).connect(mute).connect(ctx.destination);

      const Live = (window as any).chrome && ((window as any).SpeechRecognition ?? (window as any).webkitSpeechRecognition);
      if (Live) {
        rec = new Live();
        rec.lang = "en-IN";                               // copes well with Hinglish
        rec.interimResults = rec.continuous = true;
        rec.onresult = (e: any) => {
          words = Array.from(e.results as any[]).map((r) => r[0].transcript).join(" ").replace(/\s+/g, " ").trim();
          spoke = true;
          heardAt = Date.now();
          h.onText(words);
        };
        rec.onerror = () => { rec = null; };              // no speech service in this browser: the recording does it
        try { rec.start(); } catch { rec = null; }
      }
      h.onPhase("listening");

      await new Promise<void>((resolve) => {
        finish = resolve;
        tap.port.onmessage = ({ data }: MessageEvent<Float32Array>) => {
          chunks.push(data);
          const loud = Math.sqrt(data.reduce((s, x) => s + x * x, 0) / data.length), now = Date.now();
          floor = Math.min(floor * 1.01 + 0.00002, Math.max(loud, 0.002));
          peak = Math.max(peak, loud);
          if (loud > Math.max(0.008, floor * 2.5)) { spoke = true; heardAt = now; }
          h.onLevel(Math.min(1, loud * 9));
          if (now - (spoke ? heardAt : start) > (spoke ? QUIET_MS : PATIENCE_MS) || now - start > MAX_MS) resolve();
        };
      });
      h.onLevel(0);
      mic.getTracks().forEach((t) => t.stop());
      if (rec) {                                          // its last words come just after it is told to stop
        await new Promise<void>((resolve) => { rec.onend = () => resolve(); setTimeout(resolve, 900); rec.stop(); });
      }
      if (words) return h.onText(words);
      if (peak < 0.004) return h.onProblem("silence");    // a dead or muted microphone; anything louder may be a quiet voice

      h.onPhase("writing");
      const res = await fetch("/api/genie/transcribe", { method: "POST", body: toWav(chunks, ctx.sampleRate),
        headers: { "Content-Type": "audio/wav", Authorization: `Bearer ${getToken()}` }, signal: (AbortSignal as any).timeout?.(40_000) });
      const body = await res.json().catch(() => null);
      if (!res.ok) return h.onProblem("failed", body?.error?.message);
      if (!body?.text) return h.onProblem("silence");
      h.onText(body.text);
    } finally {
      mic.getTracks().forEach((t) => t.stop());
    }
  })()
    .catch((e) => h.onProblem(PROBLEMS[e?.name] ?? "failed"))
    .finally(() => { ctx.close().catch(() => {}); h.onLevel(0); h.onEnd(); });

  return () => { cancelled = true; finish(); };
}

/** Stop reading aloud. */
export function hush() {
  if ("speechSynthesis" in window) window.speechSynthesis.cancel();
}

export function speak(text: string) {
  if (!("speechSynthesis" in window)) return;
  hush();
  const u = new SpeechSynthesisUtterance(text.slice(0, 400));
  u.lang = /[\u0900-\u097F]/.test(text) ? "hi-IN" : "en-IN";
  u.rate = 1.05;
  window.speechSynthesis.speak(u);
}
