'use strict';
// 管理画面。データはすべて GitHub 上の JSON で、/api/file/<key> 経由で読み書きする。
const TYPES = ['戦艦級', '航空母艦', '重巡級', '軽巡級', '駆逐艦', '海防艦', '潜水艦', '補助艦艇'];
const CSRF = document.querySelector('meta[name=csrf]').content;
const $ = id => document.getElementById(id);
const S = { config: null, resident: null, history: null, drop: null, master: null, routes: null, log: null, lastdrop: null, limpage: null, judge: null, sha: {} };
const dirty = new Set();

// ---------------------------------------------------------------- 共通
function el(tag, props, ...children) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (k === 'class') e.className = v;
    else if (k === 'on') for (const [ev, fn] of Object.entries(v)) e.addEventListener(ev, fn);
    else if (k in e) e[k] = v;
    else e.setAttribute(k, v);
  }
  for (const c of children.flat()) if (c !== null && c !== undefined) e.append(c);
  return e;
}
// ---------------------------------------------------------------- 1 画面レイアウト
// 表は画面に入る行数だけ出し、「前・次」でページを送る (ページ全体・横のスクロールをなくすため)。
// 行を押すと右に詳細が開き、省略された列も含めて全部見られる。
const PG = {};
function paged(id, items, mk, opt = {}) {
  const host = $(id);
  let st = PG[id];
  if (!st) {
    st = PG[id] = { start: 0, stack: [], key: null, count: 0, box: host.closest('.fill') };
    const prev = el('button', { class: 'btn small', type: 'button', on: { click: () => { if (st.stack.length) { st.start = st.stack.pop(); drawPage(id); } } } }, '◀ 前');
    const next = el('button', { class: 'btn small', type: 'button', on: { click: () => { if (st.start + st.count < st.items.length) { st.stack.push(st.start); st.start += st.count; drawPage(id); } } } }, '次 ▶');
    st.info = el('span', { class: 'info' });
    st.bar = el('div', { class: 'pager' }, prev, st.info, next);
    st.prev = prev; st.next = next;
    st.box.after(st.bar);
    st.go = dir => {
      if (dir > 0 && st.start + st.count < st.items.length) { st.stack.push(st.start); st.start += st.count; drawPage(id); return true; }
      if (dir < 0 && st.stack.length) { st.start = st.stack.pop(); drawPage(id); return true; }
      return false;
    };
    pageByScroll(st);
  }
  const key = opt.key === undefined ? null : opt.key;
  if (key !== st.key) { st.start = 0; st.stack = []; }
  st.key = key;
  st.items = items; st.mk = mk; st.empty = opt.empty || 'なし';
  if (st.start >= items.length) { st.start = 0; st.stack = []; }
  drawPage(id);
}
function drawPage(id) {
  const st = PG[id], host = $(id), isTable = !!host.tBodies, body = isTable ? host.tBodies[0] : host, box = st.box;
  const visible = box.offsetParent !== null && box.clientHeight > 0;
  st.dirty = !visible;
  if (isTable) applyMinor(host);
  body.replaceChildren();
  let n = 0;
  if (!st.items.length) {
    body.append(isTable ? el('tr', { class: 'empty' }, el('td', { colSpan: host.tHead.rows[0].cells.length }, st.empty)) : el('p', { class: 'note' }, st.empty));
  } else {
    for (let i = st.start; i < st.items.length && (visible || n < 30); i++) {
      const node = st.mk(st.items[i], i);
      if (isTable) { hideCells(host, node); node.onclick = ev => openDrawer(ev, host, st.mk, st.items[i], i); }
      body.append(node);
      if (visible && n > 0 && box.scrollHeight > box.clientHeight + 1) { node.remove(); break; }
      n++;
    }
  }
  st.count = n;
  const total = st.items.length;
  st.info.textContent = total ? `${(st.start + 1).toLocaleString()}–${(st.start + n).toLocaleString()} / ${total.toLocaleString()} 件` : '0 件';
  st.prev.disabled = !st.stack.length;
  st.next.disabled = st.start + n >= total;
  st.bar.classList.toggle('single', st.start === 0 && n >= total);
}
// ホイール・スワイプでもページを送る (ボタンでも送れる)。
// 中で縦にスクロールできる欄 (更新履歴など) は、端まで行ってからさらに回したときだけ送る
function pageByScroll(st) {
  const box = st.box;
  let acc = 0, lock = 0;
  const atEdge = dir => !box.classList.contains('free') ||
    (dir > 0 ? box.scrollTop + box.clientHeight >= box.scrollHeight - 2 : box.scrollTop <= 0);
  const turn = dir => {
    const now = Date.now();
    if (now < lock) return;
    if (st.go(dir)) { lock = now + 350; if (box.classList.contains('free')) box.scrollTop = dir > 0 ? 0 : box.scrollHeight; }
  };
  box.addEventListener('wheel', e => {
    const dir = Math.sign(e.deltaY);
    if (!dir || !atEdge(dir)) { acc = 0; return; }
    e.preventDefault();
    acc += e.deltaMode === 1 ? e.deltaY * 30 : e.deltaY;   // 行単位のマウスにも合わせる
    if (Math.abs(acc) >= 60) { turn(Math.sign(acc)); acc = 0; }
  }, { passive: false });
  let y0 = null;
  box.addEventListener('touchstart', e => { y0 = e.touches[0].clientY; }, { passive: true });
  box.addEventListener('touchend', e => {
    if (y0 === null) return;
    const dy = y0 - e.changedTouches[0].clientY;   // 上へスワイプ = 次へ
    y0 = null;
    if (Math.abs(dy) >= 50 && atEdge(Math.sign(dy))) turn(Math.sign(dy));
  }, { passive: true });
}
function redrawVisible() { for (const id of Object.keys(PG)) if (PG[id].box.offsetParent !== null) drawPage(id); }
// 狭い画面では、重要でない列 (m1: 1100px 未満 / m2: 760px 未満) を隠す。詳細には出る
function applyMinor(table) {
  const w = (table.closest('.fill') || table).clientWidth || window.innerWidth;
  table._hide = [];
  const mode = table.dataset.mode || '';
  [...table.tHead.rows[0].cells].forEach((th, i) => {
    // data-only: 表示中の一覧によって出し分ける列 (艦ろぐの一覧では「艦ろぐ」列を出し、代わりに目印・限定ページを隠す)
    const only = th.dataset.only;
    const h = only && (only === 'kl' ? mode !== 'kl' : mode === 'kl') ? true
      : w < 640 ? !th.classList.contains('k')       // スマホ: 大事な列 (k) だけ。残りは行を押すと詳細に出る
      : (th.classList.contains('m1') && w < 1100) || (th.classList.contains('m2') && w < 760);
    th.classList.toggle('hide', h);
    if (h) table._hide.push(i);
  });
}
function hideCells(table, tr) { for (const i of table._hide || []) if (tr.cells[i]) tr.cells[i].classList.add('hide'); }
function openDrawer(ev, table, mk, item, i) {
  if (ev.target.closest('button,a,input,select,textarea,label,summary')) return;
  const tr = mk(item, i);
  const heads = [...table.tHead.rows[0].cells].map(th => th.textContent.trim());
  $('drawerTitle').textContent = [...tr.cells].slice(0, 3).map(td => td.textContent.trim()).join(' ');
  $('drawerBody').replaceChildren(...[...tr.cells].flatMap((td, k) => [el('dt', {}, heads[k] || '操作'), el('dd', {}, ...[...td.childNodes])]));
  $('drawer').hidden = false;
}
function closeDrawer() { $('drawer').hidden = true; }
// 小タブ (カードごと) と「説明」の折りたたみ
function initLayout() {
  document.querySelectorAll('main>section').forEach(sec => {
    const cards = [...sec.querySelectorAll(':scope>.card')];
    const titles = cards.map(c => c.dataset.title || (c.querySelector(':scope>h2') || {}).textContent || '');
    const helpEls = cards.map(c => {
      const helps = [...c.querySelectorAll(':scope>p.note, :scope>ul.legend')];
      return helps.length ? el('details', { class: 'help' }, el('summary', {}, '説明'), el('div', { class: 'help-body' }, ...helps)) : null;
    });
    if (cards.length > 1) {
      // 小タブの右端に、表示中のカードの「説明」を置く。カードの見出しは小タブと同じなので隠す
      const bar = el('div', { class: 'subtabs' }, ...cards.map((c, i) => el('button', { type: 'button', class: i ? '' : 'active', on: { click: () => showPane(sec, i) } }, titles[i])),
        el('span', { class: 'grow' }), ...helpEls.map((h, i) => h && (h.dataset.pane = i, h.hidden = i !== 0, h)));
      sec.prepend(bar);
      cards.forEach(c => { const h2 = c.querySelector(':scope>h2'); if (h2) h2.hidden = true; });
    } else {
      cards.forEach((c, i) => { const h2 = c.querySelector(':scope>h2'); if (h2 && helpEls[i]) h2.append(helpEls[i]); });
    }
    cards.forEach((c, i) => c.classList.toggle('on', i === 0));
  });
  document.addEventListener('click', e => {
    document.querySelectorAll('details.help[open]').forEach(d => { if (!d.contains(e.target)) d.open = false; });
  });
  $('drawerClose').addEventListener('click', closeDrawer);
  document.addEventListener('keydown', e => { if (e.key === 'Escape') closeDrawer(); });
  let t;
  window.addEventListener('resize', () => { clearTimeout(t); t = setTimeout(redrawVisible, 150); });
}
function showPane(sec, i) {
  sec.querySelectorAll(':scope>.subtabs button').forEach((b, k) => b.classList.toggle('active', k === i));
  sec.querySelectorAll(':scope>.card').forEach((c, k) => c.classList.toggle('on', k === i));
  sec.querySelectorAll(':scope>.subtabs details.help').forEach(d => { d.hidden = Number(d.dataset.pane) !== i; d.open = false; });
  closeDrawer();
  redrawVisible();
}
let toastTimer;
function toast(msg, isErr) {
  const t = $('toast');
  t.textContent = msg;
  t.className = 'show' + (isErr ? ' err' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.className = ''; }, isErr ? 7000 : 3000);
}
async function api(path, body) {
  const opt = body === undefined ? {} : {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': CSRF }, body: JSON.stringify(body),
  };
  const r = await fetch(path, opt);
  if (r.status === 401) { location.href = '/login'; throw new Error('ログインし直してください'); }
  const j = await r.json().catch(() => ({ error: `エラー ${r.status}` }));
  if (!r.ok) throw new Error(j.error || `エラー ${r.status}`);
  return j;
}
function setDirty(key, on) {
  if (on) dirty.add(key); else dirty.delete(key);
  document.body.classList.toggle('dirty-' + key, on);
}
function setState(msg, isErr) {
  const e = $('saveState');
  e.textContent = msg;
  e.className = isErr ? 'err' : '';
}
const clock = () => fmt(new Date()).slice(11);
// 設定 (アップデート日時・限定・除外) は操作のたびにその場で保存する。常駐リストと更新履歴は「保存」ボタン。
let saveChain = Promise.resolve();
function saveConfig(what) {
  setState('保存中…');
  saveChain = saveChain.then(async () => {
    try {
      const r = await api('/api/file/config', { content: S.config, sha: S.sha.config, message: `管理画面: ${what}` });
      S.sha.config = r.sha;
      setState(`保存しました ${clock()}`);
      watchRuns();
    } catch (e) {
      setState('保存できませんでした', true);
      toast(e.message + '（最新の状態を読み込み直しました。もう一度操作してください）', true);
      await loadAll().catch(() => {});
    }
  });
  return saveChain;
}
function markDirty(key, what) {
  closeDrawer();
  if (key === 'config') return saveConfig(what || '設定を更新');
  setDirty(key, true);
}
const pad = n => String(n).padStart(2, '0');
function fmt(d) {   // Date -> 'YYYY/MM/DD HH:MM:SS' (日本時間)
  const j = new Date(d.getTime() + 9 * 3600e3);
  return `${j.getUTCFullYear()}/${pad(j.getUTCMonth() + 1)}/${pad(j.getUTCDate())} ${pad(j.getUTCHours())}:${pad(j.getUTCMinutes())}:${pad(j.getUTCSeconds())}`;
}
function parse(s) { // 'YYYY/MM/DD HH:MM:SS' (日本時間) -> epoch ms
  const m = /^(\d{4})\/(\d{2})\/(\d{2}) (\d{2}):(\d{2}):(\d{2})$/.exec(s || '');
  return m ? Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4] - 9, +m[5], +m[6]) : NaN;
}
function fromInput(v) { // datetime-local の値 (日本時間として扱う) -> 'YYYY/MM/DD HH:MM:SS'
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2}))?/.exec(v || '');
  return m ? `${m[1]}/${m[2]}/${m[3]} ${m[4]}:${m[5]}:${m[6] || '00'}` : null;
}
const norm = s => String(s).replace(/[\s　]/g, '').toLowerCase();
const mapCmp = (a, b) => { const [a1, a2] = a.split('-').map(Number), [b1, b2] = b.split('-').map(Number); return a1 - b1 || a2 - b2; };
const nodeCmp = (a, b) => a.localeCompare(b, 'en', { numeric: true });
// 絞り込み: 空白区切りの語がすべて含まれていれば一致 (「1-3 大井」「大井 J」など)
const matchQ = (key, raw) => String(raw).split(/[\s\u3000]+/).filter(Boolean).every(t => key.includes(norm(t)));
const splitNames = s => s.split(/[、,\n]+/).map(x => x.trim()).filter(Boolean);
let nameByNorm = {}, tiByNorm = {};
function canon(name) { return nameByNorm[norm(name)] || name.trim(); }

