// Run after `npm run build` with a locally installed Chrome or Edge.
// The server supplies synthetic data and never connects to a broker.
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const { spawn } = require('node:child_process');
const assert = require('node:assert/strict');

const row = (side) => ({ side, offset_points: 0, enabled: true, resolved: true, strike: 26000,
  symbol: `NIFTY26000${side}`, average: 139, open: side === 'CE' ? 120 : 150,
  ltp: side === 'CE' ? 142 : 130, cond1_open_vs_avg: true, cond2_ltp_vs_avg: true,
  confirmations: 2, required_confirmations: 2, dual_confirmations: 2, dual_confirmed: true,
  candidate_above_open: side === 'CE' ? true : null, crossed_average: side === 'CE' ? true : null,
  quote_fresh: true, observed_at: '2026-12-14T10:00:02+05:30',
  status: 'Signal selected', execution_status: side === 'CE' ? 'Filled - position open' : undefined,
  is_winner: side === 'CE' });
const pool = { strategy_version: 'paired_v1', window_reference: 25989, spot_ltp: 26000,
  direction: 'BULLISH', trades_today: 1, guard_state: 'POSITION_OPEN', aborted_sides: [],
  window_start: '10:00', window_end: '10:05', ce: [row('CE')], pe: [row('PE')] };
const state = { fsm_state: 'POSITION_ACTIVE', broker_name: 'KOTAKNEO', trade_mode: 'PAPER',
  engine_health: { trading_ready: true }, pool, positions: [], spot_price: 26000,
  event_journal: [{ timestamp: '10:00:02', level: 'INFO', category: 'STRATEGY',
    event_name: 'PAIRED_SIGNAL', message: 'paired_v1 average=139 confirmations=2/2' }] };
const settings = { reference_ce_avg: 100, reference_pe_avg: 95, lots: 1, stop_loss_points: 20,
  target_points: 40, version: 1, exchange: 'NFO', underlying: 'NIFTY', strike_step: 50,
  trigger_window_start: '10:00', trigger_window_end: '10:05' };
let saved = null;
const server = http.createServer((req, res) => {
  const url = new URL(req.url, 'http://127.0.0.1');
  const json = data => { res.writeHead(200, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(data)); };
  if (url.pathname === '/api/auth/csrf') return json({ csrf_token: 'synthetic' });
  if (url.pathname === '/api/auth/me') return json({ username: 'synthetic' });
  if (url.pathname === '/api/monitor/status') return json(state);
  if (url.pathname === '/api/settings/current') return json({ settings });
  if (url.pathname === '/api/orders/list') return json([{ time: '10:00:02', order_id: 'PAPER_TEST',
    purpose: 'ENTRY', symbol: 'NIFTY26000CE', side: 'BUY', type: 'LIMIT_BUFFER', qty: 65,
    price: 142, trigger_price: null, status: 'FILLED' }]);
  if (url.pathname === '/api/orders/positions') return json({ active: [], closed: [], interrupted: [] });
  if (url.pathname === '/api/strikes' && req.method === 'GET') return json({ pool: { ...pool,
    ce: [{ offset_points: 0, enabled: true, average: 139 }], pe: [{ offset_points: 0, enabled: true, average: 139 }],
    ce_default_average: 100, pe_default_average: 95, direction_deadband_points: 0, confirm_ticks: 2, strike_step: 50 } });
  if (url.pathname === '/api/strikes' && req.method === 'POST') {
    let body = ''; req.on('data', chunk => { body += chunk; });
    return req.on('end', () => { saved = JSON.parse(body); json({ pool: { ...saved, strike_step: 50 }, applied: 'IMMEDIATE' }); });
  }
  const file = path.join(__dirname, '..', 'dist', url.pathname === '/' ? 'index.html' : url.pathname);
  if (!file.startsWith(path.join(__dirname, '..', 'dist'))) { res.writeHead(403); return res.end(); }
  const ext = path.extname(file);
  res.writeHead(fs.existsSync(file) ? 200 : 404, { 'Content-Type': ext === '.js' ? 'text/javascript' : ext === '.css' ? 'text/css' : 'text/html' });
  res.end(fs.existsSync(file) ? fs.readFileSync(file) : 'Not found');
});

