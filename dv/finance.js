// await dv.view("Finance/_view/finance", { dataPath: "Finance/_data/finance.json" })
// A Dataview view: copy this file into the vault (<output>/_view/finance.js is where the
// dashboard note looks unless FINANCE_VIEW says otherwise). The generated 💰 Finance note calls it.
// 💰 Finance dashboard over <output>/_data/finance.json (aggregates only, written by
// `finance render`): KPI tiles, alerts, a net-worth sparkline, meters (month,
// contributions, tax reserve, 529), tables and lists. Data strings are untrusted (bank and
// merchant text), so every node is built with createEl/createDiv/createSpan/createElementNS and
// textContent, never innerHTML or markdown. Colors are theme variables: data marks use
// --color-blue (red stays reserved for status), stepped into the dark-mode lightness
// band; status always pairs a glyph with a word.
// The cards reuse the class names dv-chart-card, dv-chart-title and dv-empty; the :where() rules below
// are zero-specificity defaults, so a CSS snippet that styles those classes takes over.
let D;
try {
  D = JSON.parse(await dv.io.load(input?.dataPath || "Finance/_data/finance.json"));
  if (!D || typeof D !== "object" || Array.isArray(D)) throw new Error("no data");
} catch (e) {
  dv.el("div", "No finance data yet — run `finance render`.", { cls: "dv-empty" });
  return;
}
const CSS = `
.fin-dash{--fin-bg:var(--dash-card,var(--background-secondary));--fin-accent:var(--color-blue);--fin-good:var(--color-green);
 --fin-warn:var(--color-yellow);--fin-crit:var(--color-red);--fin-muted:var(--text-faint);
 --fin-up:color-mix(in srgb,var(--color-green) 45%,var(--text-normal));--fin-down:color-mix(in srgb,var(--color-red) 45%,var(--text-normal))}
@supports (color:oklch(from red l c h)){.theme-dark .fin-dash{--fin-accent:oklch(from var(--color-blue) 0.66 max(c,0.12) h)}}
.fin-dash .fin-head{text-align:center;color:var(--text-muted);font-size:.9em;margin:.2em 0 .9em}
.fin-dash .fin-kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,9.5rem),1fr));gap:10px;margin-bottom:12px}
.fin-dash .fin-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,21rem),1fr));gap:12px;align-items:start;margin-bottom:12px}
:where(.fin-dash .dv-chart-card){background:var(--fin-bg);border-radius:var(--dash-radius,12px);padding:10px 14px 8px}
:where(.fin-dash .dv-chart-title){font-size:.82em;color:var(--text-muted);text-transform:uppercase;letter-spacing:.05em;margin-bottom:4px}
:where(.fin-dash .dv-empty){color:var(--text-faint);font-style:italic;padding:6px 0}
.fin-dash .dv-chart-card{margin:0 0 12px}.fin-dash .fin-grid>.dv-chart-card{margin:0}
.fin-dash .fin-tile{background:var(--fin-bg);border-radius:var(--dash-radius,12px);padding:10px 14px}
.fin-dash .fin-label{font-size:.78em;color:var(--text-muted);text-transform:uppercase;letter-spacing:.05em}
.fin-dash .fin-value{font-size:1.5em;font-weight:600;line-height:1.3;color:var(--text-normal)}
.fin-dash .fin-sub{font-size:.85em;color:var(--text-muted);margin-top:2px}
.fin-dash .fin-up{color:var(--fin-up)}.fin-dash .fin-down{color:var(--fin-down)}
.fin-dash .fin-ico{color:var(--fin-c);margin-right:4px}
.fin-dash .fin-meter{margin:8px 0 12px;max-width:40rem}
.fin-dash .fin-row{display:flex;flex-wrap:wrap;justify-content:space-between;gap:0 10px;font-size:.92em}
.fin-dash .fin-row>:last-child{margin-left:auto;color:var(--text-muted);font-variant-numeric:tabular-nums;white-space:nowrap}
.fin-dash .fin-track{position:relative;height:8px;margin-top:4px;border-radius:4px;background:color-mix(in srgb,var(--fin-c) 22%,var(--fin-bg))}
.fin-dash .fin-fill{position:absolute;top:0;bottom:0;left:0;border-radius:4px;background:var(--fin-c)}
.fin-dash .fin-tick{position:absolute;top:-3px;bottom:-3px;width:2px;margin-left:-1px;border-radius:1px;background:var(--text-normal)}
.fin-dash .fin-scroll{overflow-x:auto}
.fin-dash table.table-view-table :is(td,th).fin-num{text-align:right !important;font-variant-numeric:tabular-nums;white-space:nowrap}
.fin-dash .fin-spark{position:relative;height:72px;margin:8px 0 4px;touch-action:pan-y;outline:none}
.fin-dash .fin-spark:focus-visible{box-shadow:0 0 0 2px var(--background-modifier-border-focus);border-radius:4px}
.fin-dash .fin-spark svg{display:block;width:100%;height:100%;overflow:visible}
.fin-dash .fin-dot{position:absolute;width:8px;height:8px;margin:-4px 0 0 -4px;border-radius:50%;background:var(--fin-accent);box-shadow:0 0 0 2px var(--fin-bg);pointer-events:none}
.fin-dash .fin-xh{position:absolute;top:0;bottom:0;width:1px;background:var(--text-faint);pointer-events:none}
.fin-dash .fin-tip{position:absolute;top:-4px;background:var(--background-primary);border:1px solid var(--background-modifier-border);border-radius:6px;padding:2px 8px;font-size:.82em;white-space:nowrap;pointer-events:none;z-index:2}
.fin-dash .fin-tip b{color:var(--text-normal)}.fin-dash .fin-tip span{color:var(--text-muted);margin-left:6px}
.fin-dash .fin-ends{display:flex;justify-content:space-between;gap:8px;font-size:.8em;color:var(--text-muted)}
.fin-dash .fin-list{margin:4px 0;padding-left:1.4em}.fin-dash ul.fin-list{list-style:none;padding-left:0}.fin-dash .fin-list li{margin:4px 0}
.fin-dash details>summary{cursor:pointer;color:var(--text-muted);font-size:.82em;margin-top:4px}
.fin-dash .callout{margin:0 0 8px}.fin-dash .fin-foot{color:var(--text-muted);font-size:.85em;margin:4px 0}
@media (max-width:480px){.fin-dash .fin-value{font-size:1.25em}.fin-dash .fin-ends .fin-mid{display:none}}`;

