// Group analytics (monthly dynamics, daily strips, anomaly flags) for devices sharing a name prefix.
function mountGroup(el, { prefix, exclude = "", rules = "", noun = "Лічильник", onData } = {}) {
  el.innerHTML = `
    <div class="tiles" data-r="tiles"></div>
    <div class="panel">
      <div class="phead"><h2>По місяцях</h2><span class="muted" data-r="from"></span></div>
      <div data-r="months" class="gmonths"></div>
    </div>
    <div class="panel">
      <div class="phead"><h2>Поточний місяць по днях</h2><span class="sp"></span>
        <label class="muted"><input type="checkbox" data-r="onlyAnom"> лише з аномаліями</label></div>
      <div class="card"><table class="gtable">
        <thead><tr><th>${esc(noun)}</th><th>Дні місяця</th><th class="num">Місяць, кВт·год</th><th class="num">Прогноз</th><th class="num" data-r="prevh">Мин. міс.</th></tr></thead>
        <tbody data-r="body"><tr><td class="empty" colspan="5">Завантаження…</td></tr></tbody>
      </table></div>
      <details class="rules"><summary>Як читати таблицю і що вважається аномалією</summary><p data-r="note"></p></details>
    </div>`;
  const r = k => el.querySelector(`[data-r="${k}"]`);
  let g = null, onlyAnom = false;

  async function load() {
    try {
      g = await getJSON(`/api/group?prefix=${encodeURIComponent(prefix)}&exclude=${encodeURIComponent(exclude)}&rules=${encodeURIComponent(rules)}`);
    } catch (e) {
      r("body").innerHTML = `<tr><td colspan="5">${notReady(e, load) ? loadingBox(e.message) : errorBox(e.message)}</td></tr>`;
      return;
    }
    draw();
    onData && onData(g);
  }

  function draw() {
    const ds = g.devices;
    const sum = f => ds.reduce((s, d) => s + (f(d) || 0), 0);
    const cur = sum(d => d.month_kwh), fc = sum(d => d.forecast_kwh), prev = sum(d => d.prev_kwh);
    const prevFull = ds.some(d => d.prev_full);
    const anom = ds.filter(d => d.flags.length);
    r("from").textContent = `${ds.length} лічильників · дані з ${new Date(g.data_from).toLocaleDateString("uk-UA")}`;
    r("tiles").innerHTML = [
      ["Спожито цього місяця", `${fmt(cur, 1)}<small> кВт·год</small>`],
      ["Прогноз на місяць", `≈ ${fmt(fc, 0)}<small> кВт·год</small>`],
      [`${monLabel(g.prev_month)}${prevFull ? "" : " (неповний)"}`, `${fmt(prev, 1)}<small> кВт·год</small>`],
      ["З аномаліями", `${anom.length}<small> з ${ds.length}</small>`, anom.length ? "warnv" : "",
        anom.map(d => d.name).join(", ")],
    ].map(([k, v, c, s]) => `<div class="tile ${c || ""}"><div class="k">${k}</div><div class="v">${v}</div>${s ? `<div class="s">${esc(s)}</div>` : ""}</div>`).join("");

    // monthly totals; the current month also shows its forecast as a pale bar
    const W = Math.min(640, r("months").clientWidth || 640), H = 150, B = 18, T = 16;
    const vals = g.months.map(m => ({ m, v: sum(d => d.months[m]), f: m === g.current_month ? fc : null }));
    const max = Math.max(0.1, ...vals.map(x => Math.max(x.v, x.f || 0)));
    const bw = Math.min(64, W / Math.max(vals.length, 1));
    const y = v => T + (H - B - T) * (1 - v / max);
    r("months").innerHTML = `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}">${vals.map((x, i) => {
      const X = i * bw + bw * .15, w = bw * .7;
      return (x.f ? `<rect class="fc" x="${X}" y="${y(x.f)}" width="${w}" height="${H - B - y(x.f)}" rx="2"><title>прогноз ${fmt(x.f, 1)} кВт·год</title></rect>` : "") +
        `<rect class="b" x="${X}" y="${y(x.v)}" width="${w}" height="${Math.max(1, H - B - y(x.v))}" rx="2"><title>${monLabel(x.m)}: ${fmt(x.v, 1)} кВт·год</title></rect>
         <text x="${X + w / 2}" y="${y(Math.max(x.v, x.f || 0)) - 4}" text-anchor="middle">${fmt(x.v, x.v < 10 ? 1 : 0)}</text>
         <text x="${X + w / 2}" y="${H - 4}" text-anchor="middle">${monLabel(x.m)}</text>`;
    }).join("")}</svg>`;

    r("prevh").textContent = monLabel(g.prev_month);
    const rows = [...ds].filter(d => !onlyAnom || d.flags.length)
      .sort((a, b) => (b.flags.length > 0) - (a.flags.length > 0) || (b.forecast_kwh || 0) - (a.forecast_kwh || 0));
    r("body").innerHTML = rows.map(d => {
      const dmax = Math.max(0.01, ...d.days.map(x => x.kwh || 0));
      const strip = d.days.map(x => x.kwh == null
        ? `<i class="na" title="${x.day.slice(8)}.${x.day.slice(5, 7)}: немає даних"></i>`
        : `<i class="${x.spike ? "sp" : ""}" title="${x.day.slice(8)}.${x.day.slice(5, 7)}: ${fmt(x.kwh, 2)} кВт·год${x.base != null ? ` (звично ${fmt(x.base, 2)})` : ""}"><b style="opacity:${(x.kwh / dmax).toFixed(2)}"></b></i>`).join("");
      return `<tr class="${d.flags.length ? "anom" : ""}">
        <td class="name">${esc(d.name)}</td>
        <td><div class="strip">${strip}</div>${d.flags.length ? `<div class="flags">${d.flags.map(f => `<div>${esc(f.text)}</div>`).join("")}</div>` : ""}</td>
        <td class="num">${fmt(d.month_kwh, 2)}</td>
        <td class="num">${d.forecast_kwh == null ? "—" : "≈ " + fmt(d.forecast_kwh, 1)}</td>
        <td class="num">${d.prev_kwh == null ? "—" : fmt(d.prev_kwh, 2)}${d.prev_full || d.prev_kwh == null ? "" : '<div class="sub">неповний</div>'}</td>
      </tr>`;
    }).join("") || `<tr><td class="empty" colspan="5">${onlyAnom ? "Аномалій немає" : "Немає лічильників"}</td></tr>`;
    const R = g.rules, on = new Set(R.enabled);
    const texts = {
      spike: `день більше ніж у ${R.spike_factor}× за звичний (медіана попередніх днів) і на ${R.spike_min_kwh}+ кВт·год`,
      night: `понад ${R.night_w} Вт уночі (00–06) ${R.night_nights} ночі поспіль`,
      month: `прогноз місяця у ${R.month_factor}× більше за минулий`,
      peer: `прогноз у ${R.peer_factor}× більше за типовий у групі`,
    };
    r("note").textContent =
      `Смужка — кВт·год за кожен день місяця: яскравіше = більше (у масштабі самого лічильника), червона рамка — стрибок. ` +
      `Аномалії: ${Object.keys(texts).filter(k => on.has(k)).map(k => texts[k]).join("; ")}. ` +
      `Прогноз = споживання з початку місяця / частка місяця, що минула.`;
  }

  r("onlyAnom").addEventListener("change", e => { onlyAnom = e.target.checked; g && draw(); });
  let t;
  window.addEventListener("resize", () => { clearTimeout(t); t = setTimeout(() => g && draw(), 150); });
  every(load, REFRESH_MS * 5);
  return { reload: load };
}
