import { useCallback, useEffect, useRef, useState } from "react";
import { api, ApiError, getToken, setToken, streamSSE, type Cart, type GenieEvent, type Order, type Preview, type Profile } from "./api";
import AuthScreen from "./components/AuthScreen";
import CartPanel from "./components/CartPanel";
import Chat, { type ChatItem } from "./components/Chat";
import { stripMarkdown } from "./components/Markdown";
import ProfileDrawer from "./components/ProfileDrawer";
import { VegMark } from "./food";
import { hush, speak } from "./voice";

const FINAL = ["DELIVERED", "CANCELLED"];
const DIET: Record<string, string> = { veg: "Vegetarian", jain: "Jain", eggetarian: "Eggetarian", nonveg: "Eats everything" };
const SHORT: Record<string, string> = { veg: "Veg", jain: "Jain", eggetarian: "Egg", nonveg: "Non-veg" };
/** What to tell the user when an order moves on. It names the restaurant, because more than one order can be on its way.
 *  With two restaurants in an order, each one has its own news. */
function news(before: Order, now: Order): string | undefined {
  const who = now.restaurant_name, both = !!now.kitchens?.length;
  if (now.status !== before.status)
    return {
      ACCEPTED: `✅ ${who} accepted your order`,
      PREPARING: `👩‍🍳 ${who} ${both ? "are" : "is"} cooking your food`,
      OUT_FOR_DELIVERY: both ? `🛵 Your rider has everything from ${who} and is on the way` : `🛵 Your food from ${who} is on the way`,
      DELIVERED: `🎉 Your food from ${who} is here. Enjoy your meal!`,
      CANCELLED: `❌ Your order from ${who} is cancelled`,
    }[now.status];
  const moved = now.kitchens?.find((k, i) => k.status !== before.kitchens?.[i]?.status);
  const other = now.kitchens?.find((k) => k.id !== moved?.id);
  if (moved?.status === "READY") return `📦 ${moved.name} has packed your food`;
  if (moved?.status === "PICKED_UP") return `🛵 Picked up from ${moved.name}, next stop ${other?.name}`;
}
// e.g. the server restarted for a deploy while Genie was answering
const LOGGED_OUT = "You've been logged out because you were away for a while. Please log in again.";
const CUT_OFF = "The connection dropped before Genie finished, so please send that again. If you were confirming an order, check first whether it shows as placed.";

