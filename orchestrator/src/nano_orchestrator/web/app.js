"use strict";
// Nano's web console. No framework and no innerHTML: everything that came from a model, a web
// page or a tool is put in the page as text (the server's CSP enforces both).

const BASE = new URL("..", location.href.split("#")[0].replace(/\/ui$/, "/ui/")).href; // works behind a path prefix
const MARKER = /\n*\((choose|confirm):[^)]*\)\s*$/;
const DONE = ["SUCCEEDED", "FAILED", "CANCELLED", "SKIPPED", "TIMED_OUT"];
const $ = (id) => document.getElementById(id);

const store = {
  get(k, d) { try { const v = localStorage.getItem("nano." + k); return v === null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem("nano." + k, JSON.stringify(v)); return true; } catch { return false; } },
  del(k) { try { localStorage.removeItem("nano." + k); } catch { /* private mode */ } },
};

/** Element builder: h("div.a.b", {onclick, title}, child, "text", null) */
function h(spec, props, ...children) {
  const [tag, ...classes] = spec.split(".");
  const el = document.createElement(tag || "div");
  if (classes.length) el.className = classes.join(" ");
  for (const [k, v] of Object.entries(props || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k in el && k !== "role") el[k] = v;
    else el.setAttribute(k, v);
  }
  for (const c of children.flat()) if (c !== null && c !== undefined && c !== false) el.append(c);
  return el;
}
function svg(tag, attrs, ...children) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs || {})) el.setAttribute(k, v);
  el.append(...children);
  return el;
}

// -- API ----------------------------------------------------------------------