// ---------------------------------------------------------------- 読み込み
async function loadAll() {
  const keys = ['config', 'resident', 'history', 'drop', 'master', 'routes', 'log', 'lastdrop', 'limpage', 'judge', 'limstatus'];
  const res = await Promise.all(keys.map(k => api('/api/file/' + k)));
  keys.forEach((k, i) => { S[k] = res[i].content; S.sha[k] = res[i].sha; });
  S.config = Object.assign({ updates: [], limited_manual: [], limited_exclude: [], limited_keep: [], auto_resident_exclude: [], resident_force: [], history_months: 12,
    kanlog_rates: true, kanlog_limited: true, kanlog_auto_update: true, kanlog_exclude: [], rate_period: 'table' }, S.config || {});
  delete S.config.end_dates;   // 終了日の機能は廃止
  S.resident = S.resident || {};
  S.history = Array.isArray(S.history) ? S.history : [];
  nameByNorm = {}; tiByNorm = {};
  const ids = Object.keys(S.master || {}).map(Number).sort((a, b) => b - a);
  for (const id of ids) { const v = S.master[id]; nameByNorm[norm(v.name)] = v.name; tiByNorm[norm(v.name)] = v.ti; }
  const dl = $('shipNames');
  dl.replaceChildren(...Object.values(nameByNorm).sort((a, b) => a.localeCompare(b, 'ja')).map(n => el('option', { value: n })));
  ['resident', 'history'].forEach(k => setDirty(k, false));
  lastLoad = Date.now();
  setState(`読み込み ${clock()}`);
  renderAll();
}
function renderAll() {
  renderDash(); renderLog(); renderUpdates(); fillMapSelects(); renderResident(); renderJudge(); renderLimited(); renderLimStatus(); renderLastDrop(); renderHistory(); renderKanlog();
}

// ---------------------------------------------------------------- 保存
async function save(key, btn) {
  if (key === 'resident') readResidentTable();
  const label = { config: '設定', resident: '常駐リスト', history: '更新履歴' }[key];
  btn.disabled = true;
  try {
    const r = await api('/api/file/' + key, { content: S[key], sha: S.sha[key], message: `管理画面: ${label}を更新` });
    S.sha[key] = r.sha;
    setDirty(key, false);
    setState(`保存しました ${clock()}`);
    toast(key === 'config' ? '保存しました。再集計が自動で始まります（数分後に公開ページへ反映）' : '保存しました');
    if (key === 'config') watchRuns();
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false;
  }
}

