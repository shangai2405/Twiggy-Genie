import { useState } from "react";
import { api, setToken, type Profile } from "../api";

const DIETS = [
  ["veg", "Vegetarian"],
  ["jain", "Jain"],
  ["eggetarian", "Eggetarian"],
  ["nonveg", "Non-veg"],
];
const CITIES = ["Bengaluru", "Mumbai", "Delhi", "Hyderabad", "Chennai", "Pune"];
export const ALLERGENS = ["peanut", "tree_nut", "dairy", "gluten", "soy", "egg", "shellfish"];

export default function AuthScreen({ onAuthed }: { onAuthed: (p: Profile) => void }) {
  const [mode, setMode] = useState<"login" | "signup">("signup");
  const [form, setForm] = useState({ name: "", email: "", password: "", diet: "veg", city: "Bengaluru", default_budget: 500, address_line: "" });
  const [allergens, setAllergens] = useState<string[]>([]);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const set = (k: string, v: string | number) => setForm((f) => ({ ...f, [k]: v }));

  async function submit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      const body = mode === "login" ? { email: form.email, password: form.password } : { ...form, allergens };
      const res = await api<{ token: string; profile: Profile }>(`/api/auth/${mode}`, { method: "POST", body: JSON.stringify(body) });
      setToken(res.token);
      onAuthed(res.profile);
    } catch (err: any) {
      setError(err.message || "Something went wrong");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="auth-wrap">
      <div className="auth-hero">
        <div className="brand-mark">🧞</div>
        <h1>
          Twiggy <span>Genie</span>
        </h1>
        <p>Tell Genie what you're craving. It respects your diet and allergies every single time, and never orders without your yes.</p>
        <ul className="hero-points">
          <li>“something spicy under ₹300 in 30 minutes”</li>
          <li>“make it two”</li>
          <li>“kuch halka sa lunch, jain”</li>
        </ul>
      </div>
      <form className="auth-card" onSubmit={submit}>
        <div className="tabs">
          <button type="button" className={mode === "signup" ? "on" : ""} onClick={() => setMode("signup")}>Sign up</button>
          <button type="button" className={mode === "login" ? "on" : ""} onClick={() => setMode("login")}>Log in</button>
        </div>
        {mode === "signup" && <input placeholder="Your name" value={form.name} onChange={(e) => set("name", e.target.value)} />}
        <input type="email" required placeholder="Email" value={form.email} onChange={(e) => set("email", e.target.value)} />
        <input type="password" required minLength={8} placeholder="Password (8+ characters)" value={form.password} onChange={(e) => set("password", e.target.value)} />
        {mode === "signup" && (
          <>
            <label>Diet</label>
            <div className="seg">
              {DIETS.map(([v, l]) => (
                <button type="button" key={v} className={form.diet === v ? "on" : ""} onClick={() => set("diet", v)}>{l}</button>
              ))}
            </div>
            <label>Allergies</label>
            <div className="chips">
              {ALLERGENS.map((a) => (
                <button type="button" key={a} className={allergens.includes(a) ? "chip on" : "chip"}
                  onClick={() => setAllergens((xs) => (xs.includes(a) ? xs.filter((x) => x !== a) : [...xs, a]))}>
                  {a.replace("_", " ")}
                </button>
              ))}
            </div>
            <div className="row">
              <div>
                <label>City</label>
                <select value={form.city} onChange={(e) => set("city", e.target.value)}>
                  {CITIES.map((c) => <option key={c}>{c}</option>)}
                </select>
              </div>
              <div>
                <label>Default budget (₹)</label>
                <input type="number" min={50} value={form.default_budget} onChange={(e) => set("default_budget", Number(e.target.value))} />
              </div>
            </div>
            <input placeholder="Delivery address (e.g. 12th Main, Indiranagar)" value={form.address_line} onChange={(e) => set("address_line", e.target.value)} />
          </>
        )}
        {error && <div className="err">{error}</div>}
        <button className="primary" disabled={busy}>{busy ? "…" : mode === "signup" ? "Create account" : "Log in"}</button>
      </form>
    </div>
  );
}