// A token in the URL fragment (#token=...) is saved and removed from the address bar.
(() => {
  const m = /(?:^|[#&])token=([^&]+)/.exec(location.hash);
  if (!m) return;
  try { store.set("token", decodeURIComponent(m[1])); } catch { /* malformed */ }
  history.replaceState(null, "", location.pathname + location.search);
})();

class SignedOut extends Error {}

async function api(path, opts = {}, token = store.get("token", "")) {
  const headers = {};
  if (opts.body) headers["Content-Type"] = "application/json";
  if (token) headers.Authorization = "Bearer " + token;
  let res;
  try { res = await fetch(BASE + path, { cache: "no-store", ...opts, headers }); }
  catch (e) { if (e.name === "AbortError") throw e; throw new Error("Can't reach Nano. Is the server running?"); }
  if (res.status === 401) { showSignin(token ? "That token was not accepted." : ""); throw new SignedOut("signed out"); }
  if (!res.ok) throw new Error(await problem(res));
  return res;
}
async function problem(res) {
  const text = await res.text().catch(() => "");
  try {
    const body = JSON.parse(text);
    const d = body.detail ?? body.message ?? body.error;
    if (typeof d === "string") return d;
    if (Array.isArray(d)) return d.map((x) => `${(x.loc || []).slice(1).join(".")}: ${x.msg}`).join("; ");
    if (d && d.message) return d.message;
  } catch { /* not JSON */ }
  return text.slice(0, 300) || `HTTP ${res.status}`;
}
const getJSON = async (path) => (await api(path)).json();
const post = async (path, body) => (await api(path, { method: "POST", body: JSON.stringify(body || {}) })).json();
const seg = encodeURIComponent;

// -- signing in ---------------------------------------------------------------

function showSignin(error) {
  $("app").hidden = true; $("signin").hidden = false;
  $("signin-error").textContent = error || "";
  $("signin-token").focus();
}
async function enter(services) {
  $("signin").hidden = true; $("app").hidden = false;
  $("signout").hidden = !store.get("token", "");
  toolCount(services); route(); health();
}
$("signin-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const button = e.submitter || $("signin-form").querySelector("button"), token = $("signin-token").value.trim();
  button.disabled = true; $("signin-error").textContent = "";
  try {
    const { services } = await (await api("v1/services", {}, token)).json();
    store.set("token", token); $("signin-token").value = "";
    enter(services || []);
  } catch (err) { if (!(err instanceof SignedOut)) $("signin-error").textContent = err.message; }
  button.disabled = false;
});
$("signout").addEventListener("click", () => { $("signout-chats").checked = false; $("signout-dlg").showModal(); });
$("signout-dlg").addEventListener("close", () => {
  if ($("signout-dlg").returnValue !== "ok") return;
  if (turn) turn.ctl.abort();
  store.del("token");
  if ($("signout-chats").checked) { store.del("chats"); store.del("current"); }
  location.replace(location.pathname);
});

// -- navigation ---------------------------------------------------------------

const VIEWS = {
  chat: { title: "Chat" },
  activity: { title: "Activity", load: loadActivity, every: 2000 },
  agents: { title: "Agents", load: loadAgents, every: 3000 },
  scheduled: { title: "Scheduled", load: loadSchedules, every: 10000 },
  usage: { title: "Usage", load: loadUsage, every: 60000 },
  tools: { title: "Tools", load: loadTools, every: 15000 },
};
let view = "chat", pollTimer = 0, pollRun = 0, runId = "";
const decode = (s) => { try { return decodeURIComponent(s); } catch { return ""; } };

function route() {
  const [name, ...rest] = location.hash.slice(1).split("/");
  runId = name === "activity" ? decode(rest.join("/")) : "";
  view = Object.hasOwn(VIEWS, name) ? name : "chat";
  for (const v of Object.keys(VIEWS)) $("view-" + v).hidden = v !== view;
  for (const a of $("nav").children) {
    if (a.dataset.view === view) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  }
  $("topbar-title").textContent = VIEWS[view].title;
  document.title = view === "chat" ? "Nano" : VIEWS[view].title + " · Nano";
  closeNav(); hideTooltip(); refresh();
  if (view === "chat") { renderChat(); $("input").focus({ preventScroll: true }); }
}
/** Load the open view now, then again every few seconds while the page is visible. */
async function refresh() {
  clearTimeout(pollTimer);
  const mine = ++pollRun, v = VIEWS[view];
  if (!v.load || document.hidden || $("app").hidden) return;
  const notice = $("view-" + view).querySelector(".notice");
  try { await v.load(); if (mine === pollRun) notice.hidden = true; }
  catch (e) {
    if (e instanceof SignedOut) return;
    if (mine === pollRun) { notice.textContent = e.message; notice.hidden = false; }
  }
  if (mine === pollRun) pollTimer = setTimeout(refresh, v.every);
}
function closeNav() { document.body.classList.remove("nav"); $("menu").setAttribute("aria-expanded", "false"); }
$("menu").addEventListener("click", () => {
  $("menu").setAttribute("aria-expanded", String(document.body.classList.toggle("nav")));
});
$("scrim").addEventListener("click", closeNav);
addEventListener("keydown", (e) => { if (e.key === "Escape") closeNav(); });
addEventListener("hashchange", () => { if (!$("app").hidden) route(); });
document.addEventListener("visibilitychange", () => { if (!document.hidden && !$("app").hidden) { refresh(); health(); } });

function toolCount(services) { $("health-text").textContent = services.length + " tools"; }
let healthTimer = 0;
async function health() {
  clearTimeout(healthTimer);
  if (document.hidden) return; // visibilitychange starts it again
  let ok = false;
  try { ok = (await fetch(BASE + "readyz", { cache: "no-store" })).ok; } catch { /* offline */ }
  for (const d of document.querySelectorAll("[data-health]")) {
    d.className = "dot " + (ok ? "ok" : "bad"); d.title = ok ? "Nano is ready" : "Nano is not reachable";
  }
  if (!ok) $("health-text").textContent = "not reachable";
  else if (!$("app").hidden) {
    try {
      const [s, p] = await Promise.all([getJSON("v1/services"), getJSON("v1/plans?active=true&background=false&limit=100")]);
      toolCount(s.services || []);
      const n = p.plans.flatMap((x) => x.tasks).filter((t) => t.service === "agents" && t.operation === "run" && !DONE.includes(t.state)).length;
      $("agents-badge").textContent = n; $("agents-badge").hidden = !n; $("agents-badge").title = n + " running";
    } catch { /* shown by the views */ }
  }
  healthTimer = setTimeout(health, 15000);
}

// -- text ---------------------------------------------------------------------

function inline(text) {
  const out = [];
  const re = /`([^`\n]+)`|\*\*([^*\n]+)\*\*|\*([^*\s][^*\n]*)\*|\[([^\]\n]+)\]\((https?:\/\/[^\s)]+)\)|(https?:\/\/[^\s<>"]*[^\s<>".,;:!?)\]])/g;
  let at = 0;
  for (const m of text.matchAll(re)) {
    out.push(text.slice(at, m.index)); at = m.index + m[0].length;
    if (m[1]) out.push(h("code", null, m[1]));
    else if (m[2]) out.push(h("strong", null, inline(m[2])));
    else if (m[3]) out.push(h("em", null, inline(m[3])));
    else out.push(h("a", { href: m[5] || m[6], target: "_blank", rel: "noopener noreferrer", title: m[5] || null }, m[4] || m[6]));
  }
  out.push(text.slice(at));
  return out.filter((x) => x !== "");
}
/** The Markdown that models write: paragraphs, headings, lists, tables, code. */
function markdown(src) {
  const box = h("div.md");
  const lines = String(src).split("\n");
  const cells = (l) => l.trim().replace(/^\||\|$/g, "").split("|").map((c) => c.trim());
  const item = /^\s*([-*•]|\d+[.)])\s+/;
  let i = 0;
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) { i++; continue; }
    if (/^\s*```/.test(line)) {
      const code = []; i++;
      while (i < lines.length && !/^\s*```/.test(lines[i])) code.push(lines[i++]);
      i++; box.append(h("pre", null, h("code", null, code.join("\n")))); continue;
    }
    if (line.includes("|") && /^\s*\|?\s*:?-{2,}[-:|\s]*$/.test(lines[i + 1] || "")) {
      const head = cells(line), rows = []; i += 2;
      while (i < lines.length && lines[i].includes("|")) rows.push(cells(lines[i++]));
      box.append(h("div.table-wrap", null, h("table", null,
        h("thead", null, h("tr", null, head.map((c) => h("th", null, inline(c))))),
        h("tbody", null, rows.map((r) => h("tr", null, r.map((c) => h("td", null, inline(c))))))))); continue;
    }
    const head = /^\s*#{1,6}\s+(.*)/.exec(line);
    if (head) { box.append(h("p", null, h("strong", null, inline(head[1])))); i++; continue; }
    if (item.test(line)) {
      const ordered = /^\s*\d/.test(line), list = h(ordered ? "ol" : "ul");
      if (ordered) list.start = parseInt(line.trim(), 10);
      while (i < lines.length && item.test(lines[i]) && /^\s*\d/.test(lines[i]) === ordered) {
        const parts = [lines[i++].replace(item, "")];
        while (i < lines.length && /^\s{2,}\S/.test(lines[i]) && !item.test(lines[i])) parts.push(lines[i++].trim());
        list.append(h("li", null, inline(parts.join(" "))));
      }
      box.append(list); continue;
    }
    const para = h("p"); let first = true;
    while (i < lines.length && lines[i].trim() && (first || !(item.test(lines[i]) || /^\s*(```|#{1,6}\s)/.test(lines[i])))) {
      if (!first) para.append(h("br"));
      para.append(...inline(lines[i++])); first = false;
    }
    box.append(para);
  }
  return box;
}
const visible = (text) => text.replace(MARKER, "");
const number = (n) => Math.round(n).toLocaleString();
const short = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 }).format;
const compact = (n) => n < 10000 ? number(n) : short(n);
const plural = (n, word) => `${number(n)} ${word}${n === 1 ? "" : "s"}`;
function duration(ms) {
  const s = Math.max(0, Math.round(ms / 1000));
  if (s < 60) return s + " s";
  if (s < 3600) return `${Math.floor(s / 60)} min ${s % 60} s`;
  return `${Math.floor(s / 3600)} h ${Math.floor(s % 3600 / 60)} min`;
}
function when(value) {
  const d = new Date(value), today = new Date();
  const time = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  return d.toDateString() === today.toDateString() ? `today ${time}`
    : `${d.toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" })}, ${time}`;
}
/** Icon + word for a task, agent or run state. */
function mark(state) {
  const s = String(state || "PENDING").toUpperCase();
  if (["SUCCEEDED", "DONE"].includes(s)) return ["✓", "ok", "done"];
  if (["FAILED", "TIMED_OUT"].includes(s)) return ["✕", "bad", "failed"];
  if (s === "CANCELLED") return ["■", "bad", "stopped"];
  if (s === "REFUSED") return ["✕", "bad", "refused"];
  if (s === "REMOVED") return ["✕", "bad", "removed"];
  if (s === "SENT_BACK") return ["↩", "bad", "sent back"];
  if (s === "CUT_OFF") return ["–", "", "cut off"];
  if (["SKIPPED", "MISSED"].includes(s)) return ["–", "", s.toLowerCase()];
  if (s === "PAUSED") return ["❚❚", "", "paused"];
  if (["PENDING", "ACCEPTED"].includes(s)) return ["○", "run", "waiting"];
  if (["RUNNING", "DISPATCHED", "READY"].includes(s)) return ["●", "run", "running"];
  return ["!", "bad", s.toLowerCase().replaceAll("_", " ")];
}
function stateEl(state) {
  const [icon, cls, word] = mark(state);
  return h("span.state", null, h("span.st" + (cls ? "." + cls : ""), { "aria-hidden": "true" }, icon), " " + word);
}
function iconEl(state) {
  const [icon, cls, word] = mark(state);
  return h("span.st" + (cls ? "." + cls : ""), { role: "img", "aria-label": word, title: word }, icon);
}