const { DateTime } = dv.luxon;
const NS = "http://www.w3.org/2000/svg";
const A = v => (Array.isArray(v) ? v.filter(x => x !== null && x !== undefined) : []);
const N = v => (v === null || v === undefined || v === "" || !Number.isFinite(Number(v)) ? null : Number(v));
const FMT = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" });
const usd = c => (N(c) === null ? "—" : FMT.format(N(c) / 100));
const sgn = c => (N(c) === null ? "—" : (N(c) > 0 ? "+" : "") + usd(c));
const pct = x => (N(x) === null ? "—" : `${Math.round(N(x) * 100)}%`);
const asOf = DateTime.fromISO(String(D.as_of ?? ""));
const day = s => {
  const d = DateTime.fromISO(String(s ?? ""));
  return !s ? "—" : !d.isValid ? String(s) : d.toFormat(asOf.isValid && d.year !== asOf.year ? "LLL d, yyyy" : "LLL d");
};
const str = v => (v === null || v === undefined ? "" : String(v));
const join = (...xs) => xs.filter(x => x !== null && x !== undefined && x !== "" && x !== false).join(" · ");

const root = dv.container.createDiv({ cls: "fin-dash" });
root.createEl("style", { text: CSS });
const tone = (el, t) => { el.style.setProperty("--fin-c", `var(--fin-${t})`); return el; };
const ico = (p, g, t) => tone(p.createSpan({ cls: "fin-ico", text: g }), t);
const status = (p, [g, t, w], rest) => { ico(p, g, t); p.createSpan({ text: join(w, rest) }); };
const card = (p, title) => { const c = p.createDiv({ cls: "dv-chart-card" }); c.createDiv({ cls: "dv-chart-title", text: str(title) }); return c; };
const sec = (name, fn) => {
  try { fn(); } catch (e) {
    console.error("finance view:", name, e);
    root.createDiv({ cls: "dv-empty", text: `${name}: could not render (see the console)` });
  }
};
const table = (p, heads, rows, num = []) => {
  const t = p.createDiv({ cls: "fin-scroll" }).createEl("table", { cls: "table-view-table" });
  const hr = t.createEl("thead").createEl("tr");
  heads.forEach((h, i) => hr.createEl("th", { text: h, cls: num.includes(i) ? "fin-num" : undefined }));
  const tb = t.createEl("tbody");
  for (const r of rows) {
    const tr = tb.createEl("tr");
    r.forEach((v, i) => {
      const td = tr.createEl("td", { cls: num.includes(i) ? "fin-num" : undefined });
      if (typeof v === "function") v(td); else td.textContent = v === null || v === undefined || v === "" ? "—" : String(v);
    });
  }
  return t;
};
// meter: the fill carries the state (accent → warn → crit), the track is a lighter step of the same hue
const meter = (p, { label, value, max, text, note, t = "accent", tick }) => {
  const m = p.createDiv({ cls: "fin-meter" }), r = m.createDiv({ cls: "fin-row" });
  r.createSpan({ text: str(label) });
  r.createSpan({ text: str(text) });
  const v = N(value) ?? 0, mx = N(max), tr = tone(m.createDiv({ cls: "fin-track" }), t);
  const aria = { role: "meter", "aria-label": label, "aria-valuemin": "0", "aria-valuemax": String(mx ?? 0), "aria-valuenow": String(v), "aria-valuetext": text };
  for (const [k, x] of Object.entries(aria)) tr.setAttribute(k, x);
  tr.title = `${label}: ${text}`;
  if (mx > 0) {
    const f = tr.createDiv({ cls: "fin-fill" });
    f.style.width = `${Math.max(0, Math.min(100, (v / mx) * 100))}%`;
    if (v > 0) f.style.minWidth = "3px";
    if (N(tick) !== null) tr.createDiv({ cls: "fin-tick" }).style.left = `${Math.max(0, Math.min(100, (N(tick) / mx) * 100))}%`;
  }
  if (typeof note === "function") note(m.createDiv({ cls: "fin-sub" }));
  else if (note) m.createDiv({ cls: "fin-sub", text: note });
  return m;
};

