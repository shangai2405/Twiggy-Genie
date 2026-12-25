// @vitest-environment jsdom
// The whole web app against scripted server answers. Every test is a bug that was found on 24 December, and fails without its fix.
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, expect, test, vi } from "vitest";
import App from "../src/App";

const PROFILE = { name: "Asha Rao", email: "asha@example.com", diet: "veg", allergens: ["peanut"], city: "Bengaluru", address_line: "12th Main", default_budget: 500, meal_slot: "dinner", usual_orders: [] };
const EMPTY = { is_empty: true, items: [], item_count: 0, total: 0, warnings: [] };
const DOSA = { dish_id: "D0001", name: "Masala Dosa", unit_price: 90, quantity: 1, line_total: 90 };
const CART = { is_empty: false, restaurant_id: "R001", restaurant_name: "Dosa Co", items: [DOSA], item_count: 1, total: 90, eta_minutes: 25, warnings: [] };
const preview = (minutes: number) => ({
  confirmation_id: "conf_1", restaurant_name: "Dosa Co", items: [DOSA], total: 90, eta_minutes: 25, required_acknowledgements: [],
  expires_at: new Date(Date.now() + minutes * 60_000).toISOString(), deliver_to: { line: "12th Main", city: "Bengaluru" },
});

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const genie = (...events: object[]) => new Response([...events, { type: "done", stats: { latency_ms: 5 } }].map((e) => `data: ${JSON.stringify(e)}\n\n`).join(""));
let server: Record<string, () => Response | Promise<Response>>;
const speech = { speak: vi.fn(), cancel: vi.fn() };

beforeEach(() => {
  server = {
    "GET /api/me/profile": () => json(PROFILE),
    "GET /api/cart": () => json(EMPTY),
    "GET /api/orders": () => json({ orders: [] }),
    "GET /api/genie/conversations/latest": () => json({ conversation_id: null, messages: [] }),
  };
  vi.stubGlobal("fetch", vi.fn(async (path: string, init: RequestInit = {}) => server[`${init.method ?? "GET"} ${path}`]()));
  // what jsdom doesn't have
  vi.stubGlobal("matchMedia", () => ({ matches: true }));                    // a mouse, not a touch screen
  vi.stubGlobal("speechSynthesis", speech);
  vi.stubGlobal("SpeechSynthesisUtterance", class { constructor(public text: string) {} });
  Element.prototype.scrollIntoView = () => {};
  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) { this.open = true; });
  HTMLDialogElement.prototype.close = function () { this.open = false; this.dispatchEvent(new Event("close")); };
});
afterEach(() => { cleanup(); localStorage.clear(); vi.clearAllMocks(); vi.unstubAllGlobals(); });

/** Opens the app as somebody who is logged in, and gives back the message box. */
async function open() {
  localStorage.setItem("twiggy_token", "t");
  render(<App />);
  return (await screen.findByLabelText("Message to Genie")) as HTMLInputElement;
}
function say(box: HTMLInputElement, words: string) {
  fireEvent.change(box, { target: { value: words } });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
}

test("the sign-up page has a main part, and every field a visible label", () => {
  render(<App />);
  screen.getByRole("main");
  const fields = [...document.querySelectorAll<HTMLInputElement>("form input, form select")];
  expect(fields.length).toBe(6);
  for (const f of fields) expect(f.labels?.[0]?.textContent, f.outerHTML).toBeTruthy();
});

test("a wrong password is announced", async () => {
  server["POST /api/auth/login"] = () => json({ error: { code: "bad_login", message: "Wrong email or password" } }, 401);
  render(<App />);
  fireEvent.click(screen.getByRole("button", { name: "Log in" }));
  fireEvent.submit(document.querySelector("form")!);
  expect((await screen.findByRole("alert")).textContent).toBe("Wrong email or password");
});

test("the chat page has a heading to jump to", async () => {
  await open();
  screen.getByRole("heading", { level: 1, name: /Twiggy Genie/ });
});

test("Genie's replies are announced, without the stars", async () => {
  const box = await open();
  let answer = (_: Response) => {};
  server["POST /api/genie/chat"] = () => new Promise((resolve) => { answer = resolve; });
  say(box, "hello");
  expect(screen.getByRole("status").textContent).toBe("Genie is thinking");
  answer(genie({ type: "message", text: "Try the **Masala Dosa**" }));
  await waitFor(() => expect(screen.getByRole("status").textContent).toBe("Try the Masala Dosa"));
});

test("after a reply you can type on without a click", async () => {
  const box = await open();
  let answer = (_: Response) => {};
  server["POST /api/genie/chat"] = () => new Promise((resolve) => { answer = resolve; });
  say(box, "hello");
  expect(box.disabled).toBe(true);
  (document.activeElement as HTMLElement).blur();                            // a browser does that to a box that is switched off
  answer(genie({ type: "message", text: "Hi Asha" }));
  await screen.findAllByText("Hi Asha");
  await waitFor(() => expect(document.activeElement).toBe(box));
});

test("an expired session leads to the login page, which says why", async () => {
  const box = await open();
  server["POST /api/genie/chat"] = () => json({ detail: "Token expired" }, 401);
  say(box, "a dosa please");
  expect((await screen.findByRole("alert")).textContent).toContain("logged out");
  screen.getByLabelText("Email");
  expect(localStorage.getItem("twiggy_token")).toBeNull();
});

test("a reload keeps the buttons of a waiting preview, but not of an expired one", async () => {
  const saved = (p: object) => () => json({ conversation_id: "c1", messages: [
    { role: "user", text: "a dosa", ui: {} }, { role: "assistant", text: "Here's your order", ui: { preview: p, quick_replies: ["Yes, place it", "Change something"] } }] });
  server["GET /api/cart"] = () => json(CART);
  server["GET /api/genie/conversations/latest"] = saved(preview(5));
  await open();
  const bill = () => within(screen.getByRole("complementary", { name: "Your order" }));
  bill().getByRole("button", { name: "Yes, place it" });
  screen.getByRole("button", { name: "Change something" });
  cleanup();
  server["GET /api/genie/conversations/latest"] = saved(preview(-1));
  await open();
  expect(bill().queryByRole("button", { name: "Yes, place it" })).toBeNull();
});

test("the profile is a modal dialog: the browser keeps the focus in it, and closes it on Escape", async () => {
  await open();
  fireEvent.click(screen.getByTitle("Edit profile"));
  const dialog = screen.getByRole("dialog", { name: "Your profile" });
  expect(HTMLDialogElement.prototype.showModal).toHaveBeenCalledTimes(1);
  fireEvent(dialog, new Event("close"));                                     // what Escape ends in
  expect(screen.queryByRole("dialog")).toBeNull();
});

test("switching the voice off stops it in the middle of a sentence", async () => {
  const box = await open();
  const voice = () => screen.getByTitle("Read replies aloud");
  fireEvent.click(voice());
  server["POST /api/genie/chat"] = () => genie({ type: "message", text: "Here are three long ideas" });
  say(box, "ideas?");
  await waitFor(() => expect(speech.speak).toHaveBeenCalledTimes(1));
  speech.cancel.mockClear();
  fireEvent.click(voice());
  expect(speech.cancel).toHaveBeenCalledTimes(1);
});
