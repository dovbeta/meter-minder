// Shared helpers + top navigation for all pages.
const REFRESH_MS = 60_000;

const nf = (d) => new Intl.NumberFormat("uk-UA", { maximumFractionDigits: d, minimumFractionDigits: d });
const fmt = (v, d = 0) => v == null ? "—" : nf(d).format(v);
const esc = (s) => String(s ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
const kw = w => w == null ? "—" : Math.abs(w) >= 1000 ? `${fmt(w / 1000, 2)} кВт` : `${fmt(w, Math.abs(w) < 10 ? 1 : 0)} Вт`;
const dt = (t) => t ? new Date(t * 1000).toLocaleString("uk-UA", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }) : "—";
const hm = (t) => new Date(t * 1000).toLocaleTimeString("uk-UA", { hour: "2-digit", minute: "2-digit" });
const ago = (t) => {
  if (!t) return "—";
  const s = Math.max(0, Date.now() / 1000 - t);
  if (s < 90) return "щойно";
  if (s < 3600) return Math.round(s / 60) + " хв тому";
  if (s < 86400) return Math.round(s / 3600) + " год тому";
  return dt(t);
};
const localYm = (d = new Date()) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}`;
const MONTHS = ["січень", "лютий", "березень", "квітень", "травень", "червень", "липень", "серпень", "вересень", "жовтень", "листопад", "грудень"];
const MON = ["січ", "лют", "бер", "кві", "тра", "чер", "лип", "сер", "вер", "жов", "лис", "гру"];
const monLabel = ym => `${MON[Number(ym.slice(5)) - 1]} ${ym.slice(2, 4)}`;
const $ = (id) => document.getElementById(id);

async function getJSON(url, opts) {
  const r = await fetch(url, opts);
  if (r.status === 401) {  // session expired: back to the login page, then return here
    location.href = "/login?next=" + encodeURIComponent(location.pathname);
    throw new Error("Потрібен вхід");
  }
  const j = await r.json();
  if (!r.ok) throw Object.assign(new Error(j.error || r.statusText), { loading: !!j.loading });
  return j;
}

// Server is still doing its first poll: show a neutral note and retry shortly instead of an error.
function notReady(e, retry) {
  if (!e.loading) return false;
  setTimeout(retry, 5000);
  return true;
}
const loadingBox = (msg) => `<div class="muted">${esc(msg)}</div>`;

// Runs fn now and then periodically while the tab is visible (and once when it becomes visible again).
function every(fn, ms) {
  fn();
  setInterval(() => { if (!document.hidden) fn(); }, ms);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) fn(); });
}

function errorBox(msg) { return `<div class="err">${esc(msg)}</div>`; }

// Line chart of [[ts, v1, v2...], ...]; series k=1.. drawn as separate paths, nulls break the line.
function lineChart(pts, { height = 120, series = [1], classes = [""] } = {}) {
  const ok = pts.filter(p => series.some(k => p[k] != null));
  if (ok.length < 2) return `<div class="muted">Історія ще збирається — графік з’явиться після кількох опитувань.</div>`;
  const W = 600, H = height, t0 = pts[0][0], t1 = pts[pts.length - 1][0];
  const max = Math.max(1, ...ok.flatMap(p => series.map(k => p[k] || 0)));
  const x = t => (t - t0) / Math.max(1, t1 - t0) * W, y = v => H - Math.max(0, v) / max * (H - 6);
  const paths = series.map((k, n) => {
    let d = "", pen = false;
    for (const p of pts) {
      if (p[k] == null) { pen = false; continue; }
      d += `${pen ? "L" : "M"}${x(p[0]).toFixed(1)},${y(p[k]).toFixed(1)}`; pen = true;
    }
    return `<path class="${classes[n] || ""}" d="${d}"/>`;
  }).join("");
  return `<svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" class="spark" style="height:${H}px">${paths}</svg>
    <div class="axis"><span>${hm(t0)}</span><span>макс ${kw(max)}</span><span>${hm(t1)}</span></div>`;
}

const PAGES = [["/", "Огляд"], ["/inverters", "Інвертори"], ["/komory", "Комори"], ["/pidvaly", "Підвали"]];
(function renderNav() {
  const cur = location.pathname.replace(/\.html$/, "").replace(/^\/index$/, "/") || "/";
  document.body.insertAdjacentHTML("afterbegin", `<nav class="topnav"><div class="navin">
    <a class="brand" href="/"><img src="/favicon.svg" alt=""><span>Meter Minder</span></a>
    <div class="tabs">${PAGES.map(([h, t]) => `<a href="${h}" class="${cur === h ? "on" : ""}">${t}</a>`).join("")}</div>
    <span class="sp"></span>
    <span class="who" id="who"></span>
  </div></nav>`);
})();

// Current user ({login, role}); pages use it to hide admin-only actions.
const ME = getJSON("/api/me").then(u => {
  $("who").innerHTML = `<span class="muted">${esc(u.login)}</span> <button id="logout" class="link">Вийти</button>`;
  $("logout").addEventListener("click", async () => {
    await fetch("/api/logout", { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" });
    location.href = "/login";
  });
  return u;
}).catch(() => ({ login: null, role: "viewer" }));