sec("Header", () => {
  const h = root.createDiv({ cls: "fin-head" });
  h.createSpan({ text: asOf.isValid ? `As of ${asOf.toFormat("cccc, LLLL d, yyyy")}` : "As of an unknown date" });
  const age = asOf.isValid ? Math.round(DateTime.now().startOf("day").diff(asOf.startOf("day"), "days").days) : 0;
  if (age >= 2) { h.createSpan({ text: " · " }); status(h, ["⚠", "warn", `${age} days old`], "no render since then"); }
});

sec("Summary", () => {
  const k = D.kpi ?? {}, ck = D.checking, cd = D.card, row = root.createDiv({ cls: "fin-kpis" });
  const tile = (label, value, delta, ...subs) => {
    const t = row.createDiv({ cls: "fin-tile" });
    t.createDiv({ cls: "fin-label", text: label });
    t.createDiv({ cls: "fin-value", text: value });
    const d = N(delta);
    if (d !== null) t.createDiv({ cls: `fin-sub ${d > 0 ? "fin-up" : d < 0 ? "fin-down" : ""}`, text: d ? `${d > 0 ? "▲" : "▼"} ${usd(Math.abs(d))} since yesterday` : "no change since yesterday" });
    for (const s of subs) if (typeof s === "function") s(t.createDiv({ cls: "fin-sub" })); else if (s) t.createDiv({ cls: "fin-sub", text: s });
  };
  tile("Net worth (yours)", usd(k.networth_yours_cents), k.networth_delta_1d_cents,
    N(k.networth_commingled_cents) ? `${usd(k.networth_commingled_cents)} commingled, not counted` : null);
  tile("Cash", usd(k.cash_cents), null, ck ? `Checking ${usd(ck.cents)} · floor ${usd(ck.floor_cents)}` : null,
    ck?.below_floor ? el => status(el, ["⚠", "warn", "Checking below the floor"]) : null);
  tile("Card statement", cd ? usd(cd.statement_cents) : "—", null,
    cd ? join(N(cd.utilization) !== null && `${pct(cd.utilization)} of the limit`, cd.due_date && `due ${day(cd.due_date)}`) : "No statement yet",
    cd?.paid_in_full === true ? el => status(el, ["✓", "good", "Paid in full"]) : null);
  tile("Investments", usd(k.investments_cents), k.investments_delta_1d_cents,
    N(k.investments_commingled_cents) ? `incl. ${usd(k.investments_commingled_cents)} commingled` : null);
  const n = N(k.receivables_open_count) ?? 0;
  tile("Open receivables", usd(k.receivables_open_cents), null, `${n} open invoice${n === 1 ? "" : "s"}`);
});

