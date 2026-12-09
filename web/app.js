(function app() {
  "use strict";

  const page = document.querySelector("#page");
  const refresh = document.querySelector("#refresh");
  const assetId = new URLSearchParams(location.search).get("asset");
  const rangeKey = "defi-valuation-window";
  const time = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", dateStyle: "medium", timeStyle: "medium",
  });
  const quoteTime = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
  });
  const buybackAssets = new Set(["ldo", "sky", "jup"]);
  const annualComparisonAssets = new Set(["aave", "sky", "jup"]);
  const chartLabels = {pe: "流通估值倍数", price: "价格", daily: "每日估值收入"};
  if (assetId === "bnb") {
    chartLabels.pe = "销毁价值倍数";
    chartLabels.daily = "每日 Gas 销毁";
  }
  if (assetId === "sky" || assetId === "jup") chartLabels.daily = "每日实际回购额";
  const rankPeriods = [[365, "近一年"], [0, "全部"]];
  const chartPeriods = [[30, "30 日"], [90, "90 日"], [365, "一年"], [0, "全部"]];
  const dayMs = 86400000;
  const waitText = "正在读取估值数据…";

  let snapshot;
  let range = 365;
  try {
    if (localStorage.getItem(rangeKey) === "0") range = 0;
  } catch {
    // Private or restricted contexts may deny browser storage.
  }
  let chartRange = 365;
  let chartMetric = "pe";
  let chartCleanup;
  let fetching = false;
  let notice = "";
  let inProgress = false;
  let retryUntil = 0;
  let retryTimer;

  const esc = value => String(value ?? "").replace(/[&<>"']/g, c => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[c]);
  const num = (value, digits = 2) => Number.isFinite(value) ? value.toFixed(digits) : "—";
  const pe = value => Number.isFinite(value) ? `${num(value)}×` : "—";
  const pct = value => {
    if (!Number.isFinite(value)) return "—";
    if (value > 0 && value < 0.0005) return "&lt;0.1%";
    return `${num(value * 100, 1)}%`;
  };
  const price = value => Number.isFinite(value) ? `$${num(value, value < 0.1 ? 4 : 2)}` : "—";

  function dateTime(formatter, value) {
    const date = new Date(value);
    return value && Number.isFinite(date.getTime()) ? formatter.format(date) : "";
  }

  function timestamp(value) {
    const formatted = dateTime(time, value);
    return formatted ? `${formatted} UTC+8` : "—";
  }

  function money(value) {
    if (!Number.isFinite(value)) return "—";
    if (value < 0) return `-${money(-value)}`;
    if (value >= 1e9) return `$${num(value / 1e9)}B`;
    if (value >= 1e6) return `$${num(value / 1e6)}M`;
    if (value >= 1e3) return `$${num(value / 1e3)}K`;
    return `$${num(value)}`;
  }

  function delta(value) {
    if (!Number.isFinite(value)) return "—";
    const tone = value > 0 ? "positive" : value < 0 ? "negative" : "";
    return `<span class="${tone}">${value > 0 ? "+" : ""}${num(value, 1)}%</span>`;
  }

  function segment(name, value, options) {
    const buttons = options.map(([id, label]) =>
      `<button type="button" data-${name}="${id}" aria-pressed="${value === id}">${label}</button>`
    ).join("");
    const label = {range: "估值分位区间", chartRange: "图表日期范围", metric: "图表指标"}[name];
    return `<div class="seg" role="group" aria-label="${label}">${buttons}</div>`;
  }

  function tokenMark(id, symbol) {
    return `<span class="token-mark ${id}" aria-hidden="true">${esc(symbol.slice(0, 2))}</span>`;
  }

  function signal(summary) {
    if (!summary.action) return '<span class="tag hold">样本不足</span>';
    const title = {buy: "买入", sell: "卖出", hold: "暂停"}[summary.action];
    return `<span class="tag ${summary.action}">${title}${summary.weight ? ` ${summary.weight}%` : ""}</span>`;
  }

  function buybackNotice(id, summary) {
    if (!buybackAssets.has(id)) return "";
    const message = id === "ldo" ? "回购额高于同期 DAO 收入" : "回购额高于同期协议收入";
    if (summary.payout365 > 1) {
      const period = summary.payout30 > 1 ? "近 30 日和近 365 日" : "近 365 日";
      return `${period}${message}`;
    }
    return summary.payout30 > 1 ? message : "";
  }

  function payout(id, summary) {
    if (id === "bnb") return "不适用";
    const tracksBuybacks = buybackAssets.has(id);
    const zeroPayout = id === "aave" || tracksBuybacks ? "近 30 日无回购" : "近 30 日无回馈";
    const type = tracksBuybacks ? "回购率 · " : "";
    const notice = buybackNotice(id, summary);
    return `<strong>${pct(summary.payout30)}</strong>${summary.payout30 === 0 ? `<span class="tag pause">${zeroPayout}</span>` : ""}
      <small>${type}一年 ${pct(summary.payout365)}</small>${notice ? `<small>${notice}</small>` : ""}`;
  }

  function secondsRemaining() {
    return Math.max(0, Math.ceil((retryUntil - performance.now()) / 1000));
  }

  function statusText() {
    if (notice) return notice;
    if (fetching) return "正在连接数据源…";
    if (inProgress) return "另一请求正在刷新，当前显示上次可用数据。";
    const seconds = secondsRemaining();
    if (seconds) return `正在使用上次刷新结果，约 ${seconds} 秒后可重试。`;
    if (!snapshot) return waitText;
    const updated = snapshot.updatedAt ? `数据更新于 ${timestamp(snapshot.updatedAt)}` : "暂无估值数据";
    return Object.keys(snapshot.errors).length ? `${updated} · 部分数据待更新` : updated;
  }

  function statusMarkup() {
    const errors = Object.entries(snapshot?.errors ?? {});
    const open = page.querySelector(".update-errors")?.open;
    const details = errors.length ? `<details class="update-errors"${open ? " open" : ""}>
      <summary>查看 ${errors.length} 项更新详情</summary><ul>${errors.map(([source, reason]) =>
        `<li><strong>${esc(source)}</strong> · ${esc(reason)}</li>`).join("")}</ul></details>` : "";
    return `<div class="status${errors.length || notice ? " error" : ""}">
      <p data-refresh-status role="status">${esc(statusText())}</p>${details}</div>`;
  }

  function overviewRow(id, asset) {
    const summary = asset.latest[range];
    const link = `<a class="token" href="/pe-list.html?asset=${id}">
      ${tokenMark(id, asset.symbol)}<span><span class="symbol">${esc(asset.symbol)}</span><small>${esc(asset.name)}</small></span></a>`;
    if (!summary) {
      const quote = asset.quote;
      return `<tr class="${id}"><td>${link}</td>${quote ? `<td><strong>${price(quote.price)}</strong>
        <small>${money(quote.cap > 0 ? quote.cap : null)} · 报价 ${dateTime(quoteTime, quote.at)}</small></td>` : ""}
        <td class="empty" colspan="${quote ? 7 : 8}">暂无完整估值数据</td></tr>`;
    }
    const percent = num(summary.rank, 1);
    const rank = Number.isFinite(summary.rank) ?
      `<div class="rank"><span class="rank-track" aria-hidden="true" style="--rank:${summary.rank}%"><i></i></span>
        <strong>${percent}%</strong></div><small>自 ${summary.from}</small>` :
      `—<small>${summary.samples ?? 0} 个有效日</small>`;
    const quoteNote = summary.quoteAt ? "报价" : "收盘";
    const quotedAt = dateTime(quoteTime, summary.quoteAt);
    const burns = id === "bnb";
    return `<tr class="${id}">
      <td>${link}</td>
      <td><strong class="value-main">${price(summary.price)}</strong><small>${money(summary.cap)} · 24h ${delta(summary.change24)}</small>
        <small>收盘 ${price(summary.close)} · 30 日 ${delta(summary.price30)}</small></td>
      <td><strong class="value-main">${pe(summary.pe)}</strong><small>${burns ? "销毁价值倍数 · " : ""}收盘 ${pe(summary.closePe)}${burns ? "" : ` · FDV ${pe(summary.fdvPe)}`}</small>
        <small>30 日 ${delta(summary.pe30)}</small></td>
      <td>${rank}</td>
      <td>${signal(summary)}</td>
      <td>${summary.bands.map(value => num(value)).join(" / ") || "—"}<small>${summary.range.map(value => num(value)).join(" – ")}</small></td>
      <td><strong>${money(summary.annual)}</strong><small>${esc(asset.basis)}</small></td>
      <td>${payout(id, summary)}</td>
      <td><time datetime="${summary.date}">${summary.date}</time><small title="${esc(timestamp(summary.quoteAt))}">${quoteNote}${quotedAt ? ` ${esc(quotedAt)}` : ""}</small></td>
    </tr>`;
  }

  function circulatingCap(asset) {
    const summary = asset.latest[range];
    const cap = summary ? summary.cap : asset.quote?.cap;
    return Number.isFinite(cap) && cap > 0 ? cap : 0;
  }

  function overview() {
    const rows = Object.entries(snapshot?.assets ?? {})
      .sort(([, left], [, right]) => circulatingCap(right) - circulatingCap(left))
      .map(([id, asset]) => overviewRow(id, asset))
      .join("");
    return `<div class="intro"><h1>协议估值总览</h1><p>市值、持有人回馈与历史估值分位。</p></div>
      <div class="toolbar">${segment("range", range, rankPeriods)}${statusMarkup()}</div>
      <p class="mobile-scroll">左右滑动查看完整数据</p>
      <section class="panel" aria-labelledby="grid-title">
        <h2 class="panel-title" id="grid-title">历史估值分位</h2>
        <div class="table-scroll" tabindex="0" role="region" aria-label="协议估值数据">
          <table><thead><tr>
            <th scope="col">币种</th><th scope="col" aria-sort="descending">价格 / 市值 <span aria-hidden="true">↓</span></th><th scope="col">流通估值倍数</th>
            <th scope="col">估值分位</th><th scope="col">本周操作</th><th scope="col">P20 / P50 / P80</th>
            <th scope="col">年度估值分母</th><th scope="col">回馈率</th><th scope="col">数据日 UTC</th>
          </tr></thead><tbody>${rows || `<tr><td class="empty" colspan="9">${notice ? esc(notice) : waitText}</td></tr>`}</tbody></table>
        </div>
      </section>`;
  }

  function detailStat(label, value, note) {
    return `<div class="detail-stat"><span>${label}</span><b>${value}</b>${note ? `<small>${note}</small>` : ""}</div>`;
  }

  function detail(asset) {
    const summary = asset.latest[range];
    const controls = `<div class="toolbar">${segment("range", range, rankPeriods)}${statusMarkup()}</div>`;
    const heading = `<a class="back" href="/pe-list.html">‹ 返回总览</a>
      <div class="intro"><div class="detail-title">${tokenMark(assetId, asset.symbol)}<h1>${esc(asset.symbol)} 估值</h1></div>
      <p>${esc(asset.name)} · ${esc(asset.basis)}</p></div>`;
    if (!summary) return `${heading}${controls}<p class="empty panel">暂无完整估值数据</p>`;
    const burns = assetId === "bnb";
    const sourcePath = `${burns ? "chain" : "protocol"}/${asset.slug}`;
    const chartPeriod = chartPeriods.find(([days]) => days === chartRange)[1];
    const rank = Number.isFinite(summary.rank) ? `${num(summary.rank, 1)}%` : "—";
    const payoutLabel = buybackAssets.has(assetId) ? "回购率" : "回馈率";
    const buybackWarning = buybackNotice(assetId, summary);
    const payoutNote = `近 30 日${payoutLabel} ${burns ? "不适用" : pct(summary.payout30)}${buybackWarning ? ` · ${buybackWarning}` : ""}`;
    const denominatorNote = annualComparisonAssets.has(assetId) ?
      `90 日年化 ${money(summary.annual90)} · 30 日年化 ${money(summary.annual30)} · ${payoutNote}` : payoutNote;
    const closeNote = `收盘 ${pe(summary.closePe)}${burns ? "" : ` · FDV 倍数 ${pe(summary.fdvPe)}`}`;
    return `${heading}${controls}
      <section class="panel detail-grid" aria-label="当前估值">
        ${detailStat(chartLabels.pe, pe(summary.pe), closeNote)}
        ${detailStat("估值分位", rank, `${summary.from} 起 · ${summary.samples} 个有效日`)}
        ${detailStat("年度估值分母", money(summary.annual), denominatorNote)}
        ${detailStat("本周操作", signal(summary), `数据日 ${summary.date} UTC`)}
      </section>
      <section class="panel" aria-labelledby="chart-title">
        <div class="chart-head">
          <h2 id="chart-title">历史走势</h2>
          <div class="chart-controls">
            ${segment("metric", chartMetric, Object.entries(chartLabels))}
            ${segment("chartRange", chartRange, chartPeriods)}
            <button type="button" class="secondary" data-csv>下载 CSV（${chartPeriod}）</button>
          </div>
        </div>
        <div class="chart-wrap"><canvas role="img" aria-label="${chartLabels[chartMetric]}历史走势"></canvas><output class="chart-tip" hidden></output></div>
        <p class="chart-note" id="chart-coverage"></p>
      </section>
      <div class="detail-sources">
        <a href="https://defillama.com/${sourcePath}" target="_blank" rel="noopener">${esc(asset.symbol)} 数据 · DefiLlama</a>
        ${assetId === "sky" ? '<a href="https://financial.skyeco.com/buybacks" target="_blank" rel="noopener">SKY 实际回购</a>' : ""}
        ${assetId === "jup" ? '<a href="https://defillama.com/protocol/jupiter-aggregator" target="_blank" rel="noopener">JUP 实际回购</a>' : ""}
        ${assetId === "pendle" ? '<a href="https://docs.pendle.finance/pendle-v2/ProtocolMechanics/Mechanisms/sPENDLE" target="_blank" rel="noopener">sPENDLE 收益分配</a>' : ""}
      </div>`;
  }

  function currentRows(asset) {
    const rows = asset.history;
    if (!chartRange) return rows;
    const end = new Date(rows.at(-1).date + "T00:00:00Z");
    end.setUTCDate(end.getUTCDate() - chartRange + 1);
    const start = end.toISOString().slice(0, 10);
    return rows.filter(row => row.date >= start);
  }

  function drawChart(asset) {
    const canvas = page.querySelector("canvas");
    if (!canvas) return;
    const rows = currentRows(asset);
    const values = rows.filter(row => Number.isFinite(row[chartMetric]));
    const context = canvas.getContext("2d");
    const tip = page.querySelector(".chart-tip");
    const note = page.querySelector("#chart-coverage");
    const bands = chartMetric === "pe" ? asset.latest[range].bands : [];
    const display = chartMetric === "pe" ? pe : chartMetric === "price" ? price : money;
    note.textContent = `${rows[0].date} – ${rows.at(-1).date} UTC · ${values.length} 个有效日`;
    if (bands.length) {
      const percentileRange = range === 365 ? "近一年" : "全部历史";
      note.textContent += ` · ${percentileRange} P20 / P50 / P80 ${bands.map(value => pe(value)).join(" / ")}`;
    }
    if (assetId === "bnb" && chartMetric === "daily") {
      note.textContent += " · 最近四次 Auto-Burn 另计入年度估值分母";
    }
    let points = [];

    function paint() {
      const {width, height} = canvas.getBoundingClientRect();
      if (!width || !height || !values.length) return;
      const scale = window.devicePixelRatio || 1;
      canvas.width = Math.round(width * scale);
      canvas.height = Math.round(height * scale);
      context.scale(scale, scale);
      const dates = values.map(row => Date.parse(row.date));
      const start = dates[0];
      const dateSpan = dates.at(-1) - start;
      const amounts = values.map(row => row[chartMetric]).concat(bands);
      const lo = Math.min(...amounts);
      const hi = Math.max(...amounts);
      const padding = (hi - lo || Math.abs(hi) || 1) * 0.08;
      const min = lo < 0 ? lo - padding : Math.max(0, lo - padding);
      const max = hi + padding;
      const levels = Array.from({length: 5}, (_, index) => min + index / 4 * (max - min));
      const axisLabels = levels.map(display);
      context.font = "12px Segoe UI, sans-serif";
      const labelWidth = Math.max(...axisLabels.map(label => context.measureText(label).width));
      const bounds = {left: Math.max(69, Math.ceil(labelWidth) + 12), top: 17, right: width - 23, bottom: height - 30};
      const x = stamp => dateSpan ? bounds.left + (stamp - start) / dateSpan * (bounds.right - bounds.left)
        : (bounds.left + bounds.right) / 2;
      const y = value => bounds.bottom - (value - min) / (max - min) * (bounds.bottom - bounds.top);

      context.textAlign = "right";
      context.fillStyle = "#52617a";
      levels.forEach((level, index) => {
        const heightAt = y(level);
        context.strokeStyle = "#e7edf6";
        context.beginPath();
        context.moveTo(bounds.left, heightAt);
        context.lineTo(bounds.right, heightAt);
        context.stroke();
        context.fillText(axisLabels[index], bounds.left - 8, heightAt + 4);
      });
      if (lo < 0 && hi > 0) {
        context.strokeStyle = "#8799b7";
        context.beginPath();
        context.moveTo(bounds.left, y(0));
        context.lineTo(bounds.right, y(0));
        context.stroke();
      }
      const ticks = Math.min(width < 540 ? 2 : 4, dateSpan / dayMs);
      context.textAlign = "center";
      for (let tick = 0; tick <= ticks; tick += 1) {
        const stamp = ticks ? start + dateSpan * tick / ticks : start;
        const label = new Date(stamp).toISOString().slice(5, 10);
        context.fillText(label, x(stamp), height - 8);
      }
      context.setLineDash([4, 4]);
      context.strokeStyle = "#a2b5e6";
      for (const band of bands) {
        context.beginPath();
        context.moveTo(bounds.left, y(band));
        context.lineTo(bounds.right, y(band));
        context.stroke();
      }
      context.setLineDash([]);
      points = values.map((row, index) => [x(dates[index]), y(row[chartMetric]), row]);
      context.lineWidth = 1.65;
      context.strokeStyle = "#2850d7";
      context.beginPath();
      points.forEach(([px, py], index) => {
        if (index === 0 || dates[index] - dates[index - 1] > dayMs) context.moveTo(px, py);
        else context.lineTo(px, py);
      });
      context.stroke();
      context.fillStyle = "#2850d7";
      points.forEach(([px, py], index) => {
        if ((index > 0 && dates[index] - dates[index - 1] <= dayMs)
            || (index < points.length - 1 && dates[index + 1] - dates[index] <= dayMs)) return;
        context.beginPath();
        context.arc(px, py, 3, 0, Math.PI * 2);
        context.fill();
      });
    }

    canvas.addEventListener("pointermove", event => {
      if (!points.length) return;
      const left = canvas.getBoundingClientRect().left;
      const target = event.clientX - left;
      const closest = points.reduce((best, point) => Math.abs(point[0] - target) < Math.abs(best[0] - target) ? point : best);
      tip.textContent = `${closest[2].date} · ${display(closest[2][chartMetric])}`;
      tip.hidden = false;
    });
    canvas.addEventListener("pointerleave", () => { tip.hidden = true; });
    const observer = new ResizeObserver(paint);
    observer.observe(canvas);
    chartCleanup = () => observer.disconnect();
    paint();
  }

  function download(asset) {
    const columns = ["date", "price", "cap", "pe", "annual", "daily", "payout30", "payout365"];
    if (annualComparisonAssets.has(assetId)) columns.push("annual30", "annual90");
    const rows = currentRows(asset);
    const content = [columns.join(","), ...rows.map(row => columns.map(key => row[key] ?? "").join(","))].join("\r\n");
    const url = URL.createObjectURL(new Blob(["\uFEFF", content], {type: "text/csv;charset=utf-8"}));
    const link = document.createElement("a");
    link.href = url;
    const period = chartRange ? `${chartRange}d` : "all";
    link.download = `${asset.symbol}-valuation-${period}-${rows[0].date}_${rows.at(-1).date}.csv`;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  function render() {
    const active = document.activeElement;
    const focusAttribute = ["range", "chartrange", "metric", "csv"].find(name => active?.hasAttribute(`data-${name}`));
    const focusValue = focusAttribute ? active.getAttribute(`data-${focusAttribute}`) : null;
    const assets = snapshot?.assets;
    const asset = assets && assetId !== null && Object.hasOwn(assets, assetId) ? assets[assetId] : null;
    chartCleanup?.();
    chartCleanup = null;
    const wasOpen = page.querySelector(".table-scroll")?.scrollLeft ?? 0;

    if (assets && assetId !== null && !asset) {
      page.innerHTML = `<a class="back" href="/pe-list.html">‹ 返回总览</a>
        <div class="intro"><h1>未知币种</h1><p>请从总览选择支持的币种。</p></div>${statusMarkup()}`;
      document.title = "未知币种 · 链上估值";
    } else {
      page.innerHTML = asset ? detail(asset) : overview();
      document.title = asset ? `${asset.symbol} 估值 · 链上估值` : "协议估值总览 · 链上估值";
    }
    if (asset) drawChart(asset);
    const scroll = page.querySelector(".table-scroll");
    if (scroll) scroll.scrollLeft = wasOpen;
    if (focusAttribute) page.querySelector(`[data-${focusAttribute}="${CSS.escape(focusValue)}"]`)?.focus({preventScroll: true});
  }

  async function load(force = false) {
    if (fetching) return;
    fetching = true;
    notice = "";
    inProgress = false;
    retryUntil = 0;
    clearInterval(retryTimer);
    refresh.disabled = true;
    render();
    try {
      const response = await fetch(force ? "/api/refresh" : "/api/valuation", {method: force ? "POST" : "GET", cache: "no-store"});
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      snapshot = await response.json();
      inProgress = response.status === 202;
      const retryAfter = Number(response.headers.get("X-Refresh-Retry-After"));
      if (Number.isFinite(retryAfter) && retryAfter > 0) {
        retryUntil = performance.now() + retryAfter * 1000;
        retryTimer = setInterval(() => {
          const status = page.querySelector("[data-refresh-status]");
          if (status) status.textContent = statusText();
          if (!secondsRemaining()) clearInterval(retryTimer);
        }, 1000);
      }
    } catch (error) {
      console.error("估值接口请求失败", error);
      notice = snapshot ? "刷新失败，当前显示上次可用数据。" : "无法读取估值数据，请重试。";
    } finally {
      fetching = false;
      refresh.disabled = false;
      render();
    }
  }

  page.addEventListener("click", event => {
    const button = event.target.closest("button");
    if (!button) return;
    if (button.hasAttribute("data-range")) {
      range = Number(button.getAttribute("data-range"));
      try {
        localStorage.setItem(rangeKey, String(range));
      } catch {
        // The selected range still applies to the current page.
      }
    } else if (button.hasAttribute("data-chartrange")) {
      chartRange = Number(button.getAttribute("data-chartrange"));
    } else if (button.hasAttribute("data-metric")) {
      chartMetric = button.getAttribute("data-metric");
    } else if (button.hasAttribute("data-csv")) {
      download(snapshot.assets[assetId]);
      return;
    } else {
      return;
    }
    render();
  });
  refresh.addEventListener("click", () => load(true));
  load();
})();
