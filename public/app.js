// The admin pages. Plain JavaScript, no build step. Every value from the server goes through html``, which escapes it.
const $ = (sel, root = document) => root.querySelector(sel);
const app = $("#app"), tip = $("#tip");
class Safe { constructor(s) { this.s = s; } toString() { return this.s; } }
const esc = (v) => v instanceof Safe ? v.s : Array.isArray(v) ? v.map(esc).join("") : v === null || v === undefined || v === false ? "" : String(v).replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);
const html = (parts, ...values) => new Safe(parts.reduce((out, part, n) => out + esc(values[n - 1]) + part));
let role = null, timer = null, visit = 0;

// ---- small helpers
const inr = (n) => n === null || n === undefined ? "–" : "₹" + (n === 0 ? "0" : Math.abs(n) < 0.01 ? n.toFixed(5) : Math.abs(n) < 1 ? n.toFixed(3) : n.toLocaleString("en-IN", { maximumFractionDigits: 2 }));
const ms = (n) => n === null || n === undefined ? "–" : n < 1000 ? `${Math.round(n)} ms` : `${(n / 1000).toFixed(1)} s`;
const count = (n) => Number(n || 0).toLocaleString("en-IN");
const share = (a, b) => b ? `${(100 * a / b).toFixed(a && a / b < 0.1 ? 1 : 0)}%` : "–";
const clock = (at) => new Date(at).toLocaleTimeString("en-IN", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
const day = (at) => new Date(at).toLocaleString("en-IN", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit", hour12: false });
const short = (model) => (model || "–").split("/").pop();
const mark = (kind, text) => html`<span class="mark ${kind}" data-i="${{ good: "✓", warn: "!", bad: "✕", info: "•" }[kind]}">${text}</span>`;

async function api(path, method = "GET", body) {
  const r = await fetch("/api/" + path, { method, headers: body ? { "Content-Type": "application/json" } : {}, body: body && JSON.stringify(body) });
  const data = await r.json().catch(() => ({}));
  if (r.ok) return data;
  if (r.status === 401 && role) { role = null; draw(); }
  throw new Error(data.error?.message || `The server answered with ${r.status}.`);
}
function toast(text, bad = false) {
  const el = $("#toast"); el.textContent = text; el.className = bad ? "bad" : ""; el.hidden = false;
  clearTimeout(toast.t); toast.t = setTimeout(() => { el.hidden = true; }, bad ? 7000 : 3500);
}
async function act(button, work, done) {
  if (button) button.disabled = true;
  try { const out = await work(); if (done) toast(done); return out; } catch (error) { toast(error.message, true); } finally { if (button) button.disabled = false; }
}
const every = (seconds, work) => { clearInterval(timer); timer = setInterval(() => { if (!document.hidden && !$("dialog[open]")) work().catch(() => {}); }, seconds * 1000); };
function dialog(content, wide = false) {
  const el = document.createElement("dialog"); el.className = wide ? "wide" : ""; el.innerHTML = content; document.body.append(el);
  el.addEventListener("close", () => { el.remove(); if (location.hash.startsWith("#/requests/")) history.replaceState(null, "", "#/requests"); });
  el.addEventListener("click", (e) => { if (e.target === el || e.target.closest("[data-close]")) el.close(); });
  el.showModal(); return el;
}
document.addEventListener("pointermove", (e) => {
  const hit = e.target.closest?.("[data-tip]");
  tip.hidden = !hit; if (!hit) return;
  tip.innerHTML = ""; hit.dataset.tip.split("|").forEach((line, n) => { const el = document.createElement(n ? "div" : "b"); el.textContent = line; tip.append(el); });
  const box = tip.getBoundingClientRect();
  tip.style.left = Math.max(8, Math.min(e.clientX + 14, innerWidth - box.width - 8)) + "px"; tip.style.top = (e.clientY + box.height + 24 > innerHeight ? e.clientY - box.height - 12 : e.clientY + 16) + "px";
});
document.addEventListener("click", (e) => { const row = e.target.closest("tr.go, [data-go]"); if (row && !e.target.closest("a, button")) location.hash = row.dataset.go; });
document.addEventListener("keydown", (e) => { if (e.key === "Enter" && e.target.matches("tr.go")) location.hash = e.target.dataset.go; });

// ---- charts
function buckets(series, period, step) {
  const size = { "2 minutes": 12e4, "1 hour": 36e5, "6 hours": 216e5, "1 day": 864e5 }[step], span = { "1h": 36e5, "24h": 864e5, "7d": 6048e5, "30d": 2592e6 }[period];
  const byTime = new Map(series.map((s) => [Math.floor(Date.parse(s.at) / size), s])), last = Math.floor(Date.now() / size), out = [];
  for (let n = last - Math.round(span / size) + 1; n <= last; n++) out.push(byTime.get(n) || { at: new Date(n * size).toISOString(), requests: 0, p50: null, p95: null, errors: 0, hits: 0, inr: 0 });
  return out;
}
const nice = (max) => { const p = 10 ** Math.floor(Math.log10(max || 1)); return [1, 2, 2.5, 5, 10].map((m) => m * p).find((m) => m >= max) || 1; };
const chartWidth = () => { const main = $("#main"), pad = parseFloat(getComputedStyle(main).paddingLeft) * 2, inner = main.clientWidth - pad; return Math.max(260, innerWidth > 1080 ? (inner - 16) / 2 - 38 : inner - (innerWidth > 460 ? 38 : 30)); };
function frame(points, max, label, period) {
  const W = chartWidth(), H = 210, left = 50, right = 16, top = 10, bottom = 26, x = (n) => left + (W - left - right) * (n + 0.5) / points.length, y = (v) => top + (H - top - bottom) * (1 - v / max);
  const when = (at) => new Date(at).toLocaleString("en-IN", period === "1h" || period === "24h" ? { hour: "2-digit", minute: "2-digit", hour12: false } : { day: "numeric", month: "short" });
  const lines = [0, 0.5, 1].map((f) => html`<line class="grid-line" x1="${left}" x2="${W - right}" y1="${y(max * f)}" y2="${y(max * f)}"/><text x="${left - 8}" y="${y(max * f) + 4}" text-anchor="end">${label(max * f)}</text>`);
  const ticks = [0, Math.floor(points.length / 2), points.length - 1].map((n, i) => html`<text x="${x(n)}" y="${H - 6}" text-anchor="${["start", "middle", "end"][i]}">${when(points[n].at)}</text>`);
  return { W, H, x, y, top, floor: H - bottom, when, back: html`${lines}${ticks}` };
}
function latencyChart(points, period) {
  const max = nice(Math.max(100, ...points.map((p) => p.p95 || 0))), f = frame(points, max, ms, period), step = f.x(1) - f.x(0);
  const line = (key, color) => {
    let path = "", dots = "";
    points.forEach((p, n) => { if (p[key] === null) return; const joined = n && points[n - 1][key] !== null; path += `${joined ? "L" : "M"}${f.x(n).toFixed(1)} ${f.y(p[key]).toFixed(1)}`; if (!joined && (n === points.length - 1 || points[n + 1][key] === null)) dots += `<circle cx="${f.x(n)}" cy="${f.y(p[key])}" r="4" fill="var(${color})" stroke="var(--surface)" stroke-width="2"/>`; });
    return new Safe(`<path d="${path}" fill="none" stroke="var(${color})" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>${dots}`);
  };
  const hits = points.map((p, n) => p.p50 === null ? "" : html`<rect x="${f.x(n) - step / 2}" y="${f.top}" width="${step}" height="${f.floor - f.top}" fill="transparent" data-tip="${f.when(p.at)}|half within ${ms(p.p50)}|95% within ${ms(p.p95)}|${count(p.requests)} requests"/>`);
  return html`<svg class="chart" viewBox="0 0 ${f.W} ${f.H}" role="img" aria-label="Time to answer: median and 95th percentile">${f.back}${line("p95", "--s2")}${line("p50", "--s1")}${hits}</svg>`;
}
function requestChart(points, period) {
  const max = nice(Math.max(4, ...points.map((p) => p.requests))), f = frame(points, max, (v) => count(v), period), step = f.x(1) - f.x(0), w = Math.max(2, Math.min(24, step - 2));
  const bars = points.map((p, n) => { const h = f.floor - f.y(p.requests), r = Math.min(4, h, w / 2), x = f.x(n) - w / 2; return !p.requests ? "" : html`<path d="M${x} ${f.floor}v${-(h - r)}q0 ${-r} ${r} ${-r}h${w - 2 * r}q${r} 0 ${r} ${r}v${h - r}z" fill="var(--bar)"/><rect x="${f.x(n) - step / 2}" y="${f.top}" width="${step}" height="${f.floor - f.top}" fill="transparent" data-tip="${f.when(p.at)}|${count(p.requests)} requests|${count(p.hits)} from the cache|${count(p.errors)} failed|${inr(p.inr)}"/>`; });
  return html`<svg class="chart" viewBox="0 0 ${f.W} ${f.H}" role="img" aria-label="Requests over time">${f.back}${bars}</svg>`;
}
const bars = (rows, name, value, text, tips) => { const max = Math.max(...rows.map(value), 1e-12); return html`<div class="bars">${rows.map((r) => html`<div data-tip="${tips(r)}"><span>${name(r)}</span><i style="width:${Math.max(0.5, 100 * value(r) / max)}%"></i><span class="num">${text(r)}</span></div>`)}</div>`; };

// ---- the pages
const PAGES = [["overview", "Overview"], ["try", "Try the gateway"], ["requests", "Requests"], ["teams", "Teams and keys"], ["models", "Models"], ["prompts", "Prompts and evals"], ["agent", "Refund agent"], ["tests", "Shadow and A/B"], ["log", "Change log"]];
const state = { period: "24h", team: "", show: "" };
const outcome = (t) => t.status === 200 ? t.cache === "hit" ? mark("good", "From cache") : t.fallback ? mark("warn", "Rescued") : mark("good", "Served") : t.error === "blocked_topic" ? mark("warn", "Blocked topic") : t.status === 429 ? mark("warn", t.error === "budget_exceeded" ? "Budget used up" : "Too fast") : t.status === 499 ? mark("info", "Caller left") : mark("bad", "Failed");
let seen = new Set();
const ticket = (t) => html`<a class="ticket ${seen.size && !seen.has(t.id) ? "new" : ""}" href="#/requests/${t.id}"><b>${t.team || t.team_id}</b><span><i>${clock(t.at)}</i><i>#${t.id.slice(-4)}</i></span><hr><span><i>${short(t.model)}</i></span><span><i>${count(t.tokens_in + t.tokens_out)} tokens</i>${ms(t.ms)}</span><span><i>${inr(t.inr)}</i></span>${outcome(t)}</a>`;

async function overview(main) {
  main.innerHTML = html`<div class="top"><div><h1>On the pass</h1><p>Every AI call at Tomato goes over this counter. The newest hang on the rail.</p></div>
    <div class="row"><select id="team" aria-label="Team"><option value="">All teams</option></select><select id="period" aria-label="Period">${[["1h", "Last hour"], ["24h", "Last 24 hours"], ["7d", "Last 7 days"], ["30d", "Last 30 days"]].map(([v, t]) => html`<option value="${v}" ${v === state.period ? "selected" : ""}>${t}</option>`)}</select></div></div>
    <div class="rail" id="rail" aria-label="Latest requests"></div><div id="numbers"></div>`;
  const { teams } = await api("teams");
  $("#team").innerHTML = html`<option value="">All teams</option>${teams.map((t) => html`<option value="${t.id}" ${t.id === state.team ? "selected" : ""}>${t.name}</option>`)}`;
  const load = async () => {
    const [o, latest] = await Promise.all([api(`overview?period=${state.period}&team=${state.team}`), api(`traces?limit=12&team=${state.team}`)]);
    if (!$("#rail")) return;
    $("#rail").innerHTML = latest.length ? html`${latest.map(ticket)}` : html`<p class="empty">No requests yet.</p>`; seen = new Set(latest.map((t) => t.id));
    const t = o.totals, points = buckets(o.series, state.period, o.bucket);
    $("#numbers").innerHTML = html`<dl class="kpis">
      ${[["Requests", count(t.requests), `${count(t.limited)} over a limit, ${count(t.blocked)} blocked`], ["Half answered within", ms(t.ms?.[0]), "median, whole answer"], ["95% answered within", ms(t.ms?.[1]), `first word: 95% within ${ms(t.first_ms?.[1])}`], ["Failed", share(t.errors, t.requests), `${count(t.errors)} failed, ${count(t.rescued)} rescued by a fallback`],
        ["Spend at list price", inr(t.inr), `${count(t.tokens_in + t.tokens_out)} tokens`], ["Cache hit rate", share(t.cache_hits, t.cache_asked), `${inr(t.saved_inr)} saved by ${count(t.cache_hits)} hits`], ["Added by the gateway", ms(t.overhead?.[1]), `95% of requests, median ${ms(t.overhead?.[0])}`], ["Personal data removed", count(t.redacted), "requests with something taken out"]]
        .map(([a, b, c]) => html`<div><dt>${a}</dt><b>${b}</b><span>${c}</span></div>`)}</dl>
      <div class="grid two"><section class="card"><div class="head"><h2>Time to answer</h2><div class="legend"><span style="--c:var(--s1)"><i></i>half within</span><span style="--c:var(--s2)"><i></i>95% within</span></div></div>${latencyChart(points, state.period)}</section>
      <section class="card"><div class="head"><h2>Requests</h2></div>${requestChart(points, state.period)}</section>
      <section class="card"><h2>Spend by team</h2>${o.teams.length ? bars(o.teams, (r) => r.name, (r) => r.inr, (r) => inr(r.inr), (r) => `${r.name}|${inr(r.inr)}|${count(r.requests)} requests|${count(r.tokens)} tokens`) : html`<p class="empty">Nothing spent yet.</p>`}</section>
      <section class="card"><h2>What fallback caught</h2>${o.failures.length ? html`<div class="scroll"><table><tr><th>Provider</th><th>What happened</th><th class="num">Times</th></tr>${o.failures.map((r) => html`<tr><td>${r.provider}</td><td>${{ busy: "Busy (429)", down: "Down, slow or broken line", account: "Key or plan refused", refused: "Did not accept the request" }[r.kind] || (r.kind.includes("Chaos") ? "Made to fail for a test" : "Broke off halfway")}</td><td class="num">${count(r.times)}</td></tr>`)}</table></div><p class="muted small">Counted per attempt. Callers did not notice most of these, because the next model answered.</p>` : html`<p class="empty">No provider failed in this period.</p>`}</section></div>
      <section class="card" style="margin-top:16px"><h2>By model</h2><div class="scroll"><table><tr><th>Model</th><th class="num">Requests</th><th class="num">Half within</th><th class="num">95% within</th><th class="num">Spend</th></tr>${o.models.map((m) => html`<tr><td>${m.model}</td><td class="num">${count(m.requests)}</td><td class="num">${ms(m.p50)}</td><td class="num">${ms(m.p95)}</td><td class="num">${inr(m.inr)}</td></tr>`)}</table></div></section>
      <details class="data"><summary>Show the chart numbers as a table</summary><div class="scroll"><table><tr><th>From</th><th class="num">Requests</th><th class="num">Failed</th><th class="num">Half within</th><th class="num">95% within</th><th class="num">Spend</th></tr>${points.filter((p) => p.requests).map((p) => html`<tr><td>${day(p.at)}</td><td class="num">${p.requests}</td><td class="num">${p.errors}</td><td class="num">${ms(p.p50)}</td><td class="num">${ms(p.p95)}</td><td class="num">${inr(p.inr)}</td></tr>`)}</table></div></details>
      <p class="muted small" style="margin-top:12px">We use free plans, so spend is what the calls would cost at the providers' list prices. Load tests against the mock model are left out, choose the Load Test team to see them.</p>`;
  };
  $("#team").onchange = (e) => { state.team = e.target.value; seen = new Set(); act(null, load); }; $("#period").onchange = (e) => { state.period = e.target.value; act(null, load); };
  await load(); every(10, async () => { if (!$("details.data[open]")) await load(); });
}

async function requests(main, id) {
  main.innerHTML = html`<div class="top"><div><h1>Requests</h1><p>One line per request, whatever happened to it. Open one to see every attempt behind it.</p></div>
    <div class="row"><select id="team" aria-label="Team"><option value="">All teams</option></select><select id="show" aria-label="Show">${[["", "Everything"], ["errors", "Refused or failed"], ["fallback", "Rescued by a fallback"], ["cached", "From the cache"], ["redacted", "Personal data removed"], ["agent", "Refund agent"]].map(([v, t]) => html`<option value="${v}" ${v === state.show ? "selected" : ""}>${t}</option>`)}</select></div></div><section class="card"><div class="scroll" id="list"></div><p id="more" style="margin-top:12px"></p></section>`;
  api("teams").then(({ teams }) => { if ($("#team")) $("#team").innerHTML = html`<option value="">All teams</option>${teams.map((t) => html`<option value="${t.id}" ${t.id === state.team ? "selected" : ""}>${t.name}</option>`)}`; });
  let all = [];
  const paint = () => { $("#list").innerHTML = all.length ? html`<table><tr><th>Time</th><th>Team</th><th>Outcome</th><th>Model</th><th class="num">Tokens</th><th class="num">Cost</th><th class="num">Time</th></tr>${all.map((t) => html`<tr class="go" tabindex="0" data-go="#/requests/${t.id}"><td>${day(t.at)}</td><td>${t.team || t.team_id}<span class="sub">${[t.route, t.prompt, t.variant].filter(Boolean).join(", ") || t.policy || ""}</span></td><td>${outcome(t)}${Object.keys(t.redacted || {}).length ? html`<span class="sub">personal data removed</span>` : ""}</td><td>${short(t.model)}<span class="sub">${t.provider || ""}</span></td><td class="num">${count(t.tokens_in + t.tokens_out)}</td><td class="num">${inr(t.inr)}</td><td class="num">${ms(t.ms)}</td></tr>`)}</table>` : html`<p class="empty">Nothing matches.</p>`; };
  const load = async (more = false) => { const got = await api(`traces?limit=50&team=${state.team}&show=${state.show}&before=${more ? all.at(-1).id : ""}`); all = more ? all.concat(got) : got; if (!$("#list")) return; paint(); $("#more").innerHTML = got.length === 50 ? html`<button id="older">Show older ones</button>` : ""; if ($("#older")) $("#older").onclick = (e) => act(e.target, () => load(true)); };
  $("#team").onchange = (e) => { state.team = e.target.value; act(null, load); }; $("#show").onchange = (e) => { state.show = e.target.value; act(null, load); };
  await load(); if (id) await openTrace(id);
}
async function openTrace(id) {
  const t = await act(null, () => api("traces/" + id)); if (!t) return;
  let at = 0; const tries = (t.attempts || []).filter((a) => a.model), total = Math.max(t.ms, 1);
  const text = (v) => typeof v === "string" ? v : JSON.stringify(v, null, 2);
  dialog(html`<div class="head"><h2>${t.team || t.team_id}, ${day(t.at)}</h2><button class="plain" data-close>Close</button></div>
    <p class="print muted">${t.id}</p><dl class="facts">${[["Outcome", outcome(t)], ["Model", t.model || "none"], ["Route", t.route || `${t.policy || "–"} (policy)`], ["Whole answer", ms(t.ms)], ["First word", ms(t.first_ms)], ["Added by the gateway", ms(t.overhead_ms)], ["Tokens", `${count(t.tokens_in)} in, ${count(t.tokens_out)} out`], ["Cost", inr(t.inr)], ["Cache", { hit: "hit", miss: "miss", off: "off", skipped: "not for this request" }[t.cache] || "–"], ["Removed", Object.entries(t.redacted || {}).map(([k, n]) => `${n} ${k.toLowerCase()}`).join(", ") || "nothing"], ["Prompt", t.prompt || "–"], ["Session", t.session ? html`<a href="#/requests" data-close>${t.session}</a>` : "–"], ["Error", t.error || "none"]].map(([a, b]) => html`<div><dt>${a}</dt><dd>${b}</dd></div>`)}</dl>
    ${tries.length ? html`<h3 style="margin-bottom:8px">Attempts</h3><ol class="steps">${tries.map((a) => { const from = at; at += a.ms || 0; return html`<li><span>${a.model}</span><span class="track"><i class="${a.error ? "bad" : ""}" style="left:${Math.min(98, 100 * from / total)}%;width:${Math.min(100 - Math.min(98, 100 * from / total), 100 * (a.ms || 0) / total)}%"></i></span><span class="num">${a.error ? mark("bad", ms(a.ms)) : mark("good", ms(a.ms))}</span>${a.waited_ms ? html`<small>Every other model had failed, so we waited ${ms(a.waited_ms)} for this one.</small>` : ""}${a.error || (a.schema && a.schema !== "ok") ? html`<small>${a.error || "Did not fit the schema: " + a.schema}</small>` : ""}</li>`; })}</ol>` : ""}
    ${t.cache === "hit" && t.attempts?.[0]?.cache ? html`<p>Same as an earlier question: “${t.attempts[0].cache}” (likeness ${t.attempts[0].likeness}). <a href="#/requests/${t.attempts[0].from}" data-close>See the first answer</a></p>` : ""}
    <div class="stack" style="margin-top:18px">${t.request?.messages ? html`<div><h3>Messages</h3>${t.request.messages.map((m) => html`<p class="small muted" style="margin:8px 0 3px">${m.role}</p><pre>${m.content ? text(m.content) : text(m.tool_calls || "")}</pre>`)}</div>` : html`<pre>${text(t.request)}</pre>`}
    ${t.response ? html`<div><h3>Answer</h3><pre style="margin-top:8px">${text(t.response.message?.content || t.response.message?.tool_calls || t.response)}</pre></div>` : ""}</div>`, true);
}

async function tryIt(main) {
  const providers = (await api("eval/providers").catch(() => ({ providers: [] }))).providers;
  main.innerHTML = html`<div class="top"><div><h1>Try the gateway</h1><p>Makes a fresh team with its own key, then sends a real request and shows what the gateway did with it.</p></div></div>
    <div class="grid wide-left"><section class="card stack"><form class="fields" id="ask"><label class="full">Message<textarea name="text" rows="3" required>My order is late. Call me on 98765 43210. What should I ask the restaurant?</textarea></label>
      <label>Model or policy<select name="model"><option value="auto">auto (the team's policy)</option><option>cheapest</option><option>fastest</option><option>best</option></select></label>
      <label>Break a provider<select name="chaos"><option value="">none</option>${providers.map((p) => html`<option>${p}</option>`)}</select></label>
      <label>Blocked topics <input name="topics" placeholder="politics, medical advice"></label><label>Requests a minute<input name="rpm" type="number" min="1" max="1000" value="20"></label>
      <div class="full row"><button class="main">Send</button><button type="button" id="fresh">New team</button><span class="muted small" id="key"></span></div></form>
      <div><h3>Answer</h3><pre id="answer" style="margin-top:8px;min-height:90px" aria-live="polite">Nothing sent yet.</pre></div></section>
      <aside class="stack"><section class="card"><h2>What the gateway did</h2><div id="did"><p class="muted">Send something to see it.</p></div></section>
      <section class="card"><h2>From your own code</h2><pre id="code"></pre><p class="muted small" style="margin-top:8px">Any OpenAI client works: change the base address and the key.</p></section></aside></div>`;
  let key = null, made = "";
  const settings = () => { const f = new FormData($("#ask")); return { rpm: Number(f.get("rpm")) || 20, blocked_topics: f.get("topics").split(",").map((s) => s.trim()).filter(Boolean) }; };
  const show = () => { $("#key").textContent = key ? `Key ${key.slice(0, 10)}…` : ""; $("#code").textContent = `curl ${location.origin}/v1/chat/completions \\\n  -H "Authorization: Bearer ${key || "YOUR_KEY"}" \\\n  -H "Content-Type: application/json" \\\n  -d '{"model": "auto", "messages": [{"role": "user", "content": "Hello"}]}'`; };
  const team = async () => { const s = settings(); key = (await api("eval/team", "POST", s)).api_key; made = JSON.stringify(s); show(); };
  show(); $("#fresh").onclick = (e) => act(e.target, team, "New team, new key.");
  $("#ask").onsubmit = (e) => { e.preventDefault(); act($("#ask .main"), async () => {
    const f = new FormData(e.target); if (!key || made !== JSON.stringify(settings())) await team();
    const out = $("#answer"); out.textContent = "";
    const r = await fetch("/v1/chat/completions", { method: "POST", headers: { Authorization: "Bearer " + key, "Content-Type": "application/json", ...(f.get("chaos") ? { "X-Tomato-Chaos": "fail-provider=" + f.get("chaos") } : {}) }, body: JSON.stringify({ model: f.get("model"), stream: true, messages: [{ role: "user", content: f.get("text") }] }) });
    const h = (n) => r.headers.get("x-tomato-" + n), id = h("trace");
    if (!r.ok) { const d = await r.json(); out.textContent = `${r.status} ${d.error?.code}\n${d.error?.message}`; }
    else { const reader = r.body.pipeThrough(new TextDecoderStream()).getReader(); let rest = ""; for (;;) { const { value, done } = await reader.read(); if (done) break; rest += value; const lines = rest.split("\n"); rest = lines.pop(); for (const line of lines) if (line.startsWith("data: {")) { const d = JSON.parse(line.slice(6)); out.textContent += d.choices?.[0]?.delta?.content || (d.error ? `\n[${d.error.message}]` : ""); } } }
    $("#did").innerHTML = html`<dl class="facts" style="margin-top:0">${[["Model", h("model") || "none was called"], ["Fallback used", h("fallback") === "true" ? "yes" : "no"], ["Cache", { hit: "hit", miss: "miss", skipped: "not used" }[h("cache")] || "not used"], ["Personal data removed", h("redacted") || "none"], ["Added by the gateway", h("overhead-ms") ? ms(Number(h("overhead-ms"))) : "–"], ["Left this minute", r.headers.get("x-ratelimit-remaining-requests") ?? "–"]].map(([a, b]) => html`<div><dt>${a}</dt><dd>${b}</dd></div>`)}</dl><a class="button" href="#/requests/${id}">Open the trace</a>`;
  }); };
}

const list = (text) => text.split(",").map((s) => s.trim()).filter(Boolean);
async function teams(main) {
  const { teams: all, policies, models } = await api("teams");
  main.innerHTML = html`<div class="top"><div><h1>Teams and keys</h1><p>Each team has its own keys, limits, routes and cache. Budgets count from the first of the month.</p></div><button class="main" id="add">Add a team</button></div>
    <div class="grid two">${all.map((t) => { const used = t.budget_inr ? t.inr / t.budget_inr : 0; return html`<section class="card"><div class="head"><h2>${t.name}</h2><button class="tiny" data-edit="${t.id}">Change</button></div>
      <p>${inr(t.inr)} ${t.budget_inr === null ? "spent, no budget" : html`of ${inr(t.budget_inr)}`} <span class="muted">in ${count(t.requests)} requests</span></p>${t.budget_inr === null ? "" : html`<div class="meter ${used >= 1 ? "full" : ""}" role="img" aria-label="${share(t.inr, t.budget_inr)} of the budget used"><i style="width:${Math.min(100, 100 * used)}%"></i></div>`}
      <dl class="facts">${[["Policy", t.policy], ["Requests a minute", count(t.rpm)], ["Token budget", t.budget_tokens === null ? "none" : `${count(t.tokens)} of ${count(t.budget_tokens)}`], ["Cache", t.cache_on ? `from ${t.cache_threshold.toFixed(2)}, ${Math.round(t.cache_ttl_s / 60)} min` : "off"], ["Blocked topics", t.blocked_topics.join(", ") || "none"]].map(([a, b]) => html`<div><dt>${a}</dt><dd>${b}</dd></div>`)}</dl>
      <h3>Keys</h3>${t.keys.map((k) => html`<div class="head small" style="margin-top:6px"><span><span class="print">${k.prefix}…</span> ${k.name}${k.rpm ? `, ${k.rpm} a minute` : ""}</span>${k.revoked ? mark("info", "switched off") : html`<button class="tiny plain" data-stop="${t.id}/keys/${k.prefix}">Switch off</button>`}</div>`)}
      <button class="tiny" style="margin-top:8px" data-key="${t.id}">New key</button>
      <h3 style="margin-top:16px">Routes</h3>${t.routes.map((r) => html`<div class="head small" style="margin-top:6px"><span><b>${r.name}</b>: ${r.experiment ? `A/B test ${r.experiment.name}` : r.policy}${r.models.length ? `, ${r.models.length} models allowed` : ""}${r.shadow ? `, ${r.shadow.percent}% also to ${short(r.shadow.model)}` : ""}</span><button class="tiny plain" data-route="${t.id}/${r.name}">Change</button></div>`)}
      <button class="tiny" style="margin-top:8px" data-route="${t.id}/">New route</button></section>`; })}</div>`;
  const again = () => teams(main);
  const edit = (t) => { const d = dialog(html`<h2>${t ? "Change " + t.name : "Add a team"}</h2><form class="fields" style="margin-top:16px"><label>Name<input name="name" required maxlength="60" value="${t?.name}"></label><label>Policy<select name="policy">${policies.map((p) => html`<option ${p === (t?.policy || "cheapest") ? "selected" : ""}>${p}</option>`)}</select></label>
      <label>Requests a minute<input name="rpm" type="number" min="0" value="${t?.rpm ?? 60}"></label><label>Rupees a month <input name="budget_inr" type="number" min="0" step="any" value="${t?.budget_inr}" placeholder="no limit"></label><label>Tokens a month<input name="budget_tokens" type="number" min="0" value="${t?.budget_tokens}" placeholder="no limit"></label>
      <label>Blocked topics<input name="blocked_topics" value="${t?.blocked_topics.join(", ")}" placeholder="politics, gambling"></label><label>Cache threshold <span class="hint">0.84 is measured, higher is stricter</span><input name="cache_threshold" type="number" min="0.5" max="1" step="0.01" value="${(t?.cache_threshold ?? 0.84).toFixed(2)}"></label><label>Cache keeps answers for <span class="hint">seconds</span><input name="cache_ttl_s" type="number" min="1" value="${t?.cache_ttl_s ?? 3600}"></label>
      <label class="check full"><input type="checkbox" name="cache_on" ${t?.cache_on ?? true ? "checked" : ""}>Reuse answers to the same question</label><div class="full row"><button class="main">Save</button><button type="button" data-close>Cancel</button>${t ? html`<button type="button" class="plain" id="clear">Empty its cache</button>` : ""}</div></form>`);
    $("form", d).onsubmit = (e) => { e.preventDefault(); const v = Object.fromEntries(new FormData(e.target)); act($(".main", d), async () => { await api("teams" + (t ? "/" + t.id : ""), t ? "PUT" : "POST", { ...v, cache_on: "cache_on" in v, blocked_topics: list(v.blocked_topics) }); d.close(); await again(); }, "Saved. It counts from the next request."); };
    if ($("#clear", d)) $("#clear", d).onclick = (e) => act(e.target, () => api(`teams/${t.id}/cache/clear`, "PUT"), "The cache is empty."); };
  const route = (path) => { const [id, name] = path.split("/"), t = all.find((x) => x.id === id), r = t.routes.find((x) => x.name === name); const pick = (n, v, none) => html`<select name="${n}"><option value="">${none}</option>${models.map((m) => html`<option ${m === v ? "selected" : ""}>${m}</option>`)}</select>`;
    const d = dialog(html`<h2>${r ? "Route " + r.name : "New route for " + t.name}</h2><p class="muted">Teams use a route by its name, in the model field.</p><form class="fields" style="margin-top:16px"><label>Name<input name="name" required pattern="[A-Za-z0-9_\\-]+" value="${r?.name}" ${r ? "readonly" : ""}></label><label>Policy<select name="policy">${policies.map((p) => html`<option ${p === r?.policy ? "selected" : ""}>${p}</option>`)}</select></label>
      <fieldset class="full" style="border:0;padding:0;margin:0;display:grid;gap:6px"><legend style="font-weight:600;font-size:.9rem;padding:0 0 6px">Allowed models (none ticked: all)</legend>${models.map((m) => html`<label class="check"><input type="checkbox" name="models" value="${m}" ${r?.models.includes(m) ? "checked" : ""}>${m}</label>`)}</fieldset>
      <label>Shadow model <span class="hint">gets a copy, its answer is only compared</span>${pick("shadow", r?.shadow?.model, "no shadow traffic")}</label><label>Share of traffic to copy, %<input name="percent" type="number" min="1" max="100" value="${r?.shadow?.percent ?? 25}"></label>
      <label>A/B test name <span class="hint">empty: no test</span><input name="test" value="${r?.experiment?.name}"></label><label>Share for side A, %<input name="percent_a" type="number" min="1" max="99" value="${r?.experiment?.percent_a ?? 50}"></label><label>Side A${pick("a", r?.experiment?.a, "choose a model")}</label><label>Side B${pick("b", r?.experiment?.b, "choose a model")}</label>
      <div class="full row"><button class="main">Save</button><button type="button" data-close>Cancel</button></div></form>`);
    $("form", d).onsubmit = (e) => { e.preventDefault(); const f = new FormData(e.target), v = Object.fromEntries(f); act($(".main", d), async () => { await api(`teams/${id}/routes/${v.name}`, "PUT", { policy: v.policy, models: f.getAll("models"), shadow: v.shadow ? { model: v.shadow, percent: Number(v.percent) } : null, experiment: v.test ? { name: v.test, a: v.a, b: v.b, percent_a: Number(v.percent_a) } : null }); d.close(); await again(); }, "Saved. It counts from the next request."); }; };
  main.onclick = (e) => { const b = e.target.closest("button"); if (!b) return;
    if (b.id === "add") edit(null); else if (b.dataset.edit) edit(all.find((t) => t.id === b.dataset.edit)); else if (b.dataset.route) route(b.dataset.route);
    else if (b.dataset.stop) act(b, async () => { await api("teams/" + b.dataset.stop, "DELETE"); await again(); }, "The key no longer works.");
    else if (b.dataset.key) act(b, async () => { const { api_key } = await api(`teams/${b.dataset.key}/keys`, "POST", { name: "key" }); await again(); dialog(html`<h2>New key</h2><p style="margin:10px 0">Copy it now. Only its fingerprint is stored, so it cannot be shown again.</p><pre>${api_key}</pre><div class="row" style="margin-top:14px"><button class="main" data-close>Done</button></div>`); }); };
}

async function models(main) {
  const load = async () => { const all = await api("models"); if (!$("#models") && main.dataset.page !== "models") return;
    main.innerHTML = html`<div class="top"><div><h1>Models</h1><p>Three failures in a row open a model's circuit breaker. It then rests, and one single request may test it before it is used again.</p></div></div><section class="card" id="models"><div class="scroll"><table><tr><th>Model</th><th>State</th><th class="num">Quality</th><th class="num">First word</th><th class="num">$ in / out per million</th><th class="num">Today</th><th></th></tr>
      ${all.map((m) => html`<tr><td>${short(m.id)}<span class="sub">${m.provider}</span></td><td>${{ closed: mark("good", "Working"), open: mark("bad", m.trips ? "Breaker open" : "Resting, provider is busy"), trying: mark("warn", "Testing again"), off: mark("info", "Switched off"), spent: mark("warn", "Kept as a reserve today"), "no key": mark("info", "Not connected") }[m.state]}${m.state === "open" ? html`<span class="sub">until ${clock(m.open_until)}</span>` : ""}${m.last_error && ["open", "trying"].includes(m.state) ? html`<span class="sub" title="${m.last_error}">${m.last_error.slice(0, 90)}</span>` : ""}</td><td class="num">${m.quality} of 5</td><td class="num">${ms(m.speed_ms)}</td><td class="num">${m.usd_in.toFixed(2)} / ${m.usd_out.toFixed(2)}</td><td class="num">${count(m.used_today)} of ${count(m.per_day)}</td><td class="num">${m.state === "no key" ? "" : html`<button class="tiny" data-model="${m.id}" data-on="${!m.enabled}">${m.enabled ? "Switch off" : "Switch on"}</button>`}</td></tr>`)}</table></div></section>
      <div class="grid two" style="margin-top:16px"><section class="card"><h2>How a policy chooses</h2><p><b>cheapest</b> takes the lowest list price. <b>fastest</b> takes the shortest time to the first word, measured on real requests. <b>best</b> takes the highest quality number, which is our own ranking.</p></section><section class="card"><h2>What happens when a call fails</h2><p>A server error gets one retry after a short random pause. After that, and on a 429 or a timeout, the next model takes over, from another provider first. Once words have reached the caller we can no longer switch.</p></section></div>`; };
  main.dataset.page = "models"; await load(); every(6, load);
  main.onclick = (e) => { const b = e.target.closest("[data-model]"); if (b) act(b, async () => { await api("models/" + b.dataset.model, "PUT", { enabled: b.dataset.on === "true" }); await load(); }, "Changed. Every copy of the gateway follows within seconds."); };
}

async function prompts(main, run) {
  const [all, evals, { models: known }] = await Promise.all([api("prompts"), api("evals"), api("teams")]);
  const state = (r) => ({ done: mark("good", "Done"), running: mark("info", `${r.done} of ${r.total}`), queued: mark("info", "Waiting"), paused: mark("warn", `${r.done} of ${r.total}`) })[r.status];
  main.innerHTML = html`<div class="top"><div><h1>Prompts and evals</h1><p>Prompts live in the database. Test a new version on the eval cases first, then make it live. No deploy needed.</p></div></div>
    <div class="grid wide-left"><div class="stack">${all.map((p) => html`<section class="card"><div class="head"><div><h2>${p.name}</h2><p class="muted small">${p.about}</p></div><button class="tiny" data-new="${p.name}">New version</button></div>
      ${p.versions.map((v) => html`<details class="data" ${v.version === p.live_version ? "open" : ""}><summary><b>Version ${v.version}</b> ${v.note} ${v.version === p.live_version ? mark("good", "Live") : ""}</summary><pre style="margin:6px 0 8px">${v.template}</pre>${v.version === p.live_version ? "" : html`<button class="tiny" data-live="${p.name}/${v.version}">Make version ${v.version} live</button>`}</details>`)}</section>`)}</div>
    <aside class="stack"><section class="card"><h2>Run an eval</h2>${all.filter((p) => evals.sets.some((s) => s.prompt === p.name)).map((p) => html`<form class="stack" data-eval="${p.name}" style="gap:12px"><label>Messages for ${p.name}<select name="set">${evals.sets.filter((s) => s.prompt === p.name).map((s) => html`<option value="${s.name}">${s.about}</option>`)}</select></label><div class="row">${p.versions.map((v) => html`<label class="check"><input type="checkbox" name="versions" value="${v.version}" ${v.version >= p.versions.length - 1 ? "checked" : ""}>v${v.version}</label>`)}</div>${known.map((m, n) => html`<label class="check"><input type="checkbox" name="models" value="${m}" ${n < 2 ? "checked" : ""}>${m}</label>`)}<button class="main">Start</button></form>`)}<p class="muted small" style="margin-top:10px">Runs in the background. Free plans allow about 15 calls a minute, so two versions on two models take a few minutes.</p></section>
      <section class="card"><h2>Runs</h2>${evals.runs.length ? evals.runs.map((r) => html`<div class="head" style="padding:7px 0"><a href="#/prompts/${r.id}">${day(r.created_at)}</a><span class="small">${r.set_name.endsWith("-fresh") ? "fresh, " : ""}v${r.versions.join(", v")}, ${r.models.length} model${r.models.length > 1 ? "s" : ""}</span>${state(r)}</div>`) : html`<p class="muted">No runs yet.</p>`}</section></aside></div>`;
  main.onclick = (e) => { const b = e.target.closest("button"); if (!b) return;
    if (b.dataset.live) { const [name, version] = b.dataset.live.split("/"); act(b, async () => { await api(`prompts/${name}/live`, "PUT", { version: Number(version) }); await prompts(main); }, `${name} version ${version} is live within 5 seconds.`); }
    if (b.dataset.new) { const p = all.find((x) => x.name === b.dataset.new), d = dialog(html`<h2>New version of ${p.name}</h2><form class="stack" style="margin-top:14px"><label>Prompt <span class="hint">Variables look like {{name}}</span><textarea name="template" rows="12" required>${p.versions[0].template}</textarea></label><label>What changed?<input name="note" maxlength="200"></label><p class="muted small">Saving does not make it live.</p><div class="row"><button class="main">Save</button><button type="button" data-close>Cancel</button></div></form>`, true);
      $("form", d).onsubmit = (ev) => { ev.preventDefault(); act($(".main", d), async () => { await api(`prompts/${p.name}/versions`, "POST", Object.fromEntries(new FormData(ev.target))); d.close(); await prompts(main); }, "Saved as a new version."); }; } };
  main.onsubmit = (e) => { const f = e.target.closest("[data-eval]"); if (!f) return; e.preventDefault(); const v = new FormData(f); act($("button", f), async () => { const { id } = await api("evals", "POST", { set: v.get("set"), versions: v.getAll("versions").map(Number), models: v.getAll("models") }); location.hash = "#/prompts/" + id; }, "Started."); };
  if (run) await openRun(run, all); else every(8, async () => { if (evals.runs.some((r) => r.status !== "done") && !main.contains(document.activeElement)) await prompts(main); });
}
async function openRun(id) {
  const d = dialog(html`<div id="run"><p>Loading…</p></div>`, true); d.addEventListener("close", () => { clearInterval(tick); if (location.hash.startsWith("#/prompts/")) location.hash = "#/prompts"; });
  const load = async () => { const r = await api("evals/" + id); if (r.status === "done") clearInterval(tick);
    $("#run").innerHTML = html`<div class="head"><h2>${r.prompt} on ${r.set_name}</h2><button class="plain" data-close>Close</button></div><p class="muted">${r.done} of ${r.total} answers${r.status === "done" ? "" : ". Busy models get more time, so this can take a few minutes."} ${r.error || ""}</p>
      <div class="scroll" style="margin:14px 0"><table><tr><th>Prompt</th><th>Model</th><th class="num">Right</th><th class="num">Half within</th><th class="num">95% within</th><th class="num">Per 1,000 calls</th></tr>${r.table.map((t) => html`<tr><td>Version ${t.version}</td><td>${short(t.model)}</td><td class="num"><b>${t.passed} of ${t.cases}</b> (${t.accuracy}%)</td><td class="num">${ms(t.p50_ms)}</td><td class="num">${ms(t.p95_ms)}</td><td class="num">${inr(t.inr_per_1000)}</td></tr>`)}</table></div>
      <h3>What went wrong</h3><div class="scroll"><table><tr><th>Message</th><th>Prompt and model</th><th>Why it failed</th></tr>${r.details.filter((x) => !x.passed).map((x) => html`<tr><td>${x.variables.message}</td><td>v${x.version}<span class="sub">${short(x.model)}</span></td><td>${x.why}</td></tr>`)}</table></div>${r.details.every((x) => x.passed) ? html`<p class="empty">Nothing so far.</p>` : ""}`; };
  let tick = setInterval(() => load().catch(() => {}), 4000); await load();
}

async function agent(main) {
  let data = await api("agent"), who = data.customers[0]?.customer, talk = [], session = null, log = [], broken = "";
  const states = { paid: mark("good", "Paid back"), needs_person: mark("warn", "Waiting for a person"), declined: mark("bad", "Declined") };
  const paint = () => { const c = data.customers.find((x) => x.customer === who);
    main.innerHTML = html`<div class="top"><div><h1>Refund agent</h1><p>It thinks through the gateway, with its own key and budget. Rules in code decide about the money, not the model.</p></div><button id="reset">Start the demo again</button></div>
      <div class="grid wide-left"><section class="card stack"><div class="row"><label>You are<select id="who">${data.customers.map((x) => html`<option ${x.customer === who ? "selected" : ""}>${x.customer}</option>`)}</select></label><label>Break a provider<select id="chaos"><option value="">none</option>${["gemini", "groq"].map((p) => html`<option ${p === broken ? "selected" : ""}>${p}</option>`)}</select></label></div>
        <div class="chat" id="chat" aria-live="polite">${log.length ? log.map((l) => l.steps ? html`<div class="did">${l.steps.map((s) => html`<span><a href="#/requests/${s.trace}">${short(s.model)}</a>${s.fallback ? " (after a fallback)" : ""}${s.tools.map((x) => html`<br>${x.name}(${Object.values(x.args).join(", ")}) → ${x.result.state || x.result.error || (x.result.orders ? x.result.orders.length + " orders" : x.result.status)}`)}</span>`)}</div>` : html`<p class="say ${l.me ? "me" : ""}">${l.text}</p>`) : html`<p class="muted">Ask about an order on the right. For example: “My order ${c?.orders.at(-1)?.id} tasted bad, I want my money back.”</p>`}</div>
        <form class="row" id="say" style="flex-wrap:nowrap"><input name="text" aria-label="Your message" placeholder="Write a message" required maxlength="1000" style="flex:1"><button class="main">Send</button></form></section>
      <aside class="stack"><section class="card"><h2>${who}'s orders</h2><div class="stack" style="gap:10px">${c?.orders.map((o) => html`<div class="order"><b>${o.id}, ${o.restaurant}</b><span>${o.items.join(", ")}</span><span class="muted small">₹${count(o.total_inr)}, ${o.status.replaceAll("_", " ")}, ${day(o.placed_at)}</span></div>`)}</div></section>
      <section class="card"><h2>Refunds</h2>${data.refunds.length ? data.refunds.map((r) => html`<div class="order" style="margin-bottom:10px"><span class="head"><b>${r.order_id}, ₹${count(r.amount_inr)}</b>${states[r.state]}</span><span class="muted small">${r.customer}, ${r.reason.replaceAll("_", " ")}</span>${r.state === "needs_person" ? html`<span class="row"><button class="tiny" data-refund="${r.order_id}" data-yes="1">Approve</button><button class="tiny" data-refund="${r.order_id}">Decline</button></span>` : ""}</div>`) : html`<p class="muted">None yet. Refunds above ₹500 wait here for a person.</p>`}</section></aside></div>`; };
  paint();
  main.onchange = (e) => { if (e.target.id === "who") { who = e.target.value; talk = []; log = []; session = null; paint(); } if (e.target.id === "chaos") broken = e.target.value; };
  main.onclick = (e) => { const b = e.target.closest("button"); if (!b) return; if (b.id === "reset") act(b, async () => { await api("agent/reset", "POST"); data = await api("agent"); talk = []; log = []; session = null; paint(); }, "Fresh orders, no refunds.");
    if (b.dataset.refund) act(b, async () => { await api("refunds/" + b.dataset.refund, "PUT", { approve: !!b.dataset.yes }); data = await api("agent"); paint(); }, "Decided."); };
  main.onsubmit = (e) => { if (e.target.id !== "say") return; e.preventDefault(); const text = new FormData(e.target).get("text").trim(); if (!text) return;
    talk.push({ role: "user", content: text }); log.push({ me: true, text }, { text: "…" }); paint(); $("#say button").disabled = true;
    act(null, async () => { try { const r = await api("agent", "POST", { customer: who, session, messages: talk, chaos: broken ? "fail-provider=" + broken : null }); session = r.session; talk.push({ role: "assistant", content: r.reply }); log.pop(); log.push({ steps: r.steps }, { text: r.reply }); data = await api("agent"); } catch (error) { log.pop(); talk.pop(); throw error; } finally { if (main.isConnected && $("#say")) { paint(); $("#say input").focus({ preventScroll: true }); } } }); };
}

async function tests(main) {
  const [shadow, ab] = await Promise.all([api("shadow"), api("experiments")]);
  main.innerHTML = html`<div class="top"><div><h1>Shadow and A/B</h1><p>Two safe ways to try another model on real traffic. Set them up on a team's route.</p></div></div><div class="stack">
    <section class="card"><h2>A/B tests</h2><p class="muted">Each session stays on one side. Thumbs come from callers, through /v1/feedback.</p>${ab.length ? html`<div class="scroll"><table><tr><th>Test</th><th>Side</th><th>Model</th><th class="num">Requests</th><th class="num">Fell back</th><th class="num">Failed</th><th class="num">Half within</th><th class="num">Per 1,000 calls</th><th class="num">Liked</th><th class="num">Disliked</th></tr>${ab.map((r) => html`<tr><td>${r.test}</td><td>${r.side.toUpperCase()}</td><td>${short(r.model)}</td><td class="num">${count(r.requests)}</td><td class="num">${count(r.fell_back)}</td><td class="num">${share(r.error_rate, 1)}</td><td class="num">${ms(r.p50)}</td><td class="num">${inr(r.inr_per_1000)}</td><td class="num">${count(r.liked)}</td><td class="num">${count(r.disliked)}</td></tr>`)}</table></div>` : html`<p class="empty">No test has traffic yet.</p>`}</section>
    <section class="card"><h2>Shadow traffic</h2><p class="muted">A copy of the request goes to a second model after the caller has the answer. Likeness compares the meaning of both answers, 1 is the same.</p>${shadow.pairs.length ? html`<div class="scroll"><table><tr><th>Route</th><th>Answers callers</th><th>Shadow</th><th class="num">Copies</th><th class="num">Likeness</th><th class="num">Time, now / shadow</th><th class="num">Per 1,000, now / shadow</th></tr>${shadow.pairs.map((p) => html`<tr><td>${p.route}</td><td>${short(p.main_model)}</td><td>${short(p.shadow_model)}</td><td class="num">${count(p.requests)}${p.failed ? `, ${p.failed} failed` : ""}</td><td class="num">${p.likeness?.toFixed(2) ?? "–"}</td><td class="num">${ms(p.main_ms)} / ${ms(p.shadow_ms)}</td><td class="num">${inr(p.main_inr)} / ${inr(p.shadow_inr)}</td></tr>`)}</table></div>` : html`<p class="empty">No shadow traffic yet.</p>`}</section>
    ${shadow.latest.length ? html`<section class="card"><h2>Latest pairs</h2><div class="stack">${shadow.latest.slice(0, 8).map((s) => html`<div><p><b>${s.question}</b> <span class="muted small">likeness ${s.likeness?.toFixed(2) ?? "–"}</span></p><div class="grid two" style="gap:10px;margin-top:6px"><pre>${s.main_answer}</pre><pre>${s.shadow_answer || s.error}</pre></div></div>`)}</div></section>` : ""}</div>`;
}
async function log(main) {
  const all = await api("audit");
  main.innerHTML = html`<div class="top"><div><h1>Change log</h1><p>Every change made on these pages.</p></div></div><section class="card">${all.length ? html`<div class="scroll"><table><tr><th>When</th><th>Who</th><th>What</th></tr>${all.map((a) => html`<tr><td style="white-space:nowrap">${day(a.at)}</td><td>${a.who}</td><td style="overflow-wrap:anywhere">${a.what}</td></tr>`)}</table></div>` : html`<p class="empty">No changes yet.</p>`}</section>`;
}
const VIEWS = { overview, try: tryIt, requests, teams, models, prompts, agent, tests, log };

// ---- the front door and the frame around the pages
function door() {
  app.innerHTML = html`<div class="door"><section class="pitch"><span class="brand"><img src="/icon.svg" alt="">Tomato AI Platform</span><h1>Every AI call goes over one counter.</h1><p>Forty product teams, one gateway. It picks a model, keeps each team inside its budget, takes personal data out, reuses answers it can trust, and carries on when a provider goes down.</p>
      <pre>POST ${location.origin}/v1/chat/completions
Authorization: Bearer YOUR_TEAM_KEY</pre><p class="small">Works with any OpenAI client. <a href="/api/docs">All addresses</a></p></section>
    <section><div class="in stack"><h2>Sign in</h2><form><label>User<select name="user"><option>viewer</option><option>admin</option></select></label><label>Password<input name="password" type="password" autocomplete="current-password" required></label><div class="row"><button class="main">Sign in</button></div></form>
      <p class="muted">This is a demo with made-up teams and orders.</p><div><button id="look">Look around as a viewer</button></div><p class="muted small">Viewers see everything and can try the gateway and the refund agent. The admin login is in the README.</p></div></section></div>`;
  const enter = (user, password) => async () => { role = (await api("login", "POST", { user, password })).role; await draw(); };
  $("form").onsubmit = (e) => { e.preventDefault(); const f = new FormData(e.target); act($("form .main"), enter(f.get("user"), f.get("password"))); };
  $("#look").onclick = (e) => act(e.target, enter("viewer", "just-looking-26"));
}
async function draw() {
  clearInterval(timer); const mine = ++visit;
  if (!role) return door();
  const [page, id] = location.hash.replace(/^#\/?/, "").split("/"), name = VIEWS[page] ? page : "overview";
  if (!$(".shell")) {
    app.innerHTML = html`<div class="shell"><header class="side"><a class="brand" href="#/overview"><img src="/icon.svg" alt="">Tomato</a><nav aria-label="Pages">${PAGES.map(([p, t]) => html`<a href="#/${p}">${t}</a>`)}</nav><div class="who"><span id="role"></span><button class="plain tiny" id="theme">Light or dark</button><button class="plain tiny" id="out">Sign out</button></div></header><main id="main"></main></div>`;
    $("#out").onclick = () => act(null, async () => { await api("logout", "POST"); role = null; app.innerHTML = ""; door(); });
    $("#theme").onclick = () => { const t = document.documentElement.dataset.theme === "dark" ? "light" : "dark"; document.documentElement.dataset.theme = t; localStorage.setItem("theme", t); };
  }
  $("#role").textContent = `Signed in as ${role}`;
  document.querySelectorAll(".side nav a").forEach((a) => { const here = a.hash === "#/" + name; here ? a.setAttribute("aria-current", "page") : a.removeAttribute("aria-current"); if (here && innerWidth <= 800) a.scrollIntoView({ block: "nearest", inline: "center" }); });
  document.title = `${PAGES.find(([p]) => p === name)[1]} · Tomato AI Platform`;
  const old = $("#main"), main = old.cloneNode(false); delete main.dataset.page; old.replaceWith(main); // a fresh element, so handlers of the last page are gone
  main.innerHTML = '<p class="booting" style="padding-top:20vh">Loading…</p>'; scrollTo(0, 0);
  try { await VIEWS[name](main, id); } catch (error) { if (mine === visit && role) main.innerHTML = html`<section class="card empty"><h2>This page did not load</h2><p>${error.message}</p><p style="margin-top:12px"><button onclick="location.reload()">Try again</button></p></section>`; }
}
addEventListener("hashchange", () => { document.querySelectorAll("dialog[open]").forEach((d) => d.remove()); draw(); });
document.documentElement.dataset.theme = localStorage.getItem("theme") || (matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light");
role = await fetch("/api/me").then((r) => r.ok ? r.json() : {}).then((d) => d.role || null).catch(() => null);
draw();