sec("Alerts", () => {
  const SEV = { crit: ["danger", "⛔", "Critical"], warn: ["warning", "⚠", "Warning"], info: ["info", "ℹ", "Info"] }, O = { crit: 0, warn: 1, info: 2 };
  for (const a of [...A(D.alerts)].sort((x, y) => (O[x.severity] ?? 3) - (O[y.severity] ?? 3))) {
    const [kind, glyph, word] = SEV[a.severity] ?? SEV.info;
    const c = root.createDiv({ cls: "callout" });
    c.setAttribute("data-callout", kind);
    const t = c.createDiv({ cls: "callout-title" });
    t.createDiv({ cls: "callout-icon", text: glyph });
    t.createDiv({ cls: "callout-title-inner", text: `${word}: ${a.title ?? ""}` });
    if (a.detail) c.createDiv({ cls: "callout-content" }).createEl("p", { text: String(a.detail) });
  }
});

sec("Net worth", () => {
  const pts = A(D.networth?.series).map(p => ({ d: DateTime.fromISO(String(A(p)[0] ?? "")), c: N(A(p)[1]) }))
    .filter(p => p.d.isValid && p.c !== null).sort((a, b) => a.d - b.d);
  const c = card(root, pts.length > 1 ? `Net worth (yours) · last ${Math.round(pts.at(-1).d.diff(pts[0].d, "days").days)} days` : "Net worth (yours)");
  if (!pts.length) { c.createDiv({ cls: "dv-empty", text: "No history yet." }); return; }
  const first = pts[0], last = pts.at(-1), t0 = first.d.toMillis(), span = last.d.toMillis() - t0 || 1, cs = pts.map(p => p.c);
  const lo0 = Math.min(...cs), hi0 = Math.max(...cs), pad = (hi0 - lo0) * 0.12 || 100, lo = lo0 - pad, hi = hi0 + pad;
  const xs = pts.map(p => (pts.length === 1 ? 100 : ((p.d.toMillis() - t0) / span) * 100)), ys = cs.map(v => (1 - (v - lo) / (hi - lo)) * 100);
  const box = c.createDiv({ cls: "fin-spark" });
  box.tabIndex = 0;
  box.setAttribute("role", "img");
  box.setAttribute("aria-label", `Net worth (yours): ${usd(first.c)} on ${day(first.d.toISODate())}, ${usd(last.c)} on ${day(last.d.toISODate())}. Arrow keys step through the days.`);
  const svg = box.appendChild(document.createElementNS(NS, "svg"));
  for (const [k, v] of [["viewBox", "0 0 100 100"], ["preserveAspectRatio", "none"], ["aria-hidden", "true"]]) svg.setAttribute(k, v);
  const path = (d, attrs) => {
    const e = svg.appendChild(document.createElementNS(NS, "path"));
    e.setAttribute("d", d);
    for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  };
  const line = xs.map((x, i) => `${i ? "L" : "M"}${x.toFixed(2)} ${ys[i].toFixed(2)}`).join(" ");
  if (pts.length > 1) {
    path(`${line} L${xs.at(-1).toFixed(2)} 100 L${xs[0].toFixed(2)} 100 Z`, { fill: "var(--fin-accent)", "fill-opacity": "0.1", stroke: "none" });
    path(line, { fill: "none", stroke: "var(--fin-accent)", "stroke-width": "2", "stroke-linejoin": "round", "stroke-linecap": "round", "vector-effect": "non-scaling-stroke" });
  }
  // dots, crosshair and tooltip are HTML on top of the stretched SVG, so they keep their shape
  const place = (el, i) => { el.style.left = `${xs[i]}%`; el.style.top = `${ys[i]}%`; return el; };
  place(box.createDiv({ cls: "fin-dot" }), pts.length - 1);
  const xh = box.createDiv({ cls: "fin-xh" }), hv = box.createDiv({ cls: "fin-dot" }), tip = box.createDiv({ cls: "fin-tip" });
  const tv = tip.createEl("b"), td = tip.createSpan();
  const vis = on => { for (const e of [xh, hv, tip]) e.style.display = on ? "" : "none"; };
  let cur = pts.length - 1, raf = 0, px = 0;
  const show = i => {
    cur = Math.max(0, Math.min(pts.length - 1, i));
    place(hv, cur);
    xh.style.left = tip.style.left = `${xs[cur]}%`;
    tip.style.transform = `translate(${xs[cur] < 15 ? "0" : xs[cur] > 85 ? "-100%" : "-50%"}, -100%)`;
    tv.textContent = usd(pts[cur].c);
    td.textContent = pts[cur].d.toFormat("ccc LLL d");
    vis(true);
  };
  const near = cx => {
    const r = box.getBoundingClientRect(), x = ((cx - r.left) / (r.width || 1)) * 100;
    let b = 0;
    xs.forEach((v, i) => { if (Math.abs(v - x) < Math.abs(xs[b] - x)) b = i; });
    return b;
  };
  vis(false);
  box.addEventListener("pointermove", e => { px = e.clientX; if (!raf) raf = requestAnimationFrame(() => { raf = 0; show(near(px)); }); });
  box.addEventListener("pointerdown", e => show(near(e.clientX)));
  box.addEventListener("pointerleave", e => { if (e.pointerType === "mouse") vis(false); });
  box.addEventListener("focus", () => show(cur));
  box.addEventListener("blur", () => vis(false));
  box.addEventListener("keydown", e => {
    const i = { ArrowLeft: cur - 1, ArrowRight: cur + 1, Home: 0, End: pts.length - 1 }[e.key];
    if (i !== undefined) { e.preventDefault(); show(i); }
  });
  const ends = c.createDiv({ cls: "fin-ends" });
  ends.createSpan({ text: `${day(first.d.toISODate())} · ${usd(first.c)}` });
  if (pts.length > 2) ends.createSpan({ cls: "fin-mid", text: `low ${usd(lo0)} · high ${usd(hi0)}` });
  ends.createSpan({ text: `${day(last.d.toISODate())} · ${usd(last.c)}` }).style.color = "var(--text-normal)";
  const det = c.createEl("details");
  det.createEl("summary", { text: "Table" });
  det.addEventListener("toggle", () => {
    if (det.open && !det.querySelector("table")) table(det, ["Date", "Net worth"], [...pts].reverse().map(p => [p.d.toISODate(), usd(p.c)]), [1]);
  });
});

