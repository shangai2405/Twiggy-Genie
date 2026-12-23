import { useEffect } from "react";
import type { Cart, CartLine, Constraint, Order, Person, Preview } from "../api";
import { personTint, Plate, VegMark } from "../food";

const STEPS = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"];
const LABEL: Record<string, string> = {
  PLACED: "Placed", ACCEPTED: "Accepted", PREPARING: "Cooking", OUT_FOR_DELIVERY: "On the way", DELIVERED: "Delivered", CANCELLED: "Cancelled",
};
const MARK = { ok: "✓", broken: "✕", waiting: "•" } as const;

/** The limits the server is holding this order to, each with the words it came from. */
function Limits({ limits, unchecked }: { limits: Constraint[]; unchecked: string[] }) {
  if (!limits.length && !unchecked.length) return null;
  return (
    <section className="limits">
      <h4>Genie is holding your order to</h4>
      <ul>
        {limits.map((c) => (
          <li key={c.kind + c.value} className={`limit ${c.status} ${c.strength}`} title={c.detail || undefined}>
            <span className="mark" aria-label={c.status}>{MARK[c.status]}</span>
            <span className="what">{c.label}</span>
            <span className="from">{c.source === "profile" ? "your profile" : c.quote ? `“${c.quote}”` : "your words"}</span>
            {c.status === "broken" && c.detail && <span className="why">{c.detail}</span>}
          </li>
        ))}
        {unchecked.map((u) => (
          <li key={u} className="limit unknown" title="The menu data doesn't say, so Genie can't guarantee this">
            <span className="mark" aria-label="can't check">?</span>
            <span className="what">{u.startsWith("₹") ? u : `no ${u}`}</span>
            <span className="from">not in the menu data</span>
          </li>
        ))}
      </ul>
    </section>
  );
}

/** A group order as a tiffin carrier: one tier per person, with what they eat and what they can't have. */
function Tiffin({ people, items }: { people: Person[]; items: CartLine[] }) {
  const shared = items.filter((l) => !l.for_people?.length);
  const dish = (l: CartLine) => (
    <li key={l.dish_id}>
      <Plate name={l.name} />
      <span className="nm"><span><VegMark type={l.veg_type} /> {l.name}</span>{l.restaurant_name && <small>from {l.restaurant_name}</small>}</span>
    </li>
  );
  return (
    <div className="tiffin">
      <span className="tiffin-handle" aria-hidden="true" />
      {people.map((p, i) => (
        <div className={`tier ${personTint(i)}`} key={p.name}>
          <div className="tier-head">
            <span className="face" aria-hidden="true">{p.name[0]}</span>
            <span className="nm"><strong>{p.name}</strong><small>{p.limits.join(", ") || "eats everything"}</small></span>
            <span className={p.max_price != null && p.subtotal > p.max_price ? "tier-sum over" : "tier-sum"}>₹{p.subtotal}{p.max_price != null && ` of ₹${p.max_price}`}</span>
          </div>
          <ul>{items.filter((l) => l.for_people?.includes(p.name)).map(dish)}</ul>
        </div>
      ))}
      {shared.length > 0 && (
        <div className="tier">
          <div className="tier-head"><span className="nm"><strong>Everyone shares</strong></span></div>
          <ul>{shared.map(dish)}</ul>
        </div>
      )}
    </div>
  );
}

const Dishes = ({ people, items }: { people?: Person[]; items: CartLine[] }) =>
  people?.length ? <Tiffin people={people} items={items} /> : (
    <ul className="lines">
      {items.map((l) => (
        <li className="line" key={l.dish_id}>
          <Plate name={l.name} />
          <span className="nm">
            <span><VegMark type={l.veg_type} /> {l.name}{l.quantity > 1 && <b> × {l.quantity}</b>}</span>
            {l.restaurant_name && <small>from {l.restaurant_name}</small>}
          </span>
          <span className="amt">₹{l.line_total}</span>
        </li>
      ))}
    </ul>
  );

