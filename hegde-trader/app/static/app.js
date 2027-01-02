'use strict';
{
const $ = (id) => document.getElementById(id);
let state = null, lastGood = 0, checked = null, openSymbol = null, openMode = 'swing', chartKind = 'daily', chartData = null, company = null, timer = null;

/* ---------------------------------------------------------------- small helpers */
// Everything reaches the page as text nodes, never as markup.
function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k === 'class') el.className = v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids.flat()) if (kid !== null && kid !== undefined && kid !== false) el.append(kid);
  return el;
}
const nf = (d) => new Intl.NumberFormat('en-IN', { minimumFractionDigits: d, maximumFractionDigits: d });
const nf2 = nf(2), nf0 = nf(0);
const inr = (v, d = 2) => (v === null || v === undefined ? '' : (v < 0 ? '−₹' : '₹') + (d ? nf2 : nf0).format(Math.abs(v)));
const signed = (v) => (v > 0 ? '+' : '') + inr(v);
const rr = (v) => (v === null || v === undefined ? 'n/a' : (v > 0 ? '+' : v < 0 ? '−' : '') + Math.abs(v).toFixed(2) + 'R');
const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
// Server times are already India time, so the text is read directly and never shifted to the computer's zone.
const hm = (iso) => iso.slice(11, 16);
const day = (iso) => `${+iso.slice(8, 10)} ${MONTHS[+iso.slice(5, 7) - 1]}`;
const dayYear = (iso) => `${day(iso)} ${iso.slice(0, 4)}`;
const today = () => state.now.slice(0, 10);
const when = (iso) => (iso.slice(0, 10) === today() ? hm(iso) : `${day(iso)}, ${hm(iso)}`);
const exitBy = (x) => (x.exit_by ? dayYear(x.exit_by) + (x.exit_by_confirmed ? '' : ' (unconfirmed)') : '');
const exitByMode = (x, mode) => (mode !== 'intraday' ? exitBy(x) : !x.exit_by ? '' : x.exit_by === today() ? '15:05 today' : `15:05, ${day(x.exit_by)}`);
// Swing, intraday and short term have the same rows and buttons but separate signals and trades.
const book = (mode) => (mode === 'swing' ? state : state[mode]);
const others = () => ['intraday', 'short'].filter((mode) => state[mode].enabled);
function ago(min) {
  if (min < 60) return `${min} min old`;
  if (min < 1440) return `${Math.floor(min / 60)} h ${min % 60} min old`;
  return `${Math.floor(min / 1440)} days old`;
}
const priceAge = (p) => `Price as of ${p.as_of.slice(0, 10) === today() ? '' : day(p.as_of) + ', '}${hm(p.as_of)} IST (${ago(p.age_min)})`;
const sub = (text, cls) => (text ? h('span', { class: 'sub' + (cls ? ' ' + cls : '') }, text) : null);
const tag = (action) => h('span', { class: 'tag ' + action.split(' ')[0] }, action);

async function post(path, body) {
  const res = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error);
  return data.result;
}

/* ---------------------------------------------------------------- tables */
// columns: [heading, cell(row) -> node | string | array, class]
function table(columns, rows, opts = {}) {
  return h('div', { class: 'scroll' }, h('table', { class: 'stack' },
    h('thead', null, h('tr', null, columns.map((c) => h('th', { scope: 'col' }, c[0])))),
    h('tbody', null, rows.map((r) => h('tr', opts.click ? { class: 'click', onclick: (e) => { if (!e.target.closest('button, a')) opts.click(r); } } : null,
      columns.map(([label, cell, cls]) => h('td', { 'data-l': label, class: cls }, cell(r))))))));
}

function pastRecord(p) {
  const one = (name, count, wins, avg) => `${name}: ${count} trade${count === 1 ? '' : 's'}, ${Math.round(100 * wins / count)}% won, avg ${rr(avg)}`;
  const replay = p.replay && p.replay.trades ? one('Replay', p.replay.trades, p.replay.wins, p.replay.avg_r) : 'Replay: no trades';
  const live = p.live.count ? one('App', p.live.count, p.live.wins, p.live.avg_r) : 'App: none closed yet';
  return [replay, sub(live)];
}
function pastIntraday(p) {
  const one = (name, count, wins, net) => `${name}: ${count} trade${count === 1 ? '' : 's'}, ${Math.round(100 * wins / count)}% won, ${signed(net)}`;
  const replay = !p.replay ? 'Replay: waiting for past prices' : p.replay.trades ? one('Replay', p.replay.trades, p.replay.wins, p.replay.net) : 'Replay: no trades';
  return [replay, sub(p.live.count ? one('App', p.live.count, p.live.wins, p.live.net) : 'App: none closed yet')];
}
const lossCell = (l) => (l ? [inr(l.total), sub(`incl. ${inr(l.charges)} charges`)] : '');

function rowsTable(rows, mode = 'swing') {
  const intraday = mode === 'intraday', guess = (r) => sub(r.estimate && 'estimate');
  return table([
    ['Action', (r) => [tag(r.action), practice(r, mode), sub(r.reason),
      r.card && h('button', { type: 'button', class: 'small', onclick: () => openStock(r.symbol, false, mode) }, 'Trade card'),
      r.stop_needed && stopButton(r),
      r.trade_id && h('button', { type: 'button', class: 'small', onclick: () => openStock(r.symbol, true, mode) }, 'I sold')], 'act'],
    ['Stock', (r) => [h('button', { type: 'button', class: 'link', onclick: () => openStock(r.symbol, false, mode) }, r.symbol), sub(r.error, 'bad')]],
    ['Price', (r) => (r.price ? [inr(r.price.value), sub(priceAge(r.price)), sub(r.price.label)] : 'No price')],
    ['Buy level', (r) => inr(r.level)],
    ['Entry time', (r) => (!r.entry_time ? '' : r.trade_id ? [`Bought ${when(r.entry_time)}`, sub(`at ${inr(r.entry)}`)]
      : [`${intraday ? 'Signal' : 'Crossed'} ${when(r.entry_time)}`, sub(r.detected_at && `Detected ${when(r.detected_at)}`), sub(r.entry && `Entry ${inr(r.entry)}`)])],
    ['Stop-loss', (r) => inr(r.stop)],
    ['Target', (r) => [r.trade_id && r.target === null ? 'None' : inr(r.target), guess(r)]],
    ['Exit by', (r) => exitByMode(r, mode)],
    ['Exit time and reason', (r) => (r.exit_time ? [`${when(r.exit_time)} at ${inr(r.exit_price)}`, sub(r.exit_reason)] : '')],
    ['Qty', (r) => [r.qty === null ? '' : String(r.qty), guess(r)]],
    ['Max loss', (r) => lossCell(r.max_loss)],
    ...(intraday ? [['Profit at target', (r) => (r.target_profit ? [signed(r.target_profit.total), sub(`after ${inr(r.target_profit.charges)} charges`)] : '')]] : []),
    ['Past record', (r) => (intraday ? pastIntraday(r.past) : pastRecord(r.past)), 'wide'],
  ], rows, { click: (r) => openStock(r.symbol, false, mode) });
}

const practice = (r, mode) => (mode !== 'swing' && r.action === 'BUY SIGNAL' ? h('span', { class: 'tag PRACTICE' }, 'PRACTICE') : null);