const grid = root.createDiv({ cls: "fin-grid" });
sec("This month", () => {
  const m = D.month;
  if (!m) return;
  const pace = N(m.days_elapsed) && N(m.days_in_month) ? m.days_elapsed / m.days_in_month : null;
  const c = card(grid, join("This month", pace !== null && `day ${m.days_elapsed} of ${m.days_in_month}`));
  const bm = (label, s, b) => {
    const sv = N(s) ?? 0, bv = N(b) ?? 0, over = sv > bv;
    meter(c, { label, value: sv, max: bv, tick: pace !== null ? bv * pace : null, text: `${usd(sv)} of ${usd(bv)}`,
      t: over ? "crit" : pace !== null && sv > bv * pace * 1.1 ? "warn" : "accent",
      note: over ? el => status(el, ["⚠", "crit", "Over budget"], `by ${usd(sv - bv)}`) : null });
  };
  if (N(m.budget_cents)) bm("All spending", m.spent_cents, m.budget_cents);
  const cats = A(m.by_category);
  for (const x of cats.filter(x => N(x.budget_cents))) bm(x.category ?? "—", x.spent_cents, x.budget_cents);
  const free = cats.filter(x => !N(x.budget_cents) && N(x.spent_cents));
  if (free.length) c.createDiv({ cls: "fin-sub", text: `Unbudgeted: ${free.map(x => `${x.category} ${usd(x.spent_cents)}`).join(" · ")}` });
  if (pace !== null) c.createDiv({ cls: "fin-sub", text: "Tick = where an even pace would be today." });
  const ff = D.fun_fund;
  if (ff) c.createDiv({ cls: "fin-sub", text: ff.active ? `Fun fund ${usd(ff.balance_cents)} left · accrued ${usd(ff.accrued_cents)} · spent ${usd(ff.spent_cents)}` : `Fun fund starts ${day(ff.start)}` });
  const ms = A(D.months);
  if (ms.length) table(c, ["Month", "Spent", "Budget", "Income"], [...ms].reverse().map(x => {
    const d = DateTime.fromISO(`${x.month}-01`);
    return [d.isValid ? d.toFormat("LLL yyyy") : x.month, usd(x.spent_cents), usd(x.budget_cents), usd(x.income_cents)];
  }), [1, 2, 3]);
});