/** Keep one element per key and rebuild only what changed, so open sections, focus and selections survive polling. */
function sync(box, items, key, build, nothing) {
  const old = new Map([...box.children].map((el) => [el.dataset.key, el]));
  const next = items.map((it) => {
    const k = key(it), json = JSON.stringify(it), had = old.get(k);
    if (had && had._json === json) return had;
    const el = build(it); el.dataset.key = k; el._json = json;
    if (had) for (const d of el.querySelectorAll("details[data-id]")) {
      const before = had.querySelector(`details[data-id="${CSS.escape(d.dataset.id)}"]`);
      if (before) d.open = before.open;
    }
    return el;
  });
  if (!next.length) next.push(h("div.nothing", null, nothing));
  if (next.length !== box.children.length || next.some((el, i) => el !== box.children[i])) box.replaceChildren(...next);
}
/** A button for an API call. With `sure`, the first click only asks. */
function action(label, run, { sure, cls = "" } = {}) {
  let armed = false, timer = 0;
  const b = h("button.small" + cls, { type: "button", onclick: async () => {
    if (sure && !armed) {
      armed = true; b.textContent = sure;
      timer = setTimeout(() => { armed = false; b.textContent = label; }, 4000);
      return;
    }
    clearTimeout(timer); b.disabled = true;
    try { await run(); await refresh(); }
    catch (e) {
      if (e instanceof SignedOut) return;
      const n = b.closest(".view").querySelector(".notice"); n.textContent = e.message; n.hidden = false;
    }
    armed = false; b.textContent = label; b.disabled = false;
  } }, label);
  return b;
}

// -- conversations ------------------------------------------------------------

let chats = store.get("chats", []);  // [{id, title, messages:[{role, content, meta?}], updated}]
let current = store.get("current", null);
let turn = null;                     // the running turn: {chat, ctl, el, planIds}

const chat = () => chats.find((c) => c.id === current);
function save() {
  chats.sort((a, b) => b.updated - a.updated);
  let keep = chats.slice(0, 50);
  while (!store.set("chats", keep) && keep.length > 1) keep = keep.slice(0, -1); // storage is full: drop the oldest
  store.set("current", current);
}
// Another tab changed the conversations.
addEventListener("storage", (e) => {
  if (e.key === "nano.token" && !e.newValue) location.reload();
  if (e.key !== "nano.chats") return;
  const theirs = store.get("chats", []);
  chats = turn ? [turn.chat, ...theirs.filter((c) => c.id !== turn.chat.id)] : theirs;
  renderChat();
});
function openChat(id) {
  current = id; save();
  if (view === "chat") { renderChat(); closeNav(); $("input").focus(); } else location.hash = "chat";
}
function removeChat(c) {
  if (turn && turn.chat === c) turn.ctl.abort();
  chats = chats.filter((o) => o !== c);
  if (current === c.id) current = null;
  save(); renderChat();
}
function renderChats() {
  $("chats").replaceChildren(...chats.map((c) => h("div.chat-item" + (c.id === current ? ".active" : ""), null,
    h("button.open", { type: "button", title: c.title, onclick: () => openChat(c.id) }, c.title || "Untitled"),
    h("button.x", { type: "button", title: "Delete", "aria-label": `Delete “${c.title}”`, onclick: () => removeChat(c) }, "×"))));
}