// ---------------------------------------------------------------- 状況
function renderDash() {
  const d = S.drop || {};
  let nLim = 0, nMan = 0;
  for (const nodes of Object.values(d.maps || {})) for (const v of Object.values(nodes)) for (const r of v.ships) {
    if (r[2]) { nLim++; if (r[7] === 'manual') nMan++; }
  }
  const rows = [
    ['最終集計', d.generated || '未実行'],
    ['集計対象の報告', d.records ? `${d.records.toLocaleString()} 件（${d.data_from || '?'} ～ ${d.data_to || '?'}）` : 'なし'],
    ['有効なアップデート日時', d.cutoff || 'なし（全期間）'],
    ['常設の判定期間', ((S.judge || {}).months || []).length ? `${S.judge.months[0]} 〜 ${S.judge.months[S.judge.months.length - 1]}（設定 ${S.config.history_months} か月）` : 'なし'],
    ['限定ドロップ', `${nLim} 件（うち手動 ${nMan} 件）`],
    ['誤記録として除外', (S.drop && S.drop.rejected != null) ? `${Number(S.drop.rejected).toLocaleString()} 件（判定期間の合計）` : '—'],
    ['海域数', Object.keys(d.maps || {}).length],
    ['艦ろぐ', d.kanlog ? `${d.kanlog.maps} 海域（サイトの更新 ${d.kanlog.site_updated || '?'}）・率に${d.kanlog.rates ? '足す' : '足さない'}・限定の印を${d.kanlog.limited ? '使う' : '使わない'}` : '使っていない'],
  ];
  $('rateMode').value = S.config.rate_mode || 'node_s';
  $('histMonths').value = String(S.config.history_months || 12);
  $('ratePeriod').value = S.config.rate_period || 'table';
  const jm = (S.judge || {}).months || [];
  $('histMonthsNow').textContent = jm.length ? `いま判定に使えている月: ${jm[0]} 〜 ${jm[jm.length - 1]}（${jm.length} か月）` : '';
  $('dashInfo').replaceChildren(...rows.flatMap(([k, v]) => [el('dt', {}, k), el('dd', {}, String(v))]));
}
// ---------------------------------------------------------------- データ更新の記録
const signed = n => (n > 0 ? '+' : '') + Number(n).toLocaleString();
function renderLog() {
  const list = (Array.isArray(S.log) ? S.log : []).slice().reverse();
  const trig = { schedule: '定時の自動更新', workflow_dispatch: '手動の再集計', push: '設定の保存', manual: '手元で実行' };
  paged('logList', list, (e) => {
    const parts = [];
    if (e.drop_added !== null && e.drop_added !== undefined) parts.push(`ドロップ記録 ${signed(e.drop_added)}件`);
    if (e.build_added !== null && e.build_added !== undefined) parts.push(`建造記録 ${signed(e.build_added)}件`);
    const tags = [];
    if (e.limited_added_n) tags.push(el('span', { class: 'tag ok' }, `限定 +${e.limited_added_n}`));
    if (e.limited_removed_n) tags.push(el('span', { class: 'tag ng' }, `限定 −${e.limited_removed_n}`));
    if (e.resident_added_n) tags.push(el('span', { class: 'tag ok' }, `常駐 +${e.resident_added_n}`));
    if (e.resident_removed_n) tags.push(el('span', { class: 'tag ng' }, `常駐 −${e.resident_removed_n}`));
    if (!tags.length) tags.push(el('span', { class: 'tag' }, '掲載内容の変化なし'));
    const group = (label, arr, n) => (n ? el('div', {}, el('b', {}, `${label}（${n}件）`), ' ', arr.join('、') + (n > arr.length ? ` ほか${n - arr.length}件` : '')) : null);
    return el('details', {},
      el('summary', {},
        el('span', { class: 'when' }, (e.at || '').slice(5, 16)),
        el('span', { class: 'trig' }, trig[e.trigger] || e.trigger || ''),
        el('span', { class: 'nums' }, parts.join(' / ') || '件数の変化なし'), ...tags),
      el('div', { class: 'log-body' },
        el('div', {}, `集計後の合計: ドロップ ${Number(e.drop_records || 0).toLocaleString()}件（${(e.months || []).join('、')}、${e.data_to || '?'} まで） / 建造 ${Number(e.build_records || 0).toLocaleString()}件 / 限定 ${e.limited}件・常駐 ${e.resident}件`),
        e.cutoff ? el('div', {}, `限定の基準: ${e.cutoff} 以降`) : null,
        group('限定に追加', e.limited_added || [], e.limited_added_n),
        group('限定から外れた', e.limited_removed || [], e.limited_removed_n),
        group('常駐に追加', e.resident_added || [], e.resident_added_n),
        group('常駐から削除', e.resident_removed || [], e.resident_removed_n),
        ...(e.notes || []).map(n => el('div', { class: 'warn' }, n))));
  }, { empty: 'まだ記録がありません。次の集計から記録されます。' });
}

// ---------------------------------------------------------------- 最終ドロップ
let ldRows = null;
function buildLdRows() {
  const kind = {};
  for (const [m, nodes] of Object.entries((S.drop || {}).maps || {})) for (const [node, v] of Object.entries(nodes)) for (const r of v.ships) kind[`${m}|${node}|${r[0]}`] = r[2] ? 'limited' : 'normal';
  for (const [m, node, ship] of (S.drop || {}).single_hidden || []) kind[`${m}|${node}|${ship}`] = 'single';
  const ongoing = (S.limpage || {}).ongoing || {};   // 限定ページで継続中 (海域 -> 艦)
  const rows = [];
  for (const [m, nodes] of Object.entries((S.lastdrop || {}).maps || {})) for (const [node, ships] of Object.entries(nodes)) for (const [ship, v] of Object.entries(ships)) {
    const [at, count] = Array.isArray(v) ? v : [v, null];
    let k = kind[`${m}|${node}|${ship}`];
    if (!k) k = ((ongoing[m] || []).includes(ship) || limitedEvents(m, node, ship).some(e => !e.ended)) ? 'page' : 'none';
    rows.push({ map: m, node, ship, at, count, t: parse(at + ':00'), kind: k, key: norm(`${m}-${node} ${ship}`) });
  }
  return rows;
}
function renderLastDrop() {
  ldRows = buildLdRows();
  const months = (S.lastdrop || {}).months || [];
  $('ldRange').textContent = months.length ? ` 対象: ${months[0]} ～ ${months[months.length - 1]} の記録。` : ' まだデータがありません。次の集計で作られます。';
  drawLastDrop();
}
function drawLastDrop() {
  const q = $('ldFilter').value, k = $('ldKind').value, sort = $('ldSort').value;
  let rows = ldRows.filter(r => (k === 'all' || r.kind === k) && matchQ(r.key, q));
  const cmp = {
    old: (a, b) => a.t - b.t, new: (a, b) => b.t - a.t, count: (a, b) => (b.count || 0) - (a.count || 0),
    place: (a, b) => mapCmp(a.map, b.map) || nodeCmp(a.node, b.node) || a.ship.localeCompare(b.ship, 'ja'),
    ship: (a, b) => a.ship.localeCompare(b.ship, 'ja') || mapCmp(a.map, b.map) || nodeCmp(a.node, b.node),
  }[sort];
  rows.sort(cmp);
  const now = Date.now();
  const label = { limited: ['限定', 'wait'], normal: ['常設', ''], none: ['どちらでもない', 'ng'], page: ['継続中だが未確認', 'ng'], single: ['1隻報告', ''] };
  paged('ldTable', rows, r => {
    const h = (now - r.t) / 3600e3;
    const ago = h < 48 ? `${Math.max(0, Math.round(h))}時間前` : `${Math.floor(h / 24)}日前`;
    return el('tr', {},
      el('td', {}, r.ship), el('td', {}, r.map), el('td', {}, r.node),
      ldReasonCell(r, label),
      el('td', { class: 'num' }, r.at), el('td', { class: 'num' }, ago),
      el('td', { class: 'num' }, r.count === null ? '' : Number(r.count).toLocaleString()));
  }, { key: [q, k, sort].join('|'), empty: '該当なし' });
}

// 区分の欄: 公開していないものは理由も出す (常設の判定の理由と同じ)
function ldReasonCell(r, label) {
  const j = r.kind !== 'normal' && r.kind !== 'limited'
    ? jgRows.find(x => x.map === r.map && x.node === r.node && norm(x.ship) === norm(r.ship)) : null;
  const why = j && j.reason ? j.reason : '';
  return el('td', { title: why }, el('span', { class: 'tag ' + label[r.kind][1] }, label[r.kind][0]), why ? el('div', { class: 'sub reason' }, why) : null);
}

async function loadRuns() {
  try {
    const { runs } = await api('/api/runs');
    const ev = { schedule: '毎日の自動実行', workflow_dispatch: '手動', push: '設定の保存' };
    paged('runsTable', runs, r => {
      const st = r.status !== 'completed' ? ['実行中', 'wait'] : r.conclusion === 'success' ? ['成功', 'ok'] : [r.conclusion || '失敗', 'ng'];
      return el('tr', {},
        el('td', { class: 'num' }, fmt(new Date(r.created_at))),
        el('td', {}, ev[r.event] || r.event),
        el('td', {}, el('span', { class: 'tag ' + st[1] }, st[0])),
        el('td', {}, el('a', { href: r.url, target: '_blank', rel: 'noopener' }, 'ログ')));
    });
    return runs;
  } catch (e) { toast(e.message, true); return []; }
}