sec("Next dollar", () => {
  const nd = A(D.next_dollar);
  if (!nd.length) return;
  const S = { done: ["✓", "good", "done"], todo: ["○", "accent", "to do"], blocked: ["⛔", "crit", "blocked"], "n/a": ["–", "muted", "n/a"] };
  const c = card(grid, "Next dollar"), ol = c.createEl("ol", { cls: "fin-list" });
  for (const s of nd) {
    const li = ol.createEl("li");
    li.createSpan({ text: str(s.title ?? s.id ?? "—") }).style.fontWeight = "600";
    status(li.createDiv({ cls: "fin-sub" }), S[s.status] ?? ["•", "muted", s.status ?? ""], join(N(s.amount_cents) !== null && usd(s.amount_cents), s.detail));
  }
  if (D.policy_note) c.createDiv({ cls: "fin-sub", text: str(D.policy_note) });
});

sec("Contributions", () => {
  const co = D.contributions ?? {}, items = A(co.items);
  if (!items.length) return;
  const PACE = { ahead: ["▲", "good", "ahead"], on: ["●", "accent", "on pace"], behind: ["▼", "warn", "behind"], "n/a": ["–", "muted", "n/a"] };
  const c = card(grid, join("Contributions vs limits", co.year));
  for (const it of items) {
    const lim = N(it.limit_cents) ?? N(it.target_cents), tgt = N(it.target_cents), p = PACE[it.pace] ?? PACE["n/a"];
    meter(c, { label: it.label ?? it.kind ?? "—", value: it.ytd_cents, max: lim, t: p[1], tick: tgt !== null && lim !== null && tgt < lim ? tgt : null,
      text: lim !== null ? `${usd(it.ytd_cents)} of ${usd(lim)}` : usd(it.ytd_cents),
      note: el => status(el, p, join(it.deadline && `deadline ${day(it.deadline)}`, tgt !== null && tgt !== lim && `target ${usd(tgt)}`, it.note)) });
  }
});

