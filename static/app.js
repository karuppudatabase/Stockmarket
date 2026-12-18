let allSymbols = [];
let stockData = {};
let minRange = null;
let maxRange = null;
let dirFilter = "all";
let sortCol = "pct";
let sortAsc = false;
let isFetching = false;
let newsOpen = false;
const MIN_REFRESH_SEC = 60;
const AUTO_REFRESH_SEC = Math.max(MIN_REFRESH_SEC, 60);

async function init() {
  const res = await fetch("/api/symbols");
  allSymbols = await res.json();
  updateStatus();
  await loadAllStocks();
  setInterval(loadAllStocks, AUTO_REFRESH_SEC * 1000);

  pollAlertsBatch();
  setInterval(pollAlertsBatch, 60000);
}

function updateStatus() {
  const valid = Object.values(stockData).filter(r => r.price !== "N/A" && r.price >= 100 && r.price <= 1000).length;
  document.getElementById("statusText").innerHTML =
    `Loaded <span>${valid}</span> NSE stocks (₹100–₹1,000) • Auto-refresh every ${AUTO_REFRESH_SEC}s`;
}

async function loadAllStocks() {
  if (isFetching || allSymbols.length === 0) return;
  isFetching = true;
  await fetchInParallelBatches(allSymbols, 250, 3);
  isFetching = false;
}

async function fetchInParallelBatches(symbols, batchSize, concurrency) {
  const batches = [];
  for (let i = 0; i < symbols.length; i += batchSize) {
    batches.push(symbols.slice(i, i + batchSize));
  }

  let index = 0;
  async function worker() {
    while (index < batches.length) {
      const batch = batches[index++];
      try {
        const res = await fetch("/api/prices", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ symbols: batch })
        });
        const rows = await res.json();
        rows.forEach(r => { stockData[r.symbol] = r; });
        updateStatus();
        renderTable();
      } catch (e) {
        console.error("Batch fetch failed:", e);
      }
    }
  }

  const workers = Array.from({ length: concurrency }, () => worker());
  await Promise.all(workers);
}

const RANGE_BTNS = ["rng-all", "rng-100-200", "rng-200-300", "rng-300-400", "rng-400-500"];

function setRange(min, max, btnId) {
  minRange = min;
  maxRange = max;
  document.getElementById("minPrice").value = min !== null ? min : "";
  document.getElementById("maxPrice").value = max !== null ? max : "";
  RANGE_BTNS.forEach(id => {
    const el = document.getElementById(id);
    if (el) el.classList.toggle("active", id === btnId);
  });
  renderTable();
}

function applyCustomRange() {
  const minVal = parseFloat(document.getElementById("minPrice").value);
  const maxVal = parseFloat(document.getElementById("maxPrice").value);
  minRange = isNaN(minVal) ? null : minVal;
  maxRange = isNaN(maxVal) ? null : maxVal;
  RANGE_BTNS.forEach(id => {
    const el = document.getElementById(id);
    if (el) el.classList.remove("active");
  });
  renderTable();
}

function setDir(dir) {
  dirFilter = dir;
  ["all", "high", "low"].forEach(d => {
    document.getElementById("dir-" + d).classList.toggle("active", d === dir);
  });
  renderTable();
}

function sortBy(col) {
  if (sortCol === col) {
    sortAsc = !sortAsc;
  } else {
    sortCol = col;
    sortAsc = col === "symbol";
  }
  renderTable();
}

function getFilteredRows() {
  const q = document.getElementById("searchInput").value.trim().toUpperCase();
  return Object.values(stockData).filter(r => {
    if (r.price === "N/A" || r.price < 100 || r.price > 1000) return false;
    if (q && !r.symbol.includes(q)) return false;
    if (minRange !== null && r.price < minRange) return false;
    if (maxRange !== null && r.price > maxRange) return false;
    if (dirFilter === "high" && r.pct <= 0) return false;
    if (dirFilter === "low" && r.pct >= 0) return false;
    return true;
  }).sort((a, b) => {
    const valA = a[sortCol];
    const valB = b[sortCol];
    if (typeof valA === "string") return sortAsc ? valA.localeCompare(valB) : valB.localeCompare(valA);
    return sortAsc ? valA - valB : valB - valA;
  });
}

