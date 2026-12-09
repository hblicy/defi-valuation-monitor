const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {resolve} = require("node:path");
const {test} = require("node:test");
const {runInNewContext} = require("node:vm");

const source = readFileSync(resolve(__dirname, "../web/app.js"), "utf8");
const summary = {bands: [1, 2, 3], range: [1, 3], from: "2026-11-01", date: "2026-11-30"};
const snapshot = (history, errors = {}) => ({
  updatedAt: "2026-12-01T08:16:00Z", errors,
  assets: {bnb: {symbol: "BNB", slug: "bsc", latest: {365: summary, 0: summary}, history}},
});
const settled = () => new Promise(resolve => setImmediate(resolve));

async function launch(search, response, {blockedStorage = false} = {}) {
  const labels = [], labelPositions = [], strokes = [], markers = [], downloaded = [];
  const handlers = {}, refresh = {addEventListener(name, callback) { this[name] = callback; }};
  const status = {};
  let clock = 0, tick;
  const context = new Proxy({
    fillText(text, x) { labels.push(text); labelPositions.push({text, x}); },
    measureText(text) { return {width: text.length * 8}; },
    stroke() { strokes.push(this.strokeStyle); },
    arc(...args) { markers.push(args); },
  }, {get: (target, key) => target[key] ?? (() => {})});
  const canvas = {getBoundingClientRect: () => ({width: 720, height: 274}),
    getContext: () => context, addEventListener() {}};
  const page = {
    innerHTML: "",
    querySelector(selector) {
      if (selector === "canvas") return this.innerHTML.includes("<canvas") ? canvas : null;
      if (selector === "[data-refresh-status]") return status;
      if (selector === "#chart-coverage") return {};
      return null;
    },
    addEventListener(name, callback) { handlers[name] = callback; },
  };
  const storage = {
    getItem() { if (blockedStorage) throw new Error("storage blocked"); return null; },
    setItem() { if (blockedStorage) throw new Error("storage blocked"); },
  };
  runInNewContext(source, {
    location: {search}, localStorage: storage, URLSearchParams, Intl, Blob,
    URL: {createObjectURL(blob) { downloaded.push(blob); return "blob:test"; }, revokeObjectURL() {}},
    document: {
      querySelector: selector => selector === "#page" ? page : refresh,
      createElement: () => ({click() { downloaded.push(this.download); }, remove() {}}),
      body: {append() {}},
    },
    window: {devicePixelRatio: 1},
    fetch: async (url, options) => ({ok: true, status: 200, headers: {get: () => null},
      ...response(url, options)}),
    performance: {now: () => clock},
    setInterval: callback => { tick = callback; return 1; },
    clearInterval: () => { tick = undefined; },
    setTimeout() {},
    ResizeObserver: class {observe() {} disconnect() {}},
  });
  await settled();
  return {
    page, labels, labelPositions, strokes, markers, status, downloaded, refresh: refresh.click,
    advance(ms) { clock += ms; tick?.(); },
    click(attribute, value) {
      const button = {hasAttribute: name => name === attribute, getAttribute: () => value};
      handlers.click({target: {closest: () => button}});
    },
  };
}

test("unknown and inherited asset names render a message and overview link", async () => {
  for (const asset of ["constructor", "toString", "", "missing"]) {
    const {page} = await launch(`?asset=${asset}`, () => ({json: async () => snapshot([])}));
    assert.match(page.innerHTML, /未知币种/);
    assert.match(page.innerHTML, /href="\/pe-list\.html">‹ 返回总览/);
  }
});

test("storage denial keeps the range controls usable", async () => {
  const app = await launch("", () => ({json: async () => snapshot([])}), {blockedStorage: true});
  app.click("data-range", "0");
  assert.match(app.page.innerHTML, /data-range="0" aria-pressed="true"/);
});

test("chart draws isolated points and labels a single point once", async () => {
  const day = {date: "2026-11-30", pe: 2};
  const earlier = {date: "2026-11-15", pe: 3};
  const one = await launch("?asset=bnb", () => ({json: async () => snapshot([day])}));
  assert.match(one.page.innerHTML, /销毁价值倍数/);
  assert.equal(one.labels.filter(label => label === "11-30").length, 1);
  assert.equal(one.markers.length, 1);
  const gap = await launch("?asset=bnb", () => ({json: async () => snapshot([
    earlier, {...earlier, date: "2026-11-16"}, day,
  ])}));
  assert.equal(gap.markers.length, 1);
});

