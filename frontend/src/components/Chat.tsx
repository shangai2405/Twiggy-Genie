import { useEffect, useRef, useState, type ReactNode } from "react";
import Markdown, { stripMarkdown } from "./Markdown";
import type { Plan } from "../api";
import { Plate } from "../food";
import { listen, type VoicePhase, type VoiceProblem } from "../voice";

export type TraceStep = { id: string; name: string; args: Record<string, unknown>; by: "llm" | "code"; ok?: boolean; summary?: string };
export type ChatItem =
  | { kind: "user"; text: string }
  | { kind: "assistant"; text: string; quick?: string[] }
  | { kind: "trace"; steps: TraceStep[]; stats?: Record<string, number | string>; open?: boolean }
  | { kind: "plan"; plan: Plan }
  | { kind: "status"; text: string }
  | { kind: "error"; text: string };

/** Two dishes this person can eat that no single restaurant in their city sells, so the order needs two kitchens. */
const PAIRS: Record<string, Record<string, string>> = {
  nonveg: { Bengaluru: "Masala dosa and butter chicken", Pune: "Masala dosa and butter chicken", Delhi: "Hakka noodles and butter chicken", other: "Masala dosa and chicken biryani" },
  veg: { Delhi: "Hakka noodles and gulab jamun", Hyderabad: "Masala dosa and sprouts chaat", other: "Masala dosa and hakka noodles" },
  jain: { Bengaluru: "Idli and paneer butter masala", Pune: "Idli and paneer butter masala", Delhi: "Paneer butter masala and sprouts chaat", other: "Idli and sprouts chaat" },
};
const pairFor = (diet: string, city: string) => { const here = PAIRS[diet] ?? PAIRS.veg; return here[city] ?? here.other; };
const suggestions = (diet: string, city: string): [string, string][] => [
  ["🌶️", "Something spicy under ₹300 that arrives in 30 minutes"],
  ["🍱", "Order for 3: me, Rahul who is allergic to peanuts, and Priya who is Jain, ₹250 each"],
  ["🛵", `${pairFor(diet, city)} in one order`],
  ["🍡", "Dessert under ₹150"],
  ["🥗", "A light lunch, nothing fried"],
  ["🥙", "Kuch chatpata street food mangwa do"],
];

const HEARING: Record<VoicePhase, string> = {
  asking: "Allow the microphone to talk to Genie", listening: "Listening, speak now", writing: "Writing down what you said…",
};
const MIC_HELP: Record<VoiceProblem, string> = {
  blocked: "The microphone is blocked for this site. Click the icon left of the web address, allow the microphone, and try again. On a Mac, your browser also needs permission under System Settings, Privacy & Security, Microphone.",
  "no-mic": "No microphone found. Connect one, or type your message.",
  "in-use": "Another app is using the microphone. Close it there and try again.",
  silence: "I didn't catch any words. Check that the right microphone is selected, then try again.",
  unsupported: "This browser can't use the microphone here. Please open the site in Chrome, Safari, Edge or Firefox.",
  failed: "That didn't work. Please try again, or type your message.",
};

function MicIcon({ phase }: { phase: VoicePhase | null }) {
  if (phase === "writing" || phase === "asking") return <span className="spinner" />;
  return (
    <svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
      {phase ? <rect x="6" y="6" width="12" height="12" rx="2.5" fill="currentColor" stroke="none" />
        : <><rect x="9" y="2.5" width="6" height="11.5" rx="3" fill="currentColor" stroke="none" /><path d="M5.5 11.5a6.5 6.5 0 0 0 13 0M12 18v3.2M8.5 21.2h7" /></>}
    </svg>
  );
}

/** Steps the app takes itself, so the LLM can't skip or reword them. */
const CODE_TAG: Record<string, string> = {
  place_order: "by app, after your yes",
  declare_intent: "by app, your exact words",
  use_plan: "by app",
  preview_order: "by app",
};

