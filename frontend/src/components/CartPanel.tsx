import type { Cart, Order, Preview } from "../api";

const STEPS = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"];
const LABEL: Record<string, string> = {
  PLACED: "Placed",
  ACCEPTED: "Accepted",
  PREPARING: "Preparing",
  OUT_FOR_DELIVERY: "On the way",
  DELIVERED: "Delivered",
  CANCELLED: "Cancelled",
};

type Props = {
  cart: Cart | null;
  preview: Preview | null;
  order: Order | null;
  busy: boolean;
  onConfirm: () => void;
  onChange: () => void;
  onCancelOrder: (id: string) => void;
};

export default function CartPanel({ cart, preview, order, busy, onConfirm, onChange, onCancelOrder }: Props) {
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
            {cart!.warnings.map((w) => (
              <div key={w} className="warn">{w.split(": ").slice(1).join(": ") || w}</div>
            ))}
          </>
        )}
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
            <div className="warn">Big order: Genie will ask you to confirm this amount once more.</div>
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