test("cooldown counts down and escaped error details remain visible", async () => {
  const app = await launch("", (url, {method}) => ({
    headers: {get: () => method === "POST" ? "10" : null},
    json: async () => snapshot([], {"bnb:burn": "季度销毁 <待更新>"}),
  }));
  await app.refresh();
  assert.match(app.page.innerHTML, /bnb:burn.*季度销毁 &lt;待更新&gt;/);
  assert.match(app.page.innerHTML, /10 秒/);
  app.advance(4000);
  assert.match(app.status.textContent, /6 秒/);
  app.click("data-range", "0");
  assert.match(app.page.innerHTML, /6 秒/);
  app.advance(6000);
  assert.match(app.status.textContent, /部分数据待更新/);
});

test("accepted refresh reports the active request and retains the current view", async () => {
  const app = await launch("", (url, {method}) => ({
    status: method === "POST" ? 202 : 200, json: async () => snapshot([]),
  }));
  await app.refresh();
  assert.match(app.page.innerHTML, /另一请求正在刷新/);
  assert.match(app.page.innerHTML, /协议估值总览/);
});

test("CSV button and download name describe the filtered date range", async () => {
  const app = await launch("?asset=bnb", () => ({json: async () => snapshot([
    {date: "2026-10-15", pe: 3}, {date: "2026-11-15", pe: 2}, {date: "2026-11-30", pe: 1},
  ])}));
  app.click("data-chartrange", "30");
  assert.match(app.page.innerHTML, /下载 CSV（30 日）/);
  app.click("data-csv", "");
  const [blob, name] = app.downloaded;
  assert.equal(name, "BNB-valuation-30d-2026-11-15_2026-11-30.csv");
  const csv = await blob.text();
  assert.doesNotMatch(csv, /annual30|annual90/);
  assert.match(csv, /2026-11-15/);
  assert.doesNotMatch(csv, /2026-10-15/);
});

test("AAVE displays its income windows and withholds signals on sparse history", async () => {
  const values = {...summary, pe: 13.52, annual: 97.27e6, annual30: 231.68e6, annual90: 123.6e6,
    rank: null, samples: 3, bands: [], range: [], action: null, weight: 0};
  const data = snapshot([]);
  data.assets = {aave: {symbol: "AAVE", slug: "aave", basis: "365 日 DAO 协议收入", latest: {365: values},
    history: [{date: values.date, pe: values.pe}]}};
  const {page} = await launch("?asset=aave", () => ({json: async () => data}));
  assert.match(page.innerHTML, /样本不足/);
  assert.match(page.innerHTML, /30 日年化.*231\.68M/);
  assert.match(page.innerHTML, /90 日年化.*123\.60M/);
  assert.doesNotMatch(page.innerHTML, /—%|undefined/);
});

test("AAVE CSV includes its 30-day and 90-day annualized revenue", async () => {
  const data = snapshot([]);
  const row = {date: summary.date, pe: 13.52, annual30: 231680000, annual90: 123600000};
  data.assets = {aave: {symbol: "AAVE", slug: "aave", latest: {365: summary}, history: [row]}};
  const app = await launch("?asset=aave", () => ({json: async () => data}));
  app.click("data-csv", "");
  const csv = await app.downloaded[0].text();
  assert.match(csv, /payout365,annual30,annual90/);
  assert.match(csv, /231680000,123600000/);
});

test("zero non-AAVE payouts are marked and small positive payouts stay distinguishable", async () => {
  const data = snapshot([]);
  data.assets = {
    uni: {symbol: "UNI", latest: {365: {...summary, payout30: 0}}, history: []},
    aave: {symbol: "AAVE", latest: {365: {...summary, payout30: 0.0002}}, history: []},
  };
  const {page} = await launch("", () => ({json: async () => data}));
  assert.match(page.innerHTML, /近 30 日无回馈/);
  assert.match(page.innerHTML, /&lt;0\.1%/);
  assert.doesNotMatch(page.innerHTML, /近 30 日无回购/);
});