// 再集計が終わるまで状況を見張り、終わったら公開中のデータを読み直す
let watchTimer = null;
function watchRuns() {
  clearInterval(watchTimer);
  let n = 0, seenRunning = false;
  watchTimer = setInterval(async () => {
    const runs = await loadRuns();
    const running = runs.some(r => r.status !== 'completed');
    seenRunning = seenRunning || running;
    if ((seenRunning && !running) || ++n > 60) {
      clearInterval(watchTimer);
      if (seenRunning) {
        try {
          const [r, l, d, j] = await Promise.all(['drop', 'log', 'lastdrop', 'judge'].map(k => api('/api/file/' + k)));
          S.drop = r.content; S.log = l.content; S.lastdrop = d.content; S.judge = j.content;
          renderDash(); renderLog(); renderJudge(); renderLimited(); renderLastDrop();
          toast('再集計が終わりました。公開ページには 1〜2 分で反映されます');
        } catch (e) { /* 次の「最新に更新」で読み直す */ }
      }
    }
  }, 8000);
}
let lastLoad = 0;
async function reloadAll(silent) {
  if (dirty.size && !confirm('未保存の変更（常駐リスト・更新履歴）があります。破棄して最新を読み込みますか？')) return;
  setState('読み込み中…');
  try { await loadAll(); await loadRuns(); if (!silent) toast('最新の状態を読み込みました'); }
  catch (e) { setState('読み込めませんでした', true); toast(e.message, true); }
}

// ---------------------------------------------------------------- アップデート日時
function renderUpdates() {
  const now = Date.now();
  const list = S.config.updates.slice().sort((a, b) => parse(b.at) - parse(a.at));
  const eff = list.find(u => parse(u.at) <= now);
  paged('updTable', list, u => {
    const t = parse(u.at);
    const tag = t > now ? ['予約（未来）', 'wait'] : u === eff ? ['有効', 'ok'] : ['過去', ''];
    return el('tr', {},
      el('td', { class: 'num' }, u.at), el('td', {}, u.note || ''),
      el('td', {}, el('span', { class: 'tag ' + tag[1] }, tag[0])),
      el('td', {}, el('button', { class: 'btn small danger', on: { click: () => { S.config.updates.splice(S.config.updates.indexOf(u), 1); markDirty('config', `アップデート日時 ${u.at} を削除`); renderUpdates(); } } }, '削除')));
  }, { empty: 'まだ登録されていません' });
}