async function run() {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const chrome = process.env.CHROME_PATH || 'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe';
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'tradebot-browser-test-'));
  const browser = spawn(chrome, ['--headless=new', '--disable-gpu', '--remote-debugging-port=0',
    `--user-data-dir=${profile}`, `http://127.0.0.1:${server.address().port}/`], { windowsHide: true, stdio: 'ignore' });
  const delay = ms => new Promise(resolve => setTimeout(resolve, ms));
  try {
    const portFile = path.join(profile, 'DevToolsActivePort');
    for (let n = 0; n < 100 && !fs.existsSync(portFile); n++) await delay(100);
    assert.ok(fs.existsSync(portFile), 'Chrome debugging port was not created');
    const port = fs.readFileSync(portFile, 'utf8').split('\n')[0];
    const pages = await fetch(`http://127.0.0.1:${port}/json`).then(r => r.json());
    const ws = new WebSocket(pages.find(p => p.type === 'page').webSocketDebuggerUrl);
    await new Promise((resolve, reject) => { ws.onopen = resolve; ws.onerror = reject; });
    let id = 0;
    const pending = new Map();
    ws.onmessage = event => { const m = JSON.parse(event.data); if (pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); } };
    const evaluate = async expression => {
      const result = await new Promise(resolve => { const key = ++id; pending.set(key, resolve); ws.send(JSON.stringify({ id: key, method: 'Runtime.evaluate', params: { expression, returnByValue: true } })); });
      if (result.result.exceptionDetails) throw new Error(result.result.exceptionDetails.text);
      return result.result.result.value;
    };
    const setViewport = async (width, height) => {
      await new Promise(resolve => { const key = ++id; pending.set(key, resolve); ws.send(JSON.stringify({ id: key, method: 'Emulation.setDeviceMetricsOverride', params: { width, height, deviceScaleFactor: 1, mobile: false } })); });
    };
    await setViewport(1920, 1080);
    await delay(2000);
    let text = await evaluate('document.body.innerText');
    assert.match(text, /Filled - position open/);
    assert.match(text, /Crossed/);
    assert.match(text, /Quote time \(IST\)/);
    assert.match(text, /10:00:02/);
    assert.match(text, /paired_v1 average=139 confirmations=2\/2/);
    assert.doesNotMatch(text, /Spot level/);
    assert.equal(await evaluate("[...document.querySelectorAll('[aria-label*=" + '"table; scroll horizontally' + "]')].every(x => x.scrollWidth <= x.clientWidth)"), true);
    assert.match(text, /TRADING READY/);
    state.engine_health = { trading_ready: true, readiness: 'PARTIAL', readiness_reasons: ['Offset +50: quote missing, invalid or stale'] };
    await evaluate('location.reload()');
    await delay(1800);
    text = await evaluate('document.body.innerText');
    assert.match(text, /PARTIALLY READY/);
    await evaluate("[...document.querySelectorAll('button')].find(x => x.textContent.includes('PARTIALLY READY')).click()");
    text = await evaluate('document.body.innerText');
    assert.match(text, /Offset \+50: quote missing/);
    await setViewport(390, 844);
    assert.equal(await evaluate("document.documentElement.scrollWidth <= window.innerWidth"), true);
    await setViewport(1920, 1080);
    state.engine_health = { trading_ready: false, readiness: 'LOCKED', readiness_reasons: ['Entry safety lock active'] };
    await evaluate('location.reload()');
    await delay(1800);
    text = await evaluate('document.body.innerText');
    assert.match(text, /TRADING LOCKED/);
    await evaluate("[...document.querySelectorAll('button')].find(x => x.textContent.includes('TRADING LOCKED')).click()");
    text = await evaluate('document.body.innerText');
    assert.match(text, /Entry safety lock active/);
    await evaluate("[...document.querySelectorAll('button')].find(x => x.textContent.includes('Orders & Positions')).click()");
    await delay(500);
    text = await evaluate('document.body.innerText');
    assert.match(text, /PAPER_TEST/);
    assert.match(text, /FILLED/);
    await evaluate("[...document.querySelectorAll('button')].find(x => x.textContent.includes('Daily Parameters')).click()");
    await delay(1000);
    text = await evaluate('document.body.innerText');
    assert.match(text, /CALL OPTIONS/);
    assert.match(text, /PUT OPTIONS/);
    assert.match(text, /Shared pair average premium/i);
    assert.doesNotMatch(text, /Entry strategy/);
    const setAverage = value => evaluate(`(() => {
      const input = [...document.querySelectorAll('label')].find(x => x.textContent.includes('Shared pair average premium')).nextElementSibling;
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set.call(input, '${value}');
      input.dispatchEvent(new Event('input', { bubbles: true }));
    })()`);
    await setAverage('');
    await delay(100);
    assert.match(await evaluate('document.body.innerText'), /same positive average on both sides/);
    assert.equal(await evaluate("[...document.querySelectorAll('button')].find(x => x.textContent.includes('Apply live strike changes')).disabled"), true);
    await setAverage('139');
    await delay(100);
    await evaluate("[...document.querySelectorAll('button')].find(x => x.textContent.includes('Apply live strike changes')).click()");
    await delay(500);
    assert.equal(saved.strategy_version, 'paired_v1');
    assert.equal(saved.ce[0].average, saved.pe[0].average);
    console.log('Browser smoke passed: matrix, order state, journal, invalid average, paired configuration and save payload.');
    ws.close();
  } finally {
    browser.kill();
    server.close();
  }
}
run().catch(error => { console.error(error); process.exitCode = 1; });