const percent = (v) => (v > 0 ? '+' : v < 0 ? '−' : '') + Math.abs(v) + '%';
const share = (v) => percent(Math.round(v * 100));
const why = (r) => (r.rank ? [`Number ${r.rank} of ${state.short.stocks}`, sub(`Price ${percent(r.gain6)} in 6 months, ${percent(r.gain12)} in 12`)] : '');
const profitCell = (r) => (r.growth === null || r.growth === undefined ? 'Not known' : [`${share(r.growth)} on a year ago`, sub(r.beat !== null && `${share(r.beat)} against the estimate`)]);
const checkCell = (r) => [`${r.checks.good} good`, sub(r.checks.look && `${r.checks.look} to look at`, 'bad'), sub(r.checks.unknown && `${r.checks.unknown} not known`)];
function shortTable(rows) {
  const open = (r, sell = false) => openStock(r.symbol, sell, 'short'), guess = (r) => sub(r.estimate && 'estimate');
  return table([
    ['Action', (r) => [tag(r.action), practice(r, 'short'), sub(r.reason),
      r.filing && sub(['Read this filing: ', out(r.filing)], 'bad'),
      r.news && sub([`${r.news.source}, ${when(r.news.time)}: `, out(r.news)], 'quiet'),
      r.card && h('button', { type: 'button', class: 'small', onclick: () => open(r) }, 'Trade card'),
      r.trade_id && h('button', { type: 'button', class: 'small', onclick: () => open(r, true) }, 'I sold')], 'act'],
    ['Stock', (r) => [h('button', { type: 'button', class: 'link', onclick: () => open(r) }, r.symbol), sub(r.name), sub(r.industry), sub(r.error, 'bad')]],
    ['Price', (r) => (r.price ? [inr(r.price.value), sub(priceAge(r.price)), sub(r.price.label)] : 'No price')],
    ['Rank', why],
    ['Last profit', profitCell],
    ['Company check', checkCell],
    ['Entry', (r) => (r.entry_time ? [inr(r.entry), sub(`${r.trade_id ? 'Bought' : 'Signal'} ${when(r.entry_time)}`)] : [inr(r.level), guess(r)])],
    ['Stop-loss', (r) => [inr(r.stop), guess(r)]],
    ['Target', (r) => [r.trade_id && r.target === null ? 'None' : inr(r.target), guess(r)]],
    ['Exit by', exitBy],
    ['Exit time and reason', (r) => (r.exit_time ? [`${when(r.exit_time)} at ${inr(r.exit_price)}`, sub(r.exit_reason)] : '')],
    ['Qty', (r) => [r.qty === null ? '' : String(r.qty), sub(r.cost && `about ${inr(r.cost, 0)}`)]],
    ['Max loss', (r) => lossCell(r.max_loss)],
    ['Next results', (r) => (r.results ? day(r.results) : '')],
  ], rows, { click: (r) => open(r) });
}

const stopButton = (r) => h('button', { type: 'button', class: 'small', onclick: () => post('/api/stop-placed', { mode: 'intraday', trade_id: r.trade_id }).then(load, (e) => alert(e.message)) }, 'Stop-loss placed');
const MARKS = { true: ['✓', 'OK'], false: ['✕', 'Not OK'], null: ['?', 'Not known'] };
function checkList(list) {
  const item = (c) => h('li', { class: c.ok === false ? 'no' : c.ok ? 'yes' : 'ask' }, h('span', { class: 'mark', role: 'img', 'aria-label': MARKS[c.ok][1] }, MARKS[c.ok][0]), h('span', null, h('strong', null, c.name + ': '), c.text));
  const read = list.some((c) => c.name === 'Exchange filings');
  return h('div', { class: 'card' }, h('strong', null, 'Safety checks'), h('ul', { class: 'checks' }, [...list, { name: 'News', ok: null, text: `${read ? 'Headlines are listed on the Intraday tab, and the app does not judge them' : 'Not checked by the app'}. Look at the stock in Groww before you buy` }].map(item)));
}

function stats(items) { return h('div', { class: 'stats' }, items.map(([k, v]) => h('div', null, h('b', null, v), k))); }
const summaryStats = (s, first) => stats([[first, String(s.count)], ['Win rate', s.count ? `${s.win_rate}%` : 'n/a'],
  ['Average R, after charges', rr(s.avg_r)], ['Total after charges', s.count ? signed(s.net) : inr(0)]]);
const resultCell = (r) => (r ? [signed(r.net), sub(`${rr(r.r)}, after ${inr(r.charges)} charges`)] : '');

/* ---------------------------------------------------------------- views */
function drawPlan(p) {
  const box = $('plan');
  if (!p) return box.replaceChildren(h('p', null, 'No plan yet.'));
  const waiting = p.left_out.filter((x) => x.problem);
  box.replaceChildren(
    h('h2', null, `${p.title}: ${dayYear(p.day)}`),
    h('p', { class: 'quiet' }, `Built from the completed daily candles of ${dayYear(p.built_from)}. ` +
      (p.upcoming ? 'Buy only if the price reaches the buy level on the day.' : "The next plan is ready after 15:45 IST.")),
    p.settling ? h('p', { class: 'warning' }, 'Official closing prices can still change until 16:15. Check this plan again after that.') : '',
    waiting.length ? h('p', { class: 'warning' }, `Missing prices for ${waiting.map((x) => x.symbol).join(', ')}: ${waiting[0].reason}`) : '',
    p.rows.length ? table([
      ['Stock', (r) => h('button', { type: 'button', class: 'link', onclick: () => openStock(r.symbol) }, r.symbol)],
      ['Last close', (r) => inr(r.last_close)],
      ['Buy level', (r) => [inr(r.level), sub(`${r.away_pct}% above the last close`)]],
      ['Highest price to pay', (r) => inr(r.max_price)],
      ['Planned stop', (r) => inr(r.stop)],
      ['Target', (r) => inr(r.target)],
      ['Qty', (r) => String(r.qty)],
      ['Max loss', (r) => lossCell(r.max_loss)],
      ['Exit by', exitBy],
      ['Skip if it opens above', (r) => inr(r.skip_above)],
    ], p.rows) : h('p', null, 'No stock on the watchlist fits the rules for this day.'),
    p.left_out.length ? h('div', null, h('h3', null, 'Not in this plan'),
      h('ul', null, p.left_out.map((x) => h('li', null, `${x.symbol}: ${x.reason}`)))) : '');
}

