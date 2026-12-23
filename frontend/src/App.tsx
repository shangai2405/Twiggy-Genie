import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiError, getToken, setToken, streamSSE, type Cart, type GenieEvent, type Order, type Preview, type Profile } from "./api";
import AuthScreen from "./components/AuthScreen";
import CartPanel from "./components/CartPanel";
import Chat, { type ChatItem } from "./components/Chat";
import { stripMarkdown } from "./components/Markdown";
import ProfileDrawer from "./components/ProfileDrawer";
import { VegMark } from "./food";
import { speak } from "./voice";

const FINAL = ["DELIVERED", "CANCELLED"];
const DIET: Record<string, string> = { veg: "Vegetarian", jain: "Jain", eggetarian: "Eggetarian", nonveg: "Eats everything" };
const SHORT: Record<string, string> = { veg: "Veg", jain: "Jain", eggetarian: "Egg", nonveg: "Non-veg" };
const STATUS_TEXT: Record<string, string> = {
  ACCEPTED: "✅ The restaurant accepted your order",
  PREPARING: "👩‍🍳 Your food is being cooked",
  OUT_FOR_DELIVERY: "🛵 Your food is on the way",
  DELIVERED: "🎉 Delivered. Enjoy your meal!",
  CANCELLED: "❌ Order cancelled",
};
const BOTH_TEXT: Record<string, string> = {
  ACCEPTED: "✅ Both restaurants accepted your order",
  PREPARING: "👩‍🍳 Both kitchens are cooking",
  OUT_FOR_DELIVERY: "🛵 Your rider has everything and is on the way",
};
/** What to tell the user when an order moves on. With two restaurants, each one has its own news. */
function news(before: Order, now: Order): string | undefined {
  if (now.status !== before.status) return (now.kitchens?.length ? BOTH_TEXT[now.status] : undefined) ?? STATUS_TEXT[now.status];
  const moved = now.kitchens?.find((k, i) => k.status !== before.kitchens?.[i]?.status);
  const other = now.kitchens?.find((k) => k.id !== moved?.id);
  if (moved?.status === "READY") return `📦 ${moved.name} has packed your food`;
  if (moved?.status === "PICKED_UP") return `🛵 Picked up from ${moved.name}, next stop ${other?.name}`;
}
// e.g. the server restarted for a deploy while Genie was answering
const CUT_OFF = "The connection dropped before Genie finished, so please send that again. If you were confirming an order, check first whether it shows as placed.";

