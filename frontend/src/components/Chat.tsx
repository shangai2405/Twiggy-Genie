import { useEffect, useRef, useState } from "react";
import Markdown from "./Markdown";
import { listen, speechSupported } from "../voice";

export type TraceStep = { id: string; name: string; args: Record<string, unknown>; by: "llm" | "code"; ok?: boolean; summary?: string };
export type ChatItem =
  | { kind: "user"; text: string }
  | { kind: "assistant"; text: string; quick?: string[] }
  | { kind: "trace"; steps: TraceStep[]; stats?: Record<string, number | string>; open?: boolean }
  | { kind: "status"; text: string }
  | { kind: "error"; text: string };

const SUGGESTIONS = [
  "Order something spicy under ₹300 that arrives in 30 minutes",
  "A light lunch, nothing fried",
  "Dessert under ₹150",
  "Kuch chatpata street food mangwa do",
];

/** Steps the app takes itself, so the LLM can't skip or reword them. */
const CODE_TAG: Record<string, string> = {
  place_order: "by app, after your yes",
  declare_intent: "by app, your exact words",
};

function argText(args: Record<string, unknown>) {
  const s = Object.entries(args)
    .filter(([, v]) => v !== null && v !== undefined && v !== "")
    .map(([k, v]) => `${k}=${typeof v === "string" ? v : JSON.stringify(v)}`)
    .join(", ");
  return s.length > 90 ? s.slice(0, 90) + "…" : s;
}

function Trace({ item }: { item: Extract<ChatItem, { kind: "trace" }> }) {
  const [open, setOpen] = useState(true);
  if (!item.steps.length) return <div className="trace thinking"><span className="spinner" /> Genie is thinking…</div>;
  return (
    <div className="trace">
      <button className="trace-head" onClick={() => setOpen(!open)}>
        <span>🔧 {item.steps.length} tool call{item.steps.length > 1 ? "s" : ""}</span>
        {item.stats && <span className="muted">{(Number(item.stats.latency_ms) / 1000).toFixed(1)}s</span>}
        <span className="muted">{open ? "hide" : "show"}</span>
      </button>
      {open && (
        <ol>
          {item.steps.map((s) => (
            <li key={s.id} className={s.ok === undefined ? "run" : s.ok ? "ok" : "bad"}>
              <code>{s.name}</code>
              {s.by === "code" && <span className="tag">{CODE_TAG[s.name] ?? "by app"}</span>}
              <span className="args">{argText(s.args)}</span>
              {s.summary && <div className="sum">{s.ok ? "→ " : "✋ "}{s.summary}</div>}
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}

type Props = { items: ChatItem[]; busy: boolean; onSend: (text: string) => void; firstName: string };

export default function Chat({ items, busy, onSend, firstName }: Props) {
  const [text, setText] = useState("");
  const [listening, setListening] = useState(false);
  const stopRef = useRef<null | (() => void)>(null);
  const endRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    // braces matter: newer browsers return a Promise from scrollIntoView, which React would treat as a cleanup
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [items]);

  function submit(t = text) {
    const v = t.trim();
    if (!v || busy) return;
    onSend(v);
    setText("");
  }

  function mic() {
    if (listening) {
      stopRef.current?.();
      return;
    }
    setListening(true);
    stopRef.current = listen((t) => submit(t), () => setListening(false));
  }

  const lastAssistant = [...items].reverse().find((i) => i.kind === "assistant") as Extract<ChatItem, { kind: "assistant" }> | undefined;
  const lastIsAssistant = items.length > 0 && items[items.length - 1].kind === "assistant";

  return (
    <main className="chat">
      <div className="msgs">
        {items.length === 0 && (
          <div className="empty">
            <div className="brand-mark big">🧞</div>
            <h2>Hi {firstName || "there"}, what are you craving?</h2>
            <div className="sugg">
              {SUGGESTIONS.map((s) => (
                <button key={s} onClick={() => submit(s)}>{s}</button>
              ))}
            </div>
          </div>
        )}
        {items.map((it, i) => {
          if (it.kind === "user") return <div key={i} className="bubble user">{it.text}</div>;
          if (it.kind === "assistant") return <div key={i} className="bubble bot"><Markdown text={it.text} /></div>;
          if (it.kind === "trace") return <Trace key={i} item={it} />;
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
      <form className="composer" onSubmit={(e) => { e.preventDefault(); submit(); }}>
        <input value={text} onChange={(e) => setText(e.target.value)} placeholder={listening ? "Listening…" : "Ask Genie… (English, Hindi or Hinglish)"} disabled={busy} />
        {speechSupported() && (
          <button type="button" className={"icon " + (listening ? "rec" : "")} onClick={mic} title="Speak">🎙️</button>
        )}
        <button className="primary" disabled={busy || !text.trim()}>Send</button>
      </form>
    </main>
  );
}