function stepEl(t, run) {
  const isAgent = t.service === "agents" && t.operation === "run";
  const err = t.error ? t.error.message || t.error.code : "";
  return h("div.step", { "data-task": t.task_id }, iconEl(t.state),
    h("span.what", null, h("code", null, `${t.service}.${t.operation}`), t.command ? " " + t.command.slice(0, 200) : "",
      isAgent ? [" ", h("a", { href: typeof run === "string" ? runLink(run) : "#agents" }, "follow it")] : null, err ? " " + err : ""));
}
function actionsEl(meta) {
  if (!meta || turn) return null;
  let options = [];
  if (meta.kind === "confirm") options = [["Yes, go ahead", "yes", true], ["No", "no", false]];
  else if (meta.kind === "clarify") options = (meta.options || []).map((o) => [o, o, false]);
  if (!options.length) return null;
  return h("div.actions", null, options.map(([label, text, primary]) =>
    h("button" + (primary ? ".primary" : ""), { type: "button", onclick: () => send(text) }, label)));
}
function messageEl(m, isLast) {
  if (m.role === "user") {
    // The reply is saved when it is complete, so a question without one was cut off (page closed, connection lost).
    const cutOff = isLast && !(turn && turn.chat.id === current);
    return [h("div.msg.user", null, m.content), cutOff && h("div.actions", null, h("span.muted", null, "No reply was received."),
      h("button.small", { type: "button", onclick: () => { chat().messages.pop(); send(m.content); } }, "Send again"))];
  }
  const meta = m.meta || {}, u = meta.usage;
  return h("div.msg.assistant" + (meta.kind === "error" ? ".error" : ""), null,
    meta.tasks && meta.tasks.length ? h("div.steps", null, meta.tasks.map((t) => stepEl(t, meta.run))) : null,
    h("div.body", null, markdown(visible(m.content))),
    isLast ? actionsEl(meta) : null,
    (u && u.calls) || meta.run ? h("div.msg-foot", null,
      u && u.calls ? `${compact(u.input_tokens + u.output_tokens)} tokens, ${plural(u.calls, "model call")}` : null,
      u && u.calls && meta.run ? " · " : null, meta.run ? h("a", { href: runLink(meta.run) }, "activity") : null) : null);
}
function renderChat() {
  renderChats();
  const c = chat(), thread = $("thread"), s = $("send");
  s.textContent = turn ? "Stop" : "Send";
  if (!c || !c.messages.length) {
    thread.replaceChildren(h("div.empty", null, h("h1", null, "What should Nano do?"),
      h("div", null, "It plans, runs tools on this machine and your network, and reports back."),
      h("div.suggest", null, ["What devices are on my network?", "Write a one-page LaTeX document about tides and compile it to PDF",
        "Search the web and summarize the news on fusion power", "What do you remember about me?"]
        .map((q) => h("button", { type: "button", onclick: () => send(q) }, q)))));
    return;
  }
  thread.replaceChildren(...c.messages.flatMap((m, i) => messageEl(m, i === c.messages.length - 1)).filter(Boolean));
  if (turn && turn.chat.id === current) thread.append(turn.el);
  scroll(true);
}
function scroll(force) {
  const l = $("log");
  if (force || l.scrollHeight - l.scrollTop - l.clientHeight < 120) l.scrollTop = l.scrollHeight;
}

async function send(text) {
  text = (text || "").trim();
  if (!text || turn) return;
  let c = chat();
  if (!c) {
    c = { id: Date.now().toString(36) + Math.random().toString(36).slice(2, 6), title: text.slice(0, 60), messages: [], updated: 0 };
    chats.unshift(c); current = c.id;
  }
  c.messages.push({ role: "user", content: text }); c.updated = Date.now();

  const live = { role: "assistant", content: "", meta: { tasks: [] } };
  const steps = h("div.steps"), body = h("div.body"), typing = h("div.typing", { role: "status" }, "Checking memory…");
  const mine = turn = { chat: c, ctl: new AbortController(), planIds: [], el: h("div.msg.assistant", null, steps, body, typing) };
  save(); renderChat();

  let finalText = null, done = null, failure = "", drawn = 0;
  const draw = () => { drawn = 0; body.replaceChildren(markdown(visible(live.content))); scroll(); };
  try {
    const res = await api("v1/chat", {
      method: "POST", signal: mine.ctl.signal,
      body: JSON.stringify({ messages: c.messages.map(({ role, content }) => ({ role, content })), stream: true, timeout_s: 3500 }),
    });
    await readSSE(res, (event, data) => {
      if (event === "memory") typing.textContent = "Planning…";
      else if (event === "plan") {
        mine.planIds.push(data.plan_id); typing.textContent = "Working…";
        for (const t of data.tasks) {
          const row = { plan_id: data.plan_id, task_id: t.task_id, service: t.service, operation: t.operation, state: "PENDING",
                        command: t.service === "shell" ? t.arguments.command : undefined };
          live.meta.tasks.push(row); steps.append(row._el = stepEl(row, live.meta.run));
        }
        scroll();
      } else if (event === "task" && data.type === "task_state") {
        const row = live.meta.tasks.findLast((t) => t.task_id === data.task_id && (!data.plan_id || t.plan_id === data.plan_id));
        if (row) {
          row.state = data.task_state.state; row.error = data.task_state.error;
          const el = stepEl(row, live.meta.run); row._el.replaceWith(el); row._el = el;
        }
      } else if (event === "action") { live.meta.run = data.run; typing.textContent = doing(data); }
      else if (event === "task" && data.tool_event && data.tool_event.progress && data.tool_event.progress.phase === "action") {
        try { typing.textContent = doing(JSON.parse(data.tool_event.progress.message)); } catch { /* cut short */ }
      } else if (event === "confirm") typing.textContent = "Waiting for your confirmation";
      else if (event === "delta") { live.content += data.content; typing.textContent = ""; drawn ||= requestAnimationFrame(draw); }
      else if (event === "message") finalText = data.content;
      else if (event === "error") { failure = data.message; if (!live.content) typing.textContent = failure; }
      else if (event === "done") done = data;
    });
    if (!done && finalText === null) throw new Error(failure || "The connection to Nano was lost before the reply was complete.");
  } catch (e) {
    if (e.name === "AbortError") {
      for (const id of mine.planIds) post(`v1/plans/${seg(id)}/cancel`, { reason: "stopped from the web console" }).catch(() => {});
      live.content = live.content || "Stopped.";
    } else {
      live.meta.kind = "error";
      live.content = (live.content ? live.content + "\n\n" : "") + (e instanceof SignedOut ? "You were signed out before this was sent." : e.message);
    }
  }
  cancelAnimationFrame(drawn);
  if (finalText !== null) live.content = finalText;
  if (done) {
    Object.assign(live.meta, { kind: done.kind, options: done.options || [], plan_ids: done.plan_ids || [], usage: done.usage, run: done.id });
    if (!live.meta.tasks.length && done.tasks) live.meta.tasks = done.tasks;
  }
  for (const t of live.meta.tasks) delete t._el;
  if (!live.content) { live.content = "(no reply)"; live.meta.kind ||= "error"; }
  turn = null;
  if (chats.includes(c)) { c.messages.push(live); c.updated = Date.now(); }
  save(); renderChat(); health();
}
async function readSSE(res, onEvent) {
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf = (buf + value).replace(/\r\n/g, "\n");
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const block = buf.slice(0, i); buf = buf.slice(i + 2);
      let event = "message"; const data = [];
      for (const line of block.split("\n")) {
        if (line.startsWith("event:")) event = line.slice(6).trim();
        else if (line.startsWith("data:")) data.push(line.slice(5).replace(/^ /, ""));
      }
      if (!data.length) continue;
      let parsed;
      try { parsed = JSON.parse(data.join("\n")); } catch { console.warn("bad event", event); continue; }
      onEvent(event, parsed);
    }
  }
}

