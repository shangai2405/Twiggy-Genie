// Small typed client for the Twiggy REST API + SSE streams.

export type CartLine = {
  dish_id: string; name: string; unit_price: number; quantity: number; line_total: number;
  veg_type?: string; restaurant_name?: string; for_people?: string[];
};
/** One person in a group order. */
export type Person = { name: string; limits: string[]; max_price: number | null; subtotal: number; dishes: string[] };
type OrderExtras = { extra_fee?: number; restaurants?: { id: string; name: string }[]; people?: Person[] };
export type PlanOption = {
  option: number; label: string; restaurants: { id: string; name: string }[]; total: number; extra_fee: number; eta_minutes: number;
  items: { dish_id: string; name: string; price: number; quantity: number; restaurant_name: string; for_person: string | null }[];
};
export type Plan = { plan_id: string; options: PlanOption[]; not_found: string[]; people: Person[]; chosen: number };
/** One limit in force: from the user's own words, or from their profile. */
export type Constraint = {
  kind: string;
  value: number | string;
  label: string;
  quote: string;
  source: "user_words" | "agent" | "profile";
  strength: "hard" | "soft";
  status: "ok" | "broken" | "waiting";
  detail: string;
};
export type Cart = {
  is_empty: boolean;
  restaurant_id?: string | null;
  restaurant_name?: string | null;
  items: CartLine[];
  item_count: number;
  total: number;
  eta_minutes?: number | null;
  warnings: string[];
  constraints?: Constraint[];
} & OrderExtras;
export type Preview = {
  confirmation_id: string;
  restaurant_name: string;
  items: CartLine[];
  total: number;
  eta_minutes: number;
  expires_at: string;
  deliver_to: { line: string; city: string };
  required_acknowledgements: { code: string; message: string; dishes?: string[] }[];
} & OrderExtras;
/** One of the two restaurants in an order, with its own progress. */
export type Kitchen = { id: string; name: string; dishes: string[]; status: string; minutes_to_ready: number };
export type TimelineStep = { status: string; at: string; reached: boolean };
export type Order = {
  order_id: string;
  status: string;
  restaurant_name: string;
  items: CartLine[];
  total: number;
  eta_minutes: number;
  minutes_remaining: number;
  can_cancel: boolean;
  timeline: TimelineStep[];
  kitchens?: Kitchen[];
} & OrderExtras;
export type Profile = {
  name: string;
  email: string;
  diet: string;
  allergens: string[];
  city: string;
  address_line: string;
  address_is_default?: boolean;            // no address given yet: orders go to the city centre
  default_budget: number;
  meal_slot: string;
  usual_orders: { restaurant_name: string; dish_name: string; times_ordered: number }[];
};
export type GenieEvent =
  | { type: "conversation"; id: string }
  | { type: "tool_call"; id: string; name: string; args: Record<string, unknown>; by: "llm" | "code" }
  | { type: "tool_result"; id: string; name: string; ok: boolean; summary: string }
  | { type: "intent"; constraints: Constraint[]; not_checkable: string[] }
  | { type: "cart"; cart: Cart }
  | { type: "preview"; preview: Preview }
  | { type: "plan"; plan: Plan }
  | { type: "order"; order: Order }
  | { type: "message"; text: string; quick_replies?: string[] }
  | { type: "done"; stats: Record<string, number | string> }
  | { type: "error"; message: string };

const TOKEN_KEY = "twiggy_token";
export const getToken = () => localStorage.getItem(TOKEN_KEY);
export const setToken = (t: string | null) => (t ? localStorage.setItem(TOKEN_KEY, t) : localStorage.removeItem(TOKEN_KEY));

export class ApiError extends Error {
  constructor(public status: number, public code: string, message: string) {
    super(message);
  }
}

async function toApiError(res: Response): Promise<ApiError> {
  let code = String(res.status);
  let message = res.status >= 500 ? "Twiggy is restarting. Please try again in a minute." : res.statusText;
  try {
    const body = await res.json();
    if (body.error) ({ code, message } = body.error);
    else if (typeof body.detail === "string") message = body.detail;
    else if (Array.isArray(body.detail))
      message = body.detail
        .map((d: { loc?: string[]; msg?: string }) => `${(d.loc || []).slice(-1)[0] ?? "field"}: ${(d.msg || "").split(":")[0]}`)
        .join("; ");
  } catch {
    /* not json, e.g. the host's own error page */
  }
  if (res.status === 401) setToken(null);
  return new ApiError(res.status, code, message);
}

export async function api<T>(path: string, opts: RequestInit = {}): Promise<T> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  const token = getToken();
  if (token) headers.Authorization = `Bearer ${token}`;
  const res = await fetch(path, { ...opts, headers: { ...headers, ...(opts.headers as Record<string, string>) } });
  if (!res.ok) throw await toApiError(res);
  return res.json() as Promise<T>;
}

/** POST/GET a Server-Sent-Events endpoint with auth headers (EventSource can't send them). */
export async function streamSSE(
  path: string,
  init: RequestInit,
  onEvent: (data: any) => void,
  signal?: AbortSignal,
): Promise<void> {
  const token = getToken();
  const res = await fetch(path, {
    ...init,
    signal,
    headers: { "Content-Type": "application/json", ...(token ? { Authorization: `Bearer ${token}` } : {}) },
  });
  if (!res.ok || !res.body) throw await toApiError(res);
  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += decoder.decode(value, { stream: true });
    let idx;
    while ((idx = buf.indexOf("\n\n")) >= 0) {
      const chunk = buf.slice(0, idx);
      buf = buf.slice(idx + 2);
      const data = chunk
        .split("\n")
        .filter((l) => l.startsWith("data:"))
        .map((l) => l.slice(5).trim())
        .join("\n");
      if (data) {
        try {
          onEvent(JSON.parse(data));
        } catch {
          /* ignore partial */
        }
      }
    }
  }
}