test("the quote-only row formats a nonpositive circulating cap as missing", async () => {
  const data = snapshot([]);
  data.assets = {uni: {symbol: "UNI", quote: {price: 3.91, cap: 0}, latest: {365: null}}};
  const {page} = await launch("", () => ({json: async () => data}));
  assert.match(page.innerHTML, /\$3\.91/);
  assert.match(page.innerHTML, /— · 报价/);
  assert.doesNotMatch(page.innerHTML, /\$0\.00/);
});

test("ETH shows a chain burn multiple and links to the chain data", async () => {
  const data = snapshot([]);
  data.assets = {eth: {symbol: "ETH", slug: "ethereum", latest: {365: summary},
    history: [{date: summary.date, pe: 200}]}};
  const {page} = await launch("?asset=eth", () => ({json: async () => data}));
  assert.match(page.innerHTML, /销毁价值倍数/);
  assert.match(page.innerHTML, /defillama\.com\/chain\/ethereum/);
  assert.match(page.innerHTML, /回馈率 不适用/);
});

test("LDO labels buybacks and can plot negative DAO income", async () => {
  const data = snapshot([]);
  data.assets = {ldo: {symbol: "LDO", slug: "lido", latest: {365: {...summary, payout30: 1.23}},
    history: [{date: "2026-11-29", pe: 4, daily: -123450}, {date: summary.date, pe: 5, daily: 50000}]}};
  const app = await launch("?asset=ldo", () => ({json: async () => data}));
  assert.match(app.page.innerHTML, /近 30 日回购率 123\.0% · 回购额高于同期 DAO 收入/);
  app.click("data-metric", "daily");
  const negatives = app.labelPositions.filter(({text}) => text.startsWith("-$"));
  assert.ok(negatives.length);
  assert.ok(negatives.every(({text, x}) => x >= text.length * 8));
  assert.ok(app.strokes.includes("#8799b7"));
});

test("overview distinguishes ETH fee burns from LDO buybacks and missing data", async () => {
  for (const payout of [0, null, 1.23]) {
    const data = snapshot([]);
    data.assets = {
      eth: {symbol: "ETH", latest: {365: {...summary, fdvPe: 123}}, history: []},
      ldo: {symbol: "LDO", latest: {365: {...summary, payout30: payout}}, history: []},
    };
    const {page} = await launch("", () => ({json: async () => data}));
    const eth = page.innerHTML.match(/<tr class="eth">.*?<\/tr>/s)[0];
    const ldo = page.innerHTML.match(/<tr class="ldo">.*?<\/tr>/s)[0];
    assert.match(eth, /销毁价值倍数/);
    assert.match(eth, /不适用/);
    assert.doesNotMatch(eth, /FDV/);
    assert.match(ldo, /回购率 · 一年/);
    assert.equal(ldo.includes("近 30 日无回购"), payout === 0);
    assert.equal(ldo.includes("回购额高于同期 DAO 收入"), payout > 1);
  }
});

test("overview orders coins by circulating market cap and reorders on refresh", async () => {
  const data = snapshot([]);
  data.assets = {
    ldo: {symbol: "LDO", latest: {365: null}, quote: {price: 1, cap: 0}},
    pendle: {symbol: "PENDLE", latest: {365: {...summary, cap: 165e6}}},
    bnb: {symbol: "BNB", latest: {365: {...summary, cap: 58e9}}, quote: {cap: 1}},
    eth: {symbol: "ETH", latest: {365: null}, quote: {price: 3000, cap: 355e9}},
    hype: {symbol: "HYPE", latest: {365: {...summary, cap: 14e9}}},
  };
  const app = await launch("", (_url, {method}) => ({json: async () => {
    if (method === "POST") {
      return {...data, assets: {...data.assets, ldo: {...data.assets.ldo, quote: {price: 20, cap: 20e9}}}};
    }
    return data;
  }}));
  const order = () => [...app.page.innerHTML.matchAll(/<tr class="([a-z]+)">/g)].map(match => match[1]);
  assert.deepEqual(order(), ["eth", "bnb", "hype", "pendle", "ldo"]);
  assert.match(app.page.innerHTML, /<th[^>]+aria-sort="descending"[^>]*>价格 \/ 市值/);
  await app.refresh();
  assert.deepEqual(order(), ["eth", "bnb", "ldo", "hype", "pendle"]);
});