/** Different ways to put the same order together. One of them is already in the cart. */
function PlanCards({ plan, open, busy, onPick }: { plan: Plan; open: boolean; busy: boolean; onPick: (n: number) => void }) {
  return (
    <div className="plans" role="group" aria-label="Ways to put this order together">
      {plan.options.map((o) => (
        <button key={o.option} className={o.option === plan.chosen ? "plan on" : "plan"} disabled={busy || !open || o.option === plan.chosen} onClick={() => onPick(o.option)}>
          <strong>{o.label}</strong>
          <span className="plan-plates" aria-hidden="true">{o.items.slice(0, 4).map((i, n) => <Plate key={n} name={i.name} />)}</span>
          <span className="plan-price">₹{o.total}</span>
          <span className="plan-from">{o.eta_minutes} min from {o.restaurants.map((r) => r.name).join(" and ")}</span>
          <em>{o.option === plan.chosen ? "In your order" : open ? `Switch to option ${o.option}` : ""}</em>
        </button>
      ))}
    </div>
  );
}

function argText(args: Record<string, unknown>) {
  const s = Object.entries(args)
    .filter(([, v]) => v !== null && v !== undefined && v !== "")
    .map(([k, v]) => `${k}=${typeof v === "string" ? v : JSON.stringify(v)}`)
    .join(", ");
  return s.length > 90 ? s.slice(0, 90) + "…" : s;
}