// ---------------------------------------------------------------- 常駐リスト
function fillMapSelects() {
  const maps = [...new Set([...Object.keys(S.resident), ...Object.keys(S.routes || {})])].sort(mapCmp);
  const opts = (first) => [...(first ? [el('option', { value: '' }, first)] : []), ...maps.map(m => el('option', { value: m }, m))];
  const cur = $('resMap').value;
  $('resMap').replaceChildren(...Object.keys(S.resident).sort(mapCmp).map(m => el('option', { value: m }, m)));
  if (cur && S.resident[cur]) $('resMap').value = cur;
  $('manMap').replaceChildren(...opts());
  const kc = $('klxMap').value;
  $('klxMap').replaceChildren(...opts());
  if (kc) $('klxMap').value = kc;
}
function renderResident() {
  const m = $('resMap').value;
  const nodes = S.resident[m] || {};
  const head = el('tr', {}, el('th', {}, 'マス'), ...TYPES.map(t => el('th', {}, t)));
  const rows = Object.keys(nodes).sort(nodeCmp).map(node => el('tr', { 'data-node': node },
    el('td', { class: 'node' }, node, el('br'),
      el('button', { class: 'btn small danger', on: { click: () => { if (confirm(`${m}-${node} を削除しますか？`)) { readResidentTable(); delete S.resident[m][node]; markDirty('resident'); renderResident(); } } } }, '削除')),
    ...nodes[node].map((names, ti) => el('td', { class: 'c' + ti },
      el('textarea', { rows: Math.max(2, Math.ceil(names.join('、').length / (ti === 4 ? 17 : 7))), value: names.join('、'), on: { input: () => markDirty('resident'), change: checkResidentNames } }),
      residentLast(m, node, names)))));
  $('resTable').replaceChildren(el('thead', {}, head), el('tbody', {}, ...rows));
  $('resTable').dataset.map = m;
  checkResidentNames();
}
// ---------------------------------------------------------------- 常設の判定 (data/judge.json)
const JG_CLASS = { continuous: 'ok', added: 'ok', new: 'ok', stopped: 'ng', intermittent: 'ok', misreport: 'ng', fewnode: 'ng', none: '' };
const JG_WHY = { continuous: '', added: '', was_limited: '限定は終了済み・その後も出ている', manual: '手動で常設', page: '限定ページで継続中', auto: '', manual_off: '手動で外した', unconfirmed: 'アップデート後に未確認・件数不足', fewnode: '', suspect: '報告が偏っている', hold: '承認待ち（初めて出た艦）', manual_lim: '手動で限定', new: '', intermittent: '再開後の率', stopped: '', misreport: '' };
let jgRows = [];
const JG_WHY_KL = { kanlog: '艦ろぐで期間限定', kanlog_only: '艦ろぐだけで出ている' };
Object.assign(JG_WHY, JG_WHY_KL);
// poi と艦ろぐの率の違いが、艦ろぐの件数の少なさ (偶然のぶれ) では説明できないほど大きいもの。
// 同じ期間の S 勝利で比べた z 値が ±4 以上 (偶然なら 1 万回に 1 回もない)
const klDiff = r => r.kl_z != null && Math.abs(r.kl_z) >= 4;
const pct = x => x == null ? '—' : (x >= 10 ? x.toFixed(1) : x >= 0.1 ? x.toFixed(2) : x.toFixed(3)) + '%';
function klCell(r) {
  if (r.kl == null) return el('td', { class: 'sub' }, '艦ろぐに記録なし');
  const tip = [r.kl_lim ? `艦ろぐ: 期間限定 ${r.kl_lim}` : '', r.kl_last ? `艦ろぐの最終ドロップ: ${r.kl_last}` : '', r.kl_off ? '艦ろぐを使わない設定' : ''].filter(Boolean).join('\n');
  // 1 行に収める (表は 1 行ずつの高さでページを分けているため)。詳しくは行を押すと開く詳細に出る
  return el('td', { title: tip },
    r.kl_lim ? el('span', { class: 'tag wait' }, '期間限定') : null, r.kl_off ? el('span', { class: 'tag' }, '不使用') : null,
    el('span', { class: 'num' }, ` ${Number(r.kl).toLocaleString()} / ${Number(r.kl_n || 0).toLocaleString()} `),
    el('span', { class: 'sub' + (klDiff(r) ? ' warn' : '') }, `${pct(r.poi_rate)} / ${pct(r.kl_rate)}`),
    r.kl_lim ? el('div', { class: 'sub reason' }, `期間限定 ${r.kl_lim}`) : null);
}
function renderJudge() {
  const j = S.judge || { columns: [], rows: [], labels: {} };
  const cols = j.columns || [];
  jgRows = (j.rows || []).map(r => { const o = Object.fromEntries(cols.map((c, i) => [c, r[i]])); o.key = norm(`${o.map}-${o.node} ${o.ship}`); return o; });
  $('jgMonths').textContent = (j.months || []).length ? `対象: ${j.months[0]} 〜 ${j.months[j.months.length - 1]}、${j.generated} 時点` : 'まだ判定結果がありません。次の集計で作られます';
  const cnt = (f) => jgRows.filter(f).length;
  const pub = r => r.published === '常設';
  const items = [
    ['常設として公開', cnt(pub), 'pub常設'], ['限定として公開', cnt(r => r.published === '限定'), 'pub限定'],
    ['限定の可能性', cnt(r => r.lim && pub(r)), 'limcand'], ['報告が偏っている', cnt(r => !!r.suspect), 'suspect'],
    ['承認待ち', cnt(r => r.why === 'hold'), 'hold'], ['出なくなった', cnt(r => r.class === 'stopped'), 'stopped'],
    ['艦ろぐで限定', cnt(r => !!r.kl_lim), 'kllim'], ['艦ろぐだけ', cnt(r => r.why === 'kanlog_only'), 'klonly'], ['艦ろぐと率がはっきり違う', cnt(klDiff), 'kldiff'],
    ['Wiki と食い違う', cnt(r => (r.wiki && !pub(r)) || (!r.wiki && pub(r))), 'check'],
  ];
  $('jgSummary').replaceChildren(...items.map(([k, v, view]) => el('button', { type: 'button', class: 'chip', title: 'この一覧を表示', on: { click: () => { $('jgView').value = view; drawJudge(); } } }, el('b', {}, Number(v).toLocaleString()), el('span', {}, k))));
  drawJudge();
  renderOverrides();
}
function drawJudge() {
  const j = S.judge || {}, labels = j.labels || {};
  const q = $('jgFilter').value, view = $('jgView').value, sort = $('jgSort').value;
  const pub = r => r.published === '常設';
  const f = {
    check: r => (r.wiki && !pub(r)) || (!r.wiki && pub(r)) || r.class === 'stopped',
    wikinot: r => r.wiki && !pub(r), notwiki: r => !r.wiki && pub(r), stopped: r => r.class === 'stopped', misreport: r => r.class === 'misreport', unconfirmed: r => r.why === 'unconfirmed',
    limcand: r => r.lim && r.published === '常設', change: r => !!r.change, suspect: r => !!r.suspect, hold: r => r.why === 'hold',
    klall: r => r.kl != null, kllim: r => !!r.kl_lim, klnolim: r => r.why === 'page' && r.published === '限定' && r.kl != null && !r.kl_lim, klonly: r => r.why === 'kanlog_only', kldiff: klDiff, kloff: r => !!r.kl_off || S.config.kanlog_exclude.some(e => e.map === r.map && (!e.node || (e.node === r.node && (!e.ship || norm(e.ship) === norm(r.ship))))),
    pubnone: r => !r.published, all: () => true,
  }[view] || (r => r.published === view.slice(3));
  const rows = jgRows.filter(r => f(r) && matchQ(r.key, q));
  $('jgTable').dataset.mode = view.startsWith('kl') ? 'kl' : '';
  const cmp = {
    place: (a, b) => mapCmp(a.map, b.map) || nodeCmp(a.node, b.node) || a.ship.localeCompare(b.ship, 'ja'),
    last: (a, b) => (a.last || '').localeCompare(b.last || '') || mapCmp(a.map, b.map),
    drops: (a, b) => b.drops - a.drops,
    ship: (a, b) => a.ship.localeCompare(b.ship, 'ja') || mapCmp(a.map, b.map) || nodeCmp(a.node, b.node),
  }[sort];
  rows.sort(cmp);
  const force = S.config.resident_force, off = S.config.auto_resident_exclude;
  paged('jgTable', rows, r => {
    const a = { map: r.map, node: r.node, ship: r.ship };
    const forced = force.some(e => same(e, a)), offed = off.some(e => same(e, a));
    let btn;
    const lims = S.config.limited_manual, limd = lims.some(e => same(e, a));
    const toLim = el('button', { class: 'btn small', on: { click: () => { lims.push(Object.assign({ added: fmt(new Date()) }, a)); markDirty('config', `手動の限定を追加 ${r.map}-${r.node} ${r.ship}`); renderJudge(); renderLimited(); } } }, '限定にする');
    if (forced) btn = el('span', { class: 'tag' }, '手動で常設');
    else if (offed) btn = el('span', { class: 'tag' }, '外す設定済み');
    else if (limd) btn = el('span', { class: 'tag wait' }, '手動で限定');
    else if (r.published === '常設') btn = el('div', { class: 'btns' }, el('button', { class: 'btn small', on: { click: () => { off.push(a); markDirty('config', `常設から外す ${r.map}-${r.node} ${r.ship}`); renderJudge(); } } }, '常設から外す'), r.page !== 'ongoing' ? toLim : null);
    else btn = el('div', { class: 'btns' }, el('button', { class: 'btn small', on: { click: () => { force.push(a); markDirty('config', `常設にする ${r.map}-${r.node} ${r.ship}`); renderJudge(); } } }, '常設にする'), r.published !== '限定' && r.page !== 'ongoing' ? toLim : null);
    const why = JG_WHY[r.why] || '';
    const klx = S.config.kanlog_exclude, klOne = klx.find(e => e.map === r.map && e.node === r.node && norm(e.ship || '') === norm(r.ship));
    const klBtn = (r.kl == null || !view.startsWith('kl')) ? null : klOne
      ? el('button', { class: 'btn small', title: '艦ろぐの数と印をまた使う', on: { click: () => { klx.splice(klx.indexOf(klOne), 1); markDirty('config', `艦ろぐを使う ${r.map}-${r.node} ${r.ship}`); renderJudge(); renderKanlog(); } } }, '艦ろぐ使用')
      : r.kl_off ? el('span', { class: 'tag', title: '海域・マスごと艦ろぐを使わない設定になっています（「状況・再集計」→「艦ろぐ」）' }, '艦ろぐ不使用')
      : el('button', { class: 'btn small', title: 'この艦について、艦ろぐの数と「期間限定」の印を使わない', on: { click: () => { klx.push({ map: r.map, node: r.node, ship: r.ship }); markDirty('config', `艦ろぐを使わない ${r.map}-${r.node} ${r.ship}`); renderJudge(); renderKanlog(); } } }, '艦ろぐ除外');
    return el('tr', {},
      el('td', {}, r.map), el('td', {}, r.node), el('td', {}, r.ship),
      el('td', {}, el('span', { class: 'tag ' + (JG_CLASS[r.class] || '') }, labels[r.class] || r.class || '—'), r.rank ? el('div', { class: 'sub' }, r.rank === 'S' ? 'S勝利' : 'A/B勝利') : null),
      el('td', { title: r.reason || '' }, el('span', { class: 'tag ' + (r.published === '常設' ? '' : r.published === '限定' ? 'wait' : 'ng') }, r.published || '非公開'),
        r.reason ? el('div', { class: 'sub reason' }, r.reason) : (why ? el('div', { class: 'sub' }, why) : null)),
      el('td', { class: 'num' }, `${Number(r.drops).toLocaleString()} / ${Number(r.battles).toLocaleString()}`),
      el('td', { class: 'num' }, r.first || '—'),
      lastCell(r.map, r.node, r.ship),
      el('td', { class: 'notes' }, r.change ? el('div', {}, r.change) : null, r.lim ? el('div', { class: 'warn' }, '⚑ ' + r.lim) : null, r.suspect ? el('div', { class: 'warn' }, '⚠ ' + r.suspect) : null, !(r.change || r.lim || r.suspect) ? '—' : null),
      el('td', {}, r.wiki ? '常駐' : '—'),
      evCell(limitedEvents(r.map, r.node, r.ship), '記載なし'),
      klCell(r),
      el('td', {}, klBtn ? el('div', { class: 'btns' }, ...(btn.classList.contains('btns') ? [...btn.childNodes] : [btn]), klBtn) : btn));
  }, { key: [q, view, sort].join('|'), empty: '該当なし' });
}
function renderOverrides() {
  const table = (id, list, label, what) => paged(id, list, e => el('tr', {},
    el('td', {}, e.map), el('td', {}, e.node), el('td', {}, e.ship), lastCell(e.map, e.node, e.ship),
    el('td', {}, el('button', { class: 'btn small danger', on: { click: () => { list.splice(list.indexOf(e), 1); markDirty('config', `${what} ${e.map}-${e.node} ${e.ship}`); renderJudge(); renderLimited(); } } }, label))));
  table('forceTable', S.config.resident_force, '取り消し', '手動の常設を取り消し');
  table('autoOffTable', S.config.auto_resident_exclude, '取り消し', '常設から外すのを取り消し');
}
// 常駐の各艦の最終ドロップ。3 日以上出ていない / 記録がない艦だけを赤で出す (全部は多すぎるため)
function residentLast(map, node, names) {
  if (!names.length) return null;
  const now = Date.now();
  const old = names.map(n => [n, lastDrop(map, node, n)])
    .filter(([, v]) => !v || now - parse(v[0] + ':00') >= 72 * 3600e3);
  if (!old.length) return el('div', { class: 'res-last ok' }, '全艦 3 日以内に出ています');
  return el('div', { class: 'res-last' }, ...old.map(([n, v]) => el('div', {}, `${n}: ${v ? v[0].slice(5) : '記録なし'}`)));
}
function readResidentTable() {
  const m = $('resTable').dataset.map;
  if (!m || !S.resident[m]) return;
  for (const tr of $('resTable').tBodies[0].rows) {
    S.resident[m][tr.dataset.node] = [...tr.querySelectorAll('textarea')].map(t => [...new Set(splitNames(t.value).map(canon))]);
  }
}
function checkResidentNames() {
  const bad = new Set();
  for (const t of $('resTable').querySelectorAll('textarea')) for (const n of splitNames(t.value)) if (!nameByNorm[norm(n)]) bad.add(n);
  $('resWarn').textContent = bad.size ? `艦名マスターに無い名前: ${[...bad].join('、')}` : '';
}