sec("Taxes", () => {
  const tx = D.taxes;
  if (!tx || N(tx.total_cents) === null) return;
  const c = card(grid, join("Estimated tax", tx.year)), res = N(tx.reserve_cents), tot = N(tx.total_cents);
  meter(c, { label: "Reserve vs liability", value: res ?? 0, max: tot, t: res !== null && tot !== null && res >= tot ? "good" : "warn",
    tick: N(tx.reserve_target_cents) !== null && N(tx.reserve_target_cents) !== tot ? tx.reserve_target_cents : null,
    text: res === null ? `none · liability ${usd(tot)}` : `${usd(res)} of ${usd(tot)}`,
    note: res === null ? el => status(el, ["⚠", "warn", "No tax reserve account set"]) : null });
  if (tx.next_due) {
    const r = c.createDiv({ cls: "fin-row" }), dd = DateTime.fromISO(String(tx.next_due.date ?? ""));
    const left = dd.isValid ? Math.ceil(dd.diff(DateTime.now().startOf("day"), "days").days) : null;
    r.createSpan({ text: join(`Next due ${day(tx.next_due.date)}`, left !== null && left >= 0 && `in ${left} day${left === 1 ? "" : "s"}`) });
    r.createSpan({ text: usd(tx.next_due.amount_cents) });
  }
  c.createDiv({ cls: "fin-sub", text: join(`federal ${usd(tx.federal_cents)}`, `SE ${usd(tx.se_cents)}`, `state/local ${usd(tx.state_local_cents)}`, N(tx.marginal_rate) !== null && `marginal ${pct(tx.marginal_rate)}`) });
  const q = A(tx.quarters);
  if (q.length) table(c, ["Due", "Amount", "Paid"], q.map(x => [day(x.due), usd(x.amount_cents), el => {
    if (N(x.amount_cents) > 0 && N(x.paid_cents) >= N(x.amount_cents)) ico(el, "✓", "good");
    el.createSpan({ text: usd(x.paid_cents) });
  }]), [1, 2]);
  for (const s of [tx.assumption, ...A(tx.notes)]) if (s) c.createDiv({ cls: "fin-sub", text: String(s) });
});

sec("529", () => {
  const f = D.five29;
  if (!f || (N(f.withdrawals_cents) === null && N(f.qualified_cents) === null)) return;
  const ST = { ok: ["✓", "good", "OK"], short: ["⚠", "crit", "Short"], pending: ["⏳", "warn", "Pending"] }, s = ST[f.status] ?? ["•", "muted", f.status ?? "—"];
  const c = card(grid, join("529 withdrawals vs qualified", f.year));
  meter(c, { label: "Qualified", value: f.qualified_cents, max: f.withdrawals_cents, t: s[1],
    text: join(`${usd(f.qualified_cents)} of ${usd(f.withdrawals_cents)}`, N(f.pending_cents) && `${usd(f.pending_cents)} pending`),
    note: el => status(el, s, f.note) });
  c.createDiv({ cls: "fin-sub", text: join(`Balance ${usd(f.balance_cents)}`, f.owner && `owner: ${f.owner}`) });
});

sec("Receivables", () => {
  const rv = D.receivables ?? {}, items = A(rv.items);
  if (!items.length) return;
  table(card(root, `Receivables · ${usd(rv.open_cents)} open`), ["Invoice", "Period", "Amount", "Status", "Sent", "Days out"],
    items.map(i => [i.id, i.period, usd(i.cents), i.status, i.sent_on ? day(i.sent_on) : "—", i.days_outstanding]), [2, 5]);
});