function Road({ order }: { order: Order }) {
  const reached = STEPS.reduce((n, s, i) => (order.timeline.find((t) => t.status === s)?.reached ? i : n), 0);
  return (
    <div className="road" style={{ ["--go" as string]: reached / (STEPS.length - 1) }}>
      <div className="lane"><span className="rider" aria-hidden="true">🛵</span></div>
      <ol>{STEPS.map((s, i) => <li key={s} className={i < reached ? "past" : i === reached ? "now" : ""} aria-current={i === reached ? "step" : undefined}>{LABEL[s]}</li>)}</ol>
    </div>
  );
}

type Props = {
  cart: Cart | null;
  unchecked: string[];
  preview: Preview | null;
  order: Order | null;
  busy: boolean;
  open: boolean;                 // phones only: the panel is a sheet there
  onClose: () => void;
  onConfirm: () => void;
  onChange: () => void;
  onCancelOrder: (id: string) => void;
};

export default function CartPanel({ cart, unchecked, preview, order, busy, open, onClose, onConfirm, onChange, onCancelOrder }: Props) {
  const bill = preview ?? (cart && !cart.is_empty ? cart : null);
  const live = !!order && !["DELIVERED", "CANCELLED"].includes(order.status);
  // the tiffin already shows how much of their limit each person has used
  const limits = (cart?.constraints ?? []).filter((c) => !(c.kind === "person_budget" && c.status === "ok" && bill?.people?.length));
  useEffect(() => {
    if (!open) return;
    const esc = (e: KeyboardEvent) => { if (e.key === "Escape") onClose(); };
    window.addEventListener("keydown", esc);
    return () => window.removeEventListener("keydown", esc);
  }, [open, onClose]);

  const ticket = order && (
    <section className={`ticket ${order.status.toLowerCase()}`}>
      <h3>{order.status === "CANCELLED" ? "Order cancelled" : order.status === "DELIVERED" ? "Delivered, enjoy! 🎉" : `Arriving in about ${order.minutes_remaining} min`}</h3>
      <p>{order.restaurant_name}, ₹{order.total}</p>
      <p>Order {order.order_id}</p>
      {order.status !== "CANCELLED" && <Road order={order} />}
      {order.status !== "CANCELLED" && !bill && <Dishes people={order.people} items={order.items} />}
      {live && order.can_cancel && <button className="plain" onClick={() => onCancelOrder(order.order_id)}>Cancel order</button>}
    </section>
  );

  return (
    <aside className={open ? "side open" : "side"} aria-label="Your order">
      <button className="plain sheet-close" onClick={onClose}>Back to chat</button>
      {!bill && ticket}
      {(bill || !live) && (
        <section className="bill">
          <h3>{preview ? "Ready when you are" : "Your order"}</h3>
          {!bill ? (
            <div className="bill-empty">
              <span aria-hidden="true">🍽️</span>
              <p>Nothing here yet. Tell Genie what you feel like eating.</p>
            </div>
          ) : (
            <>
              <p className="where">{bill.restaurant_name}</p>
              <Dishes people={bill.people} items={bill.items} />
              {!!bill.extra_fee && (
                <div className="fee"><span>Extra fare for the second restaurant</span><span>₹{bill.extra_fee}</span></div>
              )}
              <div className="total"><span>Total</span><strong>₹{bill.total}</strong></div>
              <p className="where">
                {bill.eta_minutes != null && `About ${bill.eta_minutes} min`}{preview && ` to ${preview.deliver_to.line}`}
              </p>
              {!preview && cart?.warnings.filter((w) => !/^(CHECK|CONSTRAINT_MISMATCH):/.test(w)).map((w) => (
                <div key={w} className="warn">{w.split(": ").slice(1).join(": ") || w}</div>
              ))}
              {preview && preview.required_acknowledgements.length > 0 && (
                <div className="warn">
                  {preview.required_acknowledgements.some((a) => a.code === "CONSTRAINT_OVERRIDE")
                    ? "This goes past what you asked for, so Genie will check with you once more."
                    : "This is a big order for you, so Genie will ask you to confirm the amount once more."}
                </div>
              )}
              {preview && (
                <div className="btns">
                  <button className="primary" disabled={busy} onClick={onConfirm}>Yes, place it</button>
                  <button className="plain" disabled={busy} onClick={onChange}>Change</button>
                </div>
              )}
            </>
          )}
        </section>
      )}
      <Limits limits={limits} unchecked={unchecked} />
      {bill && ticket}
    </aside>
  );
}
