// The two money views on the Paper trades tab: the long-term plan, and the 1,000-a-day test.
// Uses the page's own helpers (pdRs, pdPlain, pdEsc, pdYear, pdDay, pdCls, $) at call time.
const PlanViews = (() => {
  const VIEWS = [["plan", "My plan"], ["day", "₹1,000-a-day test"], ["desk", "Trading desk"]];
  let view = "plan", busy = false, latest = null;
  const big = v => { const a = Math.abs(v), t = (n, u) => `₹${n.toLocaleString("en-IN", { maximumFractionDigits: u === "crore" ? 2 : 1 })} ${u}`; return a >= 1e7 ? t(v / 1e7, "crore") : a >= 1e5 ? t(v / 1e5, "lakh") : pdPlain(v, 0); };
  const put = (id, html) => { const n = $(id); if (n._html !== html) n.innerHTML = n._html = html; };

  const nav = () => `<div class="pv-nav" role="group" aria-label="Paper trades views">${VIEWS.map(([id, name]) => `<button data-v="${id}" aria-pressed="${id === view}">${name}</button>`).join("")}</div><div id="pv-plan"></div><div id="pv-day" hidden></div>`;

  async function send(action, body) {
    if (busy) return;
    busy = true; $("pv-err").textContent = ""; $("pv-err").className = "pv-err";
    try {
      const r = await fetch(`/api/plan/${action}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body || {}) });
      const data = await r.json();
      if (!r.ok) throw new Error(data.detail || `That didn't save (${r.status}).`);
      fill(data);
      drawPlan(data);
      if (action === "settings") { $("pv-err").textContent = "Saved."; $("pv-err").className = "pv-err pv-ok"; }
    } catch (e) { $("pv-err").textContent = e instanceof TypeError ? "The app didn't answer. Check that it's running." : e.message; }
    busy = false;
  }
  function fill(p) { for (const k of ["mix", "first", "monthly", "step"]) $("pv-" + k).value = p.settings[k]; $("pv-first").disabled = p.started; }

  function build() {
    $("pv-plan").innerHTML = `<div class="pd-top"><div><span class="pd-tag">A record only: no orders, no money moved</span><div class="pd-bal" id="pv-value"></div><p id="pv-sub"></p></div><div class="pd-kp" id="pv-kp"></div></div>
      <div class="pv-do"><div class="pd-in"><div id="pv-todo"></div><div class="pv-row" id="pv-form"><label>Amount, in rupees<input id="pv-amount" inputmode="numeric" type="number" min="500" step="500"></label><button class="pv-go" id="pv-add">I've put this in</button></div><div id="pv-move"></div><p class="pv-err" id="pv-err" role="status"></p></div></div>
      <div class="pd-in pd-grid">
        <section class="wide"><h2 id="pv-gh"></h2><p id="pv-gs"></p><div class="pd-t" id="pv-goals"></div></section>
        <section><h2>Where it could go</h2><p id="pv-cs"></p><svg class="pd-chart" id="pv-chart" role="img" aria-label="Expected value of the plan and the money put in, over 25 years"></svg></section>
        <section><h2>Year by year</h2><p>Expected on average. Real years will jump around.</p><div class="pd-t" id="pv-years"></div></section>
        <section><h2>Change the plan</h2><div class="pv-row"><label>Share in NIFTYBEES<select id="pv-mix"><option value="30">30%, calmer</option><option value="50">50%, bumpier</option></select></label><label>First amount<input id="pv-first" type="number" min="1000" step="1000"></label><label>Each month<input id="pv-monthly" type="number" min="500" step="500"></label><label>Raise it every year by<select id="pv-step"><option value="0">0%</option><option value="5">5%</option><option value="10">10%</option></select></label><button class="pv-alt" id="pv-save">Save</button></div></section>
        <section><h2>What you've recorded</h2><ul class="pd-log" id="pv-log" tabindex="0"></ul><div class="pv-row"><button class="pv-alt" id="pv-undo">Undo the last one</button></div></section>
        <section class="wide"><p id="pv-foot"></p></section></div>`;
    $("pv-day").innerHTML = `<div class="pd-top"><div><span class="pd-tag">Pretend money only</span><div class="pd-bal" id="pt-total"></div><p id="pt-sub"></p></div><div class="pd-kp" id="pt-kp"></div></div>
      <div class="pv-do"><div class="pd-in"><h2 id="pt-h"></h2><p id="pt-s"></p><ul class="pd-checks" id="pt-marks"></ul></div></div>
      <div class="pd-in pd-grid"><section class="wide"><h2>Each day's result</h2><p id="pt-cs"></p><svg class="pd-chart" id="pt-chart" role="img" aria-label="Profit or loss of each day, after charges"></svg></section>
        <section><h2>Day by day</h2><div class="pd-t" id="pt-days"></div></section><section><h2>How the test works</h2><p id="pt-how"></p></section></div>`;
    document.querySelector(".pv-nav").onclick = e => { const b = e.target.closest("button[data-v]"); if (b) { view = b.dataset.v; show(); if (last) renderPaper(last); } };
    $("pv-amount").oninput = split;
    $("pv-add").onclick = () => send("add", { amount: $("pv-amount").value });
    $("pv-move").onclick = e => { if (e.target.closest("button")) send("move"); };
    $("pv-undo").onclick = () => { if (confirm("Remove the last thing you recorded?")) send("undo"); };
    $("pv-save").onclick = () => send("settings", { mix: $("pv-mix").value, first: $("pv-first").value, monthly: $("pv-monthly").value, step: $("pv-step").value });
    latest = null; show();
  }
  function show() {
    for (const [id] of VIEWS) $("pv-" + id).hidden = id !== view;
    document.querySelectorAll(".pv-nav button").forEach(b => b.setAttribute("aria-pressed", b.dataset.v === view));
  }

  // The split follows the amount typed in the box, with the same rounding as the app uses when it records it.
  function split() {
    const d = latest?.due, p = latest;
    if (!d) return;
    const typed = +$("pv-amount").value, amount = typed >= 500 ? typed : d.amount, want = amount * p.settings.mix / 100;
    const units = p.price ? Math.min(Math.round(want / p.price), Math.floor(amount / p.price)) : null, nifty = units == null ? want : units * p.price;
    put("pv-todo", `<h2>${d.first ? "To start" : `For ${new Date().toLocaleDateString("en-IN", { month: "long" })}`}: ${pdPlain(amount, 0)}</h2><ul><li>${units == null ? `${pdPlain(nifty, 0)} in NIFTYBEES. The number of units shows once there's a price.` : `<b>${units} ${units === 1 ? "unit" : "units"} of NIFTYBEES</b>, about ${pdPlain(nifty, 0)} at ${pdPlain(p.price)} each`}</li><li><b>${pdPlain(amount - nifty, 0)} in safe savings</b>, such as a fixed deposit or liquid fund</li></ul><p>You do both yourself, in your own accounts. This button only records it at the price shown here.</p>`);
  }

  function drawPlan(p) {
    if (!latest) fill(p);
    const fresh = latest?.due?.amount !== p.due?.amount; latest = p;
    const gain = p.value == null ? 0 : p.value - p.paid, n = p.settings.mix;
    $("pv-value").textContent = !p.started ? pdPlain(0, 0) : p.value == null ? "Waiting for a price" : pdPlain(p.value, 0);
    $("pv-sub").textContent = p.started ? `You've put in ${pdPlain(p.paid, 0)}.` : "Nothing recorded yet.";
    put("pv-kp", p.started && p.value != null ? [["Gain so far", pdRs(gain, 0), pdCls(Math.round(gain))], ["NIFTYBEES", `${pdPlain(p.nifty, 0)}`, ""], ["Savings, estimated", pdPlain(p.savings, 0), ""]].map(([a, b, c]) => `<div>${a}<b class="${c}">${b}</b></div>`).join("") : "");
    const d = p.due, month = new Date().toLocaleDateString("en-IN", { month: "long" });
    $("pv-form").hidden = !d;
    if (d) {
      if (fresh && document.activeElement !== $("pv-amount")) $("pv-amount").value = d.amount;
split();
    } else put("pv-todo", `<h2 class="good">Done for ${month}</h2><p>Next: ${pdPlain(p.next.amount, 0)} from ${pdYear(p.next.date)}. Nothing else to do this month, whatever the market does.</p>`);
    const m = p.rebalance;
    put("pv-move", !m ? "" : `<h2 style="margin-top:20px">Yearly tidy-up</h2><p>${m.units === 0 ? "The mix is already right." : m.units > 0 ? `Move about ${pdPlain(m.amount, 0)} from savings into NIFTYBEES (${m.units} units).` : `Sell ${-m.units} units of NIFTYBEES, about ${pdPlain(m.amount, 0)}, and put it in savings. Selling can mean tax and charges.`} That brings it back to ${n}% NIFTYBEES.</p><div class="pv-row"><button class="pv-go">I've done this</button></div>`);
    const w = g => g ? (g.months ? `${Math.round(g.months / 12)} years (${g.year})` : "Reached") : "Not within 40 years";
    const g0 = p.goals[0];
    $("pv-gh").textContent = g0.when ? (g0.when.months ? `₹25,000 a month: about ${Math.round(g0.when.months / 12)} years away` : "The pot is big enough for ₹25,000 a month") : "₹25,000 a month: not within 40 years at this pace";
    $("pv-gs").textContent = "The income would rise 5% a year to keep up with prices. The last column is for income worth the same as that amount today.";
    const done = p.started && p.value != null ? p.value : 0;
    put("pv-goals", `<table><thead><tr><th>Monthly income</th><th>Money needed</th><th>So far</th><th>Reached in</th><th>In today's money</th></tr></thead><tbody>${p.goals.map(g => `<tr><td>${pdPlain(g.income, 0)}</td><td>${big(g.need)}</td><td>${(100 * done / g.need).toFixed(1)}%</td><td>${w(g.when)}</td><td>${w(g.today)}</td></tr>`).join("")}</tbody></table>`);
    $("pv-cs").textContent = `${n}% NIFTYBEES and ${100 - n}% savings, growing ${p.growth}% a year as in the past.`;
    const at = [1, 3, 5, 10, 15, 20, 25].map(y => p.curve[y]);
    put("pv-years", `<table><thead><tr><th>After</th><th>Money put in</th><th>Could be worth</th></tr></thead><tbody>${at.map(r => `<tr><td>${r[0]} ${r[0] === 1 ? "year" : "years"}</td><td>${big(r[2])}</td><td>${big(r[1])}</td></tr>`).join("")}</tbody></table>`);
    put("pv-log", [...p.entries].reverse().map(e => `<li><span>${pdDay(e.date)}</span><div>${e.kind === "add" ? `Put in ${pdPlain(e.amount, 0)}` : "Yearly tidy-up"} <span>${e.units >= 0 ? e.units : "sold " + -e.units} units at ${pdPlain(e.price)}, ${pdPlain(e.savings, 0)} savings</span></div><b></b></li>`).join("") || "<li><span></span><div>Nothing yet</div></li>");
    $("pv-undo").hidden = !p.entries.length;
    put("pv-foot", `In tests since 2007, this mix's worst fall was ${p.fall}%. Growth and money needed come from NIFTYBEES's official values from June 2007 to December 2026, with savings assumed to earn ${p.savings_rate}%, before tax and charges. Past prices don't promise future ones. ${p.price ? `NIFTYBEES price: ${pdPlain(p.price)}, ${pdYear(p.price_day)}. ` : ""}Keep emergency money outside this plan.`);
    lines("pv-chart", p.curve, p.goals[0].need);
  }

  function lines(id, curve, need) {
    const svg = $(id), W = svg.clientWidth, R = 84, key = W + JSON.stringify(curve[25]) + need + curve[0];
    if (!W || svg._key === key) return;
    svg._key = key;
    const hi = Math.max(need, curve[25][1]) * 1.06, x = i => 4 + (W - R - 8) * i / 25, y = v => 192 - 180 * v / hi;
    const marks = [[y(curve[25][1]), "Worth", "var(--hot)"], [y(curve[25][2]), "Put in", "var(--soft)"], [y(need), "₹25,000/mo", "var(--good)"]].sort((a, b) => a[0] - b[0]);
    for (let i = 1; i < 3; i++) marks[i][0] = Math.max(marks[i][0], marks[i - 1][0] + 17);
    const over = Math.max(0, marks[2][0] - 194);
    const path = k => curve.map((r, i) => `${x(i)},${y(r[k])}`).join(" ");
    svg.innerHTML = `<line x1="4" x2="${W - R}" y1="${y(need)}" y2="${y(need)}" stroke="var(--good)" stroke-dasharray="4 4"/><polyline points="${path(2)}" fill="none" stroke="var(--soft)" stroke-width="2"/><polyline points="${path(1)}" fill="none" stroke="var(--hot)" stroke-width="2.5"/>`
      + marks.map(([v, t, c]) => `<text x="${W - R + 6}" y="${v - over + 4}" font-size="13" fill="${c}">${t}</text>`).join("")
      + curve.map((r, i) => `<rect x="${x(i) - (W - R) / 52}" y="0" width="${(W - R) / 26}" height="200" fill="transparent"><title>After ${i} years: could be worth ${big(r[1])}, put in ${big(r[2])}</title></rect>`).join("")
      + `<text x="4" y="214" font-size="14" fill="var(--soft)">Now</text><text x="${W - R}" y="214" text-anchor="end" font-size="14" fill="var(--soft)">25 years</text>`;
  }

  function drawDay(t, desk) {
    const left = Math.max(0, t.need_days - t.full_days), money = v => v == null ? "–" : pdRs(v, 0);
    $("pt-total").textContent = money(t.total); $("pt-total").className = "pd-bal " + pdCls(t.total);
    $("pt-sub").textContent = `After charges, on ${pdPlain(t.capital, 0)} of pretend money.`;
    put("pt-kp", [["Average a day", money(t.average), pdCls(t.average || 0)], ["Days at ₹1,000 or more", `${t.hit} of ${t.ended}`, ""], ["Losing days", `${t.lost} of ${t.ended}`, ""], ["Full days", `${t.full_days} of ${t.need_days}`, ""]].map(([a, b, c]) => `<div>${a}<b class="${c}">${b}</b></div>`).join(""));
    $("pt-h").textContent = { waiting: `Starts on ${pdYear(t.start)}`, running: `Running: ${left} full ${left === 1 ? "day" : "days"} to go`, failed: "Failed. No real money should follow these rules", passed: "Passed. That's still only about three months of evidence" }[t.status];
    $("pt-s").textContent = t.status === "passed" ? `The average was ${money(t.average)} a day. The goal was ₹1,000.` : t.status === "failed" ? (t.worst > t.max_fall ? `It fell ${t.worst}% from its highest point, past the ${t.max_fall}% limit, so the test ended.` : "It missed at least one of the three marks below.") : `The pass mark was fixed before the first day. All three must be true after ${t.need_days} full days.`;
    const mark = (ok, a, b) => `<li><b class="${ok === false ? "off" : ""}" ${ok == null ? 'style="background:var(--line);color:var(--ink)"' : ""}>${ok == null ? "–" : ok ? "Yes" : "No"}</b><div>${a}<span>${b}</span></div></li>`;
    const some = t.ended > 0;
    put("pt-marks", mark(some ? t.total > 0 : null, "A profit after charges", `Now ${money(t.total)}.`)
      + mark(some && t.hold != null ? t.total > t.hold : null, "Better than holding NIFTYBEES", t.hold == null ? "Measured from the first day." : `The same money in NIFTYBEES: ${money(t.hold)}.`)
      + mark(some ? t.worst <= t.max_fall : null, `Never more than ${t.max_fall}% below its highest point`, `Worst so far: ${t.worst}%.`));
    $("pt-cs").textContent = t.days.length ? "After charges. The dashed line is ₹1,000." : `The first bar appears on ${pdYear(t.start)}, once the market opens with the app running.`;
    bars("pt-chart", t.days, t.target);
    put("pt-days", t.days.length ? `<table><thead><tr><th>Day</th><th>Won</th><th>Result</th><th>Total</th></tr></thead><tbody>${[...t.days].reverse().slice(0, 70).map(r => `<tr><td>${pdDay(r.date)}${r.live ? " (so far)" : r.full ? "" : " (part day)"}</td><td>${r.won}/${r.trades}</td><td class="${pdCls(r.net)}">${money(r.net)}</td><td class="${pdCls(r.total)}">${money(r.total)}</td></tr>`).join("")}</tbody></table>` : "<p>No days yet.</p>");
    const past = desk.smart?.compare?.Intraday?.smart;
    put("pt-how", `It follows the trading desk's intraday buys at twice the size: ${pdPlain(t.trade_value, 0)} a trade. The desk makes at most 10 of these a day, so if every one hit its usual target, the day would make about ${pdPlain(t.best_day, 0)} before charges. ₹1,000 a day needs nearly every trade to win.${past?.total ? ` On about 30 days of past prices, these rules won ${past.won} of ${past.total} trades and ${past.net < 0 ? "lost" : "made"} ${pdPlain(Math.abs(past.net), 0)} at the desk's size.` : ""}<br><br>A day counts only if the app had live prices for at least 90% of it, so keep it running from 9:15 to 3:30. Money counts on every day, full or not. Swing trades aren't included.${desk.intraday_enabled ? "" : ' <b class="bad">Intraday buying is switched off, so this test isn\'t making any trades.</b>'}${desk.paused ? ' <b class="bad">New buys are paused.</b>' : ""}${t.changed ? ' <b class="bad">The desk\'s switches were changed during the test, so its days aren\'t all alike.</b>' : ""}`);
  }

  function bars(id, days, target) {
    const svg = $(id), W = svg.clientWidth, R = 72;
    svg.style.display = days.length ? "" : "none";
    if (!days.length || !svg.clientWidth) return;
    const key = svg.clientWidth + JSON.stringify(days); if (svg._key === key) return; svg._key = key;
    const w = svg.clientWidth - R - 8, slots = Math.max(60, days.length), hi = Math.max(target, ...days.map(d => d.net)) * 1.1, lo = Math.min(-target / 4, ...days.map(d => d.net)) * 1.1;
    const y = v => 8 + 184 * (hi - v) / (hi - lo), step = w / slots;
    svg.innerHTML = [[target, "₹1,000", "var(--hot)", "4 4"], [0, "₹0", "var(--line)", ""]].map(([v, n, c, dash]) => `<line x1="4" x2="${4 + w}" y1="${y(v)}" y2="${y(v)}" stroke="${c}" stroke-dasharray="${dash}"/><text x="${w + 10}" y="${y(v) + 4}" font-size="14" fill="var(--soft)">${n}</text>`).join("")
      + days.map((d, i) => `<rect x="${4 + i * step + 1}" width="${Math.max(2, step - 2)}" y="${Math.min(y(0), y(d.net))}" height="${Math.max(1.5, Math.abs(y(0) - y(d.net)))}" rx="1.5" fill="var(--${d.net < 0 ? "bad" : "good"})"/><rect x="${4 + i * step}" width="${step}" y="0" height="200" fill="transparent"><title>${pdDay(d.date)}: ${pdRs(d.net, 0)}</title></rect>`).join("")
      + `<text x="4" y="214" font-size="14" fill="var(--soft)">${pdDay(days[0].date)}</text>`;
  }

  function render(s) {
    const old = !s.plan;                        // the app hasn't been restarted since this page was updated
    document.querySelector(".pv-nav").hidden = old;
    if (old && view !== "desk") { view = "desk"; show(); }
    if (view === "plan" && s.plan && !busy) drawPlan(s.plan);
    if (view === "day" && s.daily_goal) drawDay(s.daily_goal, s.paper_desk);
  }
  return { nav, build, render, current: () => view };
})();