// Wiki HTML -> {map: {node: [8 分類の艦名配列]}} (青字は除く)
function parseWiki(html) {
  const doc = new DOMParser().parseFromString(html, 'text/html');
  const out = {};
  for (const h of doc.querySelectorAll('h4')) {
    const mm = /^(\d-\d)\./.exec(h.textContent.trim());
    if (!mm) continue;
    let n = h.nextElementSibling, table = null;
    for (let i = 0; n && i < 6 && !table; i++, n = n.nextElementSibling) table = n.matches('table') ? n : n.querySelector('table');
    if (!table) continue;
    for (const tr of table.querySelectorAll('tbody tr')) {
      const tds = tr.children;
      if (tds.length < 9) continue;
      const head = tds[0].cloneNode(true);
      head.querySelectorAll('br').forEach(b => b.replaceWith(' '));   // 「C<br>ボス」「G<br>第一<br>ボス」
      const node = head.textContent.trim().split(/\s+/)[0];
      if (!node) continue;
      const cols = [];
      for (let ti = 0; ti < 8; ti++) {
        const tokens = [];
        const walk = (nd, blue) => {
          for (const c of nd.childNodes) {
            if (c.nodeType === 3) { if (!blue) tokens.push(...c.textContent.split(/[、,\s　]+/).filter(Boolean)); }
            else if (c.nodeType === 1) {
              if (c.tagName === 'SUP' || /note/.test(c.className || '')) continue;   // 脚注の番号
              const col = (c.style && c.style.color || '').toLowerCase();
              walk(c, blue || col === 'blue' || col === 'rgb(0, 0, 255)');
            }
          }
        };
        walk(tds[ti + 1], false);
        const names = [];
        for (let i = 0; i < tokens.length;) {   // 「De Ruyter」など空白入りの艦名をつなぐ
          let hit = 0;
          for (const k of [3, 2, 1]) {
            const cand = tokens.slice(i, i + k).join(' ').replace(/[※*]/g, '');
            if (i + k <= tokens.length && nameByNorm[norm(cand)]) { names.push(nameByNorm[norm(cand)]); hit = k; break; }
          }
          if (!hit) { names.push(tokens[i].replace(/[※*]/g, '')); hit = 1; }
          i += hit;
        }
        cols.push(names);
      }
      (out[mm[1]] = out[mm[1]] || {})[node] = cols;
    }
  }
  return out;
}
function showWikiDiff(wiki) {
  readResidentTable();
  const box = $('wikiDiff');
  const lines = [];
  const maps = [...new Set([...Object.keys(wiki), ...Object.keys(S.resident)])].sort(mapCmp);
  for (const m of maps) {
    const nodes = [...new Set([...Object.keys(wiki[m] || {}), ...Object.keys(S.resident[m] || {})])].sort(nodeCmp);
    for (const node of nodes) {
      const w = (wiki[m] || {})[node], r = (S.resident[m] || {})[node];
      if (!w) { lines.push([`${m}-${node}`, [], ['（Wiki にこのマスがありません）']]); continue; }
      if (!r) { lines.push([`${m}-${node}`, ['（常駐リストにこのマスがありません）'], []]); continue; }
      const add = [], del = [];
      for (let ti = 0; ti < 8; ti++) {
        const ws = new Set(w[ti].map(norm)), rs = new Set(r[ti].map(norm));
        for (const n of w[ti]) if (!rs.has(norm(n))) add.push(`${n}（${TYPES[ti]}）`);
        for (const n of r[ti]) if (!ws.has(norm(n))) del.push(`${n}（${TYPES[ti]}）`);
      }
      if (add.length || del.length) lines.push([`${m}-${node}`, add, del]);
    }
  }
  if (!Object.keys(wiki).length) { box.replaceChildren(el('p', { class: 'warn' }, '表を読み取れませんでした。「出撃ドロップ」ページの HTML か確認してください。')); return; }
  box.className = 'diff';
  box.replaceChildren(
    el('p', {}, lines.length ? `差分 ${lines.length} マス（Wiki ${Object.keys(wiki).length} 海域を読み取り）` : `差分はありません（Wiki ${Object.keys(wiki).length} 海域を読み取り）`),
    ...lines.map(([place, add, del]) => el('div', { class: 'd' },
      el('a', { href: '#', on: { click: e => { e.preventDefault(); const m = place.split('-').slice(0, 2).join('-'); if (S.resident[m]) { $('resMap').value = m; renderResident(); window.scrollTo({ top: 0, behavior: 'smooth' }); } } } }, place), ' ',
      add.length ? el('span', { class: 'add' }, 'Wiki にあり常駐リストに無い: ' + add.join('、') + ' ') : null,
      del.length ? el('span', { class: 'del' }, '常駐リストにあり Wiki に無い: ' + del.join('、')) : null)));
}

// ---------------------------------------------------------------- 限定ドロップ
function autoLimited() {
  const out = [];
  for (const [m, nodes] of Object.entries((S.drop || {}).maps || {})) for (const [node, v] of Object.entries(nodes)) for (const r of v.ships) {
    if (r[2] && r[7] !== 'manual') out.push({ map: m, node, ship: r[0], ti: r[1], rate: r[3], drops: r[4], n: r[5], why: r[7] });
  }
  return out.sort((a, b) => mapCmp(a.map, b.map) || nodeCmp(a.node, b.node) || a.ship.localeCompare(b.ship, 'ja'));
}
// 期間限定ドロップのページ (data/limited_page.json) と照合する
// 戻り値: [{title, start, status, ended}]  継続中のものを先に、新しい順
function limitedEvents(map, node, ship) {
  const page = S.limpage || {};
  const ev = page.events || [];
  const nn = norm(ship);
  const hits = (page.entries || [])
    .filter(([m, n, s]) => m === map && (n === null || n === node || (n === 'ボス' && ((S.drop.maps || {})[map] || {})[node]?.boss)) && norm(s) === nn)
    .map(([, , , ei, ended]) => ({ ...(ev[ei] || {}), ended: !!ended }));
  const seen = new Set();
  const list = hits.filter(h => { const k = h.title + h.start + h.ended; if (seen.has(k)) return false; seen.add(k); return true; })
    .sort((a, b) => (a.ended - b.ended) || (b.start || '').localeCompare(a.start || ''));
  // 個別のイベント表に無い、昔から続いている限定: ページ先頭の「現在継続中」一覧 (出撃ドロップの青字は使わない)
  if (!list.some(e => !e.ended) && ((page.ongoing || {})[map] || []).some(n => norm(n) === nn)) {
    list.unshift({ title: '限定ページ先頭の「現在継続中」一覧に記載（海域単位）', start: '', ended: false, note: true });
  }
  return list;
}
const evLabel = e => e.note ? e.title : `${e.title} ${e.start}〜${e.end || ''}${e.status === '終了' ? '（終了済）' : e.ended ? '（この艦は終了）' : ''}${e.memo ? `（${e.memo}）` : ''}`;
function evCell(list, emptyText) {
  if (!list.length) return el('td', { class: 'ev none' }, emptyText);
  const [first, ...rest] = list;
  return el('td', { class: 'ev' + (first.ended ? ' past' : '') },
    el('div', {}, evLabel(first)),
    rest.length ? el('div', { class: 'ev-more' }, `ほか ${rest.length} 件: ` + rest.map(evLabel).join(' / ')) : null);
}

// 最終ドロップ [日時, 回数] と、その表示用のセル (3 日以上前は赤字)
function lastDrop(map, node, ship) {
  const nodeMap = (((S.lastdrop || {}).maps || {})[map] || {})[node] || {};
  let v = nodeMap[ship];
  if (!v) {
    const nn = norm(ship);
    const hit = Object.entries(nodeMap).find(([k]) => norm(k) === nn);
    v = hit && hit[1];
  }
  if (!v) return null;
  return Array.isArray(v) ? v : [v, null];
}
function lastCell(map, node, ship) {
  const v = lastDrop(map, node, ship);
  if (!v) return el('td', { class: 'num none-cell' }, '記録なし');
  const h = (Date.now() - parse(v[0] + ':00')) / 3600e3;
  const ago = h < 48 ? `${Math.max(0, Math.round(h))}時間前` : `${Math.floor(h / 24)}日前`;
  return el('td', { class: 'num' + (h >= 72 ? ' stale' : ''), title: v[1] === null ? '' : `保存している期間で ${Number(v[1]).toLocaleString()} 回` }, `${v[0]}（${ago}）`);
}