sec("Investments", () => {
  const inv = A(D.investments);
  if (!inv.length) return;
  const c = card(root, "Investments");
  table(c, ["Account", "Value", "1d", "MTD", "YTD", "Top holdings"], inv.map(i => [
    el => { el.createSpan({ text: str(i.label ?? "—") }); if (i.owner && i.owner !== "self") el.createSpan({ cls: "fin-sub", text: ` · ${i.owner}` }); },
    usd(i.value_cents), sgn(i.delta_1d_cents), sgn(i.delta_mtd_cents), sgn(i.delta_ytd_cents),
    [...A(i.holdings)].sort((a, b) => (N(b.weight) ?? 0) - (N(a.weight) ?? 0)).slice(0, 3).map(h => `${h.symbol ?? "?"} ${pct(h.weight)}`).join(" · ")]), [1, 2, 3, 4]);
  const s = D.individual_stocks;
  if (s && N(s.share) !== null) {
    meter(c, { label: "Individual stocks (share of investments)", value: s.share, max: 1, tick: N(s.cap_high), t: s.over_cap ? "warn" : "accent",
      text: `${pct(s.share)} · ${usd(s.value_cents)}`,
      note: el => (s.over_cap ? status(el, ["⚠", "warn", "Over the cap"], `cap ${pct(s.cap_low)}–${pct(s.cap_high)} of investments`) : el.createSpan({ text: `cap ${pct(s.cap_low)}–${pct(s.cap_high)} of investments` })) });
  }
});

sec("Recurring", () => {
  const rc = D.recurring ?? {}, items = A(rc.items);
  if (!items.length) return;
  table(card(root, `Recurring · ${usd(rc.monthly_total_cents)} a month`), ["Merchant", "Cadence", "Last", "Date", "Status"], items.map(i => [
    i.merchant, i.cadence, el => {
      el.createSpan({ text: usd(i.last_cents) });
      if (i.change) el.createDiv({ cls: "fin-sub", text: join(i.change, N(i.prev_cents) !== null && `was ${usd(i.prev_cents)}`) });
    }, day(i.last_date), i.status]), [2]);
});

sec("Levers", () => {
  const lv = A(D.levers);
  if (lv.length) table(card(root, "Levers"), ["Lever", "Status", "Est. savings", "Detail"], lv.map(l => [l.title ?? l.id, l.status, usd(l.est_savings_cents), l.detail]), [2]);
});

const lists = root.createDiv({ cls: "fin-grid" });
const listCard = (title, items, S, text, meta) => {
  if (!items.length) return;
  const ul = card(lists, title).createEl("ul", { cls: "fin-list" });
  for (const x of items) {
    const li = ul.createEl("li");
    ico(li, ...(S[x.status] ?? ["•", "muted"]));
    li.createSpan({ text: str(text(x) ?? "—") });
    const mt = meta(x);
    if (mt) li.createSpan({ cls: "fin-sub", text: ` · ${mt}` });
  }
};
sec("To-dos", () => listCard("To-dos", A(D.todos), { done: ["✓", "good"], todo: ["☐", "muted"], "in-progress": ["◐", "accent"], blocked: ["⛔", "crit"] },
  x => x.title ?? x.id, x => join(x.status, x.due && `due ${day(x.due)}`)));
sec("Open questions", () => listCard("Open questions", A(D.questions).filter(q => !["answered", "closed", "done"].includes(q.status)), { open: ["?", "accent"], answered: ["✓", "good"], closed: ["✓", "good"] },
  x => x.text ?? x.id, x => x.status));

sec("Data through", () => {
  const names = Object.fromEntries(A(D.accounts).filter(a => a.key).map(a => [a.key, a.label ?? a.key]));
  const dt = Object.entries(D.data_through ?? {}).sort((a, b) => String(b[1]).localeCompare(String(a[1])));
  if (dt.length) root.createDiv({ cls: "fin-foot", text: `Data through: ${dt.map(([k, d]) => `${names[k] ?? k} ${day(d)}`).join(" · ")}` });
  for (const s of A(D.stale)) status(root.createDiv({ cls: "fin-foot" }), ["⚠", "warn", `${s.label ?? s.account ?? "An account"} is ${s.days ?? "?"} days stale`]);
});
