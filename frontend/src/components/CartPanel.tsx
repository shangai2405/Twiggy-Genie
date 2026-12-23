import type { Cart, Constraint, Order, Preview } from "../api";

const STEPS = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"];
const LABEL: Record<string, string> = {
  PLACED: "Placed",
  ACCEPTED: "Accepted",
  PREPARING: "Preparing",
  OUT_FOR_DELIVERY: "On the way",
  DELIVERED: "Delivered",
  CANCELLED: "Cancelled",
};

const MARK = { ok: "✓", broken: "✕", waiting: "•" } as const;

/** The limits the server is holding this order to, each with the words it came from. */
function Limits({ limits, unchecked }: { limits: Constraint[]; unchecked: string[] }) {
  if (!limits.length && !unchecked.length) return null;
  return (
    <div className="limits">
      <h4>Holding your order to</h4>
      <ul>
        {limits.map((c) => (
          <li key={c.kind + c.value} className={`limit ${c.status} ${c.strength}`} title={c.detail || undefined}>
            <span className="mark" aria-label={c.status}>{MARK[c.status]}</span>
            <span className="what">{c.label}</span>
            <span className="from">{c.source === "profile" ? "your profile" : `“${c.quote}”`}</span>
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
    </div>
  );
}

type Props = {
  cart: Cart | null;
  unchecked: string[];
  preview: Preview | null;
  order: Order | null;
  busy: boolean;
  onConfirm: () => void;
  onChange: () => void;
  onCancelOrder: (id: string) => void;
};

export default function CartPanel({ cart, unchecked, preview, order, busy, onConfirm, onChange, onCancelOrder }: Props) {
  const empty = !cart || cart.is_empty;
  return (
    <aside className="side">
      <section className="panel">
        <div className="panel-head">
          <h3>Cart</h3>
          {!empty && <span className="muted">{cart!.restaurant_name}</span>}
        </div>
        {empty ? (
          <p className="muted small">Your cart is empty. Ask Genie for something tasty.</p>
        ) : (
          <>
            <ul className="lines">
              {cart!.items.map((l) => (
                <li key={l.dish_id}>
                  <span className="qty">{l.quantity}×</span>
                  <span className="nm">{l.name}</span>
                  <span className="amt">₹{l.line_total}</span>
                </li>
              ))}
            </ul>
            <div className="total">
              <span>Total</span>
              <strong>₹{cart!.total}</strong>
            </div>
            {cart!.eta_minutes != null && <div className="muted small">Arrives in ~{cart!.eta_minutes} min</div>}
            {cart!.warnings.filter((w) => !/^(CHECK|CONSTRAINT_MISMATCH):/.test(w)).map((w) => (
              <div key={w} className="warn">{w.split(": ").slice(1).join(": ") || w}</div>
            ))}
          </>
        )}
        <Limits limits={cart?.constraints ?? []} unchecked={unchecked} />
      </section>

      {preview && (
        <section className="panel preview">
          <div className="panel-head">
            <h3>Confirm order</h3>
            <span className="pill">needs your yes</span>
          </div>
          <div className="muted small">{preview.restaurant_name} · to {preview.deliver_to.line}</div>
          <ul className="lines">
            {preview.items.map((l) => (
              <li key={l.dish_id}>
                <span className="qty">{l.quantity}×</span>
                <span className="nm">{l.name}</span>
                <span className="amt">₹{l.line_total}</span>
              </li>
            ))}
          </ul>
          <div className="total">
            <span>Total · ~{preview.eta_minutes} min</span>
            <strong>₹{preview.total}</strong>
          </div>
          {preview.required_acknowledgements.length > 0 && (
            <div className="warn">
              {preview.required_acknowledgements.some((a) => a.code === "CONSTRAINT_OVERRIDE")
                ? "This goes past what you asked for, so Genie will check with you once more."
                : "Big order: Genie will ask you to confirm this amount once more."}
            </div>
          )}
          <div className="btns">
            <button className="primary" disabled={busy} onClick={onConfirm}>Yes, place it</button>
            <button className="ghost" disabled={busy} onClick={onChange}>Change</button>
          </div>
        </section>
      )}

      {order && (
        <section className="panel">
          <div className="panel-head">
            <h3>Order {order.order_id}</h3>
            <span className={"pill " + (order.status === "CANCELLED" ? "bad" : order.status === "DELIVERED" ? "good" : "")}>{LABEL[order.status]}</span>
          </div>
          <div className="muted small">{order.restaurant_name} · ₹{order.total}{order.status !== "DELIVERED" && order.status !== "CANCELLED" ? ` · ~${order.minutes_remaining} min left` : ""}</div>
          {order.status !== "CANCELLED" && (
            <ol className="track">
              {STEPS.map((s) => {
                const reached = order.timeline.find((t) => t.status === s)?.reached;
                return (
                  <li key={s} className={reached ? "done" : ""}>
                    <span className="dot" />
                    {LABEL[s]}
                  </li>
                );
              })}
            </ol>
          )}
          {order.can_cancel && (
            <button className="ghost small-btn" onClick={() => onCancelOrder(order.order_id)}>Cancel order</button>
          )}
        </section>
      )}
    </aside>
  );
}