export default function App() {
  const [profile, setProfile] = useState<Profile | null>(null);
  const [loading, setLoading] = useState(!!getToken());
  const [items, setItems] = useState<ChatItem[]>([]);
  const [cart, setCart] = useState<Cart | null>(null);
  const [preview, setPreview] = useState<Preview | null>(null);
  const [orders, setOrders] = useState<Order[]>([]);          // on their way, newest first, and those that arrived since
  const [unchecked, setUnchecked] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [speakOn, setSpeakOn] = useState(false);
  const [showProfile, setShowProfile] = useState(false);
  const [petals, setPetals] = useState(0);         // marigold petals when an order is placed
  const [sheet, setSheet] = useState(false);       // on a phone the order opens as a sheet over the chat
  const [goodbye, setGoodbye] = useState("");      // why the login screen is showing
  const conversationId = useRef<string | null>(null);
  const known = useRef<Record<string, Order>>({});            // each order as last heard, to tell what is news

  const push = (it: ChatItem) => setItems((xs) => [...xs, it]);

  /** The latest about an order, from Genie or the live connection. Several can be on their way at once. */
  const heard = useCallback((o: Order) => {
    const before = known.current[o.order_id];
    known.current[o.order_id] = o;
    setOrders((xs) => (xs.some((x) => x.order_id === o.order_id) ? xs.map((x) => (x.order_id === o.order_id ? o : x))
      : [o, ...xs.filter((x) => !FINAL.includes(x.status))]));                       // a new order clears away the finished ones
    const text = before && news(before, o);
    if (text) push({ kind: "status", text });
  }, []);
  const catchUp = useCallback((list: Order[]) => {            // oldest first, so the newest ends up on top
    [...list].reverse().filter((o) => known.current[o.order_id] || !FINAL.includes(o.status)).forEach(heard);
  }, [heard]);

  const bootstrap = useCallback(async () => {
    try {
      const [p, c, conv, orders] = await Promise.all([
        api<Profile>("/api/me/profile"),
        api<Cart>("/api/cart"),
        api<{ conversation_id: string | null; messages: { role: string; text: string; ui: { quick_replies?: string[]; preview?: Preview } }[] }>("/api/genie/conversations/latest"),
        api<{ orders: Order[] }>("/api/orders"),
      ]);
      setProfile(p);
      setCart(c);
      conversationId.current = conv.conversation_id;
      const last = conv.messages.length - 1, open: Preview | undefined = conv.messages[last]?.ui.preview;
      setItems(conv.messages.map((m, i) => (m.role === "user" ? { kind: "user", text: m.text }
        : { kind: "assistant", text: m.text, quick: i === last ? m.ui.quick_replies : undefined })));      // a waiting preview still has its buttons
      if (open && !c.is_empty && Date.parse(open.expires_at) > Date.now()) setPreview(open);
      catchUp(orders.orders);
    } catch (e) {
      setProfile(null);   // api() already forgets the token on a 401; anything else may work after a refresh
      if (e instanceof ApiError && e.status === 401) setGoodbye(LOGGED_OUT);
    } finally {
      setLoading(false);
    }
  }, [catchUp]);

  useEffect(() => {
    if (getToken()) bootstrap();
  }, [bootstrap]);

  // G3: live order tracking pushed into the chat over SSE. One connection carries every order that is on its way.
  const onTheWay = orders.filter((o) => !FINAL.includes(o.status));
  const waiting = onTheWay.length > 0;
  useEffect(() => {
    if (!waiting) return;
    const ctrl = new AbortController();
    (async () => {
      while (!ctrl.signal.aborted && getToken()) {
        await streamSSE("/api/orders/events", { method: "GET" }, heard, ctrl.signal).catch(() => {});
        await new Promise((r) => setTimeout(r, 2000));
        if (!ctrl.signal.aborted) await refresh();            // it broke off: the server restarted, or the phone changed networks
      }
    })();
    return () => ctrl.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [waiting]);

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
            if (e.order.status === "PLACED" && !known.current[e.order.order_id]) setPetals((n) => n + 1);
            heard(e.order);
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
      if (err instanceof ApiError && err.status === 401) return leave(LOGGED_OUT);      // nothing works here any more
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
      catchUp(o.orders);
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) leave(LOGGED_OUT);
      /* otherwise still offline: the message above says what to do */
    }
  }

  async function cancelOrder(id: string) {
    try {
      heard(await api<Order>(`/api/orders/${id}/cancel`, { method: "POST", body: JSON.stringify({ reason: "Cancelled from app" }) }));
    } catch (e: any) {
      if (e instanceof ApiError && e.status === 401) return leave(LOGGED_OUT);
      push({ kind: "error", text: e.message });
    }
  }

  function leave(why = "") {
    setGoodbye(why);
    hush();
    setShowProfile(false);
    setSheet(false);
    setToken(null);
    setProfile(null);
    setItems([]);
    setCart(null);
    setPreview(null);
    setOrders([]);
    known.current = {};
    setUnchecked([]);
    conversationId.current = null;
  }

  const soonest = Math.min(...onTheWay.map((o) => o.minutes_remaining));
  const bar = cart && !cart.is_empty ? { emoji: "🧾", text: `${cart.item_count} item${cart.item_count > 1 ? "s" : ""}, ₹${cart.total}`, go: "See your order" }
    : onTheWay.length > 1 ? { emoji: "🛵", text: `${onTheWay.length} orders, first in about ${soonest} min`, go: "Track them" }
    : waiting ? { emoji: "🛵", text: `Arriving in about ${soonest} min`, go: "Track it" } : null;

  if (loading) return <div className="loading"><span className="spinner" /></div>;
  if (!profile) return <AuthScreen notice={goodbye} onAuthed={() => { setGoodbye(""); setLoading(true); bootstrap(); }} />;

  return (
    <div className="app">
      <header className="top">
        <h1 className="brand"><span className="lamp" aria-hidden="true">🧞</span>Twiggy Genie</h1>
        <button className="prof-chip" onClick={() => setShowProfile(true)} title="Edit profile">
          <VegMark type={profile.diet === "jain" ? "veg" : profile.diet === "eggetarian" ? "egg" : profile.diet} />
          <span className="narrow">{SHORT[profile.diet] ?? profile.diet}</span>
          <span className="wide">{DIET[profile.diet] ?? profile.diet}{profile.allergens.length > 0 && `, no ${profile.allergens.join(", ").replace(/_/g, " ")}`}</span>
          <span className="extra">in {profile.city}, usually up to ₹{profile.default_budget}</span>
        </button>
        <div className="top-actions">
          <button className={"on-dark " + (speakOn ? "on" : "")} aria-pressed={speakOn} aria-label={speakOn ? "Voice on" : "Voice off"} title="Read replies aloud"
            onClick={() => { if (speakOn) hush(); setSpeakOn(!speakOn); }}>
            <span aria-hidden="true">{speakOn ? "🔊" : "🔇"}</span> <span className="wide">{speakOn ? "Voice on" : "Voice off"}</span>
          </button>
          <button className="on-dark wide" onClick={() => leave()}>Log out</button>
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
        <CartPanel cart={cart} unchecked={unchecked} preview={preview} orders={orders} busy={busy} open={sheet} onClose={() => setSheet(false)}
          onConfirm={() => { setSheet(false); send("Yes, place it"); }} onChange={() => { setSheet(false); send("I want to change something"); }} onCancelOrder={cancelOrder} />
      </div>
      {showProfile && <ProfileDrawer profile={profile} onClose={() => setShowProfile(false)} onSaved={(p) => setProfile(p)} onLogout={() => leave()} />}
    </div>
  );
}