const same = (a, b) => a.map === b.map && a.node === b.node && norm(a.ship) === norm(b.ship);
function renderLimited() {
  const q = $('limFilter').value;
  const ex = S.config.limited_exclude;
  const rows = autoLimited().filter(a => !ex.some(e => same(e, a)))
    .filter(a => matchQ(norm(`${a.map}-${a.node} ${a.ship}`), q));
  paged('autoTable', rows, a => {
    const excluded = false;
    return el('tr', {},
      el('td', {}, a.map), el('td', {}, a.node), el('td', {}, a.ship),
      el('td', { class: 'num' }, a.rate === null ? '—' : a.rate + '%'),
      el('td', { class: 'num' }, `${a.drops} / ${a.n}`),
      el('td', {}, a.why === 'page' ? '限定ページで継続中' : a.why === 'kanlog' ? '艦ろぐで期間限定' : judgeLabel(a.map, a.node, a.ship)),
      lastCell(a.map, a.node, a.ship),
      evCell(limitedEvents(a.map, a.node, a.ship), '限定ページに記載なし'),
      el('td', {}, excluded ? el('span', { class: 'tag' }, '除外予定') : [
        el('button', { class: 'btn small', on: { click: () => { ex.push({ map: a.map, node: a.node, ship: a.ship }); markDirty('config', `限定から除外 ${a.map}-${a.node} ${a.ship}`); renderLimited(); } } }, '除外'), ' ',
        el('button', { class: 'btn small', on: { click: () => { S.config.resident_force.push({ map: a.map, node: a.node, ship: a.ship }); markDirty('config', `常設にする ${a.map}-${a.node} ${a.ship}`); renderLimited(); renderJudge(); } } }, '常設にする')]));
  }, { key: q, empty: '該当なし' });

  // 1 隻報告で載せていないもの / 復元したもの
  const keepList = S.config.limited_keep;
  const singles = ((S.drop || {}).single_hidden || []).map(([map, node, ship, n]) => ({ map, node, ship, n }))
    .filter(a => !keepList.some(e => same(e, a)));
  paged('singleTable', singles, a => el('tr', {},
    el('td', {}, a.map), el('td', {}, a.node), el('td', {}, a.ship), el('td', { class: 'num' }, Number(a.n).toLocaleString()),
    lastCell(a.map, a.node, a.ship),
    evCell(limitedEvents(a.map, a.node, a.ship), '記載なし'),
    el('td', {}, el('button', { class: 'btn small', on: { click: () => { keepList.push({ map: a.map, node: a.node, ship: a.ship }); markDirty('config', `1隻報告を復元 ${a.map}-${a.node} ${a.ship}`); renderLimited(); } } }, '復元'))));
  paged('keepTable', keepList, e => el('tr', {},
    el('td', {}, e.map), el('td', {}, e.node), el('td', {}, e.ship), lastCell(e.map, e.node, e.ship),
    el('td', {}, el('button', { class: 'btn small danger', on: { click: () => { keepList.splice(keepList.indexOf(e), 1); markDirty('config', `復元を取り消し ${e.map}-${e.node} ${e.ship}`); renderLimited(); } } }, '取り消し'))));

  const man = S.config.limited_manual;
  paged('manTable', man, e => el('tr', {},
    el('td', {}, e.map), el('td', {}, e.node), el('td', {}, e.ship), el('td', { class: 'num' }, e.added || ''), lastCell(e.map, e.node, e.ship),
    el('td', {}, el('button', { class: 'btn small danger', on: { click: () => { man.splice(man.indexOf(e), 1); markDirty('config', `手動の限定を削除 ${e.map}-${e.node} ${e.ship}`); renderLimited(); } } }, '削除'))));
  paged('exTable', ex, e => el('tr', {},
    el('td', {}, e.map), el('td', {}, e.node), el('td', {}, e.ship), lastCell(e.map, e.node, e.ship),
    el('td', {}, el('button', { class: 'btn small danger', on: { click: () => { ex.splice(ex.indexOf(e), 1); markDirty('config', `除外を解除 ${e.map}-${e.node} ${e.ship}`); renderLimited(); } } }, '解除'))));
}
// ---------------------------------------------------------------- 限定ページ (Wiki) の取得状況と HTML の送信
// ---------------------------------------------------------------- 艦ろぐ
let KL = { meta: null, runs: [] };
function renderKanlog() {
  const c = S.config;
  $('klRates').checked = c.kanlog_rates !== false; $('klLimited').checked = c.kanlog_limited !== false; $('klAuto').checked = c.kanlog_auto_update !== false;
  const m = KL.meta || {}, k = (S.drop || {}).kanlog;
  const t = x => x ? fmt(new Date(x * 1000)) : '—';
  const pages = m.pages || {}, bad = Object.entries(pages).filter(([, v]) => v !== 'ok');
  const rows = [
    ['サイトの更新日時', m.site_updated || '—'],
    ['最後にページを取った日時', t(m.fetched_at)],
    ['最後に確かめた日時', t(m.checked_at) + (m.ok === false ? '（失敗あり）' : '')],
    ['取ったページ', Object.keys(pages).length ? `${Object.keys(pages).length - bad.length} / ${Object.keys(pages).length}` + (bad.length ? `（失敗: ${bad.map(([p]) => p).join('、')}）` : '') : '—'],
    ['最後の知らせ', m.message || '—'],
    ['サーバーの見張り', !KL.watch ? '—' : !KL.watch.enabled ? '止めている（.env の KANLOG_WATCHDOG=0）'
      : (KL.watch.message || '待機中（奇数時の 20〜50 分に、その時間の取得が動いたかを確かめます）') + (KL.watch.last_dispatch ? `／最後にサーバーから起動: ${t(KL.watch.last_dispatch)}` : '')],
    ['集計に使った分', k ? `${k.maps} 海域・艦 ${Number(k.pairs).toLocaleString()} 組（うち期間限定 ${k.limited_pairs} 組）・サイトの更新 ${k.site_updated}` : 'まだ使っていません（次の集計から使います）'],
  ];
  $('klStatus').replaceChildren(...rows.flatMap(([a, b]) => [el('dt', {}, a), el('dd', { class: a === '最後の知らせ' && m.ok === false ? 'warn' : '' }, String(b))]));
  const ev = { schedule: '2 時間ごとの自動実行', workflow_dispatch: '手動' };
  paged('klRuns', KL.runs, r => {
    const st = r.status !== 'completed' ? ['実行中', 'wait'] : r.conclusion === 'success' ? ['成功', 'ok'] : [r.conclusion || '失敗', 'ng'];
    return el('tr', {}, el('td', { class: 'num' }, fmt(new Date(r.created_at))), el('td', {}, ev[r.event] || r.event),
      el('td', {}, el('span', { class: 'tag ' + st[1] }, st[0])), el('td', {}, el('a', { href: r.url, target: '_blank', rel: 'noopener' }, 'ログ')));
  }, { empty: 'まだ実行されていません' });
  const list = c.kanlog_exclude;
  paged('klxTable', list.slice().sort((a, b) => mapCmp(a.map, b.map) || nodeCmp(a.node || '', b.node || '')), e => el('tr', {},
    el('td', {}, e.map), el('td', {}, e.node || '（全体）'), el('td', {}, e.ship || '（全体）'),
    el('td', {}, el('button', { class: 'btn small danger', on: { click: () => { list.splice(list.indexOf(e), 1); markDirty('config', `艦ろぐを使う ${e.map}${e.node ? '-' + e.node : ''} ${e.ship || ''}`); renderKanlog(); renderJudge(); } } }, '取り消し'))),
    { empty: 'なし（すべて使う）' });
}
async function loadKanlog() {
  try { KL = await api('/api/kanlog'); } catch (e) { toast(e.message, true); }
  renderKanlog(); renderLimStatus();
}
function renderLimStatus() {
  const W = (typeof KL !== 'undefined' && KL) ? KL.wiki : null;
  const st = S.limstatus || {}, pg = st.page || (S.limpage ? { events: (S.limpage.events || []).length, entries: (S.limpage.entries || []).length, ongoing: Object.keys(S.limpage.ongoing || {}).length } : null);
  const t = x => x ? fmt(new Date(x * 1000)) : '—';
  const files = st.files || {};
  const rows = [
    ['読み取った内容', pg ? `イベント ${pg.events} 件・艦 ${pg.entries} 件・継続中一覧 ${pg.ongoing} 海域` : '—'],
    ['サーバーが最後に取りに行った日時', !W ? '—' : !W.enabled ? '止めている（.env の WIKI_FETCH=0）' : t(W.last_try)],
    ['サーバーが最後に取れた日時', W ? t(W.last_ok) : '—'],
    ['サーバーが最後に送った日時（内容が変わった）', W ? t(W.last_change) : '—'],
    ['サーバーの知らせ', W?.message || '—'],
    ['読み取った原本が最後に変わった日時', t(st.changed_at)],
    ['今のページ', files['current.html'] ? `イベント ${files['current.html'].events} 件・継続中一覧 ${files['current.html'].ongoing} 海域` : 'なし'],
    ['アーカイブ', files['archive.html'] ? `イベント ${files['archive.html'].events} 件` : 'なし'],
  ];
  $('limStatus').replaceChildren(...rows.flatMap(([k, v]) => [el('dt', {}, k), el('dd', { class: k === '最後の知らせ' && st.ok === false ? 'warn' : '' }, v)]));
}
document.querySelectorAll('input[data-limsrc]').forEach(inp => inp.addEventListener('change', async e => {
  const f = e.target.files[0], which = e.target.dataset.limsrc;
  e.target.value = '';
  if (!f) return;
  const msg = $('limUploadMsg');
  msg.textContent = '送信中...';
  try {
    const html = await f.text();
    await api('/api/limsrc/' + which, { html });
    msg.textContent = `${which === 'current' ? '今のページ' : 'アーカイブ'}を保存しました。数分後に再集計されます。`;
    toast('限定ページの HTML を保存しました');
    watchRuns();
  } catch (err) { msg.textContent = ''; toast(err.message, true); }
}));

