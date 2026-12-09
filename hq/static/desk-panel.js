// Campaign Desk: paste a bounty, see every job, one Needs Me list, preview/approve/copy/open, results per campaign.
// Same service as chat and the Scout inbox (POST /api/desk/intake). Nothing posts or submits from here.
(function () {
  const root = document.getElementById("desk");
  if (!root) return;
  const BASE = window.DESK_API_BASE || "";
  const css = `
    #desk { padding:0 22px 4px; position:relative; z-index:1; }
    #desk h2 { display:flex; gap:10px; align-items:center; flex-wrap:wrap; } #desk h3 { margin:14px 0 6px; font-size:15px; }
    #desk .dcard { border:1px solid var(--line,#2a3342); border-radius:14px; padding:12px 14px; margin:8px 0; background:rgba(255,255,255,.03); }
    #desk .dgrid { display:grid; gap:8px; } #desk .row { display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
    #desk .tag { font-size:12px; padding:2px 8px; border-radius:999px; border:1px solid var(--line,#2a3342); }
    #desk .warn { color:#ffb347; } #desk .bad { color:#ff6b6b; } #desk .ok { color:#2dd4bf; }
    #desk video { max-width:220px; border-radius:10px; background:#000; } #desk table { width:100%; border-collapse:collapse; font-size:13px; }
    #desk td, #desk th { text-align:left; padding:4px 8px; border-top:1px solid var(--line,#2a3342); }
    #desk textarea, #desk input { width:100%; box-sizing:border-box; }
    @media (max-width:900px) { #desk { padding:0 14px 4px; } }`;
  document.head.insertAdjacentHTML("beforeend", `<style>${css}</style>`);
  const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;"}[c]));
  const post = (path, body) => fetch(BASE + "/api/desk" + path, {method: "POST", headers: {"Content-Type": "application/json", "X-HQ": "1"}, body: JSON.stringify(body || {})})
    .then(async r => { const j = await r.json().catch(() => ({})); if (!r.ok) throw new Error(j.detail || j.error || "Something went wrong"); return j; });
  let data = null, open = null, detail = null, msg = "", draft = "";

  const left = h => h == null ? "no deadline" : h <= 0 ? `<b class="bad">overdue</b>` : h < 24 ? `<b class="warn">${h.toFixed(0)} h left</b>` : `${(h / 24).toFixed(1)} d left`;
  const money = n => "$" + (n || 0).toFixed(2);

  function needRow(n) {
    const act = n.kind === "membership" ? `<button data-act="joined" data-job="${n.job_id}">I joined it</button>`
      : n.kind === "submit" ? `<a href="${esc(n.link || "#")}" target="_blank" rel="noopener">Open bounty</a>`
      : n.path ? `<span class="muted">${esc(n.path)}</span>` : "";
    return `<div class="dcard"><div><b>${esc(n.campaign)}</b>${n.bounty ? " · " + esc(n.bounty) : ""} <span class="muted">· ${n.handle ? esc(n.handle) : "no handle yet"} · ${left(n.hours_left)}</span></div>
      <div>${esc(n.text)}</div><div class="row">${act}${n.link ? `<a href="${esc(n.link)}" target="_blank" rel="noopener">Open link</a>` : ""}
      <button class="ghost" data-open="${n.job_id}">Details</button></div></div>`;
  }
  function jobRow(j) {
    return `<tr><td>#${j.id}</td><td><b>${esc(j.campaign)}</b><div class="muted">${esc(j.bounty || "")}</div></td><td>${esc(j.handle || "—")}</td>
      <td>${left(j.hours_left)}<div class="muted">${j.deadline ? esc(j.deadline.slice(0, 16).replace("T", " ")) + " UTC" : ""}</div></td>
      <td>${esc(j.next_action)}<div class="muted">rev ${j.rev} · ${esc(j.stage)}</div></td><td><button class="ghost" data-open="${j.id}">Open</button></td></tr>`;
  }
  function renderDetail(d) {
    const b = d.revision.brief.fields, j = d.job;
    const rules = Object.entries(b).filter(([, f]) => f.known).map(([k, f]) => `<tr><td>${esc(k)}</td><td>${esc(JSON.stringify(f.value))}</td><td class="muted">${esc(f.quote || "")}</td></tr>`).join("");
    const unknown = d.revision.brief.unknowns.map(esc).join(", ");
    const renders = d.renders.map(x => {
      const p = x.delivered_path;
      return `<div class="dcard"><div class="row"><b>${esc(x.platform)}</b> <span class="tag">${esc(x.status)}</span> <span class="muted">rev ${x.brief_rev}${x.render_seconds ? ` · rendered in ${x.render_seconds.toFixed(1)} s` : ""}</span></div>
        ${x.path && x.status !== "stale" ? `<video controls preload="metadata" src="${BASE}/api/desk/render/${x.id}/video"></video>` : ""}
        ${x.qc ? `<div class="${x.qc.ok ? "ok" : "bad"}">${x.qc.ok ? "Checks passed" : "Checks failed"}${(x.qc.defects || []).map(f => `<div class="muted">${f.t != null ? f.t + " s: " : ""}${esc(f.what)}</div>`).join("")}${(x.qc.needs_human || []).map(h => `<div class="warn">Look at: ${esc(h)}</div>`).join("")}</div>` : ""}
        <div class="row">
          ${x.status === "rendered" && x.qc && x.qc.ok ? `<button data-approve="${x.id}" data-sha="${x.sha256}">Approve this file</button>` : ""}
          ${p ? `<button class="ghost" data-folder="${x.id}">Open Folder</button><button class="ghost" data-caption="${x.id}">Copy Caption</button>` : ""}
          ${p ? `<input data-posturl="${x.id}" placeholder="Paste the public post URL after you publish" style="max-width:340px"><button data-post="${x.id}">Save post URL</button>` : ""}
        </div></div>`;
    }).join("") || `<div class="muted">No edits yet.</div>`;
    const assets = d.rights.assets.map(a => `<tr><td>${esc(a.name)}</td><td>${esc(a.kind)}</td><td class="${a.rights === "cleared" ? "ok" : "warn"}">${esc(a.rights)}</td><td class="muted">${esc(a.evidence || "")}</td>
      <td>${a.rights !== "cleared" ? `<input data-grantnote="${a.id}" placeholder="Where does permission come from?"><button data-grant="${a.id}">Allow</button>` : ""}</td></tr>`).join("");
    const holds = d.rights.holds.map(h => `<div class="dcard bad"><b>Held:</b> ${esc(h.text)} <input data-holdnote="${esc(h.code)}" placeholder="Why it is OK (sponsor's answer)"><button data-release="${esc(h.code)}">Release</button></div>`).join("");
    const posts = d.posts.map(p => `<tr><td>${esc(p.url)}</td><td>${esc(p.state)}</td><td>${p.submit_by ? esc(p.submit_by.slice(0, 16).replace("T", " ")) + " UTC" : ""}</td>
      <td><button data-submitted="${j.id}" data-render="${p.render_id ?? ""}">I submitted it</button></td></tr>`).join("");
    return `<div class="dcard"><div class="row"><b>#${j.id} ${esc(j.campaign || j.title)}</b><span class="tag">${esc(j.stage)}</span><span class="tag">membership: ${esc(j.membership)}</span>
        <button class="ghost" data-close>Close</button></div>
      ${d.revision.changes.length ? `<div class="warn">Revision ${d.revision.rev} changed: ${d.revision.changes.map(c => esc(c.field)).join(", ")}</div>` : ""}
      ${holds}
      <h3>Rights, checked separately</h3><div class="muted">Membership: ${esc(d.rights.membership)} · Accounts: ${d.rights.accounts.eligible.length} eligible${d.rights.accounts.ineligible.length ? ", " + d.rights.accounts.ineligible.map(i => esc(i.account.handle) + " (" + esc(i.reasons.join("; ")) + ")").join("; ") : ""}</div>
      <table><tr><th>Asset</th><th>Kind</th><th>Permission</th><th>Evidence</th><th></th></tr>${assets || `<tr><td colspan="5" class="muted">No files yet</td></tr>`}</table>
      <h3>Edits</h3>${renders}
      ${posts ? `<h3>Posts</h3><table>${posts}</table>` : ""}
      <h3>The brief (original wording) ${unknown ? `<span class="muted">unknown: ${unknown}</span>` : ""}</h3><table>${rules}</table>
      <div class="row" style="margin-top:8px"><input data-minutes placeholder="Minutes you spent on this" style="max-width:200px"><button data-logmin="${j.id}">Log minutes</button><button class="ghost" data-advance="${j.id}">Nudge desk</button></div></div>`;
  }
  function render() {
    const needs = data.needs.map(needRow).join("") || `<div class="muted">Nothing needs you right now.</div>`;
    const jobs = data.jobs.length ? `<table><tr><th>Job</th><th>Campaign · bounty</th><th>Handle</th><th>Deadline</th><th>Next action</th><th></th></tr>${data.jobs.map(jobRow).join("")}</table>` : `<div class="muted">No campaign jobs yet. Paste a bounty above.</div>`;
    const stats = data.stats.length ? `<table><tr><th>Campaign</th><th>Approved</th><th>Posted</th><th>Owner min</th><th>Render s</th><th>Est.</th><th>Paid</th><th>$/owner hr</th></tr>${data.stats.map(s =>
      `<tr><td>${esc(s.campaign)}</td><td>${s.approved_clips}</td><td>${s.posts}</td><td>${s.owner_minutes_logged ? s.owner_minutes : "not logged"}</td><td>${s.render_seconds}</td><td>${money(s.estimated_usd)}</td><td>${money(s.paid_usd)}</td><td>${s.usd_per_owner_hour ?? "—"}</td></tr>`).join("")}</table>` : "";
    root.innerHTML = `<section><h2>🎬 Campaign Desk <span class="muted">paste a bounty link or the company's instructions</span></h2>
      <textarea id="desktext" rows="3" placeholder="Paste a campaign link, or the brief, rules and assets text. Clipping.net links are saved as bookmarks only.">${esc(draft)}</textarea>
      <div class="row"><button id="deskgo">Start campaign</button>${msg ? `<span class="muted">${esc(msg)}</span>` : ""}</div>
      <h3>Needs me (${data.needs.length})</h3>${needs}<h3>Jobs</h3>${jobs}${stats ? `<h3>Results by campaign</h3>${stats}` : ""}
      <div id="deskdetail">${detail ? renderDetail(detail) : ""}</div></section>`;
    wire();
  }
  function wire() {
    const $ = s => root.querySelectorAll(s);
    const run = async (fn) => { try { const r = await fn(); msg = r.message || "Done"; } catch (e) { msg = e.message; } await load(); };
    root.querySelector("#desktext").oninput = e => { draft = e.target.value; };
    root.querySelector("#deskgo").onclick = () => run(async () => { const t = draft; const r = await post("/intake", {text: t}); draft = ""; open = r.job_id; return r; });
    $("[data-open]").forEach(b => b.onclick = () => { open = +b.dataset.open; load(); });
    $("[data-close]").forEach(b => b.onclick = () => { open = null; detail = null; render(); });
    $("[data-act='joined']").forEach(b => b.onclick = () => run(() => post(`/job/${b.dataset.job}/membership`, {state: "joined"})));
    $("[data-approve]").forEach(b => b.onclick = () => run(() => post(`/render/${b.dataset.approve}/approve`, {sha256: b.dataset.sha, reviewer: "Steven"})));
    $("[data-grant]").forEach(b => b.onclick = () => run(() => post(`/asset/${b.dataset.grant}/grant`, {evidence: root.querySelector(`[data-grantnote="${b.dataset.grant}"]`).value})));
    $("[data-release]").forEach(b => b.onclick = () => run(() => post(`/job/${open}/hold/release`, {code: b.dataset.release, note: root.querySelector(`[data-holdnote="${b.dataset.release}"]`).value})));
    $("[data-folder]").forEach(b => b.onclick = () => run(() => post(`/render/${b.dataset.folder}/open-folder`)));
    $("[data-caption]").forEach(b => b.onclick = async () => {
      try { const c = await (await fetch(`${BASE}/api/desk/render/${b.dataset.caption}/card`)).json(); await navigator.clipboard.writeText(c.caption); b.textContent = "Copied"; } catch { b.textContent = "Copy failed"; }
    });
    $("[data-post]").forEach(b => b.onclick = () => run(() => post(`/render/${b.dataset.post}/posted`, {url: root.querySelector(`[data-posturl="${b.dataset.post}"]`).value})));
    $("[data-submitted]").forEach(b => b.onclick = () => run(() => post(`/job/${b.dataset.submitted}/submitted`, {render_id: b.dataset.render ? +b.dataset.render : null})));
    $("[data-logmin]").forEach(b => b.onclick = () => run(() => post(`/job/${b.dataset.logmin}/minutes`, {minutes: parseFloat(root.querySelector("[data-minutes]").value)})));
    $("[data-advance]").forEach(b => b.onclick = () => run(() => post(`/job/${b.dataset.advance}/advance`)));
  }
  async function load() {
    try {
      data = await (await fetch(BASE + "/api/desk/board")).json();
      detail = open ? await (await fetch(`${BASE}/api/desk/job/${open}`)).json() : null;
      if (!document.activeElement || !root.contains(document.activeElement) || document.activeElement.tagName === "BUTTON") render();
    } catch { /* try again next time */ }
  }
  load();
  setInterval(load, 15000);
})();
