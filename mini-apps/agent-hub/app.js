const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => [...document.querySelectorAll(sel)];

// The hub listener is 127.0.0.1:8795. AntiGem blocks the app's own ports from a
// mini app, so the hub never shares the IDE server's port.
const BASE = "http://127.0.0.1:8795";

let state = {
  tab: "chats",
  agent: "all",
  q: "",
  chats: [],
  shared: [],
  providers: [],
  open: null, // { agent, id, title }
};

function toast(msg, ms = 2200) {
  const el = $("#toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(el._t);
  el._t = setTimeout(() => el.classList.add("hidden"), ms);
}

async function api(path, opts = {}) {
  const res = await fetch(BASE + path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!res.ok) {
    let msg = `HTTP ${res.status}`;
    try {
      const j = await res.json();
      if (j.error) msg = j.error;
    } catch {}
    throw new Error(msg);
  }
  return res.json();
}

function timeAgo(ms) {
  if (!ms) return "";
  const s = Math.max(1, Math.floor((Date.now() - Number(ms)) / 1000));
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

function esc(s) {
  const d = document.createElement("div");
  d.textContent = s == null ? "" : String(s);
  return d.innerHTML;
}

// ---------- tabs ----------
$("#tabs").addEventListener("click", (e) => {
  const btn = e.target.closest(".tab");
  if (!btn) return;
  state.tab = btn.dataset.tab;
  $$(".tab").forEach((b) => b.classList.toggle("active", b === btn));
  $$(".pane").forEach((p) => p.classList.toggle("active", p.id === `pane-${state.tab}`));
  if (state.tab === "chats") loadChats();
  if (state.tab === "shared") loadShared();
  if (state.tab === "providers") loadProviders();
});

$("#agent-chips").addEventListener("click", (e) => {
  const btn = e.target.closest(".chip");
  if (!btn) return;
  state.agent = btn.dataset.agent;
  $$("#agent-chips .chip").forEach((c) => c.classList.toggle("active", c === btn));
  loadChats();
});

let searchTimer;
$("#chat-search").addEventListener("input", (e) => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(() => {
    state.q = e.target.value.trim();
    loadChats();
  }, 250);
});

// ---------- chats ----------
async function loadChats() {
  const qs = new URLSearchParams({ agent: state.agent });
  if (state.q) qs.set("q", state.q);
  try {
    const data = await api(`/api/chats?${qs}`);
    state.chats = data.chats || [];
    renderChats();
  } catch (e) {
    toast(`Hub: ${e.message}`);
    setHub(false);
  }
}

function badge(agent) {
  return `<span class="badge ${esc(agent)}">${esc(agent)}</span>`;
}

function renderChats() {
  const list = $("#chat-list");
  const empty = $("#chats-empty");
  list.innerHTML = "";
  empty.classList.toggle("hidden", state.chats.length > 0);
  for (const c of state.chats) {
    const el = document.createElement("div");
    el.className = "card";
    el.innerHTML = `
      <div class="row1">
        ${badge(c.agent)}
        <div class="title">${esc(c.title || c.slug || c.id)}</div>
      </div>
      <div class="preview">${esc(c.preview || "")}</div>
      <div class="meta">${timeAgo(c.updated_at)}${c.directory ? " · " + esc(c.directory.split("/").pop()) : ""}</div>
    `;
    el.addEventListener("click", () => openChat(c.agent, c.id, c.title || c.slug || c.id));
    list.append(el);
  }
}

async function openChat(agent, id, title) {
  try {
    const data = await api(`/api/chat/${encodeURIComponent(agent)}/${encodeURIComponent(id)}`);
    if (data.error) throw new Error(data.error);
    state.open = { agent, id, title: data.info?.title || title };
    $("#sheet-title").textContent = data.info?.title || title;
    const sub = [];
    if (data.info?.directory) sub.push(data.info.directory);
    if (data.info?.model?.id) sub.push(data.info.model.id);
    if (data.info?.steps) sub.push(`${data.info.steps} steps`);
    $("#sheet-sub").textContent = sub.join(" · ");
    renderTranscript(data.messages || []);
    $("#composer").classList.toggle("hidden", agent !== "shared");
    $("#sheet").classList.remove("hidden");
    setHub(true);
  } catch (e) {
    toast(e.message);
  }
}

function renderTranscript(messages) {
  const el = $("#transcript");
  el.innerHTML = "";
  if (!messages.length) {
    el.innerHTML = `<div class="empty">No messages parsed.</div>`;
    return;
  }
  for (const m of messages) {
    const role = m.role || m.agent || "assistant";
    const b = document.createElement("div");
    b.className = `bubble ${role === "user" ? "user" : "assistant"}`;
    const who = m.agent && m.agent !== role ? `${m.agent} · ${role}` : role;
    let html = `<div class="who">${esc(who)}</div>`;
    html += esc(m.text || "");
    if (m.tool_calls?.length) {
      html += `<div class="tools">🔧 ${m.tool_calls.map((t) => esc(t.name)).join(", ")}</div>`;
    }
    b.innerHTML = html;
    el.append(b);
  }
  el.scrollTop = el.scrollHeight;
}

$("#sheet-back").addEventListener("click", () => {
  $("#sheet").classList.add("hidden");
  state.open = null;
});

$("#sheet-menu").addEventListener("click", async () => {
  if (!state.open) return;
  const { agent, id } = state.open;
  const what = prompt("Action: rename, delete, import-to-opencode");
  if (!what) return;
  try {
    if (what === "rename") {
      const title = prompt("New title", state.open.title || "");
      if (!title) return;
      await api(`/api/chat/${agent}/${id}`, { method: "PATCH", body: JSON.stringify({ title }) });
      toast("Renamed");
      loadChats();
      $("#sheet-title").textContent = title;
    } else if (what === "delete") {
      if (!confirm("Delete this chat?")) return;
      await api(`/api/chat/${agent}/${id}`, { method: "DELETE" });
      toast("Deleted");
      $("#sheet").classList.add("hidden");
      loadChats();
    } else if (what === "import-to-opencode" || what === "import") {
      const r = await api(`/api/chat/${agent}/${id}/to-opencode`, { method: "POST", body: "{}" });
      toast(r.ok ? "Imported into OpenCode" : r.error || r.body || "Import failed");
    } else {
      toast("Unknown action");
    }
  } catch (e) {
    toast(e.message);
  }
});

// ---------- shared ----------
async function loadShared() {
  try {
    const data = await api("/api/shared");
    state.shared = data.threads || [];
    const list = $("#shared-list");
    const empty = $("#shared-empty");
    list.innerHTML = "";
    empty.classList.toggle("hidden", state.shared.length > 0);
    for (const t of state.shared) {
      const el = document.createElement("div");
      el.className = "card";
      el.innerHTML = `
        <div class="row1">
          ${badge("shared")}
          <div class="title">${esc(t.title)}</div>
        </div>
        <div class="preview">${t.messages} messages</div>
        <div class="meta">${timeAgo(t.updated_at)}</div>
      `;
      el.addEventListener("click", () => openChat("shared", t.id, t.title));
      list.append(el);
    }
    setHub(true);
  } catch (e) {
    toast(`Hub: ${e.message}`);
    setHub(false);
  }
}

$("#new-shared").addEventListener("click", async () => {
  const title = prompt("Shared thread title", "Cross-agent chat");
  if (!title) return;
  try {
    await api("/api/shared", { method: "POST", body: JSON.stringify({ title }) });
    loadShared();
  } catch (e) {
    toast(e.message);
  }
});

$("#composer-send").addEventListener("click", async () => {
  const text = $("#composer-input").value.trim();
  if (!text || !state.open) return;
  try {
    await api(`/api/shared/${state.open.id}/messages`, {
      method: "POST",
      body: JSON.stringify({ agent: "user", role: "user", text }),
    });
    $("#composer-input").value = "";
    const data = await api(`/api/shared/${state.open.id}`);
    renderTranscript(data.messages || []);
    loadShared();
  } catch (e) {
    toast(e.message);
  }
});

// ---------- providers ----------
async function loadProviders() {
  try {
    const data = await api("/api/providers");
    state.providers = data.providers || [];
    const list = $("#provider-list");
    const empty = $("#providers-empty");
    list.innerHTML = "";
    empty.classList.toggle("hidden", state.providers.length > 0);
    for (const p of state.providers) {
      const el = document.createElement("div");
      el.className = "card";
      const models = (p.models || []).map((m) => m.id || m.name).join(", ");
      el.innerHTML = `
        <div class="row1">
          <span class="badge ${p.kind === "anthropic" ? "claude" : "opencode"}">${esc(p.kind || "openai")}</span>
          <div class="title">${esc(p.name || p.id)}</div>
        </div>
        <div class="preview">${esc(p.baseURL || "")}</div>
        <div class="meta">${models ? esc(models) + " · " : ""}${p.has_api_key ? "key set" : "no key"}${p.source ? " · from " + esc(p.source) : ""}</div>
      `;
      el.addEventListener("click", () => {
        if (confirm(`Delete provider ${p.id}?`)) deleteProvider(p.id);
      });
      list.append(el);
    }
    setHub(true);
  } catch (e) {
    toast(`Hub: ${e.message}`);
    setHub(false);
  }
}

async function deleteProvider(id) {
  try {
    await api(`/api/providers/${encodeURIComponent(id)}`, { method: "DELETE" });
    toast("Removed from hub");
    loadProviders();
  } catch (e) {
    toast(e.message);
  }
}

$("#sync-providers").addEventListener("click", async () => {
  try {
    const r = await api("/api/providers/sync", { method: "POST", body: "{}" });
    toast(`Synced ${r.count ?? r.pushed?.length ?? 0} providers`);
    loadProviders();
  } catch (e) {
    toast(e.message);
  }
});

$("#add-provider").addEventListener("click", () => {
  $("#prov-sheet").classList.remove("hidden");
});

$("#prov-back").addEventListener("click", () => {
  $("#prov-sheet").classList.add("hidden");
});

$("#p-save").addEventListener("click", async () => {
  const id = $("#p-id").value.trim();
  if (!id) {
    toast("ID is required");
    return;
  }
  const models = $("#p-models").value
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean)
    .map((line) => {
      const [mid, name] = line.split("|").map((s) => s.trim());
      return { id: mid, name: name || mid };
    });
  const body = {
    id,
    name: $("#p-name").value.trim() || id,
    kind: $("#p-kind").value,
    baseURL: $("#p-url").value.trim(),
    apiKey: $("#p-key").value.trim(),
    models,
    defaultModel: models[0]?.id || "",
    claude_primary: $("#p-primary").checked,
  };
  try {
    await api("/api/providers", { method: "POST", body: JSON.stringify(body) });
    toast("Saved and pushed");
    $("#prov-sheet").classList.add("hidden");
    loadProviders();
  } catch (e) {
    toast(e.message);
  }
});

// ---------- hub status ----------
function setHub(ok) {
  $("#status-dot").className = `dot ${ok ? "ok" : "bad"}`;
  $("#status-text").textContent = ok ? "hub" : "hub offline";
}

async function pingHub() {
  try {
    await api("/api/health");
    setHub(true);
  } catch {
    setHub(false);
  }
}

// start
pingHub();
loadChats();
setInterval(pingHub, 15000);
