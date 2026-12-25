import { useEffect, useRef, useState } from "react";
import { api, type Profile } from "../api";
import { ALLERGENS } from "./AuthScreen";

const CITIES = ["Bengaluru", "Mumbai", "Delhi", "Hyderabad", "Chennai", "Pune"];

export default function ProfileDrawer({ profile, onClose, onSaved, onLogout }: { profile: Profile; onClose: () => void; onSaved: (p: Profile) => void; onLogout: () => void }) {
  const [p, setP] = useState({ ...profile, address_line: profile.address_is_default ? "" : profile.address_line });
  const [msg, setMsg] = useState("");
  const dialog = useRef<HTMLDialogElement>(null);
  useEffect(() => { if (!dialog.current?.open) dialog.current?.showModal(); }, []);       // keeps the focus inside, closes on Escape, gives the focus back
  const close = () => dialog.current?.close();
  const [mcp, setMcp] = useState<{ token: string; mcp_url: string } | null>(null);

  async function save() {
    try {
      const out = await api<Profile>("/api/me/profile", {
        method: "PUT",
        body: JSON.stringify({ name: p.name, diet: p.diet, allergens: p.allergens, city: p.city, address_line: p.address_line, default_budget: p.default_budget }),
      });
      onSaved(out);
      setP({ ...out, address_line: out.address_is_default ? "" : out.address_line });
      setMsg("Saved");
    } catch (e: any) {
      setMsg(e.message);
    }
  }

  async function newToken() {
    try {
      setMcp(await api<{ token: string; mcp_url: string }>("/api/me/mcp-tokens", { method: "POST", body: JSON.stringify({ label: "assistant" }) }));
    } catch (e: any) {
      setMsg(e.message);
    }
  }

  const snippet = mcp
    ? JSON.stringify({ mcpServers: { twiggy: { url: mcp.mcp_url, headers: { Authorization: `Bearer ${mcp.token}` } } } }, null, 2)
    : "";

  return (
    <dialog className="drawer-bg" ref={dialog} aria-labelledby="p-title" onClose={onClose} onClick={close}>
      <div className="drawer" onClick={(e) => e.stopPropagation()}>
        <div className="panel-head">
          <h2 id="p-title">Your profile</h2>
          <button className="plain" onClick={close}>Close</button>
        </div>
        <label htmlFor="p-name">Name</label>
        <input id="p-name" autoComplete="name" maxLength={120} value={p.name} onChange={(e) => setP({ ...p, name: e.target.value })} />
        <label htmlFor="p-diet">Diet</label>
        <select id="p-diet" value={p.diet} onChange={(e) => setP({ ...p, diet: e.target.value })}>
          <option value="veg">Vegetarian</option>
          <option value="jain">Jain</option>
          <option value="eggetarian">Eggetarian</option>
          <option value="nonveg">Non-veg</option>
        </select>
        <label id="p-allergies">Allergies (Genie will never add these)</label>
        <div className="chips" role="group" aria-labelledby="p-allergies">
          {ALLERGENS.map((a) => (
            <button key={a} className={p.allergens.includes(a) ? "chip on" : "chip"} aria-pressed={p.allergens.includes(a)}
              onClick={() => setP({ ...p, allergens: p.allergens.includes(a) ? p.allergens.filter((x) => x !== a) : [...p.allergens, a] })}>
              {a.replace("_", " ")}
            </button>
          ))}
        </div>
        <div className="row">
          <div>
            <label htmlFor="p-city">City</label>
            <select id="p-city" value={p.city} onChange={(e) => setP({ ...p, city: e.target.value, address_line: "" })}>
              {CITIES.map((c) => <option key={c}>{c}</option>)}
            </select>
          </div>
          <div>
            <label htmlFor="p-budget">Default budget (₹)</label>
            <input id="p-budget" type="number" min={50} max={100000} value={p.default_budget} onChange={(e) => setP({ ...p, default_budget: Number(e.target.value) })} />
          </div>
        </div>
        <label htmlFor="p-address">Delivery address</label>
        <input id="p-address" autoComplete="street-address" maxLength={255} placeholder={`${p.city} city centre, until you add one`} value={p.address_line} onChange={(e) => setP({ ...p, address_line: e.target.value })} />
        <button className="primary" onClick={save}>Save</button>
        <div className="muted small" role="status">{msg}</div>

        <hr />
        <h3>Use Twiggy from Claude, Cursor or any MCP client</h3>
        <p className="muted small">Create a personal token. Anyone with it can order as you, so keep it private.</p>
        <button className="ghost" onClick={newToken}>Create MCP token</button>
        {mcp && (
          <>
            <pre className="code" tabIndex={0} aria-label="Configuration for your MCP client">{snippet}</pre>
            <button className="ghost small-btn" onClick={() => navigator.clipboard.writeText(snippet)}>Copy config</button>
          </>
        )}
        <hr />
        <button className="plain" onClick={onLogout}>Log out</button>
      </div>
    </dialog>
  );
}