function removeTrade(t, mode) {
  if (!confirm(`Remove this ${t.symbol} trade from your records? Use this only for an entry made by mistake.`)) return;
  post('/api/remove-trade', { mode, trade_id: t.id }).then(load, (e) => alert(e.message));
}
function drawTrades(t, box, mode) {
  const intraday = mode === 'intraday', short = mode === 'short';
  const remove = ['', (r) => h('button', { type: 'button', class: 'small', onclick: () => removeTrade(r, mode) }, 'Remove')];
  const bought = ['Bought', (r) => [`${r.qty} at ${inr(r.buy_price)}`, sub(`${day(r.buy_time)}, ${hm(r.buy_time)}`)]];
  box.replaceChildren(
    h('h2', null, intraday ? 'My intraday trades' : short ? 'My short-term trades' : 'My trades'),
    h('p', { class: 'quiet' }, 'Only trades you recorded with “I bought”. Charges are estimated from Groww’s rates.'),
    summaryStats(t.summary, 'Closed trades'),
    h('h3', null, 'Open positions'),
    t.open.length ? table([
      ['Stock', (r) => [h('strong', null, r.symbol), r.alert_reason ? tag('SELL IN GROWW') : null, sub(r.alert_reason && `${r.alert_reason}: ${inr(r.alert_price)} at ${when(r.alert_time)}`), sub(r.paused)]],
      bought,
      ['Price', (r) => (r.price ? [inr(r.price.value), sub(priceAge(r.price)), sub(r.price.label)] : 'No price')],
      ['If sold at this price', (r) => resultCell(r.if_sold_now)],
      ['Stop-loss', (r) => inr(r.stop)], ['Target', (r) => (r.target === null ? 'None' : inr(r.target))],
      ['Max loss', (r) => lossCell(r.max_loss)], ['Exit by', (r) => (intraday ? exitByMode(r, mode) : dayYear(r.exit_by))],
      ['', (r) => h('button', { type: 'button', class: 'small', onclick: () => openStock(r.symbol, true, mode) }, 'I sold')], remove,
    ], t.open) : h('p', null, 'None. Use “I bought” on a trade card after you buy in Groww.'),
    h('h3', null, 'Closed trades'),
    t.closed.length ? table([
      ['Stock', (r) => h('strong', null, r.symbol)], bought,
      ['Sold', (r) => [inr(r.sell_price), sub(`${day(r.sell_time)}, ${hm(r.sell_time)}`)]],
      ['Before charges', (r) => signed(r.result.gross)], ['Profit or loss', (r) => resultCell(r.result)], remove,
    ], t.closed) : h('p', null, 'None yet.'));
}

function drawRecord(rec, box, mode) {
  const intraday = mode === 'intraday', short = mode === 'short';
  const names = { OPEN: 'Open', CLOSED: 'Closed', VOID: 'Cancelled' };
  box.replaceChildren(
    h('h2', null, intraday ? 'Intraday app record' : short ? 'Short-term app record' : 'App record'),
    h('p', { class: 'quiet' }, 'Every signal the app saved, as if each was bought at its entry price. This is separate from your own trades.'),
    summaryStats(rec.summary, 'Closed signals'),
    rec.signals.length ? table([
      ['Stock', (r) => [h('strong', null, r.symbol), sub(r.skipped ? 'You skipped it' : '')]],
      ['Status', (r) => names[r.status]],
      [intraday || short ? 'Signal' : 'Crossed', (r) => [`${day(r.entry_time)}, ${hm(r.entry_time)}`, sub(`Detected ${day(r.detected_at)}, ${hm(r.detected_at)}`)]],
      ['Entry', (r) => inr(r.entry)], ['Stop-loss', (r) => inr(r.stop)], ['Target', (r) => inr(r.target)], ['Qty', (r) => String(r.qty)],
      ['Exit', (r) => (r.exit_price === null ? sub(r.exit_reason) || '' : [`${inr(r.exit_price)}, ${day(r.exit_time)}, ${hm(r.exit_time)}`, sub(r.exit_reason)])],
      ['Result', (r) => resultCell(r.result)],
    ], rec.signals) : h('p', null, 'No signals yet.'));
}

function drawIntraday(s, loading) {
  $('i-off').hidden = s.enabled;
  $('i-on').hidden = !s.enabled;
  if (!s.enabled) return $('i-off').replaceChildren(s.reason);
  const p = s.replay, t = s.today;
  $('i-event').hidden = !s.event;
  $('i-event').textContent = s.event ? `${s.event}. Check the news before any intraday trade.` : '';
  $('i-today').className = t && t.stop ? 'warning' : '';
  $('i-today').replaceChildren(...(!t ? [] : t.stop ? [h('strong', null, 'Stop for today. '), `${t.stop}. No more buy signals until tomorrow.`]
    : [`Your trades today: ${t.trades} of ${t.max_trades}. Result so far: ${signed(t.net)}. The app stops buy signals at a loss of ${inr(t.loss_limit, 0)}.`]));
  $('i-practice').replaceChildren(h('strong', null, 'Practice only. '), 'Follow these signals on paper before you use real money. ' + (p && p.trades
    ? `Over the last ${p.sessions} trading days on these ${p.stocks} stocks, the same rules and checks found ${p.trades} trade${p.trades === 1 ? '' : 's'}, won ${p.wins} and ${p.net < 0 ? 'lost' : 'made'} ${inr(Math.abs(p.net), 0)} after charges.` : p ? `Over the last ${p.sessions} trading days these rules found no trade in these ${p.stocks} stocks.` : '') + (s.tested && p && p.trades < 30 ? ` That is too little to judge them. In ${s.tested.years}, ${s.tested.trades} trades in large and mid-sized companies came out at about break-even.` : ''));
  $('i-rows').replaceChildren(loading ? h('p', null, 'Getting the first prices…') : rowsTable(s.rows, 'intraday'));
  $('i-rows').classList.remove('off');
  drawChecked(s.checked || []);
  loadAnalysis();
  drawTrades(s.trades, $('i-trades'), 'intraday'); drawRecord(s.record, $('i-record'), 'intraday');
}