// データの判定 (常設にならなかった理由) を短く
function judgeLabel(map, node, ship) {
  const r = jgRows.find(r => r.map === map && r.node === node && norm(r.ship) === norm(ship));
  if (!r) return '';
  return `データ: ${((S.judge || {}).labels || {})[r.class] || r.class}`;
}
// ---------------------------------------------------------------- 更新履歴
function renderHistory() {
  paged('histList', S.history.map((h, i) => [h, i]).reverse(), ([h, i]) => el('div', { class: 'hist' },
    el('div', { class: 'row' },
      el('input', { type: 'text', value: h['更新日時'] || '', size: 12, on: { input: e => { h['更新日時'] = e.target.value; markDirty('history'); } } }),
      h.auto ? el('span', { class: 'tag' }, '自動') : null,
      el('span', { class: 'grow' }),
      el('button', { class: 'btn small danger', on: { click: () => { S.history.splice(i, 1); markDirty('history'); renderHistory(); } } }, '削除')),
    el('textarea', { rows: Math.max(2, (h['更新内容'] || []).length), value: (h['更新内容'] || []).join('\n'), on: { input: e => { h['更新内容'] = e.target.value.split('\n').map(x => x.trim()).filter(Boolean); markDirty('history'); } } })), { empty: 'まだありません' });
}

// ---------------------------------------------------------------- イベント
document.querySelectorAll('#tabs button').forEach(b => b.addEventListener('click', () => {
  if (b.dataset.tab !== 'resident') readResidentTable();
  document.querySelectorAll('#tabs button').forEach(x => x.classList.toggle('active', x === b));
  document.querySelectorAll('main>section').forEach(s => s.classList.toggle('active', s.id === 'tab-' + b.dataset.tab));
  closeDrawer();
  redrawVisible();
}));
document.querySelectorAll('.btn.save').forEach(b => b.addEventListener('click', () => save(b.dataset.save, b)));
$('rerunBtn').addEventListener('click', async e => {
  e.target.disabled = true;
  try { await api('/api/rerun', {}); toast('再集計を開始しました'); watchRuns(); }
  catch (err) { toast(err.message, true); }
  finally { setTimeout(() => { e.target.disabled = false; }, 5000); }
});
$('rateMode').addEventListener('change', e => {
  S.config.rate_mode = e.target.value;
  markDirty('config', `ドロップ率の計算方法を変更 (${e.target.value})`);
});
$('runsReload').addEventListener('click', () => reloadAll());
$('reloadBtn').addEventListener('click', () => reloadAll());
// 別の端末で変更したあとにこの画面へ戻ってきたら、自動で最新を読み込む
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible' && !dirty.size && Date.now() - lastLoad > 30000) reloadAll(true);
});
$('updAdd').addEventListener('click', () => {
  const at = fromInput($('updAt').value);
  if (!at) return toast('日時を入力してください', true);
  if (S.config.updates.some(u => u.at === at)) return toast('同じ日時が登録済みです', true);
  S.config.updates.push({ at, note: $('updNote').value.trim() });
  $('updAt').value = ''; $('updNote').value = '';
  markDirty('config', `アップデート日時 ${at} を追加`); renderUpdates();
});
$('resMap').addEventListener('change', () => { readResidentTable(); renderResident(); });
$('resAddNode').addEventListener('click', () => {
  const m = $('resMap').value;
  const node = (prompt(`${m} に追加するマス名（例: K）`) || '').trim();
  if (!node) return;
  readResidentTable();
  if (S.resident[m][node]) return toast('そのマスは既にあります', true);
  S.resident[m][node] = TYPES.map(() => []);
  markDirty('resident'); renderResident();
});
$('resAddMap').addEventListener('click', () => {
  const m = (prompt('追加する海域（例: 7-6）') || '').trim();
  if (!/^\d+-\d+$/.test(m)) return m ? toast('「7-6」の形式で入力してください', true) : null;
  readResidentTable();
  if (!S.resident[m]) { S.resident[m] = {}; markDirty('resident'); }
  fillMapSelects(); $('resMap').value = m; renderResident();
});
$('wikiFile').addEventListener('change', async e => {
  const f = e.target.files[0];
  if (!f) return;
  try { showWikiDiff(parseWiki(await f.text())); } catch (err) { toast('解析に失敗しました: ' + err.message, true); }
});
$('limFilter').addEventListener('input', renderLimited);
['jgFilter', 'jgView', 'jgSort'].forEach(id => $(id).addEventListener(id === 'jgFilter' ? 'input' : 'change', drawJudge));
$('ratePeriod').addEventListener('change', e => {
  S.config.rate_period = e.target.value;
  markDirty('config', `常設の率を出す期間を変更 (${e.target.value})`);
});
[['klRates', 'kanlog_rates', 'ドロップ率に艦ろぐの件数を足す'], ['klLimited', 'kanlog_limited', '艦ろぐの期間限定の印を使う'], ['klAuto', 'kanlog_auto_update', '艦ろぐを取ったら再集計する']].forEach(([id, key, what]) =>
  $(id).addEventListener('change', e => { S.config[key] = e.target.checked; markDirty('config', `${what}: ${e.target.checked ? 'する' : 'しない'}`); renderKanlog(); }));
$('klxAdd').addEventListener('click', () => {
  const e = { map: $('klxMap').value, node: $('klxNode').value.trim().toUpperCase(), ship: $('klxShip').value.trim() ? canon($('klxShip').value) : '' };
  if (!e.map) return toast('海域を選んでください', true);
  if (e.ship && !e.node) return toast('艦名を入れるときはマスも入れてください', true);
  if (S.config.kanlog_exclude.some(x => x.map === e.map && (x.node || '') === e.node && norm(x.ship || '') === norm(e.ship))) return toast('登録済みです', true);
  S.config.kanlog_exclude.push(e);
  $('klxNode').value = ''; $('klxShip').value = '';
  markDirty('config', `艦ろぐを使わない ${e.map}${e.node ? '-' + e.node : ''} ${e.ship}`); renderKanlog(); renderJudge();
});
$('klRun').addEventListener('click', async e => {
  e.target.disabled = true;
  try { await api('/api/kanlog/run', {}); toast('艦ろぐの取得を始めました。取れたら再集計も自動で始まります（合わせて数分）'); setTimeout(loadKanlog, 6000); watchRuns(); }
  catch (err) { toast(err.message, true); }
  finally { setTimeout(() => { e.target.disabled = false; }, 8000); }
});
$('klReload').addEventListener('click', () => loadKanlog());
$('wikiRun').addEventListener('click', async e => {
  e.target.disabled = true;
  try { const r = await api('/api/wiki/run', {}); toast(r.message || '取得しました'); loadKanlog(); if (r.changed) watchRuns(); }
  catch (err) { toast(err.message, true); }
  finally { e.target.disabled = false; }
});
$('histMonths').addEventListener('change', e => {
  S.config.history_months = Number(e.target.value);
  markDirty('config', `常設を判定する期間を ${e.target.value} か月に変更`);
});
['ldFilter', 'ldKind', 'ldSort'].forEach(id => $(id).addEventListener(id === 'ldFilter' ? 'input' : 'change', drawLastDrop));
$('manAdd').addEventListener('click', () => {
  const e = { map: $('manMap').value, node: $('manNode').value.trim(), ship: canon($('manShip').value), added: fmt(new Date()) };
  if (!e.map || !e.node || !e.ship) return toast('海域・マス・艦名を入力してください', true);
  if (!nameByNorm[norm(e.ship)] && !confirm(`「${e.ship}」は艦名マスターにありません。このまま追加しますか？`)) return;
  if (S.config.limited_manual.some(x => same(x, e))) return toast('登録済みです', true);
  S.config.limited_manual.push(e);
  $('manShip').value = '';
  markDirty('config', `手動の限定を追加 ${e.map}-${e.node} ${e.ship}`); renderLimited();
});
$('manClear').addEventListener('click', () => {
  if (!S.config.limited_manual.length || !confirm(`手動で追加した ${S.config.limited_manual.length} 件をすべて削除しますか？`)) return;
  S.config.limited_manual = [];
  markDirty('config', '手動の限定をすべて削除'); renderLimited();
});
$('histAdd').addEventListener('click', () => {
  S.history.push({ '更新日時': fmt(new Date()).slice(0, 10), '更新内容': [] });
  markDirty('history'); renderHistory();
});
window.addEventListener('beforeunload', e => { if (dirty.size) { e.preventDefault(); e.returnValue = ''; } });
$('logoutForm').addEventListener('submit', () => dirty.clear());
window.addEventListener('pagehide', () => clearInterval(watchTimer));

initLayout();
loadAll().then(() => Promise.all([loadRuns(), loadKanlog()])).catch(e => toast(e.message, true));