export default function App() {
  const [profile, setProfile] = useState<Profile | null>(null);
  const [loading, setLoading] = useState(!!getToken());
  const [items, setItems] = useState<ChatItem[]>([]);
  const [cart, setCart] = useState<Cart | null>(null);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [order, setOrder] = useState<Order | null>(null);
  const [unchecked, setUnchecked] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [speakOn, setSpeakOn] = useState(false);
  const [showProfile, setShowProfile] = useState(false);
  const [petals, setPetals] = useState(0);         // marigold petals when an order is placed
  const [sheet, setSheet] = useState(false);       // on a phone the order opens as a sheet over the chat
  const conversationId = useRef<string | null>(null);

  const push = (it: ChatItem) => setItems((xs) => [...xs, it]);

  const bootstrap = useCallback(async () => {
    try {
      const [p, c, conv, orders] = await Promise.all([
        api<Profile>("/api/me/profile"),
        api<Cart>("/api/cart"),
        api<{ conversation_id: string | null; messages: { role: string; text: string; ui: any }[] }>("/api/genie/conversations/latest"),
        api<{ orders: Order[] }>("/api/orders"),
      ]);
      setProfile(p);
      setCart(c);
      conversationId.current = conv.conversation_id;
      setItems(conv.messages.map((m) => (m.role === "user" ? { kind: "user", text: m.text } : { kind: "assistant", text: m.text })));
      const active = orders.orders.find((o) => !FINAL.includes(o.status));
      if (active) setOrder(active);
    } catch {
      setProfile(null);   // api() already forgets the token on a 401; anything else may work after a refresh
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    if (getToken()) bootstrap();
  }, [bootstrap]);

  // G3: live order tracking pushed into the chat over SSE.
  useEffect(() => {
    if (!order || FINAL.includes(order.status)) return;
    const ctrl = new AbortController();
    let last = order;
    streamSSE(`/api/orders/${order.order_id}/events`, { method: "GET" }, (o: Order) => {
      setOrder(o);
      const text = news(last, o);
      last = o;
      if (text) push({ kind: "status", text });
    }, ctrl.signal).catch(() => {});
    return () => ctrl.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [order?.order_id]);

  async function send(text: string) {
    setBusy(true);
    push({ kind: "user", text });
    push({ kind: "trace", steps: [] });
    const updateTrace = (fn: (t: Extract<ChatItem, { kind: "trace" }>) => Extract<ChatItem, { kind: "trace" }>) =>
      setItems((xs) => {
        const idx = xs.map((x) => x.kind).lastIndexOf("trace");
        if (idx < 0) return xs;
        const copy = xs.slice();
        copy[idx] = fn(copy[idx] as Extract<ChatItem, { kind: "trace" }>);
        return copy;
      });
    let finished = false;
    try {
      await streamSSE("/api/genie/chat", { method: "POST", body: JSON.stringify({ message: text, conversation_id: conversationId.current }) }, (e: GenieEvent) => {
        switch (e.type) {
          case "conversation":
            conversationId.current = e.id;
            break;
          case "tool_call":
            updateTrace((t) => ({ ...t, steps: [...t.steps, { id: e.id, name: e.name, args: e.args, by: e.by }] }));
            break;
          case "tool_result":
            updateTrace((t) => ({ ...t, steps: t.steps.map((s) => (s.id === e.id ? { ...s, ok: e.ok, summary: e.summary } : s)) }));
            break;
          case "intent":
            setCart((c) => ({ ...(c ?? { is_empty: true, items: [], item_count: 0, total: 0, warnings: [] }), constraints: e.constraints }));
            setUnchecked(e.not_checkable);
            break;
          case "cart":
            setCart(e.cart);
            setPreview(null);
            break;
          case "preview":
            setPreview(e.preview);
            break;
          case "plan":
            push({ kind: "plan", plan: e.plan });
            break;
          case "order":
            if (e.order.status === "PLACED") setPetals((n) => n + 1);
            setOrder(e.order);
            setPreview(null);
            setUnchecked([]);
            break;
          case "message":
            push({ kind: "assistant", text: e.text, quick: e.quick_replies });
            if (speakOn) speak(stripMarkdown(e.text));
            break;
          case "done":
            finished = true;
            updateTrace((t) => ({ ...t, stats: e.stats }));
            break;
          case "error":
            finished = true;
            push({ kind: "error", text: e.message });
            break;
        }
      });
      if (!finished) throw new TypeError("stream ended early");
    } catch (err: any) {
      push({ kind: "error", text: err instanceof ApiError ? err.message : CUT_OFF });
      if (!(err instanceof ApiError)) refresh();   // a cut-off "yes" may still have placed the order
    } finally {
      // drop an empty trace (pure yes/no turns that used no tools)
      setItems((xs) => xs.filter((x) => !(x.kind === "trace" && x.steps.length === 0)));
      setBusy(false);
    }
  }

  async function refresh() {
    try {
      const [c, o] = await Promise.all([api<Cart>("/api/cart"), api<{ orders: Order[] }>("/api/orders")]);
      setCart(c);
      if (c.is_empty) setPreview(null);
      const active = o.orders.find((x) => !FINAL.includes(x.status));
      if (active) setOrder(active);
    } catch {
      /* still offline: the message above says what to do */
    }
  }

  async function cancelOrder(id: string) {
    try {
      const o = await api<Order>(`/api/orders/${id}/cancel`, { method: "POST", body: JSON.stringify({ reason: "Cancelled from app" }) });
      setOrder(o);
      push({ kind: "status", text: `${STATUS_TEXT.CANCELLED} · ${o.order_id}` });
    } catch (e: any) {
      push({ kind: "error", text: e.message });
    }
  }

  function logout() {
    setShowProfile(false);
    setSheet(false);
    setToken(null);
    setProfile(null);
    setItems([]);
    setCart(null);
    setPreview(null);
    setOrder(null);
    setUnchecked([]);
    conversationId.current = null;
  }

  const live = order && !FINAL.includes(order.status);
  const bar = cart && !cart.is_empty ? { emoji: "🧾", text: `${cart.item_count} item${cart.item_count > 1 ? "s" : ""}, ₹${cart.total}`, go: "See your order" }
    : live ? { emoji: "🛵", text: `Arriving in about ${order.minutes_remaining} min`, go: "Track it" } : null;

  if (loading) return <div className="loading"><span className="spinner" /></div>;
  if (!profile) return <AuthScreen onAuthed={() => { setLoading(true); bootstrap(); }} />;

  return (
    <div className="app">
      <header className="top">
        <div className="brand"><span className="lamp" aria-hidden="true">🧞</span>Twiggy Genie</div>
        <button className="prof-chip" onClick={() => setShowProfile(true)} title="Edit profile">
          <VegMark type={profile.diet === "jain" ? "veg" : profile.diet === "eggetarian" ? "egg" : profile.diet} />
          <span className="narrow">{SHORT[profile.diet] ?? profile.diet}</span>
          <span className="wide">{DIET[profile.diet] ?? profile.diet}{profile.allergens.length > 0 && `, no ${profile.allergens.join(", ").replace(/_/g, " ")}`}</span>
          <span className="extra">in {profile.city}, usually up to ₹{profile.default_budget}</span>
        </button>
        <div className="top-actions">
          <button className={"on-dark " + (speakOn ? "on" : "")} aria-pressed={speakOn} aria-label="Read replies aloud" title="Read replies aloud" onClick={() => setSpeakOn(!speakOn)}>
            <span aria-hidden="true">{speakOn ? "🔊" : "🔇"}</span> <span className="wide">{speakOn ? "Voice on" : "Voice off"}</span>
          </button>
          <button className="on-dark wide" onClick={logout}>Log out</button>
        </div>
      </header>
      <div className="awning" aria-hidden="true"><i /></div>
      {petals > 0 && <div className="petals" key={petals} aria-hidden="true">{Array.from({ length: 22 }, (_, i) => <i key={i} />)}</div>}
      <div className="body">
        <Chat items={items} busy={busy} onSend={send} firstName={profile.name.split(" ")[0]} diet={profile.diet} city={profile.city} orderBar={bar && (
          <button type="button" className="orderbar" onClick={() => setSheet(true)}>
            <span aria-hidden="true">{bar.emoji}</span><strong>{bar.text}</strong><span className="go">{bar.go}</span>
          </button>
        )} />
        {sheet && <div className="sheet-bg" onClick={() => setSheet(false)} />}
        <CartPanel cart={cart} unchecked={unchecked} preview={preview} order={order} busy={busy} open={sheet} onClose={() => setSheet(false)}
          onConfirm={() => { setSheet(false); send("Yes, place it"); }} onChange={() => { setSheet(false); send("I want to change something"); }} onCancelOrder={cancelOrder} />
      </div>
      {showProfile && <ProfileDrawer profile={profile} onClose={() => setShowProfile(false)} onSaved={(p) => setProfile(p)} onLogout={logout} />}
    </div>
  );
}