/* ---------------------------------------------------------------- one stock checked by name (intraday) */
function say(text) { $('i-check-msg').hidden = !text; $('i-check-msg').textContent = text || ''; }
function checkStock(name) {
  const button = $('i-check').querySelector('button');
  button.disabled = true;
  $('i-choices').hidden = true;
  say(`Reading prices, results dates and news for “${name}”. This takes about 10 seconds.`);
  post('/api/check', { mode: 'intraday', name }).then((x) => {
    if (!x.choices) { $('i-name').value = ''; say(''); showAnalysis(x.symbol); return load(); }
    say('Which one do you mean?');
    $('i-choices').hidden = false;
    $('i-choices').replaceChildren(...x.choices.map((c) => h('button', { type: 'button', onclick: () => checkStock(c.symbol) }, `${c.name} (${c.symbol})`)));
  }).catch((e) => say(e.message)).finally(() => { button.disabled = false; });
}
function showAnalysis(symbol) {
  checked = symbol;
  $('i-analysis').replaceChildren(symbol ? h('p', null, `Reading ${symbol}…`) : '');
  drawChecked(state.intraday.checked || []);
  loadAnalysis();
}
function loadAnalysis() {
  const symbol = checked;
  if (!symbol) return;
  fetch(`/api/analysis?symbol=${encodeURIComponent(symbol)}`).then((r) => r.json()).then((d) => {
    if (checked !== symbol) return;
    if (d.error) { checked = null; $('i-analysis').replaceChildren(h('p', { class: 'warning' }, d.error)); } else drawAnalysis(d);
  }, () => {});
}
function drawChecked(list) {
  $('i-checked').hidden = !list.length;
  $('i-checked').replaceChildren(h('span', { class: 'quiet' }, 'Following until the session ends:'), ...list.map((c) =>
    h('button', { type: 'button', class: 'small', 'aria-pressed': String(c.symbol === checked), onclick: () => showAnalysis(c.symbol) }, c.symbol)));
}
function drawAnalysis(d) {
  const r = state.intraday.rows.find((x) => x.symbol === d.symbol), all = d.factors, n = (ok) => all.filter((f) => f.ok === ok).length, t = d.tested;
  const line = (x) => h('li', { class: x.ok === false ? 'no' : x.ok ? 'yes' : 'ask' }, h('span', { class: 'mark', role: 'img', 'aria-label': { true: 'In favour', false: 'Against', null: 'Not known' }[x.ok] }, MARKS[x.ok][0]), h('span', null, h('strong', null, x.name + ': '), x.text));
  const groups = [...new Set(all.map((f) => f.group))];
  const stop = () => post('/api/uncheck', { mode: 'intraday', symbol: d.symbol }).then(() => { showAnalysis(null); return load(); }, (e) => say(e.message));
  $('i-analysis').replaceChildren(h('article', { class: 'card analysis' },
    h('h3', null, d.name === d.symbol ? d.symbol : `${d.name} (${d.symbol})`),
    r && r.price ? h('p', { class: 'quiet' }, `${inr(r.price.value)}. ${priceAge(r.price)}. ${r.price.label}`) : null,
    h('p', { class: 'verdict' }, tag(d.action), r && practice(r, 'intraday'), ' ', h('strong', null, d.title + '. '), d.reason + (/[.!?]$/.test(d.reason) ? '' : '.')),
    h('div', { class: 'two' },
      h('div', null, h('h4', null, 'When to buy'), h('p', null, d.buy || (d.action === 'WAIT' ? 'The entry price appears here once the buy level is set.' : 'No entry right now.'))),
      h('div', null, h('h4', null, 'When to sell, whichever comes first'), d.exits.length
        ? [h('ul', { class: 'exits' }, d.exits.map((x) => h('li', null, h('strong', null, x.price === null ? x.name : `${x.name} ${inr(x.price)}`), sub(x.text)))), r && r.estimate ? h('p', { class: 'quiet' }, 'These are estimates. The final prices come with the buy signal.') : null]
        : h('p', null, 'The exit prices appear together with the entry price.'))),
    h('div', { class: 'buttons' }, h('button', { type: 'button', onclick: () => openStock(d.symbol, false, 'intraday') }, r && r.card ? 'Trade card and chart' : 'Levels and chart'), h('button', { type: 'button', onclick: stop }, 'Stop following')),
    h('h4', null, `Factors: ${n(true)} in favour, ${n(false)} against${n(null) ? `, ${n(null)} not known` : ''}`),
    h('p', { class: 'quiet' }, 'This is not a score. In tests, stocks with more factors in favour did no better.'),
    h('div', { class: 'two' }, groups.map((g) => h('div', null, h('strong', null, g), h('ul', { class: 'checks' }, all.filter((f) => f.group === g).map(line))))),
    all.some((f) => f.group === 'Today') ? null : h('p', { class: 'quiet' }, 'Today’s factors, such as volume and the day’s average price, appear after the first 5 minutes of trading.'),
    h('h4', null, 'Safety checks: one ✕ means no trade'), h('ul', { class: 'checks' }, d.checks.map(line)),
    h('h4', null, 'Prices to know'), h('dl', null, d.prices.map((p) => field(p.name, inr(p.value)))),
    h('h4', null, 'News and filings'), items(d.news, 'No headline or filing of the last 3 days names this company.'),
    d.problems.length ? h('p', { class: 'quiet' }, `Some news could not be read. ${d.problems.join('; ')}`) : null,
    h('p', { class: 'warning' }, h('strong', null, 'Practice only. '), `In ${t.years} these entry and exit rules made ${t.trades} trades in large and mid-sized companies. ${t.won_pct}% made money, and after charges the average was ${percent(t.average)}, so about break-even. They are built to avoid bad trades and are not proven to earn. Follow them on paper first.`)));
}
$('i-check').onsubmit = (e) => { e.preventDefault(); checkStock($('i-name').value.trim()); };

function drawShort(s) {
  $('s-off').hidden = s.enabled;
  $('s-on').hidden = !s.enabled;
  if (!s.enabled) return $('s-off').replaceChildren(s.reason);
  const p = s.replay, years = p && Math.max(1, Math.round((Date.parse(p.to) - Date.parse(p.from)) / 31557600e3));
  $('s-practice').replaceChildren(h('strong', null, 'Practice only. '), 'Follow these signals on paper before you use real money. ' + (p && p.trades
    ? `Over the last ${years} year${years === 1 ? '' : 's'}, the same rules made ${p.trades} trades, won ${Math.round(100 * p.wins / p.trades)}% and ${p.net < 0 ? 'lost' : 'made'} ${inr(Math.abs(p.net), 0)} after charges, ${Math.abs(100 * p.net / s.capital).toFixed(0)}% of ${inr(s.capital, 0)}. At one point they were down ${inr(p.worst_fall, 0)} from their best. The NIFTY 50 ${p.index_pct < 0 ? 'fell' : 'rose'} ${Math.abs(Math.round(p.index_pct))}% in that time.` : ''));
  $('s-error').hidden = !s.error && !s.company_error;
  $('s-error').textContent = s.error ? `Short-term prices are not updating. ${s.error}` : s.company_error ? `Some company data could not be updated, so older data may be shown. ${s.company_error}` : '';
  $('s-market').className = s.ready && !s.index_up ? 'warning' : '';
  $('s-market').textContent = s.loading ? '' : !s.ready ? `Waiting for the latest ${s.waiting === 'results' ? 'company results' : 'closing prices'}. The list of stocks appears once they arrive.`
    : s.index_up ? `Market check: the NIFTY 50 is above its 200-day average, so new buys are allowed. List for ${dayYear(s.day)}.`
      : 'No new buys now: the NIFTY 50 is below its 200-day average. Keep following the stocks you already own.';
  $('s-list').textContent = `Stocks: the NIFTY 100 as listed on ${dayYear(s.list_date)}. NSE changes the list at the end of March and September.` +
    (s.missing.length ? ` No prices for ${s.missing.join(', ')}, so they are left out today.` : '') + ' The tested past uses this same list, which makes it look better than it was: companies that did badly and dropped out are missing.';
  $('s-rows').replaceChildren(s.loading ? h('p', null, 'Reading six years of prices and results for 100 stocks. This takes about a minute the first time.') : s.rows.length ? shortTable(s.rows) : '');
  $('s-rows').classList.remove('off');
  drawTrades(s.trades, $('s-trades'), 'short'); drawRecord(s.record, $('s-record'), 'short');
}

const PHASES = { open: 'Market open', pre_open_order_entry: 'Opens at 09:15', pre_open_matching: 'Opens at 09:15',
  closed_weekend: 'Market closed: weekend' };