const input = $("input");
function grow() { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 200) + "px"; }
input.addEventListener("input", grow);
input.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); if (!turn) $("composer-form").requestSubmit(); }
});
$("composer-form").addEventListener("submit", (e) => {
  e.preventDefault();
  if (turn) { turn.ctl.abort(); return; }
  const text = input.value; input.value = ""; grow(); send(text);
});
$("new").addEventListener("click", () => openChat(null));

// -- activity -----------------------------------------------------------------

const runLink = (id) => "#activity/" + seg(id || "");
const quoted = (s, n = 90) => { s = String(s ?? "").replace(/\s+/g, " ").trim(); return s.length > n ? s.slice(0, n - 1) + "…" : s; };
const callText = (t) => {
  const first = Object.values(t.arguments || {}).find((v) => typeof v === "string" && v.trim());
  return `${t.service}.${t.operation}` + (first ? " " + quoted(first) : "");
};
/** One line per kind of object. Every object can also be opened in full. */
const SUMMARY = {
  Route: (p) => (p.kinds || []).join(", "),
  TurnDecision: (p) => p.action === "run" ? "run " + ((p.graph || {}).nodes || []).map(callText).join("; ") : `${p.action}: ${quoted(p.message)}`,
  RuntimePlan: (p) => (p.tasks || []).map(callText).join("; "),
  TurnResult: (p) => `${p.kind}: ${quoted(p.message)}`,
  Job: (p) => quoted(p.goal) + (p.files.length ? ` (${p.files.join(", ")})` : ""),
  JobResult: (p) => `${p.status.replaceAll("_", " ")}: ${quoted(p.message)}`,
  ResearchOrder: (p) => p.needed ? "look up " + p.queries.map((q) => `“${q}”`).join(", ") : "no facts needed",
  Selection: (p) => plural(p.keep.length, "sentence") + " kept" + (p.keep.length ? ": " + p.keep.join(", ") : ""),
  Notes: (p) => `${plural(p.notes.length, "note")} from ${plural(new Set(p.notes.map((n) => n.source)).size, "page")}`,
  CitedText: (p) => `${p.title}: ${plural(p.sections.flatMap((s) => s.sentences).length, "sentence")}, each with its notes`,
  CitedAnswer: (p) => `${plural(p.sentences.length, "sentence")}, each with its notes`,
  Cut: (p) => `${plural(p.removed, "sentence")} removed, ${number(p.kept)} kept`,
  WritingOrder: (p) => `${p.path}, ${plural(p.notes.length, "note")}` + (p.words_min ? `, ${p.words_min} to ${p.words_max} words` : ""),
  Draft: (p) => `${p.path}, ${plural(p.words, "word")}`,
  Review: (p) => {
    const n = {}; for (const j of Object.values(p.judgements)) n[j.verdict] = (n[j.verdict] || 0) + 1;
    return Object.entries(n).map(([k, v]) => `${v} ${k.replaceAll("_", " ")}`).join(", ");
  },
  Revision: (p) => p.problems.map((x) => x.code).join(", "),
};
/** Refused output can have any shape. */
function summary(a) {
  try { const s = SUMMARY[a.contract](a.payload); if (typeof s === "string" && !s.includes("undefined")) return s; } catch { /* below */ }
  return quoted(a.payload.raw ?? JSON.stringify(a.payload));
}
const who = (a) => a.agent && a.actor === "agent" ? a.agent : a.actor;
const doing = (a) => `${who(a)}: ${a.contract} ${a.status === "refused" ? "refused" : quoted(summary(a), 70)}`;

const json = (v) => h("pre", null, h("code", null, JSON.stringify(v, null, 2)));
const table = (head, rows) => h("div.table-wrap", null, h("table", null, h("thead", null, h("tr", null, head.map((x) => h("th", null, x)))),
  h("tbody", null, rows.map((r) => h("tr", null, r.map((x) => h("td", null, x)))))));