function renderTable() {
  const rows = getFilteredRows();
  document.getElementById("cnt-all").textContent = rows.length;
  document.getElementById("matchInfo").textContent = `Showing ${rows.length} matching stocks`;

  const tbody = document.getElementById("stockBody");
  tbody.innerHTML = rows.map(r => {
    const cls = r.change >= 0 ? "pos" : "neg";
    const sign = r.change >= 0 ? "+" : "";
    return `
      <tr>
        <td class="sym">${r.symbol}</td>
        <td class="price">${r.price.toFixed(2)}</td>
        <td class="${cls}">${sign}${r.change.toFixed(2)} (${sign}${r.pct.toFixed(2)}%)</td>
        <td>-${r.from_high.toFixed(2)}<span class="sub-val">H: ${r.day_high.toFixed(2)}</span></td>
        <td class="pos">+${r.from_low.toFixed(2)}<span class="sub-val">L: ${r.day_low.toFixed(2)}</span></td>
      </tr>
    `;
  }).join("");
}

async function exportExcel() {
  const rows = getFilteredRows().map(r => ({
    symbol: r.symbol,
    price: r.price,
    change: r.change,
    pct_change: r.pct,
    high: r.day_high,
    low: r.day_low
  }));

  if (rows.length === 0) {
    alert("No stocks to export.");
    return;
  }

  try {
    const res = await fetch("/api/export", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ stocks: rows })
    });
    if (!res.ok) throw new Error("Export failed");
    const blob = await res.blob();
    const url = window.URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "NSE_Live_Screener.xlsx";
    document.body.appendChild(a);
    a.click();
    a.remove();
    window.URL.revokeObjectURL(url);
  } catch (err) {
    alert("Export error: " + err.message);
  }
}

function toggleNewsPanel() {
  newsOpen = !newsOpen;
  const panel = document.getElementById("newsPanel");
  const btn = document.getElementById("newsToggleBtn");
  panel.style.display = newsOpen ? "block" : "none";
  btn.textContent = newsOpen ? "✕ Close News" : "📰 Open News";
  btn.classList.toggle("active", newsOpen);
  if (newsOpen) {
    loadNewsPanel();
  }
}

async function loadNewsPanel() {
  const box = document.getElementById("newsContent");
  const sym = document.getElementById("searchInput").value.trim().toUpperCase();
  box.innerHTML = "Loading latest NSE filings & news...";
  try {
    const url = sym
      ? `/api/check-news?symbol=${encodeURIComponent(sym)}&mins=360&view=1`
      : `/api/check-news?mins=360&view=1`;
    const res = await fetch(url);
    const data = await res.json();
    if (data.updates && data.updates.length > 0) {
      box.innerHTML = data.updates.map(line => `<div class="news-row">${line}</div>`).join("");
      box.querySelectorAll("a").forEach(a => {
        a.target = "_blank";
        a.rel = "noopener noreferrer";
      });
    } else {
      box.innerHTML = "No new headlines or NSE announcements in the last 6 hours.";
    }
  } catch (e) {
    box.innerHTML = "Failed to load news: " + e.message;
  }
}

async function pollAlertsBatch() {
  try {
    const res = await fetch("/api/check-alerts");
    const data = await res.json();
    const bar = document.getElementById("alertFeedBar");
    if (!bar) return;
    const alertsText = (data.alerts_sent && data.alerts_sent.length > 0)
      ? "🚨 Triggered: " + data.alerts_sent.map(a => `${a.symbol} (+${a.pct}% @ ₹${a.price})`).join(", ")
      : "No 5%–7% movers in this batch";
    bar.textContent = `Batch ${data.batch} • ${alertsText}`;
  } catch (e) {}
}

init();