function draw() {
  const s = state;
  $('demo').hidden = !s.provider.demo;
  const phase = s.market.phase === 'closed_holiday' ? `Market closed: ${s.market.holiday}` : PHASES[s.market.phase] || 'Market closed';
  $('status').textContent = `${dayYear(s.now)}, ${hm(s.now)} IST. ${phase}. Prices: ${s.provider.label}.`;
  $('error').hidden = !s.error;
  $('error').textContent = s.error ? `Prices are not updating. ${s.error}` : '';
  // A sell notice stays until the sale is recorded, however old it is, and goes away once it is.
  const mustSell = (b, name) => {
    const warned = new Set(b.rows.filter((r) => r.trade_id && r.filing).map((r) => r.trade_id));
    const open = new Set(b.trades.open.filter((t) => t.alert_reason || t.paused || warned.has(t.id)).map((t) => t.symbol));
    return b.alerts.filter((a) => a.kind !== 'BUY' && open.delete(a.symbol)).map((a) => ({ ...a, title: name + a.title }));
  };
  const recent = [...others().flatMap((mode) => mustSell(s[mode], mode === 'intraday' ? 'Intraday: ' : 'Short term: ')), ...mustSell(s, '')];
  $('recent').hidden = !recent.length;
  $('recent').replaceChildren(...recent.map((a) => h('p', { class: a.kind.toLowerCase() }, h('strong', null, `${a.title}. `), `${a.body} (Detected ${when(a.created)})`)));
  $('rows').replaceChildren(s.loading ? h('p', null, 'Getting the first prices…') : rowsTable(s.rows));
  $('rows').classList.remove('off');
  $('limits').textContent = s.limits ? `Your limits: capital ${inr(s.limits.capital, 0)}, ${s.limits.risk_pct}% risk per trade, at most ${s.limits.position_pct}% in one stock.` : '';
  $('watch').hidden = s.provider.demo;
  if (document.activeElement !== $('watch-text') && !$('watch').open) $('watch-text').value = s.watchlist.join(', ');
  drawPlan(s.plan); drawTrades(s.trades, $('trades'), 'swing'); drawRecord(s.record, $('record'), 'swing');
  drawIntraday(s.intraday, s.loading);
  drawShort(s.short);
  const all = [...s.rows, ...others().flatMap((mode) => s[mode].rows)];
  const sells = all.filter((r) => r.action === 'SELL IN GROWW').length, buys = all.filter((r) => r.action === 'BUY SIGNAL').length;
  document.title = sells ? `(${sells}) Sell in Groww` : buys ? `(${buys}) Buy signal` : 'Live signals';
  if (openSymbol) drawStock();
  notify();
}

/* ---------------------------------------------------------------- notifications */
function notify() {
  notifyBook('swing', state.provider.name, state.provider.demo ? 'DEMO: ' : '', 15);
  if (state.intraday.enabled) notifyBook('intraday', state.provider.name + '-intraday', 'Intraday practice: ', 10);
  if (state.short.enabled) notifyBook('short', state.provider.name + '-short', 'Short term practice: ', 60);
}
function notifyBook(mode, name, prefix, buyMinutes) {
  const alerts = book(mode).alerts, key = 'last-alert-' + name, ids = alerts.map((a) => a.id), top = Math.max(0, ...ids);
  let last = localStorage.getItem(key);
  if (last === null) { localStorage.setItem(key, top); return; }
  last = +last > top ? 0 : +last;               // the demo was started again
  const now = Date.parse(state.now);
  for (const a of alerts.filter((x) => x.id > last).reverse()) {
    if (a.kind === 'BUY' && now - Date.parse(a.created) > buyMinutes * 60e3) continue;
    if ('Notification' in window && Notification.permission === 'granted') {
      const n = new Notification(prefix + a.title, { body: a.body, tag: `${name}-${a.id}`, requireInteraction: a.kind === 'SELL' });
      n.onclick = () => { window.focus(); openStock(a.symbol, false, mode); n.close(); };
    }
  }
  localStorage.setItem(key, top);
}
function alertButton() {
  const b = $('alerts-on'), p = 'Notification' in window ? Notification.permission : 'denied';
  b.textContent = p === 'granted' ? 'Alerts are on' : p === 'denied' ? 'Alerts are blocked in this browser' : 'Turn on alerts';
  b.disabled = p !== 'default';
}
$('alerts-on').onclick = () => Notification.requestPermission().then((p) => {
  alertButton();
  if (p === 'granted') new Notification('Alerts are on', { body: 'This is a test. Buy and sell alerts will look like this while the page is open.' });
});

/* ---------------------------------------------------------------- one stock */
const row = () => book(openMode).rows.find((r) => r.symbol === openSymbol);
function openStock(symbol, sell = false, mode = 'swing') {
  if (!book(mode).rows.some((r) => r.symbol === symbol)) return;
  if (openSymbol !== symbol || openMode !== mode) { chartData = null; $('chart').replaceChildren(); }
  if (openMode !== mode) pickChart(mode === 'intraday' ? 'five_minute' : 'daily');
  openSymbol = symbol; openMode = mode;
  $('stock-form').replaceChildren();
  $('stock-company').replaceChildren(); $('stock-more').replaceChildren(); company = null;
  drawStock();
  if (!$('stock').open) $('stock').showModal();
  $('stock').scrollTop = 0;
  if (mode === 'short') loadCompany();
  if (sell && row().trade_id) sellForm();
}
$('stock').addEventListener('close', () => { openSymbol = null; $('stock-form').replaceChildren(); });
$('stock-close').onclick = () => $('stock').close();

const field = (label, value, note) => h('div', null, h('dt', null, label), h('dd', null, value, sub(note)));
const PLACE_STOP = 'Check the live price in Groww. Place the stop-loss in Groww right after you buy.';
const stopOrder = (o) => `Trigger ${inr(o.trigger)}, limit ${inr(o.limit)}`;
const PLACE_INTRADAY = `Choose Intraday in Groww. ${PLACE_STOP} Do not move it lower later. If the price falls past the limit without selling, sell at the market price. Sell by 15:05 even if neither the stop-loss nor the target is reached.`;
const PLACE_SHORT = 'Choose Delivery in Groww and check the live price. Right after you buy, place a GTT sell order for the stop-loss. Do not move it lower later. Sell on the exit date even if neither the stop-loss nor the target is reached.';
function shortText(r) {
  const c = r.card;
  return [`SHORT TERM PRACTICE: ${r.symbol}, ${r.name} (${r.action})`, `Entry: ${inr(c.buy_level)}`, `Highest price to pay: ${inr(c.max_price)}`, `Quantity: ${c.qty} (about ${inr(r.cost, 0)})`,
    `Stop-loss GTT: ${stopOrder(r.stop_order)}`, `Target: ${inr(c.target)}`, `Max loss: ${inr(c.max_loss.total)} including charges`, `Exit by: ${exitBy(c)}`,
    r.results && `Company results: ${dayYear(r.results)}`, PLACE_SHORT].filter(Boolean).join('\n');
}
function cardText(r) {
  if (openMode === 'short') return shortText(r);
  const c = r.card, intraday = openMode === 'intraday';
  return [`${state.provider.demo ? 'DEMO DATA: ' : ''}${intraday ? 'INTRADAY PRACTICE: ' : ''}${r.symbol} (${r.action})`, `${intraday ? 'Entry' : 'Buy level'}: ${inr(c.buy_level)}`, `Highest price to pay: ${inr(c.max_price)}`,
    `Stop-loss: ${inr(c.stop)}`, intraday && `Stop-loss order: ${stopOrder(r.stop_order)}`, `Target: ${inr(c.target)}`, `Quantity: ${c.qty}`, `Max loss: ${inr(c.max_loss.total)} including charges`,
    intraday && `Profit at target: ${inr(r.target_profit.total)} after charges`, `Exit by: ${exitByMode(c, openMode)}`, intraday ? PLACE_INTRADAY : PLACE_STOP].filter(Boolean).join('\n');
}
function drawStock() {
  const r = row();
  if (!r) return $('stock').close();
  const intraday = openMode === 'intraday', short = openMode === 'short';
  $('stock-name').textContent = r.symbol + (intraday ? ' (intraday)' : short ? ` (${r.name})` : '');
  $('stock-price').textContent = r.price ? `${inr(r.price.value)}. ${priceAge(r.price)}. ${r.price.label}` : 'No price';
  const c = r.card, copy = h('button', { type: 'button', onclick: () => navigator.clipboard.writeText(cardText(r)).then(() => { copy.textContent = 'Copied'; }, () => { copy.textContent = 'Could not copy'; }) }, 'Copy');
  const actions = h('div', { class: 'buttons' },
    c && copy,
    r.can_buy && h('button', { type: 'button', class: 'main', onclick: () => buyForm() }, 'I bought'),
    r.can_skip && h('button', { type: 'button', onclick: () => post('/api/skipped', { mode: openMode, signal_id: r.signal_id }).then(load, showProblem) }, 'I skipped'),
    r.stop_needed && stopButton(r),
    r.trade_id && h('button', { type: 'button', class: 'main', onclick: () => sellForm() }, 'I sold'));
  $('stock-action').replaceChildren(h('p', null, tag(r.action), practice(r, openMode), ' ', r.reason));
  $('stock-card').replaceChildren(h('div', { class: 'card' },
    h('strong', null, c ? 'Trade card' : 'Levels'),
    c ? h('dl', null, field('Stock', r.symbol), intraday || short ? field('Product in Groww', intraday ? 'Intraday' : 'Delivery') : '', field(intraday || short ? 'Entry' : 'Buy level', inr(c.buy_level)), field('Highest price to pay', inr(c.max_price)), field('Stop-loss', inr(c.stop), (intraday || short) && `${short ? 'GTT' : 'order'} limit ${inr(r.stop_order.limit)}`),
      field('Target', inr(c.target)), field('Quantity', String(c.qty), short && `about ${inr(r.cost, 0)}`), field('Max loss', inr(c.max_loss.total), `incl. ${inr(c.max_loss.charges)} charges`),
      intraday ? field('Profit at target', signed(r.target_profit.total), `after ${inr(r.target_profit.charges)} charges`) : '', field('Exit by', exitByMode(c, openMode)))
      : r.stop !== null ? h('dl', null, r.estimate ? field(short ? 'Entry' : 'Buy level', inr(r.level), short && 'estimate') : field(r.trade_id ? 'You paid' : 'Entry', inr(r.entry)), field('Stop-loss', inr(r.stop), short && r.estimate && 'estimate'), field('Target', r.target === null ? 'None' : inr(r.target), r.estimate && 'estimate'), field('Exit by', exitByMode(r, openMode)))
        : h('p', { class: 'quiet' }, 'No trade levels for this stock right now.'),
    c && c.warning ? h('p', { class: 'warning' }, c.warning) : null,
    r.filing ? h('p', { class: 'warning' }, `A serious exchange filing came out on ${dayYear(r.filing.time)}: `, out(r.filing), '. The app cannot judge it. Read it and decide whether to sell.') : null,
    short && r.results ? h('p', { class: 'warning' }, `Company results are expected on ${dayYear(r.results)}, before the exit date. The price can jump that day, past the stop-loss too. If they are weak, the app will say sell.`) : null,
    c ? h('p', null, intraday ? PLACE_INTRADAY : short ? PLACE_SHORT : PLACE_STOP) : null,
    c ? h('p', { class: 'quiet' }, intraday ? 'A sudden fall can lose more than the max loss.' : 'A gap at the open can lose more than the max loss.') : null,
    actions), intraday ? checkList(r.checks) : '');
  loadChart();
}

