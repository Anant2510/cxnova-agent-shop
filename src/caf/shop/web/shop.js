/* Shared helpers for the shop pages: API calls with the stored token, small DOM utilities, formatting, signing in through
   the identity provider, and the two panels several pages show (the people of an account, the audit log). */
(function () {
  const BASE = (function () {
    // works at the root and behind a reverse proxy prefix: the server wrote this script's address, so everything before
    // "/shop/static/" is the prefix; pages served under /shop also carry it in their path
    const me = document.currentScript && document.currentScript.getAttribute("src") || "";
    const j = me.indexOf("/shop/static/");
    if (j >= 0) return me.slice(0, j);
    const i = location.pathname.indexOf("/shop");
    return i > 0 ? location.pathname.slice(0, i) : "";
  })();
  const THEME_KEY = "cxnova.theme.2";   // porcelain (light) unless this browser chose midnight
  function theme() { try { return localStorage.getItem(THEME_KEY) === "dark" ? "dark" : "light"; } catch (e) { return "light"; } }
  function setTheme(t) { try { localStorage.setItem(THEME_KEY, t); } catch (e) {} document.documentElement.setAttribute("data-theme", t); }
  document.documentElement.setAttribute("data-theme", theme());
  const TOKEN_KEY = "cxnova.shop.token", ADMIN_KEY = "cxnova.shop.admin";   // a customer's key or person; the operator's token or staff

  // A sign-in through the identity provider ends on a page of this layer with the session after the "#" (so it never
  // reaches a server log). It is taken out of the address before anything else reads it and kept where that kind of
  // account keeps its token: a customer's person in place of a customer key, the operator's staff in place of the token.
  let signinProblem = "";
  (function () {
    const frag = location.hash.slice(1);
    if (!/(^|&)(session|signin_error)=/.test(frag)) return;
    const p = new URLSearchParams(frag), s = p.get("session") || "";
    try { history.replaceState(null, "", location.pathname + location.search); } catch (e) { location.hash = ""; }
    signinProblem = p.get("signin_error") || "";
    if (!/^cxs_[A-Za-z0-9_-]{30,}$/.test(s)) return;
    try {
      if (p.get("account") === "operator") localStorage.setItem(ADMIN_KEY, s);
      else { localStorage.setItem(TOKEN_KEY, s); localStorage.removeItem(ADMIN_KEY); }   // the portal prefers the operator's token: it is not theirs
    } catch (e) {}
  })();
  // Why the sign-in just tried did not go through; said once (`peek`: ask without using it up).
  function signinError(peek) { const m = signinProblem; if (!peek) signinProblem = ""; return m; }
  // Signed in to the other kind of account than the page is for ("operator" on a customer's page, "customer" on the operator's)?
  function signedInAs(kind) { try { return (localStorage.getItem(kind === "operator" ? ADMIN_KEY : TOKEN_KEY) || "").startsWith("cxs_"); } catch (e) { return false; } }

  function token() { try { return localStorage.getItem(TOKEN_KEY) || ""; } catch (e) { return ""; } }
  function setToken(t) { try { t ? localStorage.setItem(TOKEN_KEY, t) : localStorage.removeItem(TOKEN_KEY); } catch (e) {} }

  async function api(path, opts) {
    opts = opts || {};
    const headers = Object.assign({ "Accept": "application/json" }, opts.headers || {});
    if (opts.body !== undefined && !(opts.body instanceof FormData)) headers["Content-Type"] = "application/json";
    const t = opts.token !== undefined ? opts.token : token();
    if (t) headers["Authorization"] = "Bearer " + t;
    const res = await fetch(BASE + path, { method: opts.method || (opts.body !== undefined ? "POST" : "GET"), headers,
      body: opts.body !== undefined ? (typeof opts.body === "string" ? opts.body : JSON.stringify(opts.body)) : undefined });
    let data = null;
    const text = await res.text();
    try { data = text ? JSON.parse(text) : null; } catch (e) { data = { detail: text }; }
    if (!res.ok) {
      const err = new Error((data && (data.detail || data.message)) || ("HTTP " + res.status));
      err.status = res.status; err.data = data; throw err;
    }
    return data;
  }

  // ---- signing in and out
  let ssoAsked = null;
  function sso() { return ssoAsked || (ssoAsked = api("/auth/config", { token: "" }).catch(() => ({ sso: false }))); }
  /* For a sign-in card: the "Sign in with ..." button, shown when single sign-on is set up on this server, above the key
     form (`other` says what that form is: "or use a customer key"). `next`: the page to come back to, without the prefix. */
  function signInWith(next, other) {
    const box = h("div", { class: "sso", hidden: true });
    sso().then((c) => {
      if (!c || !c.sso) return;
      box.hidden = false;
      box.append(h("a", { class: "btn primary", href: BASE + "/auth/login?next=" + encodeURIComponent(next) }, "Sign in with " + c.name), h("div", { class: "or" }, other || "or use a key"));
    });
    return box;
  }
  // A session is ended on the server; a key or a token is only forgotten by this browser (the caller clears it).
  async function signOut(t) { if (t && t.startsWith("cxs_")) { try { await api("/auth/logout", { method: "POST", token: t }); } catch (e) {} } }
  function actorName(a) {   // who did it, as the audit log names them, in words
    if (!a) return "";
    const door = /^(mcp|a2a):/.exec(a);   // a decision that came in through an assistant or an orchestrator
    if (door) return actorName(a.slice(door[0].length)) + " over " + door[1].toUpperCase();
    if (a.startsWith("user:")) return a.slice(5);
    if (a.startsWith("key:")) return "Key " + a.slice(4);
    if (a.startsWith("customer:")) return "The account's key";   // as decisions were recorded before a key was named by its prefix
    if (a.startsWith("cli")) return "Command line" + (a.length > 4 ? " (" + a.slice(4) + ")" : "");
    if (a.startsWith("config:")) return "Server setting " + a.slice(7);
    return { "operator-token": "Operator token", local: "Local caller, on the server", admin: "Operator", operator: "Operator", anonymous: "Not signed in" }[a] || a;
  }

  /* The people of an account: who may sign in and what each may do. `path` is the collection (the operator's view of a
     customer, the operator's own staff, or an owner's own account); `api` is the page's API function; `role` is the
     role offered for a new person, `first` the one offered while the account has nobody. */
  function people(opts) {
    const call = opts.api || api, box = h("div", { class: "people stack" }, h("p", { class: "muted small" }, "Loading…"));
    async function load() {
      let data;
      try { data = await call(opts.path); } catch (e) { clear(box).append(h("div", { class: "notice warn small" }, e.message)); return; }
      const roles = data.roles || [], users = data.users || [];
      const pick = (value, onchange, label) => h("select", { onchange, "aria-label": label || "Role" }, roles.map((r) => h("option", { value: r.role, selected: r.role === value }, r.role)));
      const act = async (fn, done) => { try { await fn(); if (done) toast(done); } catch (e) { toast(e.message, 6000); } load(); };
      const one = (u) => opts.path + "/" + encodeURIComponent(u.id);
      const email = h("input", { type: "email", required: true, autocomplete: "off", placeholder: "person@company.com" });
      const name = h("input", { type: "text", autocomplete: "off", placeholder: "Optional" });
      const role = pick((!users.length && opts.first) || opts.role || (roles[0] || {}).role);   // an account's first person is usually its owner
      clear(box).append(h("div", { class: "stack" },
        data.sso === false ? h("div", { class: "notice warn small" }, "Single sign-on is not set up on this server yet, so nobody can sign in. People added here can, once it is.") : null,
        (data.named_admins || []).length ? h("p", { class: "small muted" }, "Let in as admin on their first sign-in (CAF_OIDC_ADMINS): " + data.named_admins.join(", ") + ".") : null,
        users.length ? h("table", null, h("thead", null, h("tr", null, h("th", null, "Person"), h("th", null, "Role"), h("th", null, "Status"), h("th", null, "Last sign-in"), h("th", null, ""))),
          h("tbody", null, users.map((u) => h("tr", null,
            h("td", null, h("strong", null, u.name || u.email), u.name ? h("div", { class: "xs muted" }, u.email) : null),
            h("td", null, pick(u.role, (e) => act(() => call(one(u), { method: "PATCH", body: { role: e.target.value } }), u.email + " is now " + e.target.value), "Role of " + u.email)),
            h("td", null, h("span", { class: "chip " + (u.status === "active" ? "good" : "warn") }, u.status)),
            h("td", { class: "small muted" }, when(u.last_login_at) || "Never"),
            h("td", null, h("div", { class: "row", style: "gap:6px;flex-wrap:nowrap" },
              h("button", { class: "btn sm", type: "button", onclick: () => act(() => call(one(u), { method: "PATCH", body: { status: u.status === "active" ? "suspended" : "active" } }), u.email + (u.status === "active" ? " is suspended" : " can sign in again")) }, u.status === "active" ? "Suspend" : "Restore"),
              h("button", { class: "btn sm ghost", type: "button", onclick: () => { if (window.confirm("Remove " + u.email + "? They will no longer be able to sign in.")) act(() => call(one(u), { method: "DELETE" }), "Removed " + u.email); } }, "Remove"))))))) :
          h("p", { class: "muted small" }, opts.empty || "Nobody yet. Add the first person below."),
        h("form", { class: "row", onsubmit: (e) => { e.preventDefault(); const who = email.value.trim(); act(() => call(opts.path, { method: "POST", body: { email: who, name: name.value.trim(), role: role.value } }), "Added " + who); } },
          h("label", { class: "f grow" }, "E-mail, as their sign-in has it", email), h("label", { class: "f" }, "Name", name), h("label", { class: "f" }, "Role", role),
          h("button", { class: "btn primary", type: "submit" }, "Add person")),
        h("dl", { class: "kv small" }, roles.map((r) => [h("dt", null, r.role), h("dd", null, r.says)]))));
    }
    load();
    return box;
  }

  /* The audit log: who changed what, newest first. `path` is the operator's log (with `accounts: true` it shows whose
     account each entry is on, and offers the check of the chain at `verify`) or an owner's view of their own account. */
  const ACTIONS = { "customer.created": "Account created", "customer.updated": "Account changed", "policy.saved": "Policy saved", "key.issued": "Key issued", "key.revoked": "Key revoked",
    "subscriptions.set": "Subscriptions set", "user.added": "Person added", "user.updated": "Person changed", "user.removed": "Person removed", "signin.ok": "Signed in",
    "signin.refused": "Sign-in refused", "signout": "Signed out", "approval.decided": "Held action decided", "approval.refused": "Decision refused", "flow.saved": "Flow saved",
    "flow.published": "Flow published", "flow.unpublished": "Flow unpublished", "flow.deleted": "Flow deleted", "request.status": "Access request updated",
    "agents.checked": "Agents checked", "agents.evaluated": "Agents evaluated on the live model", "agent.made": "Agent made", "agent.removed": "Agent removed", "workspace.saved": "Workspace saved", "workspace.cleared": "Workspace cleared",
    "spend.alert": "Spend passed a mark of the monthly cap", "trigger.added": "Trigger added", "trigger.paused": "Trigger paused", "trigger.resumed": "Trigger resumed",
    "trigger.removed": "Trigger removed", "runs.pruned": "Runs past their days removed", "account.exported": "Account exported", "account.erased": "Account erased" };
  function auditDetail(d) {
    return Object.entries(d || {}).map(([k, v]) => {
      if (v && typeof v === "object" && !Array.isArray(v) && "from" in v && "to" in v) return k + ": " + v.from + " to " + v.to;
      if (Array.isArray(v)) return k + ": " + v.join(", ");
      if (v && typeof v === "object") return k + ": " + Object.entries(v).map(([a, b]) => a + " " + b).join(", ");
      return k + ": " + v;
    }).join("; ");
  }
  function auditLog(opts) {
    const call = opts.api || api, rows = h("tbody"), more = h("button", { class: "btn sm", type: "button", hidden: true }, "Older entries"), state = h("p", { class: "muted small" }, "Loading…");
    const kind = h("select", { "aria-label": "Kind of entry", onchange: () => load(true) }, [["", "Everything"], ["policy", "Policies and systems"], ["user", "People"], ["key", "Keys"], ["subscriptions", "Subscriptions"],
      ["customer", "Accounts"], ["approval", "Decisions on held actions"], ["signin", "Sign-ins"], ["flow", "Flows"]].concat(opts.accounts ? [["agent", "Agents"]] : []).map(([v, t]) => h("option", { value: v }, t)));
    const checked = h("span", { class: "small" });
    let last = null;
    async function load(fresh) {
      if (fresh) { clear(rows); last = null; }
      const q = new URLSearchParams({ limit: "50" });
      if (kind.value) q.set("action", kind.value);
      if (opts.customer) q.set("customer", opts.customer);
      if (last) q.set("before", String(last));
      let entries;
      try { entries = (await call(opts.path + "?" + q)).entries; } catch (e) { state.textContent = e.message; state.hidden = false; return; }
      entries.forEach((e) => rows.append(h("tr", null, h("td", { class: "small muted", style: "white-space:nowrap" }, when(e.ts)), h("td", { class: "small" }, actorName(e.actor), e.ip ? h("div", { class: "xs muted mono" }, e.ip) : null),
        h("td", null, h("span", { class: "what" }, ACTIONS[e.action] || e.action), h("div", { class: "xs muted mono" }, e.target)),
        opts.accounts ? h("td", { class: "small mono" }, e.customer_id || "") : null, h("td", { class: "small" }, auditDetail(e.detail)))));
      if (entries.length) last = entries[entries.length - 1].id;
      more.hidden = entries.length < 50;
      state.hidden = rows.childElementCount > 0; state.textContent = "Nothing recorded" + (kind.value ? " of this kind." : " yet.");
    }
    more.addEventListener("click", () => load(false));
    load(true);
    return h("div", { class: "audit stack" },
      h("div", { class: "row" }, h("label", { class: "f" }, "Show", kind),
        opts.verify ? h("button", { class: "btn sm right", type: "button", title: "Every entry carries the hash of the one before it: an entry that was changed or removed shows", onclick: async () => {
          try { const v = await call(opts.verify); clear(checked).append(h("span", { class: "chip " + (v.ok ? "good" : "bad") }, v.ok ? "Intact: " + v.entries + " entries" : "Broken at entry " + v.broken_at + ": " + v.problem)); }
          catch (e) { checked.textContent = e.message; } } }, "Check the log") : null, checked),
      h("table", null, h("thead", null, h("tr", null, h("th", null, "When"), h("th", null, "Who"), h("th", null, "What"), opts.accounts ? h("th", null, "Account") : null, h("th", null, "Details"))), rows),
      state, h("div", null, more));
  }

  // An API refusal that no page handled (a role that may not do this, a session that has ended) is said, not swallowed.
  window.addEventListener("unhandledrejection", (e) => { const r = e.reason; if (r && r.status && r.message) { e.preventDefault(); toast(r.message, 6000); } });

  function h(tag, attrs, ...children) {
    const el = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "html") el.innerHTML = v;
      else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
      else if (k === "dataset") Object.assign(el.dataset, v);
      else el.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children.flat(Infinity)) {
      if (c === null || c === undefined || c === false) continue;
      el.append(c.nodeType ? c : document.createTextNode(String(c)));
    }
    return el;
  }
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));
  function clear(el) { while (el.firstChild) el.removeChild(el.firstChild); return el; }

  function toast(msg, ms) {
    $$(".toast").forEach(x => x.remove());   // one message at a time: the newest replaces the last
    const t = h("div", { class: "toast", role: "status" }, msg);
    document.body.append(t);
    setTimeout(() => t.remove(), ms || 2600);
  }
  function money(v, cur) {
    if (v === null || v === undefined) return "";
    const n = Number(v);
    return (cur === "USD" ? "$" : (cur || "") + " ") + (Number.isInteger(n) ? n.toLocaleString() : n.toFixed(2));
  }
  function num(v) { return Number(v || 0).toLocaleString(); }
  /* Where an account stands against its spend caps this month (`budget` of /shop/me and of the admin's customer view).
     Nothing when the policy sets no cap. Amber from 80% of the month's cap, red once it is reached. */
  function spend(v, cur) { const n = Number(v || 0); return (cur === "USD" ? "$" : (cur || "") + " ") + (n && n < 0.01 ? n.toFixed(4) : n.toFixed(2)); }
  function budgetNote(b) {
    if (!b || (!b.spend_per_month && !b.spend_per_run)) return null;
    const cur = b.currency, share = b.spend_per_month ? b.share : 0, over = share >= 1, near = share >= 0.8;
    const marks = (b.alerts || []).filter(a => a.kind === "spend").map(a => Math.round(a.level * 100) + "% on " + when(a.ts)).reverse();
    return h("div", { class: "notice" + (over ? " bad" : near ? " warn" : ""), "data-budget": over ? "reached" : near ? "near" : "ok" },
      h("strong", null, "Budget. "),
      b.spend_per_month ? spend(b.spent, cur) + " of " + spend(b.spend_per_month, cur) + " spent on model calls this month (" + Math.round(share * 100) + "%). " : "",
      over ? "The cap is reached: no run starts until next month, or until the cap in the policy is raised. " : "",
      b.spend_per_run ? "One run stops calling the model at " + spend(b.spend_per_run, cur) + ". " : "",
      marks.length ? h("span", { class: "muted" }, "Passed " + marks.join(", ") + ".") : null);
  }
  function when(iso) { if (!iso) return ""; const d = new Date(iso); return isNaN(d) ? iso : d.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" }); }
  const CATS = ["strategy", "content", "web", "experimentation", "design", "engineering", "quality", "operations", "compliance", "activation", "analytics", "platform"];
  function catClass(c) { return CATS.includes(c) ? c : ""; }
  function catColor(c) { return CATS.includes(c) ? "var(--cat-" + c + ")" : "var(--ink-3)"; }
  function tierLabel(tiers) {
    const t = new Set(tiers || []);
    if (t.has("complex") || t.has("pro")) return (t.has("fast") || t.has("balanced")) ? "fast + strong model" : "strong model";
    if (t.size) return "fast model";
    return "no model calls";
  }
  function param(name) { return new URLSearchParams(location.search).get(name); }
  function pathTail() { const parts = location.pathname.replace(/\/+$/, "").split("/"); return decodeURIComponent(parts[parts.length - 1] || ""); }
  function copy(text) { navigator.clipboard && navigator.clipboard.writeText(text).then(() => toast("Copied")); }
  function mark() {   // the CX Nova mark: a node, a path and a baseline, on a lacquered tile in the theme's colour
    return h("span", { class: "mark", html: "<svg viewBox='0 0 32 32' width='30' height='30' aria-hidden='true'><defs>"
      + "<linearGradient id='cxn-tile' x1='0' y1='0' x2='0' y2='1'><stop offset='0' style='stop-color:var(--mark-a)'/><stop offset='1' style='stop-color:var(--mark-b)'/></linearGradient>"
      + "<linearGradient id='cxn-gloss' x1='0' y1='0' x2='0' y2='1'><stop offset='0' stop-color='#fff' stop-opacity='.42'/><stop offset='1' stop-color='#fff' stop-opacity='0'/></linearGradient></defs>"
      + "<rect width='32' height='32' rx='8' fill='url(#cxn-tile)'/><path d='M0 8 Q0 0 8 0 H24 Q32 0 32 8 V13 Q16 18 0 13 Z' fill='url(#cxn-gloss)'/>"
      + "<circle cx='9' cy='11' r='3' fill='#fff'/><path d='M9 11 L21 11 Q24 11 24 14 L24 22' stroke='#fff' stroke-width='2.4' fill='none' stroke-linecap='round'/>"
      + "<path d='M6 24 H26' stroke='#fff' stroke-width='2.4' stroke-linecap='round'/></svg>" });
  }
  function topbar(current) {
    const product = document.body.dataset.product || "CX Nova Agent Orchestration Layer";
    const company = document.body.dataset.company || "Coforge";
    const links = [["portal", "Portal", BASE + "/portal"], ["designer", "Designer", BASE + "/shop/designer"], ["console", "Console", BASE + "/console"],
      ["shop", "Storefront", BASE + "/shop"], ["account", "My account", BASE + "/shop/account"], ["admin", "Admin", BASE + "/shop/admin"], ["docs", "API", BASE + "/docs"]];
    const toggle = h("button", { class: "btn sm ghost theme-toggle", type: "button", title: "Switch between the porcelain and midnight themes", "aria-label": "Switch theme",
      onclick: () => { setTheme(theme() === "dark" ? "light" : "dark"); clear(toggle).append(themeIcon()); } }, themeIcon());
    return h("header", { class: "topbar" }, h("div", { class: "inner" },
      h("a", { class: "brand", href: BASE + "/portal" }, mark(), h("div", null, h("div", { class: "name" }, product), h("div", { class: "by" }, "by " + company))),
      h("nav", { class: "nav", "aria-label": "Sections" }, links.map(([id, label, href]) => h("a", { href, "aria-current": id === current ? "page" : null }, label))),
      h("div", { class: "right" }, toggle)));
  }
  function themeIcon() {  // the icon names the theme you would switch to
    const sun = "<circle cx='10' cy='10' r='3.5'/><path d='M10 2v2M10 16v2M2 10h2M16 10h2M4.3 4.3l1.4 1.4M14.3 14.3l1.4 1.4M4.3 15.7l1.4-1.4M14.3 5.7l1.4-1.4'/>";
    const moon = "<path d='M16 12.5A6.5 6.5 0 0 1 7.5 4a6.5 6.5 0 1 0 8.5 8.5z'/>";
    return h("span", { html: "<svg viewBox='0 0 20 20' width='16' height='16' aria-hidden='true' fill='none' stroke='currentColor' stroke-width='1.6' stroke-linecap='round' stroke-linejoin='round'>" + (theme() === "dark" ? sun : moon) + "</svg>" });
  }

  function footer() {
    const product = document.body.dataset.product || "CX Nova Agent Orchestration Layer";
    return h("footer", { class: "site" }, h("div", { class: "inner" }, h("span", null, product + " · built on the Coforge Agentic Framework"),
      h("a", { href: BASE + "/docs" }, "API reference"), h("a", { href: BASE + "/.well-known/agent-card.json" }, "A2A agent card"),
      h("a", { href: BASE + "/mcp" }, "MCP endpoint")));
  }
  window.Shop = { BASE, api, token, setToken, theme, setTheme, h, $, $$, clear, toast, money, spend, budgetNote, num, when, catClass, catColor, tierLabel, param, pathTail, copy, topbar, footer, themeIcon,
    sso, signInWith, signOut, signinError, signedInAs, actorName, people, auditLog };
})();