const linkTo = (url) => /^https?:\/\//.test(url) ? h("a", { href: url, target: "_blank", rel: "noopener noreferrer" }, url) : url;
const citedTable = (sentences) => table(["Sentence", "Notes"], sentences.map((s) => [s.text, s.notes.join(", ")]));
const DETAIL = {
  RuntimePlan: (p, { plan }) => (p.tasks || []).map((t) => {
    const now = plan && plan.tasks.find((x) => x.task_id === t.id);
    return h("div.call", null, h("div.step", null, now ? iconEl(now.state) : null, h("code", null, `${t.service}.${t.operation}`),
      t.depends_on.length ? h("span.muted", null, "after " + t.depends_on.join(", ")) : null),
      json(t.arguments), now && now.error ? h("p.error-text", null, `${now.error.code}: ${now.error.message}`) : null,
      now && now.output ? [h("div.muted.small", null, "Result"), json(now.output)] : null);
  }),
  Notes: (p) => p.notes.length ? table(["Note", "Text from the page", "Source"], p.notes.map((n) => [n.id, n.text, linkTo(n.source)])) : null,
  CitedText: (p) => p.sections.map((s) => [h("h3", null, s.heading), citedTable(s.sentences)]),
  CitedAnswer: (p) => citedTable(p.sentences),
  Draft: (p) => h("pre", null, h("code", null, p.text)),
  Review: (p, { said }) => table(["Statement", "Verdict", "Note"], Object.entries(p.judgements).map(([id, j]) =>
    [(said || {})[id] || id, j.verdict.replaceAll("_", " "), j.note])),
};
function actionEl({ a, plan, said, start }) {
  let detail = null;
  try { detail = DETAIL[a.contract] && DETAIL[a.contract](a.payload, { plan, said }); } catch { /* the JSON shows it */ }
  const refused = a.status === "refused", state = refused ? ({ Revision: "SENT_BACK", Cut: "REMOVED" }[a.contract] || "REFUSED") : plan ? plan.state : "";
  return h("div.action" + (a.agent ? ".sub" : "") + (refused ? ".refused" : ""), null,
    h("details", { "data-id": "action" },
      h("summary", null, h("span.at", null, duration(a.at_unix_ms - start)), h("span.who", null, who(a)),
        h("code", null, a.contract), h("span.what", null, summary(a)), state ? stateEl(state) : null),
      a.problems.length ? table(["Refused because", ""], a.problems.map((p) => [h("code", null, p.code), (p.item ? p.item + ": " : "") + p.message])) : null,
      a.model ? h("p.muted.small", null, `${a.model}, ${duration(a.seconds * 1000)}`) : null,
      detail, h("details", { "data-id": "raw", open: !detail }, h("summary", null, "Object"), json(a.payload))));
}
let shownRun = null;
function drawRun() {
  const { run, actions, plans } = shownRun, mine = $("run-who").value, live = ["RUNNING", "PENDING"].includes(run.state);
  const last = actions.at(-1), busy = Object.values(plans).some((p) => ["RUNNING", "PENDING"].includes(p.state));
  sync($("run-head"), [{ ...run, busy, last: last && last.at_unix_ms }], (r) => r.id, (r) => h("div.item", null,
    h("div.item-head", null, h("span.name", null, r.request || "(no text)"), stateEl(r.state),
      h("span.meta", null, `${when(r.created_unix_ms)}, ${plural(actions.length, "action")}, ${number(r.refused)} refused`)),
    live && !busy && last ? h("p.goal.muted", null, "Waiting for the model since ", h("span", { "data-since": last.at_unix_ms },
      duration(Date.now() - last.at_unix_ms))) : null));
  const groups = ["everyone", "orchestrator", ...new Set(actions.map((a) => a.agent).filter(Boolean))];
  if (groups.join("\n") !== [...$("run-who").options].map((o) => o.value).join("\n")) {
    $("run-who").replaceChildren(...groups.map((g) => h("option", { value: g, selected: g === mine }, g)));
  }
  const said = {}, items = [];
  for (const a of actions) {
    if (a.contract === "Draft") said[a.agent] = Object.fromEntries((a.payload.statements || []).map((s) => [s.id, s.text]));
    items.push({ a, plan: plans[a.plan_id], start: actions[0].at_unix_ms, said: a.contract === "Review" ? said[a.agent] : undefined });
  }
  const picked = $("run-who").value;
  sync($("run-actions"), items.filter(({ a }) => (!$("run-refused").checked || a.status === "refused")
    && (picked === "everyone" || (picked === "orchestrator" ? !a.agent : a.agent === picked))),
  (i) => i.a.id, actionEl, "Nothing here yet.");
}
$("run-who").addEventListener("change", drawRun);
$("run-refused").addEventListener("change", drawRun);
async function loadActivity() {
  const id = runId;
  $("runs-list").hidden = !!id; $("run").hidden = !id || !shownRun || shownRun.run.id !== id;
  if (id) {
    const got = await getJSON("v1/activity/" + seg(id));
    if (id !== runId) return;
    shownRun = got; $("run").hidden = false; drawRun();
    return;
  }
  const { runs } = await getJSON("v1/activity");
  sync($("runs-list"), runs, (r) => r.id, (r) => h("a.item.run", { href: runLink(r.id) },
    h("div.item-head", null, h("span.name", null, quoted(r.request, 160) || "(no text)"), stateEl(r.state),
      h("span.meta", null, `${ORIGIN[r.source] || r.source}, ${when(r.created_unix_ms)}`))),
  "Nothing yet. Every request appears here with what the orchestrator and its agents did about it.");
}

// -- agents -------------------------------------------------------------------

function agentEl(a) {
  const running = !DONE.includes(a.state);
  const time = running ? h("span", { "data-since": a.created_unix_ms }, duration(Date.now() - a.created_unix_ms))
    : duration(a.updated_unix_ms - a.created_unix_ms);
  const err = a.error ? a.error.message || a.error.code : "";
  return h("div.item", null,
    h("div.item-head", null, h("span.name", null, a.name), stateEl(running ? a.state : a.status),
      h("span.meta", null, time, `, ${plural(a.steps.length, "step")}, ${compact(a.tokens)} tokens, `, h("a", { href: runLink(a.run) }, "activity")),
      running ? h("span.buttons", null, action("Stop", () =>
        post(`v1/plans/${seg(a.plan_id)}/tasks/${seg(a.task_id)}/cancel`, { reason: "stopped from the web console" }), { sure: "Really stop?" })) : null),
    a.goal && a.goal !== a.request ? h("p.goal", null, a.goal) : null,
    err ? h("p.error-text", null, err) : null,
    a.steps.length ? h("details", { "data-id": "steps", open: running }, h("summary", null, "Steps"),
      h("ul.tree", null, a.steps.map((s) => h("li", null, iconEl(s.state),
        h("span.what", null, s.what, s.errors.map((e) => h("span.err", null, e))))))) : null,
    a.report ? h("details", { "data-id": "report" }, h("summary", null, "Report"), h("div.report", null, markdown(a.report))) : null);
}
const ORIGIN = { chat: "From a chat", schedule: "Scheduled", api: "From the API" };
async function loadAgents() {
  const { agents } = await getJSON("v1/agents?limit=60");
  const requests = new Map(); // one request can start several agents
  for (const a of agents) {
    if (!requests.has(a.plan_id)) requests.set(a.plan_id, { id: a.plan_id, source: a.source, text: a.schedule || a.request, at: a.created_unix_ms, agents: [] });
    requests.get(a.plan_id).agents.push(a);
  }
  sync($("agents-list"), [...requests.values()], (r) => r.id, (r) => h("section.request", null,
    h("p.from", null, `${ORIGIN[r.source] || "From " + r.source}, ${when(r.at)}`, r.text ? [": ", h("b", null, r.text)] : null),
    h("div.children", null, r.agents.map(agentEl))),
  "No sub-agents yet. Nano starts one when a request takes research or several tries, like installing a program and learning to use it.");
}
setInterval(() => {
  if (view === "agents" || view === "activity") for (const el of document.querySelectorAll("[data-since]")) el.textContent = duration(Date.now() - el.dataset.since);
}, 1000);

// -- scheduled tasks ----------------------------------------------------------

const DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
const form = $("schedule-form"), field = (n) => form.elements.namedItem(n);
let scheduled = [];