/* ---------------------------------------------------------------- one company (short term) */
function loadCompany() {
  const symbol = openSymbol;
  fetch(`/api/company?symbol=${encodeURIComponent(symbol)}`).then((r) => r.json()).then((d) => {
    if (openSymbol === symbol && openMode === 'short' && !d.error) { company = d; drawCompany(); }
  }, () => {});
}
// Links come from the server, which allows only the publishers' own https addresses.
const out = (x) => h('a', { href: x.link, target: '_blank', rel: 'noopener noreferrer' }, x.title);
const items = (list, empty) => (list.length ? h('ul', { class: 'items' }, list.map((x) => h('li', null, out(x), sub(`${x.source}, ${dayYear(x.time)}${x.text ? '. ' + x.text : ''}`, x.serious && 'bad')))) : h('p', { class: 'quiet' }, empty));
function drawCompany() {
  const c = company, f = c.figures, ratio = (v) => (v === null ? 'Not known' : v.toFixed(1)), part = (v) => (v === null ? 'Not known' : `${Math.round(v * 100)}%`);
  const line = (x) => h('li', { class: x.ok === false ? 'no' : x.ok ? 'yes' : 'ask' }, h('span', { class: 'mark', role: 'img', 'aria-label': MARKS[x.ok][1] }, MARKS[x.ok][0]), h('span', null, h('strong', null, x.name + ': '), x.text));
  $('stock-company').replaceChildren(h('div', { class: 'card' }, h('strong', null, 'Company check'),
    h('ul', { class: 'checks' }, c.checks.map(line)),
    c.problems.length ? h('p', { class: 'warning' }, `Some data could not be updated. ${c.problems.join('; ')}`) : null));
  const cr = (v, unit = c.unit) => (v === null || v === undefined ? 'Not known' : `${v < 0 ? '−' : ''}${unit}${Math.abs(Math.round(v / 1e7)).toLocaleString('en-IN')} crore`);
  const by = (n) => (n ? `${n} analyst${n === 1 ? '' : 's'}` : ''), known = (...parts) => parts.filter(Boolean).join(', ');
  $('stock-more').replaceChildren(
    h('h3', null, 'Quarterly reports'), c.quarters.length ? table([
      ['Quarter ending', (q) => new Date(q.end + 'T00:00:00Z').toLocaleDateString('en-GB', { month: 'short', year: 'numeric', timeZone: 'UTC' })],
      ['Sales', (q) => cr(q.sales)], ...(c.lender ? [] : [['EBITDA', (q) => [cr(q.ebitda), sub(q.ebitda > 0 && q.sales && `${Math.round(100 * q.ebitda / q.sales)}% of sales`)]]]),
      ['Net profit', (q) => cr(q.profit)], ['Profit per share', (q) => (q.eps === null ? 'Not known' : inr(q.eps).replace('₹', c.unit))]], c.quarters) : h('p', { class: 'quiet' }, 'Yahoo has no quarterly reports for this company.'),
    c.quarters.length ? h('p', { class: 'quiet' }, c.lender ? 'EBITDA is left out, because it says little about banks and lenders.' : 'EBITDA is the profit before interest, tax and depreciation, here without one-off items.') : null,
    h('h3', null, 'What analysts expect next'), c.coming.length ? table([
      ['Results', (q) => q.name],
      ['Profit per share', (q) => (q.eps === null ? 'Not known' : [inr(q.eps), sub(known(q.eps_ago !== null && `${inr(q.eps_ago)} a year ago`, by(q.eps_analysts)))])],
      ['Sales', (q) => (q.sales_avg === null || q.sales_avg === undefined ? 'Not known' : [cr(q.sales_avg, '₹'), sub(known(q.same ? q.sales !== null && `${share(q.sales)} on a year ago` : 'cannot be compared with the report', by(q.sales_analysts)))])]], c.coming) : h('p', { class: 'quiet' }, 'Yahoo has no forecasts for this company.'),
    h('p', { class: 'quiet' }, 'These are published opinions, often from a few analysts, and are often wrong. Nobody outside the company knows the real figures before they are announced.'),
    h('h3', null, 'Block deals and large shareholders'), items(c.deals, 'None in the news and filings the app has read.'),
    h('p', { class: 'quiet' }, 'The app sees a deal only when a newspaper or a filing reports it. For the full list, open ', out(c.deals_link), '.'),
    h('h3', null, 'Meetings and calls with investors'), items(c.meetings, 'None announced since the app began reading filings.'),
    h('h3', null, 'Trades by promoters and other insiders'), c.insiders.length ? table([
      ['Date', (t) => dayYear(t.date)], ['Who', (t) => t.who], ['What', (t) => ({ Sale: 'Sold', Purchase: 'Bought' }[t.kind] || 'Received or bought')], ['Shares', (t) => t.shares.toLocaleString('en-IN')]], c.insiders) : h('p', { class: 'quiet' }, 'Yahoo shows none in the last 6 months.'),
    h('h3', null, 'Results and plans in the news'), items(c.talk, 'Nothing found about this company yet.'),
    h('h3', null, 'Filings with the exchange'), items(c.filings, c.since ? `Nothing important since ${dayYear(c.since)}, when the app began reading them.` : 'Not read yet.'),
    h('h3', null, 'Results against estimates'), c.results.length ? table([
      ['Reported', (r) => dayYear(r.date)], ['Profit per share', (r) => inr(r.reported)],
      ['On a year ago', (r) => (r.growth === null ? 'Not known' : r.before < 0 ? 'Loss a year ago' : share(r.growth))],
      ['Estimate', (r) => (r.estimate === null ? 'None' : inr(r.estimate))],
      ['Against the estimate', (r) => (r.beat === null ? '' : share(r.beat))]], c.results) : h('p', { class: 'quiet' }, 'Yahoo has no past results for this company.'),
    h('h3', null, 'Key figures'), h('dl', { class: 'figures' }, field('Price to profit (P/E)', ratio(f.pe)), field('P/E on next year’s forecast', ratio(f.forward_pe)),
      field('Profit out of sales', part(f.margin)), field('Return on owners’ money', part(f.roe)), field('Held by promoters and insiders', part(f.insiders)), field('Held by funds', part(f.institutions)),
      c.ex_dividend ? field('Buy before this day for the dividend', dayYear(c.ex_dividend)) : ''),
    h('h3', null, 'Other news'), items(c.news, 'No other headlines name this company yet.'),
    h('h3', null, 'Read more yourself'), h('ul', { class: 'items' }, c.links.map((x) => h('li', null, out(x)))));
}