function Trace({ item, latest }: { item: Extract<ChatItem, { kind: "trace" }>; latest: boolean }) {
  const [toggled, setToggled] = useState<boolean | null>(null);
  const open = toggled ?? latest;                          // older ones fold away by themselves
  const setOpen = setToggled;
  if (!item.steps.length) return <div className="trace thinking"><span className="spinner" /> Genie is thinking…</div>;
  return (
    <div className="trace">
      <button className="trace-head" onClick={() => setOpen(!open)}>
        <span>What Genie did, {item.steps.length} step{item.steps.length > 1 ? "s" : ""}</span>
        {item.stats && <span className="muted">{(Number(item.stats.latency_ms) / 1000).toFixed(1)}s</span>}
        <span className="muted">{open ? "hide" : "show"}</span>
      </button>
      {open && (
        <ol>
          {item.steps.map((s) => (
            <li key={s.id} className={s.ok === undefined ? "run" : s.ok ? "ok" : "bad"}>
              <div className="step" title={argText(s.args)}>
                <code>{s.name}</code>
                {s.by === "code" && <span className="tag">{CODE_TAG[s.name] ?? "by app"}</span>}
                <span className="args">{argText(s.args)}</span>
              </div>
              {s.summary && <div className="sum">{s.ok ? "→ " : "✋ "}{s.summary}</div>}
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}

type Props = { items: ChatItem[]; busy: boolean; onSend: (text: string) => void; firstName: string; diet: string; city: string; orderBar: ReactNode };

export default function Chat({ items, busy, onSend, firstName, diet, city, orderBar }: Props) {
  const [text, setText] = useState("");
  const [voice, setVoice] = useState<VoicePhase | null>(null);
  const [level, setLevel] = useState(0);
  const [notice, setNotice] = useState("");
  const stopRef = useRef<null | (() => void)>(null);
  const endRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLInputElement>(null);
  useEffect(() => {
    // braces matter: newer browsers return a Promise from scrollIntoView, which React would treat as a cleanup
    if (items.length) endRef.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [items]);
  useEffect(() => {                                       // the box was switched off while Genie answered. Not on a phone: the keyboard would cover the reply
    if (!busy && items.length && document.activeElement === document.body && window.matchMedia("(pointer: fine)").matches) inputRef.current?.focus();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [busy]);

  function submit(t = text) {
    const v = t.trim();
    if (!v) inputRef.current?.focus();
    if (!v || busy) return;
    stopRef.current?.();
    setNotice("");
    onSend(v);
    setText("");
  }

  function mic() {
    if (voice) return stopRef.current?.();                // a second tap: finished speaking
    const typed = text.trim() ? text.trim() + " " : "";
    setNotice("");
    stopRef.current = listen({
      onPhase: setVoice,
      onLevel: setLevel,
      onText: (words) => setText(typed + words),
      onProblem: (problem, detail) => setNotice(detail || MIC_HELP[problem]),
      onEnd: () => {
        stopRef.current = null;
        setVoice(null);
        inputRef.current?.focus();                        // to correct a word, or press Enter
      },
    });
  }

  const lastAssistant = [...items].reverse().find((i) => i.kind === "assistant") as Extract<ChatItem, { kind: "assistant" }> | undefined;
  const lastTrace = items.map((i) => i.kind).lastIndexOf("trace");
  const lastPlan = items.map((i) => i.kind).lastIndexOf("plan");
  const planOpen = !!lastAssistant?.quick?.some((q) => q.startsWith("Option "));      // Genie's latest message still offers the options
  const lastIsAssistant = items.length > 0 && items[items.length - 1].kind === "assistant";
  const newest = items[items.length - 1];

  return (
    <main className="chat">
      <div className="msgs">
        {items.length === 0 && (
          <div className="empty">
            <h2>{firstName ? `${firstName}, what` : "What"} are we eating today?</h2>
            <div className="sugg">
              {suggestions(diet, city).map(([emoji, s]) => (
                <button key={s} onClick={() => submit(s)}><span aria-hidden="true">{emoji}</span>{s}</button>
              ))}
            </div>
          </div>
        )}
        {items.map((it, i) => {
          if (it.kind === "user") return <div key={i} className="bubble user">{it.text}</div>;
          if (it.kind === "assistant") return <div key={i} className="bubble bot"><Markdown text={it.text} /></div>;
          if (it.kind === "trace") return <Trace key={i} item={it} latest={i === lastTrace} />;
          if (it.kind === "plan") return i === lastPlan && it.plan.options.length > 1 ? <PlanCards key={i} plan={it.plan} open={planOpen} busy={busy} onPick={(n) => submit(`Option ${n}`)} /> : null;
          if (it.kind === "status") return <div key={i} className="status">{it.text}</div>;
          return <div key={i} className="bubble error">{it.text}</div>;
        })}
        {lastIsAssistant && lastAssistant?.quick && lastAssistant.quick.length > 0 && !busy && (
          <div className="quick">
            {lastAssistant.quick.map((q) => (
              <button key={q} onClick={() => submit(q)}>{q}</button>
            ))}
          </div>
        )}
        <div ref={endRef} />
      </div>
      <div className="unseen" role="status">{busy ? "Genie is thinking" : newest && "text" in newest && newest.kind !== "user" ? stripMarkdown(newest.text) : ""}</div>
      {orderBar}
      {notice && <p className="notice" role="alert">{notice}<button type="button" onClick={() => setNotice("")}>OK</button></p>}
      <form className={voice ? "composer hearing" : "composer"} onSubmit={(e) => { e.preventDefault(); submit(); }}>
        <input ref={inputRef} value={text} onChange={(e) => setText(e.target.value)} aria-label="Message to Genie" placeholder={voice ? HEARING[voice] : "Ask in Hindi or English"} disabled={busy} readOnly={!!voice} />
        <button type="button" className={"icon mic " + (voice ?? "")} onClick={mic} disabled={busy || voice === "writing"} style={{ ["--level" as string]: level }}
          title={voice ? "Stop listening" : "Speak instead of typing"} aria-label={voice ? "Stop listening" : "Speak instead of typing"} aria-pressed={!!voice}>
          <MicIcon phase={voice} />
        </button>
        <button className="primary" disabled={busy}>Send</button>
      </form>
    </main>
  );
}