/** The form's fields for a stored task, if its cron line is one the form can make. */
function toFields(t) {
  if (t.every_minutes) return { kind: "every", minutes: t.every_minutes };
  if (t.at) return { kind: "once", at: String(t.at).replace(" ", "T").slice(0, 16) };
  const m = /^(\d+) (\d+) \* \* (\*|1-5|[0-7])$/.exec(t.cron || "");
  if (!m) return { kind: "cron", cron: t.cron };
  const time = m[2].padStart(2, "0") + ":" + m[1].padStart(2, "0");
  if (m[3] === "*") return { kind: "daily", time };
  return m[3] === "1-5" ? { kind: "weekdays", time } : { kind: "weekly", time, day: String(m[3] % 7) };
}
function describe(t) {
  const f = toFields(t);
  return { every: () => `every ${plural(f.minutes, "minute")}`, once: () => "once", cron: () => "cron " + f.cron,
    daily: () => `every day at ${f.time}`, weekdays: () => `Monday to Friday at ${f.time}`,
    weekly: () => `every ${DAYS[f.day]} at ${f.time}` }[f.kind]();
}
function fromFields() {
  const kind = field("kind").value, [hour, minute] = (field("time").value || "08:00").split(":").map(Number);
  if (kind === "every") return { every_minutes: Number(field("minutes").value) };
  if (kind === "once") return { at: field("at").value };
  if (kind === "cron") return { cron: field("cron").value.trim() };
  return { cron: `${minute} ${hour} * * ${{ daily: "*", weekdays: "1-5", weekly: field("day").value }[kind]}` };
}
function showKind() {
  for (const el of form.querySelectorAll("[data-for]")) {
    const on = el.dataset.for.split(" ").includes(field("kind").value);
    el.hidden = !on;
    for (const x of el.querySelectorAll("input, select")) { x.disabled = !on; x.required = on; }
  }
}
function editSchedule(t) {
  form.reset(); $("schedule-error").textContent = "";
  form.dataset.editing = t ? t.name : "";
  if (t) for (const [k, v] of Object.entries({ name: t.name, goal: t.goal, ...toFields(t) })) field(k).value = v;
  field("name").readOnly = !!t;
  showKind(); form.hidden = false; form.scrollIntoView({ block: "nearest" }); field(t ? "goal" : "name").focus();
}
field("kind").addEventListener("change", showKind);
$("schedule-new").addEventListener("click", () => editSchedule(null));
$("schedule-cancel").addEventListener("click", () => { form.hidden = true; });
form.addEventListener("submit", async (e) => {
  e.preventDefault();
  const name = field("name").value.trim(), slug = name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
  if (!form.dataset.editing && scheduled.some((t) => t.name === slug)) {
    $("schedule-error").textContent = `There already is a task called ${slug}. Edit that one or pick another name.`; return;
  }
  const button = e.submitter || form.querySelector(".primary"); button.disabled = true; $("schedule-error").textContent = "";
  try { await post("v1/schedules", { name, goal: field("goal").value.trim(), ...fromFields() }); form.hidden = true; await refresh(); }
  catch (err) { $("schedule-error").textContent = err.message; }
  button.disabled = false;
});

function scheduleEl(t) {
  const url = "v1/schedules/" + seg(t.name), running = t.runs.some((r) => r.status === "running");
  return h("div.item", null,
    h("div.item-head", null, h("span.name", null, t.name),
      h("span.meta", null, describe(t) + (t.enabled ? `, next ${when(t.next_run)}` : t.at ? "" : ", paused")),
      running ? stateEl("running") : null,
      h("span.buttons", null,
        action("Run now", () => post(url + "/run")),
        t.enabled ? action("Pause", () => post(url + "/pause")) : t.at ? null : action("Resume", () => post(url + "/resume")),
        h("button.small", { type: "button", onclick: () => editSchedule(t) }, "Edit"),
        action("Delete", () => api(url, { method: "DELETE" }), { sure: "Really delete?", cls: ".danger" }))),
    h("p.goal", null, t.goal),
    t.runs.map((r) => h("details", { "data-id": r.plan_id }, h("summary", null, stateEl(r.status), ` ${when(r.due)}`),
      r.report ? h("div.report", null, markdown(r.report)) : h("a", { href: "#agents" }, "Follow it under Agents"))));
}
async function loadSchedules() {
  scheduled = (await getJSON("v1/schedules?runs=5")).tasks;
  sync($("schedule-list"), scheduled, (t) => t.name, scheduleEl,
    "Nothing scheduled. Add a task here, or ask in the chat: “every weekday at 8, …”.");
}

// -- usage --------------------------------------------------------------------

const SOURCES = { chat: "Chat", agent: "Sub-agents", api: "API" };
const tokensOf = (r) => r.input_tokens + r.output_tokens;
let usageShown = "";