function showProblem(e) {
  $('stock-form').querySelector('.problem')?.remove();
  $('stock-form').prepend(h('p', { class: 'problem', role: 'alert' }, e.message));
}
const input = (id, label, props) => h('div', null, h('label', { for: id }, label), h('input', { id, required: true, ...props }));
const nowLocal = () => state.now.slice(0, 16);
function buyForm() {
  const r = row(), out = h('div'), signal = r.signal_id;
  const mode = openMode, read = () => ({ mode, symbol: r.symbol, signal_id: signal, price: $('f-price').value, qty: $('f-qty').value, time: $('f-time').value });
  const check = () => post('/api/bought', read()).then((x) => {
    $('stock-form').querySelector('.problem')?.remove();
    out.replaceChildren(
      x.warnings.map((w) => h('p', { class: 'warning' }, w)).reduce((d, w) => (d.append(w), d), h('div')),
      h('dl', null, field('Stop-loss (unchanged)', inr(x.stop)), field('Your target', x.target === null ? 'None' : inr(x.target)),
        field('Risk per share', inr(x.risk_per_share)), field('Max loss', x.max_loss ? inr(x.max_loss.total) : 'n/a', x.max_loss && `incl. ${inr(x.max_loss.charges)} charges`), field('Exit by', exitByMode(x, mode))),
      h('button', { type: 'button', class: 'main', onclick: () => post('/api/bought', { ...body, save: true }).then(() => { $('stock-form').replaceChildren(h('p', { role: 'status' }, mode === 'short' ? `Saved. Place a GTT sell order in Groww now: ${stopOrder(x.stop_order)}.` : x.stop_order ? `Saved. Place the stop-loss order in Groww now: ${stopOrder(x.stop_order)}. Then click “Stop-loss placed”.` : 'Saved. Place the stop-loss in Groww now if you have not already.')); return load(); }).catch(showProblem) }, x.warnings.length ? 'Save anyway' : 'Save trade'));
    const body = read();
  }, (e) => { out.replaceChildren(); showProblem(e); });
  const form = h('form', { class: 'card', onsubmit: (e) => { e.preventDefault(); check(); }, oninput: () => out.replaceChildren() },
    h('strong', null, `I bought ${r.symbol}`),
    h('div', { class: 'fields' }, input('f-price', 'Price you paid', { type: 'number', step: '0.01', min: '0.01', inputmode: 'decimal' }),
      input('f-qty', 'Quantity', { type: 'number', step: '1', min: '1', inputmode: 'numeric', value: r.qty || '' }),
      input('f-time', 'Time (India)', { type: 'datetime-local', value: nowLocal() })),
    h('button', { type: 'submit' }, 'Work out my levels'), out);
  $('stock-form').replaceChildren(form);
  $('f-price').focus();
}
function sellForm() {
  const r = row(), mode = openMode;
  const form = h('form', { class: 'card', onsubmit: (e) => {
    e.preventDefault();
    post('/api/sold', { mode, trade_id: r.trade_id, price: $('f-price').value, time: $('f-time').value }).then((x) => {
      $('stock-form').replaceChildren(h('div', { class: 'card', role: 'status' }, h('strong', null, `${x.net >= 0 ? 'Profit' : 'Loss'} after charges: ${signed(x.net)}`),
        h('dl', null, field('Before charges', signed(x.gross)), field('Groww charges', inr(x.charges), x.same_day ? 'Same-day sale, so intraday rates' : 'Delivery rates'), field('In R', rr(x.r))),
        h('p', { class: 'quiet' }, 'Estimated from Groww’s rates. Your contract note is final. Cancel any stop-loss order still open in Groww.')));
      return load();
    }).catch(showProblem);
  } },
  h('strong', null, `I sold all ${r.qty} ${r.symbol}`),
  h('div', { class: 'fields' }, input('f-price', 'Price you got', { type: 'number', step: '0.01', min: '0.01', inputmode: 'decimal' }), input('f-time', 'Time (India)', { type: 'datetime-local', value: nowLocal() })),
  h('button', { type: 'submit', class: 'main' }, 'Save sale'));
  $('stock-form').replaceChildren(form);
  $('f-price').focus();
}

/* ---------------------------------------------------------------- candle chart */
const NS = 'http://www.w3.org/2000/svg';
function svg(tagName, attrs, text) {
  const el = document.createElementNS(NS, tagName);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  if (text !== undefined) el.textContent = text;
  return el;
}
function loadChart() {
  const symbol = openSymbol, mode = openMode;
  fetch(`/api/chart?symbol=${encodeURIComponent(symbol)}&mode=${mode}`).then((r) => r.json()).then((d) => {
    if (openSymbol === symbol && openMode === mode && !d.error) { chartData = d; drawChart(); }
  }, () => {});
}
function pickChart(kind) {
  chartKind = kind;
  document.querySelectorAll('[data-chart]').forEach((x) => x.setAttribute('aria-pressed', x.dataset.chart === kind));
}
document.querySelectorAll('[data-chart]').forEach((b) => { b.onclick = () => { pickChart(b.dataset.chart); drawChart(); }; });

