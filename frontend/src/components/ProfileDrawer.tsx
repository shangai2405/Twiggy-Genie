import { useState } from "react";
import { api, type Profile } from "../api";
import { ALLERGENS } from "./AuthScreen";

const CITIES = ["Bengaluru", "Mumbai", "Delhi", "Hyderabad", "Chennai", "Pune"];

export default function ProfileDrawer({ profile, onClose, onSaved, onLogout }: { profile: Profile; onClose: () => void; onSaved: (p: Profile) => void; onLogout: () => void }) {
  const [p, setP] = useState(profile);
  const [msg, setMsg] = useState("");
  const [mcp, setMcp] = useState<{ token: string; mcp_url: string } | null>(null);

  async function save() {
    try {
      const out = await api<Profile>("/api/me/profile", {
        method: "PUT",
        body: JSON.stringify({ name: p.name, diet: p.diet, allergens: p.allergens, city: p.city, address_line: p.address_line, default_budget: p.default_budget }),
      });
      onSaved(out);
      setMsg("Saved");
    } catch (e: any) {
      setMsg(e.message);
    }
  }

  async function newToken() {
    setMcp(await api<{ token: string; mcp_url: string }>("/api/me/mcp-tokens", { method: "POST", body: JSON.stringify({ label: "assistant" }) }));
  }

  const snippet = mcp
    ? JSON.stringify({ mcpServers: { twiggy: { url: mcp.mcp_url, headers: { Authorization: `Bearer ${mcp.token}` } } } }, null, 2)
    : "";

  return (
    <div className="drawer-bg" onClick={onClose}>
      <div className="drawer" onClick={(e) => e.stopPropagation()}>
        <div className="panel-head">
          <h3>Your profile</h3>
          <button className="plain" onClick={onClose}>Close</button>
        </div>
        <label htmlFor="p-name">Name</label>
        <input id="p-name" value={p.name} onChange={(e) => setP({ ...p, name: e.target.value })} />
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
            <select id="p-city" value={p.city} onChange={(e) => setP({ ...p, city: e.target.value })}>
              {CITIES.map((c) => <option key={c}>{c}</option>)}
            </select>
          </div>
          <div>
            <label htmlFor="p-budget">Default budget (₹)</label>
            <input id="p-budget" type="number" value={p.default_budget} onChange={(e) => setP({ ...p, default_budget: Number(e.target.value) })} />
          </div>
        </div>
        <label htmlFor="p-address">Delivery address</label>
        <input id="p-address" value={p.address_line} onChange={(e) => setP({ ...p, address_line: e.target.value })} />
        <button className="primary" onClick={save}>Save</button>
        {msg && <div className="muted small">{msg}</div>}

        <hr />
        <h4>Use Twiggy from Claude, Cursor or any MCP client</h4>
        <p className="muted small">Create a personal token. Anyone with it can order as you, so keep it private.</p>
        <button className="ghost" onClick={newToken}>Create MCP token</button>
        {mcp && (
          <>
            <pre className="code">{snippet}</pre>
            <button className="ghost small-btn" onClick={() => navigator.clipboard.writeText(snippet)}>Copy config</button>
          </>
        )}
        <hr />
        <button className="plain" onClick={onLogout}>Log out</button>
      </div>
    </div>
  );
}