function usageTable(title, rows, label = (k) => k) {
  return h("section", null, h("h2", null, title), h("div.table-wrap", null, h("table", null,
    h("thead", null, h("tr", null, h("th", null, ""), ["Read", "Written", "Calls", "Model time"].map((t) => h("th.num", null, t)))),
    h("tbody", null, rows.map((r) => h("tr", null, h("td", null, label(r.key)), h("td.num", null, number(r.input_tokens)),
      h("td.num", null, number(r.output_tokens)), h("td.num", null, number(r.calls)), h("td.num", null, duration(r.seconds * 1000))))))));
}
function everyDay(u) {
  const by = new Map(u.by_day.map((r) => [r.key, r])), [y, m, d] = u.today.split("-").map(Number);
  return Array.from({ length: u.days }, (_, i) => {
    const day = new Date(Date.UTC(y, m - 1, d - (u.days - 1 - i))), key = day.toISOString().slice(0, 10);
    return { ...(by.get(key) || { input_tokens: 0, output_tokens: 0, calls: 0, seconds: 0 }), key,
             label: day.toLocaleDateString([], { month: "short", day: "numeric", timeZone: "UTC" }) };
  });
}
function chartEl(days, width) {
  const H = 220, top = 12, bottom = 24, left = 52, plot = H - top - bottom, max = Math.max(...days.map(tokensOf));
  const pow = 10 ** Math.floor(Math.log10(max / 4 || 1)), step = Math.max(1, [1, 2, 2.5, 5, 10].find((f) => f * pow * 4 >= max) * pow);
  const y = (v) => top + plot * (1 - v / (4 * step)), slot = (width - left) / days.length, bar = Math.min(24, Math.max(2, slot - 2));
  const tick = 4 * step < 10000 ? number : short;
  const el = svg("svg", { viewBox: `0 0 ${width} ${H}`, height: H, role: "group", "aria-label": "Tokens per day" });
  for (let i = 0; i <= 4; i++) {
    const t = svg("text", { x: left - 8, y: y(i * step) + 4, "text-anchor": "end" }); t.textContent = tick(i * step);
    el.append(svg("line", { class: "grid", x1: left, x2: width, y1: y(i * step), y2: y(i * step) }), t);
  }
  const every = Math.ceil(56 / slot);
  days.forEach((d, i) => {
    const x = left + slot * i + (slot - bar) / 2, a = y(d.input_tokens), b = y(tokensOf(d)), r = Math.min(4, bar / 2);
    const g = svg("g", { class: "col", tabindex: d.calls ? 0 : -1, role: "img",
      "aria-label": `${d.label}: ${number(d.input_tokens)} read, ${number(d.output_tokens)} written` });
    g.append(svg("rect", { class: "hit", x: left + slot * i, y: top, width: slot, height: plot }));
    const column = (cls, y0, y1, round) => { // y0 is the lower edge
      const height = y0 - y1; if (height <= 0) return;
      const q = round ? Math.min(r, height) : 0;
      g.append(svg("path", { class: cls, d: `M${x},${y0}V${y1 + q}Q${x},${y1} ${x + q},${y1}H${x + bar - q}Q${x + bar},${y1} ${x + bar},${y1 + q}V${y0}Z` }));
    };
    const stacked = a - b > 3; // room for the 2px gap between the two parts
    column("s1", top + plot, a, !stacked);
    if (stacked) column("s2", a - 2, b, true);
    if (d.calls) {
      const show = () => showTooltip(g, d);
      g.addEventListener("pointerenter", show); g.addEventListener("focus", show);
      g.addEventListener("pointerleave", hideTooltip); g.addEventListener("blur", hideTooltip);
    }
    el.append(g);
    if ((days.length - 1 - i) % every === 0) {
      const t = svg("text", { x: Math.min(x + bar / 2, width - 20), y: H - 6, "text-anchor": "middle" }); t.textContent = d.label; el.append(t);
    }
  });
  return el;
}
function showTooltip(g, d) {
  const tip = $("tooltip"), line = (cls, v, name) => h("div" + cls, null, h("b", null, v), h("span.t", null, " " + name));
  tip.replaceChildren(h("div.t", null, d.label), line(".k.key-2", number(d.output_tokens), "written"),
    line(".k.key-1", number(d.input_tokens), "read"), line("", number(d.calls), "calls"));
  tip.hidden = false;
  const r = g.getBoundingClientRect(), t = tip.getBoundingClientRect();
  tip.style.left = Math.max(8, Math.min(innerWidth - t.width - 8, r.left + r.width / 2 - t.width / 2)) + "px";
  tip.style.top = Math.max(8, r.top - t.height - 4) + "px";
}
function hideTooltip() { $("tooltip").hidden = true; }

function drawUsage(u) {
  const days = everyDay(u), today = days.at(-1), open = !!$("usage-body").querySelector("details[open]");
  if (!u.total.calls) { $("usage-body").replaceChildren(h("div.nothing", null, "No model calls in this period.")); return; }
  const tile = (label, value) => h("div.card.tile", null, h("div.label", null, label), h("div.value", null, value));
  const chart = h("div.chart");
  $("usage-body").replaceChildren(
    h("div.tiles", null, tile("Tokens", compact(tokensOf(u.total))), tile("Tokens today", compact(tokensOf(today))),
      tile("Model calls", compact(u.total.calls)), tile("Model time", duration(u.total.seconds * 1000))),
    h("div.card", null, h("div.chart-head", null, h("h3", null, "Tokens per day"),
      h("div.legend", null, h("span.key-1", null, "Read"), h("span.key-2", null, "Written"))), chart),
    h("details", { open }, h("summary", null, "Days as a table"), usageTable("", days.filter((d) => d.calls).reverse())),
    usageTable("By source", u.by_source, (k) => SOURCES[k] || k), usageTable("By model", u.by_model),
    ...(u.by_agent.length ? [usageTable("By sub-agent", u.by_agent.slice(0, 20))] : []));
  chart.append(chartEl(days, Math.max(280, chart.clientWidth)));
}
async function loadUsage() {
  const u = await getJSON("v1/usage?days=" + $("usage-days").value);
  $("usage-body").classList.remove("stale");
  const json = JSON.stringify(u);
  if (json !== usageShown) { usageShown = json; hideTooltip(); drawUsage(u); }
}
$("usage-days").addEventListener("change", () => { $("usage-body").classList.add("stale"); refresh(); });
let resizeTimer = 0;
addEventListener("resize", () => {
  clearTimeout(resizeTimer);
  resizeTimer = setTimeout(() => { if (view === "usage" && usageShown) { hideTooltip(); drawUsage(JSON.parse(usageShown)); } }, 150);
});

// -- tools --------------------------------------------------------------------

async function loadTools() {
  const [s, p] = await Promise.all([getJSON("v1/services"), getJSON("v1/plans?background=false&limit=20")]);
  sync($("tools-list"), s.services || [], (x) => x.service, (x) => h("div.svc", null, h("span.name", null, x.service),
    h("small", null, (x.operations || []).map((o) => o.name || o.operation || o).join(", "))), "No tools are registered.");
  sync($("plans-list"), p.plans, (x) => x.plan_id, (x) => h("div.item", null,
    h("div.item-head", null, stateEl(x.state), h("span", null, x.labels.request || x.labels.what || x.plan_id),
      h("span.meta", null, when(x.created_unix_ms))),
    h("details", { "data-id": "tasks" }, h("summary", null, plural(x.tasks.length, "task")), x.tasks.map((t) => stepEl(t)))), "No plans yet.");
}

// -- start --------------------------------------------------------------------

(async () => {
  document.body.classList.remove("loading");
  try { enter((await getJSON("v1/services")).services || []); }
  catch (e) { if (!(e instanceof SignedOut)) { $("app").hidden = false; route(); health(); } }
})();
