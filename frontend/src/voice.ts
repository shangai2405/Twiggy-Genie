// Voice in (Web Speech API recognition) and voice out (speechSynthesis). Works in Chrome/Edge;
// the mic button hides itself where recognition isn't available.

type Recognition = {
  lang: string;
  interimResults: boolean;
  onresult: ((e: any) => void) | null;
  onerror: ((e: any) => void) | null;
  onend: (() => void) | null;
  start: () => void;
  stop: () => void;
};

export const speechSupported = () => typeof window !== "undefined" && !!((window as any).SpeechRecognition || (window as any).webkitSpeechRecognition);

export function listen(onText: (text: string) => void, onEnd: () => void, lang = "en-IN"): () => void {
  const Ctor = (window as any).SpeechRecognition || (window as any).webkitSpeechRecognition;
  const rec: Recognition = new Ctor();
  rec.lang = lang; // en-IN copes well with Hinglish
  rec.interimResults = false;
  rec.onresult = (e: any) => onText(Array.from(e.results).map((r: any) => r[0].transcript).join(" "));
  rec.onerror = () => onEnd();
  rec.onend = () => onEnd();
  rec.start();
  return () => rec.stop();
}

export function speak(text: string) {
  if (!("speechSynthesis" in window)) return;
  window.speechSynthesis.cancel();
  const u = new SpeechSynthesisUtterance(text.slice(0, 400));
  u.lang = /[\u0900-\u097F]/.test(text) ? "hi-IN" : "en-IN";
  u.rate = 1.05;
  window.speechSynthesis.speak(u);
}