function drawChart() {
  const box = $('chart'), r = openSymbol && row();
  if (!chartData || !r) return;
  const W = box.clientWidth, H = Math.min(360, Math.max(260, W * 0.55)), right = 74, bottom = 24, top = 12;
  const all = chartData[chartKind], bars = all.slice(-Math.max(20, Math.floor((W - right) / 7)));
  if (!bars.length) return box.replaceChildren(h('p', { class: 'quiet' }, 'No candles to show yet.'));
  const lines = [['Target', r.target, 'target'], [r.trade_id ? 'You paid' : r.entry_time || openMode === 'short' ? 'Entry' : 'Buy level', r.entry ?? r.level, 'entry'], ['Stop', r.stop, 'stop']].filter((l) => l[1]);
  const lo = Math.min(...bars.map((b) => b.low), ...lines.map((l) => l[1])), hi = Math.max(...bars.map((b) => b.high), ...lines.map((l) => l[1]));
  const pad = (hi - lo) * 0.05 || 1, y = (v) => top + (hi + pad - v) / (hi - lo + 2 * pad) * (H - top - bottom);
  const step = (W - right) / bars.length, x = (i) => (i + 0.5) * step, bw = Math.max(2, Math.min(12, step - 2));
  const label = (b) => (chartKind === 'daily' ? day(b.t) + (b.forming ? ' (today so far)' : '') : `${day(b.t)}, ${hm(b.t)}`);
  const s = svg('svg', { viewBox: `0 0 ${W} ${H}`, height: H, role: 'img', 'aria-label': `${r.symbol} candle chart. ${lines.map((l) => `${l[0]} ${inr(l[1])}`).join(', ')}` });
  for (let i = 0; i <= 3; i++) {
    const v = lo + (hi - lo) * i / 3;
    s.append(svg('line', { class: 'grid', x1: 0, x2: W - right, y1: y(v), y2: y(v) }));
    if (!lines.some((l) => Math.abs(y(l[1]) - y(v)) < 30)) s.append(svg('text', { x: W - right + 6, y: y(v) + 4 }, nf2.format(v)));
  }
  const ticks = Math.max(2, Math.floor((W - right) / 130));
  for (let i = 0; i < ticks; i++) {
    const at = Math.floor((i + 0.5) * bars.length / ticks), b = bars[at];
    s.append(svg('text', { x: x(at), y: H - 6, 'text-anchor': 'middle' }, chartKind === 'daily' ? day(b.t) : hm(b.t)));
  }
  bars.forEach((b, i) => {
    const cls = b.close >= b.open ? 'up' : 'down', yo = y(Math.max(b.open, b.close)), yc = y(Math.min(b.open, b.close));
    s.append(svg('line', { class: cls, x1: x(i), x2: x(i), y1: y(b.high), y2: y(b.low) }), svg('rect', { class: cls, x: x(i) - bw / 2, y: yo, width: bw, height: Math.max(1, yc - yo) }));
  });
  // Level labels sit in the right margin, pushed apart when two levels are close.
  let lastY = -99;
  for (const [name, v, cls] of lines) {
    const ty = Math.max(y(v), lastY + 28);
    lastY = ty;
    s.append(svg('line', { class: cls, x1: 0, x2: W - right, y1: y(v), y2: y(v) }), svg('text', { class: 'level', x: W - right + 6, y: ty - 2 }, name), svg('text', { class: 'level', x: W - right + 6, y: ty + 12 }, nf2.format(v)));
  }
  const cross = svg('line', { class: 'cross', y1: top, y2: H - bottom, x1: -9, x2: -9 }), read = h('p', { class: 'read' });
  const show = (i) => {
    const b = bars[i];
    cross.setAttribute('x1', x(i)); cross.setAttribute('x2', x(i));
    read.textContent = `${label(b)}: open ${nf2.format(b.open)}, high ${nf2.format(b.high)}, low ${nf2.format(b.low)}, close ${nf2.format(b.close)}`;
  };
  let at = bars.length - 1;
  s.append(cross);
  s.addEventListener('pointermove', (e) => { at = Math.max(0, Math.min(bars.length - 1, Math.floor((e.clientX - s.getBoundingClientRect().left) / step))); show(at); });
  s.setAttribute('tabindex', '0');
  s.addEventListener('keydown', (e) => { const d = { ArrowLeft: -1, ArrowRight: 1 }[e.key]; if (d) { e.preventDefault(); at = Math.max(0, Math.min(bars.length - 1, at + d)); show(at); } });
  const focused = box.contains(document.activeElement);
  box.replaceChildren(read, s, h('p', { class: 'quiet' }, 'Hollow green candles closed higher; filled red candles closed lower.'));
  show(at); cross.setAttribute('x1', -9); cross.setAttribute('x2', -9);
  if (focused) s.focus();
}
const resized = new ResizeObserver(() => { if (openSymbol) drawChart(); });
resized.observe($('stock'));

/* ---------------------------------------------------------------- page */
function showTab(name) {
  document.querySelectorAll('[data-tab]').forEach((x) => { x.setAttribute('aria-pressed', x.dataset.tab === name); $(x.dataset.tab).hidden = x.dataset.tab !== name; });
}
document.querySelectorAll('[data-tab]').forEach((b) => { b.onclick = () => { showTab(b.dataset.tab); history.replaceState(null, '', '#' + b.dataset.tab); }; });
if (document.querySelector(`[data-tab="${CSS.escape(location.hash.slice(1))}"]`)) showTab(location.hash.slice(1));
document.querySelectorAll('[data-step]').forEach((b) => { b.onclick = () => post('/api/demo', { step: b.dataset.step }).then(load, (e) => alert(e.message)); });
$('watch-form').onsubmit = (e) => {
  e.preventDefault();
  const symbols = $('watch-text').value.split(/[\s,]+/).filter(Boolean);
  post('/api/watchlist', { symbols }).then((list) => { $('watch-msg').textContent = `Saved ${list.length} stocks. New ones get prices within a minute.`; $('watch-text').value = list.join(', '); return load(); })
    .catch((err) => { $('watch-msg').textContent = err.message; });
};

function lost() {
  $('error').hidden = false;
  $('error').textContent = 'The app is not answering, so nothing on this page is updating. Check that it is still running in the terminal.';
  if (!state || Date.now() - lastGood < 30e3) return;
  // Old rows must not keep inviting a purchase.
  for (const r of [...state.rows, ...others().flatMap((mode) => state[mode].rows)]) if (r.action === 'BUY SIGNAL') { r.action = 'STALE'; r.reason = 'The app stopped updating'; r.card = null; }
  $('rows').replaceChildren(rowsTable(state.rows));
  $('rows').classList.add('off');
  if (state.intraday.enabled) $('i-rows').replaceChildren(rowsTable(state.intraday.rows, 'intraday'));
  $('i-rows').classList.add('off');
  if (checked) $('i-analysis').replaceChildren(h('p', { class: 'warning' }, 'The app stopped updating, so this stock check is hidden.'));
  if (state.short.enabled) $('s-rows').replaceChildren(shortTable(state.short.rows));
  $('s-rows').classList.add('off');
  if (openSymbol) drawStock();
}
async function load() {
  clearTimeout(timer);
  try {
    const res = await fetch('/api/state');
    if (!res.ok) throw new Error('state');
    state = await res.json();
    lastGood = Date.now();
    draw();
  } catch (e) {
    console.error(e);
    lost();
  }
  clearTimeout(timer);
  timer = setTimeout(load, state && (state.provider.demo || state.loading) ? 3000 : 15000);
}
document.addEventListener('visibilitychange', () => { if (!document.hidden) load(); });
alertButton();
load();
}
