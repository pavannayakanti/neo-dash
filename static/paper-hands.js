/* Paper Desk hands. Plain JavaScript, no libraries, no build step.
 *
 *   const hands = PaperHands.mount(document.getElementById('paper-hands'), { onSelect: id => showTrade(id) });
 *   hands.update(fingers);          // call on every price push
 *   hands.select('L2');             // optional: highlight a finger from elsewhere
 *
 * fingers: exactly ten objects, L1..L5 then R1..R5:
 *   { id:'L1', rule:'Opening range break', note:'waiting', pos:null }
 *   { id:'L2', rule:'Dip to VWAP', pos:{ sym:'SBIN', entry:812.4, last:818.1, stop:806.7, target:823.8, net:21.4, path:[812.4,813.0,...] } }
 * short is the rule's name in a word or two, drawn along the bottom of the card.
 * net is rupees after charges and sets the colour. path is recent prices, oldest first.
 * watch (optional, used only when pos is null) is a buy the finger was stopped from making, in the same shape as
 * pos. It is drawn grey and dashed with "not bought", so it can't be mistaken for a trade.
 * note is the short text on an empty card: 'waiting', 'stale', 'paused', 'done today'.
 */
(function (root) {
  const NS = 'http://www.w3.org/2000/svg', ZERO = 195;
  const CSS = `
.ph{--ph-ink:#f6efdf;--ph-dim:#a9c2c4;--ph-up:#62d6a8;--ph-dn:#ff8570;--ph-hot:#ffd25e;--ph-metal:#c9d3d2;--ph-shade:#8fa3a4;--ph-dark:#0b2830;--ph-stage:#0f323c;--ph-line:#2a5560;
 background:var(--ph-stage);border-block:1px solid var(--ph-line);padding:8px max(16px,calc((100% - 1248px)/2));display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,340px),1fr));gap:0 24px}
.ph svg{display:block;width:100%;max-width:620px;margin:auto}.ph text{font-family:Inter,"Segoe UI",system-ui,sans-serif}
.ph .ph-card{cursor:pointer}.ph .ph-card:focus{outline:none}.ph .ph-card:focus-visible rect:first-child{stroke:var(--ph-hot);stroke-width:4}
.ph .move{transition:transform .3s}@media(prefers-reduced-motion:reduce){.ph .move{transition:none}}`;
  const el = (tag, attrs, parent) => {
    const e = document.createElementNS(NS, tag);
    for (const k in attrs) e.setAttribute(k, attrs[k]);
    if (parent) parent.append(e);
    return e;
  };
  const pct = v => (v < 0 ? '−' : '+') + Math.abs(v).toFixed(2) + '%';
  // +1 at the target, 0 at the buy price, -1 at the stop
  const progress = p => Math.max(-1.1, Math.min(1, p.last >= p.entry
    ? (p.last - p.entry) / (p.target - p.entry || 1) : (p.last - p.entry) / (p.entry - p.stop || 1)));

  function palm(svg, title) {
    el('line', { x1: 0, x2: 380, y1: ZERO, y2: ZERO, stroke: 'var(--ph-line)', 'stroke-dasharray': '3 5' }, svg);
    el('rect', { x: 150, y: -20, width: 80, height: 50, fill: '#7f9596' }, svg);
    el('path', { d: 'M52 34Q52 18 70 18H310Q328 18 328 34L336 66Q338 84 318 84H62Q42 84 44 66Z', fill: 'var(--ph-metal)' }, svg);
    el('path', { d: 'M44 66Q42 84 62 84H318Q338 84 336 66Z', fill: 'var(--ph-shade)' }, svg);
    el('path', { d: 'M60 26H320', stroke: '#fff', 'stroke-width': 3, 'stroke-linecap': 'round', opacity: .7 }, svg);
    el('rect', { x: 118, y: 34, width: 144, height: 30, rx: 6, fill: 'var(--ph-dark)' }, svg);
    el('text', { x: 190, y: 54, fill: 'var(--ph-hot)', 'text-anchor': 'middle', 'font-size': 15, 'font-weight': 600 }, svg).textContent = title;
  }

  function finger(svg, k) {
    const x = 40 + k * 75, b = 68 + k * 61, f = { x, b, kx: (b + x) / 2 + (k < 2 ? -9 : k > 2 ? 9 : 7) };
    const limb = (c, w) => el('path', { fill: 'none', stroke: c, 'stroke-width': w, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' }, svg);
    f.limb = limb('var(--ph-shade)', 11);
    f.shine = limb('var(--ph-metal)', 5);
    el('circle', { cx: b, cy: 82, r: 7, fill: 'var(--ph-dark)' }, svg);
    f.id = el('text', { x: b, y: 73, 'text-anchor': 'middle', 'font-size': 11, 'font-weight': 700, fill: 'var(--ph-dark)' }, svg);
    f.knuckle = el('circle', { cx: f.kx, cy: 106, r: 4.5 }, svg);
    f.tip = el('circle', { cx: x, r: 5, fill: 'var(--ph-ink)' }, svg);
    f.card = el('g', { class: 'ph-card', role: 'button', tabindex: 0 }, svg);
    f.string = el('line', { x1: x, x2: x, 'stroke-width': 2 }, f.card);
    f.move = el('g', { class: 'move' }, f.card);
    f.box = el('rect', { x: x - 35, width: 70, height: 94, rx: 7, fill: 'var(--ph-dark)' }, f.move);
    el('rect', { x: x - 9, y: -5, width: 18, height: 9, rx: 2, fill: 'var(--ph-metal)' }, f.move);
    f.name = el('text', { x, y: 20, 'text-anchor': 'middle', 'font-weight': 600, fill: 'var(--ph-ink)' }, f.move);
    f.spark = el('polyline', { fill: 'none', 'stroke-width': 1.8 }, f.move);
    f.value = el('text', { x, y: 69, 'text-anchor': 'middle', 'font-size': 13, 'font-weight': 700 }, f.move);
    f.short = el('text', { x, y: 86, 'text-anchor': 'middle', fill: 'var(--ph-hot)' }, f.move);
    return f;
  }

  function mount(host, opt = {}) {
    if (!document.getElementById('ph-css')) {
      const s = document.createElement('style');
      s.id = 'ph-css'; s.textContent = CSS; document.head.append(s);
    }
    host.classList.add('ph');
    host.replaceChildren();
    const parts = [];
    let data = [], picked = null;
    ['Left: intraday', 'Right: swing'].forEach(title => {
      const svg = el('svg', { viewBox: '0 0 380 350', role: 'group', 'aria-label': title }, host);
      palm(svg, title);
      for (let k = 0; k < 5; k++) {
        const i = parts.length, f = finger(svg, k), go = () => { if (data[i]) { select(data[i].id); if (opt.onSelect) opt.onSelect(data[i].id); } };
        f.card.addEventListener('click', go);
        f.card.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); go(); } });
        parts.push(f);
      }
    });

    function draw() {
      parts.forEach((f, i) => {
        const d = data[i];
        if (!d) return;
        const ghost = !d.pos && !!d.watch, p = d.pos || d.watch, r = p ? progress(p) : 0, y = ZERO - (r > 0 ? 48 : 52) * r, tip = p ? 128 - 6 * r : 118;
        const col = ghost ? 'var(--ph-shade)' : !p ? 'var(--ph-line)' : p.net < 0 ? 'var(--ph-dn)' : 'var(--ph-up)', on = d.id === picked, name = p ? p.sym : d.id;
        f.limb.setAttribute('d', `M${f.b} 82L${f.kx} 106L${f.x} ${tip}`);
        f.shine.setAttribute('d', `M${f.b - 2} 82L${f.kx - 2} 105L${f.x - 2} ${tip}`);
        f.knuckle.setAttribute('fill', p ? col : 'var(--ph-dark)');
        f.tip.setAttribute('cy', tip);
        f.string.setAttribute('y1', tip); f.string.setAttribute('y2', y - 3); f.string.setAttribute('stroke', col);
        f.move.style.transform = `translateY(${y}px)`;
        f.id.textContent = d.id;
        f.move.style.opacity = ghost ? .85 : p ? 1 : .7;
        f.box.setAttribute('stroke-dasharray', ghost ? '5 4' : 'none'); f.string.setAttribute('stroke-dasharray', ghost ? '4 4' : 'none');
        f.name.setAttribute('fill', ghost ? 'var(--ph-dim)' : 'var(--ph-ink)');
        f.box.setAttribute('stroke', on ? 'var(--ph-hot)' : col); f.box.setAttribute('stroke-width', on ? 3 : 1.5);
        f.name.textContent = name; f.name.setAttribute('font-size', Math.min(13.5, 90 / name.length));
        f.value.textContent = p ? pct((p.last / p.entry - 1) * 100) : d.note || 'waiting';
        f.value.setAttribute('fill', p && !ghost ? col : 'var(--ph-dim)');
        const foot = ghost ? 'not bought' : d.short || ' ';
        f.short.textContent = foot; f.short.setAttribute('font-size', Math.min(12, 116 / foot.length)); f.short.setAttribute('fill', ghost ? 'var(--ph-dim)' : 'var(--ph-hot)');
        const h = p ? [...(p.path || []).slice(-30), p.last] : [], lo = Math.min(...h), hi = Math.max(...h);
        f.spark.setAttribute('stroke', col);
        f.spark.setAttribute('points', h.map((q, j) => `${f.x - 28 + 56 * j / Math.max(1, h.length - 1)},${50 - 22 * (q - lo) / (hi - lo || 1)}`).join(' '));
        f.card.setAttribute('aria-label', ghost ? `${d.id} ${d.short || d.rule} picked ${p.sym} but did not buy it` : p ? `${d.id} ${d.short || d.rule} holds ${p.sym}, ${pct((p.last / p.entry - 1) * 100)}` : `${d.id}, ${d.rule}, ${d.note || 'waiting'}`);
      });
    }
    function select(id) { picked = id; draw(); }
    return {
      select,
      update(fingers) {
        if (!Array.isArray(fingers) || fingers.length !== 10) throw new Error('PaperHands needs ten fingers, L1 to L5 then R1 to R5');
        data = fingers;
        draw();
      },
    };
  }

  // Made-up trades for checking the look before real ones exist. Never save these to the account.
  function sample() {
    const T = [['L1', 'Opening range break', 'KETTLE', .8], ['L2', 'Dip to VWAP', 'WOBBLE', -.7], ['L3', 'New day high', 'PICKLE', .35], ['L4', '5-min average cross', null, 0], ['L5', 'Oversold bounce', 'BUTTON', -.2],
      ['R1', '20-day high', 'NOODLE', .6], ['R2', 'Dip in an uptrend', 'PUDDLE', -.45], ['R3', 'Two-day oversold', null, 0], ['R4', 'Daily average cross', 'TURNIP', .95], ['R5', 'Quiet day, then break', 'TEAPOT', .15]];
    const S = ['Range break', 'VWAP dip', 'New high', 'Avg cross', 'Bounce', '20-day high', 'Trend dip', 'Oversold', 'Day cross', 'Quiet break'];
    return T.map(([id, rule, sym, r], i) => {
      const short = S[i];
      if (!sym) return { id, rule, short, note: 'waiting', pos: null };
      const up = i < 5 ? 1.4 : 10, dn = i < 5 ? .7 : 5, entry = 500, last = entry * (1 + (r > 0 ? up : dn) * r / 100);
      const path = Array.from({ length: 28 }, (_, j) => entry + (last - entry) * j / 28 + Math.sin(j * 1.7 + i) * entry * up / 900);
      const why = [['rule', rule + '.'], ['mood', 'Rising: 34 of 50 stocks up, so this rule may buy.'], ['stops', `It usually moves ${(dn / 2).toFixed(2)}% every ${i < 5 ? '5 minutes' : 'day'}, so the stop is ${dn}% away and the target ${up}%.`], ['checks', 'Passed every buy check that was on.']];
      return { id, rule, short, pos: { why, trail: true, moves: 0, first_stop: entry * (1 - dn / 100), sym, entry, last, stop: entry * (1 - dn / 100), target: entry * (1 + up / 100), net: (last - entry) * 10 - (i < 5 ? 8 : 70), path } };
    });
  }
  root.PaperHands = { mount, sample };
})(window);
