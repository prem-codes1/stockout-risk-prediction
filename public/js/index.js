'use strict';
/*
 * Purpose: Client-side controller for the Stockout Risk Predictor SPA (Dashboard KPIs/table, Product Search autocomplete,
 *          SVG 12-week demand chart, Gemini AI explanation cards, 2 MB chunked file uploads, and product deletion).
 * Where used: Loaded by `public/index.html` and served from `/js/index.js`.
 * Workflow role: Presentation-tier logic that communicates with all FastAPI REST endpoints and mirrors backend risk/reorder formulas.
 */
// Browser code for the dashboard and the product search screen.

// ---------- shared state ----------
const state = {
  forecasts: [],          // every product: { code, name, predicted_demand, next_week, live_stock, stock_source }
  metrics: null,          // model accuracy from /metrics
  stock: {},              // manual stock entry removed; stock comes only from the live provider
  filter: 'all',
  tableQuery: '',
  liveStock: {},          // { productCode: units } from live provider
};

// ---------- small helpers ----------
const $ = (id) => document.getElementById(id);

// Manual stock entry is removed: stock always comes from the live provider.
// Clear any values saved by the old manual-entry feature.
try { localStorage.removeItem('stockLevels'); } catch (e) { /* storage unavailable */ }
function hasStock() {
  return false;
}
function typicalError() {
  return state.metrics ? state.metrics.mae_model : 0;
}
// Same rule as the server: HIGH below forecast, MEDIUM below 1.5x forecast, else LOW
function riskOf(stock, forecast) {
  if (stock < forecast) return 'HIGH';
  if (stock < 1.5 * forecast) return 'MEDIUM';
  return 'LOW';
}
function suggestedOrder(forecast, stock) {
  return Math.max(0, Math.round(forecast + typicalError() - stock));
}
function fmt(n) { return Math.round(n).toLocaleString(); }
function badge(risk) {
  if (!risk) return '<span class="badge risk-none">ENTER STOCK</span>';
  return `<span class="badge risk-${risk.toLowerCase()}">${risk}</span>`;
}
function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

// ---------- view switching & SPA routing ----------
const VIEW_PATHS = {
  dashboard: '/dashboard',
  search: '/search',
  upload: '/add-data',
};
const PATH_VIEWS = {
  '/': 'dashboard',
  '/dashboard': 'dashboard',
  '/search': 'search',
  '/add-data': 'upload',
};

function viewFromLocation() {
  const path = window.location.pathname.replace(/\/+$/, '') || '/';
  if (PATH_VIEWS[path]) return PATH_VIEWS[path];
  const hash = window.location.hash.replace(/^#\/?/, '');
  if (VIEW_PATHS[hash]) return hash;
  if (hash === 'add-data') return 'upload';
  return 'dashboard';
}

function activateView(viewName) {
  const target = VIEW_PATHS[viewName] ? viewName : 'dashboard';
  document.querySelectorAll('.nav-btn').forEach((b) => b.classList.toggle('active', b.dataset.view === target));
  document.querySelectorAll('.view').forEach((view) => {
    view.hidden = view.id !== `view-${target}`;
  });
  if (target === 'upload' && typeof syncUploadViewStatus === 'function') {
    syncUploadViewStatus();
  }
}

function navigateTo(viewName, { replace = false } = {}) {
  const target = VIEW_PATHS[viewName] ? viewName : 'dashboard';
  const nextPath = VIEW_PATHS[target];
  activateView(target);
  if (window.location.pathname !== nextPath) {
    const fn = replace ? 'replaceState' : 'pushState';
    window.history[fn]({ view: target }, '', nextPath);
  }
}

document.querySelectorAll('.nav-btn').forEach((btn) => {
  btn.addEventListener('click', () => navigateTo(btn.dataset.view));
});

window.addEventListener('popstate', () => {
  activateView(viewFromLocation());
});

// Apply initial route once all DOM refs and handlers are initialized
queueMicrotask(() => navigateTo(viewFromLocation(), { replace: true }));

// ---------- dashboard ----------
function dashboardRows() {
  // When filtering by risk or searching, search across all products; otherwise show top 50 + manual stock
  const useAll = state.filter !== 'all' || Boolean(state.tableQuery);
  const map = new Map();
  for (const f of state.forecasts) {
    if (useAll || hasStock(f.code)) map.set(f.code, f);
  }
  if (!useAll) {
    for (const f of state.forecasts.slice(0, 50)) map.set(f.code, f);
  }

  let rows = [...map.values()].map((f) => {
    // Priority: manual entry > live stock > none
    const manualStocked = hasStock(f.code);
    const liveStocked = state.liveStock[f.code] !== undefined && state.liveStock[f.code] !== null;
    const stock = manualStocked ? Number(state.stock[f.code]) : (liveStocked ? Number(state.liveStock[f.code]) : null);
    const stockSource = manualStocked ? 'manual' : (liveStocked ? 'live' : 'none');

    return {
      ...f,
      stock,
      stockSource,
      risk: stock !== null ? riskOf(stock, f.predicted_demand) : null,
      shortage: stock !== null ? Math.max(0, f.predicted_demand - stock) : null,
      order: stock !== null ? suggestedOrder(f.predicted_demand, stock) : null,
    };
  });

  // Filter by selected risk chip ('all', 'high', 'medium', 'low', or 'nostock')
  if (state.filter === 'nostock') rows = rows.filter((r) => r.risk === null);
  else if (state.filter !== 'all') rows = rows.filter((r) => r.risk === state.filter.toUpperCase());

  // Apply live text filter against both product name and SKU code
  if (state.tableQuery) {
    const q = state.tableQuery.toLowerCase();
    rows = rows.filter((r) => (r.name || '').toLowerCase().includes(q) || r.code.toLowerCase().includes(q));
  }

  // Products with stock first, biggest shortage at the top; then by forecast
  rows.sort((a, b) => {
    if (a.shortage !== null && b.shortage !== null) return b.shortage - a.shortage;
    if (a.shortage !== null) return -1;
    if (b.shortage !== null) return 1;
    return b.predicted_demand - a.predicted_demand;
  });
  return rows;
}

function renderCards() {
  // Count products with any stock (manual or live) so KPI totals reflect live coverage
  const withStock = state.forecasts.filter((f) => hasStock(f.code) || (state.liveStock[f.code] !== undefined && state.liveStock[f.code] !== null));
  const risks = withStock.map((f) => {
    const stock = hasStock(f.code) ? Number(state.stock[f.code]) : Number(state.liveStock[f.code]);
    return riskOf(stock, f.predicted_demand);
  });
  const high = risks.filter((r) => r === 'HIGH').length;
  const medium = risks.filter((r) => r === 'MEDIUM').length;

  // Update High Risk, Medium Risk, Total Demand, and Model MAE KPI cards
  $('cardHigh').textContent = withStock.length ? high.toLocaleString() : '–';
  $('cardHighSub').textContent = withStock.length
    ? `of ${withStock.length} products with stock data`
    : 'No stock data available';
  $('cardMedium').textContent = withStock.length ? medium.toLocaleString() : '–';
  $('cardMediumSub').textContent = withStock.length
    ? `of ${withStock.length} products with stock data`
    : 'No stock data available';

  const total = state.forecasts.reduce((sum, f) => sum + f.predicted_demand, 0);
  $('cardForecast').textContent = fmt(total);
  $('cardForecastSub').textContent = state.forecasts[0]
    ? `units next week (week of ${state.forecasts[0].next_week})`
    : 'units next week';

  if (state.metrics) {
    $('cardMae').textContent = `±${state.metrics.mae_model}`;
    $('cardMaeSub').textContent = `units per product. A simple 4-week average gives ±${state.metrics.mae_4week_average}`;
  }
}

function renderTable() {
  const body = $('tableBody');
  const rows = dashboardRows();
  if (rows.length === 0) {
    body.replaceChildren(Object.assign(document.createElement('tr'), {
      innerHTML: '<td colspan="6" class="empty">No products match this filter.</td>',
    }));
    return;
  }

  // Batch DOM row creation in a DocumentFragment so the browser performs only one reflow
  const frag = document.createDocumentFragment();
  for (const r of rows) {
    const tr = document.createElement('tr');

    const nameCell = el('td', 'product-cell');
    nameCell.append(document.createTextNode(r.name || r.code), el('small', null, r.code));

    const stockCell = el('td', 'num');
    const input = el('input', 'stock-input');
    input.type = 'number';
    input.min = '0';
    input.step = '1';
    input.placeholder = 'enter';
    // Show manual entry if exists, otherwise show live stock as placeholder
    const displayValue = hasStock(r.code) ? state.stock[r.code] : (r.stockSource === 'live' ? r.stock : '');
    input.value = displayValue;
    input.setAttribute('aria-label', `Stock for ${r.name || r.code}`);
    // Add visual indicator for live stock
    if (r.stockSource === 'live' && !hasStock(r.code)) {
      input.classList.add('live-stock');
      input.title = 'Live stock data (click to override)';
    }
    input.readOnly = true; // stock is read-only; it comes from the live provider
    stockCell.append(input);

    if (r.stockSource === 'live') {
      stockCell.append(el('span', 'stock-source live', 'live'));
    }

    const riskCell = el('td');
    riskCell.innerHTML = badge(r.risk);

    tr.append(
      nameCell,
      el('td', 'num', fmt(r.predicted_demand)),
      stockCell,
      el('td', 'num', r.shortage === null ? '–' : fmt(r.shortage)),
      riskCell,
      el('td', 'num', r.order === null ? '–' : fmt(r.order)),
    );
    frag.append(tr);
  }
  body.replaceChildren(frag);
}

function refreshDashboard() {
  renderCards();
  renderTable();
}

document.querySelectorAll('.chip').forEach((chip) => {
  chip.addEventListener('click', () => {
    state.filter = chip.dataset.filter;
    document.querySelectorAll('.chip').forEach((c) => c.classList.toggle('active', c === chip));
    renderTable();
  });
});

$('tableSearch').addEventListener('input', (event) => {
  state.tableQuery = event.target.value.trim();
  renderTable();
});

async function loadDashboard() {
  try {
    // Fetch all-product forecasts and model MAE metrics in parallel to minimize initial load time
    const [forecastRes, metricsRes] = await Promise.all([fetch('/forecasts'), fetch('/metrics')]);
    const forecastData = await forecastRes.json();
    state.forecasts = forecastData.forecasts;
    state.metrics = metricsRes.ok ? await metricsRes.json() : null;

    // Load live stock data
    try {
      const stockRes = await fetch('/stock/bulk');
      if (stockRes.ok) {
        const stockData = await stockRes.json();
        state.liveStock = stockData.stock || {};
      }
    } catch (e) {
      console.warn('Could not load live stock:', e);
    }

    refreshDashboard();
  } catch (error) {
    $('tableBody').replaceChildren(Object.assign(document.createElement('tr'), {
      innerHTML: '<td colspan="6" class="empty">Could not load products. Is the server running?</td>',
    }));
  }
}

// ---------- product search: suggestions ----------
const productInput = $('product');
const suggestionList = $('suggestions');
const stockInput = $('currentStock');
const predictButton = $('predictBtn');
const result = $('result');

let selectedCode = null;
let activeIndex = -1;
let currentMatches = [];
let searchTimer = null;
let searchId = 0;

function hideSuggestions() {
  suggestionList.hidden = true;
  suggestionList.replaceChildren();
  activeIndex = -1;
}

function renderSuggestions(matches) {
  currentMatches = matches;
  activeIndex = -1;
  if (matches.length === 0) return hideSuggestions();
  suggestionList.replaceChildren(...matches.map((m) => {
    const li = el('li', 'suggestion');
    li.setAttribute('role', 'option');
    li.append(el('span', null, m.name), el('span', 'code', m.code));
    // mousedown runs before the input loses focus, so the choice is not lost
    li.addEventListener('mousedown', (event) => {
      event.preventDefault();
      selectProduct(m.code, m.name);
    });
    return li;
  }));
  suggestionList.hidden = false;
}

function setActive(index) {
  const items = suggestionList.querySelectorAll('.suggestion');
  items.forEach((item) => item.classList.remove('active'));
  if (index >= 0 && index < items.length) {
    items[index].classList.add('active');
    activeIndex = index;
  }
}

async function fetchSuggestions(text) {
  const id = ++searchId;
  try {
    const res = await fetch(`/products?q=${encodeURIComponent(text)}`);
    const data = await res.json();
    if (id === searchId) renderSuggestions(data.products);
  } catch (e) {
    hideSuggestions();
  }
}

productInput.addEventListener('input', () => {
  selectedCode = null;
  const text = productInput.value.trim();
  clearTimeout(searchTimer);
  if (!text) return hideSuggestions();
  searchTimer = setTimeout(() => fetchSuggestions(text), 150);
});

productInput.addEventListener('keydown', (event) => {
  const open = !suggestionList.hidden && currentMatches.length > 0;
  if (event.key === 'ArrowDown' && open) {
    event.preventDefault();
    setActive(Math.min(activeIndex + 1, currentMatches.length - 1));
  } else if (event.key === 'ArrowUp' && open) {
    event.preventDefault();
    setActive(Math.max(activeIndex - 1, 0));
  } else if (event.key === 'Enter') {
    event.preventDefault();
    if (open && activeIndex >= 0) {
      const m = currentMatches[activeIndex];
      selectProduct(m.code, m.name);
    } else {
      hideSuggestions();
      predict();
    }
  } else if (event.key === 'Escape') {
    hideSuggestions();
  }
});

productInput.addEventListener('blur', () => setTimeout(hideSuggestions, 100));

function selectProduct(code, name) {
  selectedCode = code;
  productInput.value = name;
  hideSuggestions();
  // The stock box stays as the user left it. If it is empty, the server uses live stock.
  predict();
}

// ---------- product search: result ----------
function showChoices(matches) {
  const heading = el('p', 'message', 'More than one product matches. Pick one:');
  const list = el('div', 'choices');
  for (const m of matches) {
    const b = el('button', 'choice', `${m.name} (${m.code})`);
    b.type = 'button';
    b.addEventListener('click', () => selectProduct(m.code, m.name));
    list.append(b);
  }
  result.replaceChildren(heading, list);
}

function showError(text) {
  result.replaceChildren(el('div', 'error', text));
}

// Forecast range bar: shaded band (forecast ± typical error), forecast marker, your stock line
function rangeBar(forecast, stock) {
  const m = typicalError();
  // Confidence band spans [max(0, forecast - MAE), forecast + MAE]
  const low = Math.max(0, forecast - m);
  const high = forecast + m;
  const max = Math.max(high, stock, 1) * 1.15;  // 15% headroom so labels never clip on the right
  const pct = (v) => `${((v / max) * 100).toFixed(2)}%`;  // Normalize value to CSS percentage width/offset

  const wrap = el('div', 'range-wrap');
  wrap.append(el('p', 'range-title', `Forecast range: ${fmt(low)} to ${fmt(high)} units`));
  const bar = el('div', 'range');
  const band = el('div', 'band');
  band.style.left = pct(low);
  band.style.width = pct(high - low);
  const marker = el('div', 'marker');
  marker.style.left = pct(forecast);
  const markerLabel = el('span', 'marker-label', `Forecast ${fmt(forecast)}`);
  markerLabel.style.left = pct(forecast);
  bar.append(band, marker, markerLabel);
  const stockLine = el('div', 'stock-marker');
  stockLine.style.left = pct(stock);
  const stockLabel = el('span', 'stock-label', `Stock ${fmt(stock)}`);
  stockLabel.style.left = pct(stock);
  bar.append(stockLine, stockLabel);
  wrap.append(bar);
  return wrap;
}

// 12 weeks of actual demand, with next week's forecast as a dashed point
function drawChart(container, weeks, forecast) {
  const last = weeks.slice(-12);
  const n = last.length;
  const W = 600, H = 200, P = 30;
  const values = last.map((w) => w.demand).concat([forecast]);
  const max = Math.max(...values, 1) * 1.15;
  // Map week index i (0..n) and demand value v onto SVG pixel coordinates with padding P
  const x = (i) => P + (i * (W - 2 * P)) / n;
  const y = (v) => H - P - (v / max) * (H - 2 * P);
  const NS = 'http://www.w3.org/2000/svg';
  const svgEl = (tag, attrs) => {
    const node = document.createElementNS(NS, tag);  // SVG elements require XML namespace, not createElement
    for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
    return node;
  };

  const svg = svgEl('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img', 'aria-label': 'Weekly demand, last 12 weeks, with forecast' });
  // Horizontal guide lines
  for (let i = 0; i <= 4; i++) {
    const v = (max / 1.15) * (i / 4);
    svg.append(svgEl('line', { x1: P, x2: W - P, y1: y(v), y2: y(v), stroke: 'var(--border)' }));
    const label = svgEl('text', { x: 4, y: y(v) + 4 });
    label.textContent = fmt(v);
    svg.append(label);
  }
  // Actual demand line
  const points = last.map((w, i) => `${x(i)},${y(w.demand)}`).join(' ');
  svg.append(svgEl('polyline', { class: 'line-actual', points }));
  last.forEach((w, i) => svg.append(svgEl('circle', { class: 'dot-actual', cx: x(i), cy: y(w.demand), r: 3 })));
  // Forecast point, joined to the last actual week
  const fx = x(n);
  svg.append(svgEl('line', {
    class: 'line-forecast', x1: x(n - 1), y1: y(last[n - 1].demand), x2: fx, y2: y(forecast),
  }));
  svg.append(svgEl('circle', { class: 'dot-forecast', cx: fx, cy: y(forecast), r: 5 }));
  const fLabel = svgEl('text', { x: fx - 6, y: y(forecast) - 10, 'text-anchor': 'end' });
  fLabel.textContent = `forecast ${fmt(forecast)}`;
  svg.append(fLabel);

  const wrap = el('div', 'chart');
  wrap.append(svg, el('p', 'note', 'Blue line: actual weekly demand (last 12 weeks). Dashed orange point: next week’s forecast.'));
  container.replaceChildren(wrap);
}

function whyPanel(weeks, forecastInfo) {
  const last4 = weeks.slice(-4);
  const avg4 = last4.reduce((s, w) => s + w.demand, 0) / last4.length;
  const latest = weeks[weeks.length - 1];
  const month = forecastInfo ? new Date(forecastInfo.next_week + 'T00:00:00Z').toLocaleString('en', { month: 'long', timeZone: 'UTC' }) : '–';

  const panel = el('div', 'panel');
  panel.append(el('h3', null, 'What the forecast is based on'));
  const list = el('ul');
  for (const w of last4) {
    const li = el('li');
    li.append(el('span', null, `Week ${w.week}`), el('strong', null, `${fmt(w.demand)} units`));
    list.append(li);
  }
  const rows = [
    ['4-week average', `${fmt(avg4)} units`],
    ['Latest unit price', latest.unit_price.toFixed(2)],
    ['Forecast month', month],
  ];
  for (const [label, value] of rows) {
    const li = el('li');
    li.append(el('span', null, label), el('strong', null, value));
    list.append(li);
  }
  panel.append(list);
  return panel;
}

async function showResult(data, weeks) {
  const forecast = data.predicted_demand;
  const stock = Number(data.current_stock);
  const risk = riskOf(stock, forecast);
  const stockSource = data.stock_source || 'manual';

  const card = el('div', 'result-card');
  const head = el('div', 'result-head');
  const titleBox = el('div');
  titleBox.append(el('h2', null, data.product_name || data.stock_code), el('div', 'code', `Code ${data.stock_code} · next week ${data.next_week}`));
  const badgeBox = el('div');
  badgeBox.innerHTML = badge(risk);
  head.append(titleBox, badgeBox);

  const grid = el('div', 'stat-grid');
  const stats = [
    ['Forecast next week', `${fmt(forecast)} units`],
    ['Current stock', `${fmt(stock)} units`],
    ['Shortage', `${fmt(Math.max(0, forecast - stock))} units`],
    ['Suggested order', `${fmt(suggestedOrder(forecast, stock))} units`],
  ];
  for (const [label, value] of stats) {
    const box = el('div', 'stat');
    box.append(el('span', null, label), el('strong', null, value));
    grid.append(box);
  }

  // Add stock source indicator
  if (stockSource === 'live') {
    const sourceNote = el('p', 'stock-source-note');
    sourceNote.innerHTML = '<span class="badge live">Live stock data</span> (edit above to override)';
    grid.append(sourceNote);
  }

  const analysis = el('div', 'analysis');
  const chartBox = el('div');
  analysis.append(chartBox);
  if (weeks) {
    analysis.append(whyPanel(weeks, { next_week: data.next_week }));
    drawChart(chartBox, weeks, forecast);
  }

  card.append(head, rangeBar(forecast, stock), grid, analysis);
  result.replaceChildren(card);

  // Add AI explanation button
  addExplainButton(data, weeks);

}

async function predict() {
  const text = productInput.value.trim();
  const product = selectedCode || text;
  const currentStock = parseFloat(stockInput.value);

  if (!product) return showError('Please type a product name or code.');
  // current_stock is now optional - server will auto-fetch if not provided
  if (!Number.isNaN(currentStock) && currentStock < 0) return showError('Please enter a valid stock number (0 or more).');

  predictButton.disabled = true;
  predictButton.textContent = 'Predicting…';
  result.replaceChildren(el('p', 'message', 'Predicting…'));

  try {
    const body = { product };
    if (!Number.isNaN(currentStock)) body.current_stock = currentStock;

    const response = await fetch('/predict', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    const data = await response.json();

    if (response.status === 409 && data.matches) {
      // Multiple products matched the query: render clickable disambiguation list
      showChoices(data.matches);
    } else if (!response.ok || data.error) {
      showError(data.error || 'The server returned an error. Please try again.');
    } else {
      // Past weeks for the chart and the "what the forecast is based on" panel
      let weeks = null;
      try {
        const hist = await fetch(`/history/${encodeURIComponent(data.stock_code)}`);
        if (hist.ok) weeks = (await hist.json()).weeks;
      } catch (e) { /* the chart is optional */ }
      await showResult(data, weeks);
    }
  } catch (error) {
    showError('Could not reach the server. Make sure it is running (npm start) and reload the page.');
  } finally {
    predictButton.disabled = false;
    predictButton.textContent = 'Predict';
  }
}

predictButton.addEventListener('click', () => { hideSuggestions(); predict(); });

// ---------- AI Explanation ----------
async function fetchExplanation(productCode, productName, forecastData, features, historyData) {
  try {
    const response = await fetch('/explain', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        product: productCode,
        forecast: forecastData,
        features,
        history: historyData,
      }),
    });
    const data = await response.json();
    if (!response.ok || data.error) {
      throw new Error(data.error || 'Failed to fetch explanation');
    }
    return data.explanation;
  } catch (error) {
    console.error('Explanation fetch error:', error);
    return null;
  }
}

function renderExplanation(explanation) {
  if (!explanation) return el('div', 'ai-explanation', 'Forecast analysis details are unavailable at this moment.');

  const container = el('div', 'ai-explanation');

  // Source indicator - subtle and professional
  const sourceBadge = el('div', 'ai-source');
  sourceBadge.textContent = '📊 Forecast Analysis & Executive Breakdown';

  // Summary
  const summary = el('p', 'ai-summary', explanation.summary);

  // Drivers
  const driversSection = el('div', 'ai-section');
  const driversTitle = el('h4', null, 'Key Drivers');
  const driversList = el('ul', 'ai-list');
  explanation.drivers.forEach(d => {
    const li = el('li', null, d);
    driversList.append(li);
  });
  driversSection.append(driversTitle, driversList);

  // Risks
  const risksSection = el('div', 'ai-section');
  const risksTitle = el('h4', null, 'Risks to Monitor');
  const risksList = el('ul', 'ai-list');
  explanation.risks.forEach(r => {
    const li = el('li', null, r);
    risksList.append(li);
  });
  risksSection.append(risksTitle, risksList);

  // Confidence
  const confidenceColors = { HIGH: 'var(--low)', MEDIUM: 'var(--medium)', LOW: 'var(--high)' };
  const confidence = el('div', 'ai-confidence');
  confidence.innerHTML = `Forecast Confidence: <strong style="color: ${confidenceColors[explanation.confidence] || 'var(--text)'}">${explanation.confidence}</strong>`;

  container.append(sourceBadge, summary, driversSection, risksSection, confidence);
  return container;
}

// Cache explanations per product code to keep view fast and toggleable
const explanationCache = new Map();

async function toggleForecastDetails(button, productCode, productName, forecastData, features, historyData) {
  let container = document.getElementById('ai-explanation-container');
  if (!container) {
    container = el('div', 'ai-explanation-container');
    container.id = 'ai-explanation-container';
    container.hidden = true;
    result.appendChild(container);
  }

  // If already visible for the current product, toggle it closed
  if (!container.hidden && container.dataset.productCode === productCode) {
    container.hidden = true;
    button.textContent = '📊 View Forecast Details';
    return;
  }

  // Check if we already fetched/cached it
  if (explanationCache.has(productCode)) {
    container.dataset.productCode = productCode;
    container.replaceChildren(renderExplanation(explanationCache.get(productCode)));
    container.hidden = false;
    button.textContent = '📊 Hide Forecast Details';
    return;
  }

  // Fetch in background while showing retrieval state
  button.disabled = true;
  button.textContent = 'Opening details…';
  container.hidden = false;
  container.dataset.productCode = productCode;
  container.innerHTML = '<div class="ai-loading">Retrieving forecast breakdown…</div>';

  const explanation = await fetchExplanation(productCode, productName, forecastData, features, historyData);

  button.disabled = false;
  if (explanation) {
    if (explanation.source === 'gemini') {
      explanationCache.set(productCode, explanation);
    }
    container.replaceChildren(renderExplanation(explanation));
    button.textContent = '📊 Hide Forecast Details';
  } else {
    container.innerHTML = '<div class="ai-error">Could not load forecast details. Please try again.</div>';
    button.textContent = '📊 View Forecast Details';
  }
}

function addExplainButton(data, weeks) {
  // Check if we already have the button
  if (document.getElementById('explain-btn')) return;

  // Find a good place to insert the button - after the stat-grid
  const statGrid = result.querySelector('.stat-grid');
  if (!statGrid) return;

  const btn = el('button', 'primary explain-btn', '📊 View Forecast Details');
  btn.id = 'explain-btn';
  btn.style.marginTop = '16px';
  btn.style.width = '100%';
  btn.addEventListener('click', () => {
    toggleForecastDetails(btn, data.stock_code, data.product_name || data.stock_code, data,
      // We need features - fetch from history endpoint which we already have in weeks
      {
        lag_1: weeks?.[weeks.length - 1]?.demand || 0,
        lag_2: weeks?.[weeks.length - 2]?.demand || 0,
        lag_3: weeks?.[weeks.length - 3]?.demand || 0,
        lag_4: weeks?.[weeks.length - 4]?.demand || 0,
        rolling_mean_4: weeks && weeks.length ? weeks.slice(-4).reduce((s, w) => s + w.demand, 0) / Math.min(4, weeks.length) : 0,
        rolling_mean_8: weeks && weeks.length ? weeks.slice(-8).reduce((s, w) => s + w.demand, 0) / Math.min(8, weeks.length) : 0,
        rolling_std_4: (() => {
          const last4 = weeks ? weeks.slice(-4) : [];
          if (last4.length <= 1) return 0;
          const m = last4.reduce((a, b) => a + b.demand, 0) / last4.length;
          return Math.sqrt(last4.reduce((s, w) => s + Math.pow(w.demand - m, 2), 0) / (last4.length - 1));
        })(),
        UnitPrice: weeks?.[weeks.length - 1]?.unit_price || 0,
        month: new Date(data.next_week).getMonth() + 1,
        week_of_year: Math.ceil((new Date(data.next_week).getTime() - new Date(new Date(data.next_week).getFullYear(), 0, 1).getTime()) / (7 * 24 * 60 * 60 * 1000)),
      },
      weeks || []
    );
  });

  statGrid.parentNode.insertBefore(btn, statGrid.nextSibling);
}

// ---------- start ----------
loadDashboard();

// ---------- add data and delete: background jobs ----------
const uploadFile = $('uploadFile');
const uploadBtn = $('uploadBtn');
const uploadStatus = $('uploadStatus');
const deleteBtn = $('deleteBtn');
const deleteStatus = $('deleteStatus');
let jobPoll = null;

function showStatus(target, text, kind) {
  target.replaceChildren(el('p', kind ? `message ${kind}` : 'message', text));
}

function readFileAsBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(',')[1] || '');
    reader.onerror = () => reject(new Error('Could not read the file.'));
    reader.readAsDataURL(file);
  });
}

const uploadTracker = $('uploadTracker');
const wfBusyBanner = $('wfBusyBanner');
const wfBusyText = $('wfBusyText');
const wfFileName = $('wfFileName');
const wfStatusBadge = $('wfStatusBadge');
const wfPercent = $('wfPercent');
const wfBarTrack = $('wfBarTrack');
const wfBarFill = $('wfBarFill');
const wfSteps = $('wfSteps');
const wfElapsed = $('wfElapsed');
const wfEtaLabel = $('wfEtaLabel');
const wfEta = $('wfEta');

const WORKFLOW_STEPS = [
  { key: 'upload', title: 'Upload file', desc: 'Sending CSV / Excel file to the server' },
  { key: 'read', title: 'Validate & parse', desc: 'Checking required Online Retail columns' },
  { key: 'ingest', title: 'Ingest & deduplicate', desc: 'Inserting new rows, updating changes & trimming 2-year window' },
  { key: 'aggregate', title: 'Aggregate weekly sales', desc: 'Computing weekly demand & prices in MySQL' },
  { key: 'train', title: 'Retrain ML model', desc: 'Fitting demand forecast model & updating accuracy metrics' },
  { key: 'done', title: 'Completed', desc: 'Dashboard & predictions are ready with the new data' },
];

const STAGE_ORDER = { upload: 0, read: 1, ingest: 2, aggregate: 3, train: 4, done: 5 };

let wfState = {
  active: false,
  busyOtherUser: false,
  fileName: '',
  stage: 'upload',
  percent: 0,
  message: '',
  status: 'running',
  elapsedSeconds: 0,
  etaSeconds: null,
  lastTickMs: Date.now(),
};
let wfTicker = null;

function formatDuration(sec) {
  if (sec === null || sec === undefined || !Number.isFinite(sec)) return 'Calculating…';
  const s = Math.max(0, Math.round(sec));
  const mins = Math.floor(s / 60);
  const rem = s % 60;
  if (mins === 0) return `${rem}s`;
  return `${mins}m ${String(rem).padStart(2, '0')}s`;
}

function startWfTicker() {
  if (wfTicker) return;
  wfTicker = setInterval(() => {
    if (!wfState.active || wfState.status !== 'running') {
      stopWfTicker();
      return;
    }
    const now = Date.now();
    const dt = Math.floor((now - wfState.lastTickMs) / 1000);
    if (dt >= 1) {
      wfState.elapsedSeconds += dt;
      if (wfState.etaSeconds !== null && wfState.etaSeconds > 1) {
        wfState.etaSeconds = Math.max(1, wfState.etaSeconds - dt);
      }
      wfState.lastTickMs = now;
      wfElapsed.textContent = formatDuration(wfState.elapsedSeconds);
      wfEta.textContent = wfState.etaSeconds !== null ? `~${formatDuration(wfState.etaSeconds)}` : 'Estimating…';
    }
  }, 1000);
}

function stopWfTicker() {
  clearInterval(wfTicker);
  wfTicker = null;
}

function renderWorkflow(opts = {}) {
  Object.assign(wfState, opts);
  wfState.active = true;
  wfState.lastTickMs = Date.now();
  uploadTracker.hidden = false;

  wfBusyBanner.hidden = !wfState.busyOtherUser;
  if (wfState.busyOtherUser) {
    wfBusyText.textContent = 'Another upload update is in progress, please wait.';
    wfEtaLabel.textContent = 'Estimated wait time before you can upload';
  } else {
    wfEtaLabel.textContent = 'Estimated time remaining';
  }

  wfFileName.textContent = wfState.fileName || 'Dataset update';
  const pct = Math.max(0, Math.min(100, Math.round(wfState.percent || 0)));
  wfPercent.textContent = `${pct}%`;
  wfBarTrack.setAttribute('aria-valuenow', String(pct));
  wfBarFill.style.width = `${pct}%`;
  wfBarFill.classList.toggle('failed', wfState.status === 'failed');

  wfStatusBadge.classList.remove('done', 'failed');
  if (wfState.status === 'done') {
    wfStatusBadge.textContent = 'COMPLETED';
    wfStatusBadge.classList.add('done');
  } else if (wfState.status === 'failed') {
    wfStatusBadge.textContent = 'FAILED';
    wfStatusBadge.classList.add('failed');
  } else {
    wfStatusBadge.textContent = wfState.busyOtherUser ? 'WAITING' : 'IN PROGRESS';
  }

  // Map backend pipeline stage name to 0..5 step index and render step-by-step status badges
  const activeIdx = STAGE_ORDER[wfState.stage] ?? 1;
  const items = WORKFLOW_STEPS.map((step, idx) => {
    const li = document.createElement('li');
    let cls = 'wf-step';
    let icon = String(idx + 1);
    let tag = 'Next';
    let desc = step.desc;

    if (wfState.status === 'done') {
      cls += ' done';
      icon = '✓';
      tag = 'Done';
    } else if (wfState.status === 'failed' && idx === activeIdx) {
      cls += ' failed';
      icon = '!';
      tag = 'Failed';
      desc = wfState.message || step.desc;
    } else if (idx < activeIdx) {
      cls += ' done';
      icon = '✓';
      tag = 'Done';
    } else if (idx === activeIdx) {
      cls += ' active';
      icon = '●';
      tag = 'Active';
      if (wfState.message) desc = wfState.message;
    }

    li.className = cls;
    const node = el('div', 'wf-node', icon);
    const body = el('div', 'wf-step-body');
    body.appendChild(el('div', 'wf-step-title', step.title));
    body.appendChild(el('div', 'wf-step-desc', desc));
    const tagEl = el('div', 'wf-step-tag', tag);
    li.append(node, body, tagEl);
    return li;
  });
  wfSteps.replaceChildren(...items);

  wfElapsed.textContent = formatDuration(wfState.elapsedSeconds);
  if (wfState.status === 'done') {
    wfEta.textContent = '0s (Complete)';
    stopWfTicker();
  } else if (wfState.status === 'failed') {
    wfEta.textContent = 'Stopped';
    stopWfTicker();
  } else {
    wfEta.textContent = wfState.etaSeconds !== null ? `~${formatDuration(wfState.etaSeconds)}` : 'Estimating…';
    startWfTicker();
  }
}

function applyJobToWorkflow(job, busyOtherUser = false) {
  renderWorkflow({
    busyOtherUser,
    fileName: job.file_name || wfState.fileName || 'Dataset update',
    stage: job.stage || (job.status === 'done' ? 'done' : 'read'),
    percent: job.percent ?? (job.status === 'done' ? 100 : 12),
    message: job.error || job.message || '',
    status: job.status === 'done' ? 'done' : job.status === 'failed' ? 'failed' : 'running',
    elapsedSeconds: job.elapsed_seconds ?? wfState.elapsedSeconds,
    etaSeconds: job.eta_seconds ?? null,
  });
}

async function syncUploadViewStatus() {
  if (jobPoll) return;
  try {
    const job = await (await fetch('/upload/status')).json();
    if (job.status === 'running') {
      uploadBtn.disabled = true;
      showStatus(uploadStatus, 'Another upload update is in progress, please wait.');
      applyJobToWorkflow(job, true);
      waitForUploadJob(true);
    }
  } catch (err) {
    /* ignore transient check failure */
  }
}

function waitForUploadJob(busyOtherUser = false) {
  clearInterval(jobPoll);
  jobPoll = setInterval(async () => {
    try {
      const job = await (await fetch('/upload/status')).json();
      if (job.status === 'running') {
        applyJobToWorkflow(job, busyOtherUser);
        return;
      }
      clearInterval(jobPoll);
      jobPoll = null;
      finishUpload(job, busyOtherUser);
    } catch (err) {
      /* network hiccup: keep checking */
    }
  }, 2500);
}

// Checks the background job every 3 seconds and shows its progress in the given box.
function waitForJob(target, onDone) {
  clearInterval(jobPoll);
  jobPoll = setInterval(async () => {
    try {
      const job = await (await fetch('/upload/status')).json();
      if (job.status === 'running') {
        showStatus(target, job.message || 'Working...');
        return;
      }
      clearInterval(jobPoll);
      jobPoll = null;
      onDone(job);
    } catch (err) {
      /* network hiccup: keep checking */
    }
  }, 3000);
}

function finishUpload(job, busyOtherUser = false) {
  uploadBtn.disabled = false;
  if (job.status === 'done') {
    applyJobToWorkflow(job, false);
    const r = job.result;
    if (busyOtherUser) {
      showStatus(uploadStatus,
        'Previous upload update completed. You can now upload your CSV file.',
        'success');
    } else {
      showStatus(uploadStatus,
        `Done. ${r.rows_added.toLocaleString()} new rows added, ${r.duplicates_skipped.toLocaleString()} duplicate rows skipped, ` +
        `${(r.rows_updated || 0).toLocaleString()} rows updated, ${r.new_products.toLocaleString()} new products. The model was retrained (typical error ${r.mae_model} units).`,
        'success');
      uploadFile.value = '';
    }
    loadDashboard();
  } else {
    applyJobToWorkflow(job, busyOtherUser);
    showStatus(uploadStatus, job.error || 'The update failed.', 'error');
  }
}

function finishDelete(job) {
  deleteBtn.disabled = false;
  if (job.status === 'done') {
    const r = job.result;
    showStatus(deleteStatus, `Deleted ${r.deleted_name || r.deleted_code}. The model was retrained without it.`, 'success');
    loadDashboard();
  } else {
    showStatus(deleteStatus, job.error || 'The retrain failed.', 'error');
  }
}

const CHUNK_BYTES = 2 * 1024 * 1024; // each piece is sent separately, so no request is large

function bytesToBase64(bytes) {
  let binary = '';
  // Process 32 KB slices at a time because String.fromCharCode(...largeArray) overflows the JS call stack
  const step = 0x8000;
  for (let i = 0; i < bytes.length; i += step) {
    binary += String.fromCharCode.apply(null, bytes.subarray(i, i + step));
  }
  return btoa(binary);
}

async function postJson(url, body) {
  const res = await fetch(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(data.error || `The server returned an error (HTTP ${res.status}).`);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

uploadBtn.addEventListener('click', async () => {
  const file = uploadFile.files[0];
  if (!file) return showStatus(uploadStatus, 'Please choose an .xlsx or .csv file first.', 'error');

  uploadBtn.disabled = true;
  uploadStatus.replaceChildren();
  const uploadStarted = Date.now();
  renderWorkflow({
    busyOtherUser: false,
    fileName: file.name,
    stage: 'upload',
    percent: 2,
    message: `Preparing ${file.name} (${(file.size / (1024 * 1024)).toFixed(2)} MB)...`,
    status: 'running',
    elapsedSeconds: 0,
    etaSeconds: null,
  });

  try {
    const { upload_id } = await postJson('/upload/start', { file_name: file.name });
    const total = Math.max(1, Math.ceil(file.size / CHUNK_BYTES));
    for (let index = 0; index < total; index++) {
      const piece = new Uint8Array(await file.slice(index * CHUNK_BYTES, (index + 1) * CHUNK_BYTES).arrayBuffer());
      const pct = Math.max(3, Math.round(((index + 1) / total) * 10));
      renderWorkflow({
        busyOtherUser: false,
        fileName: file.name,
        stage: 'upload',
        percent: pct,
        message: `Uploading chunk ${index + 1} of ${total} (${Math.round(((index + 1) / total) * 100)}%)`,
        status: 'running',
        elapsedSeconds: Math.floor((Date.now() - uploadStarted) / 1000),
      });
      await postJson('/upload/chunk', { upload_id, index, data_base64: bytesToBase64(piece) });
    }
    await postJson('/upload/finish', { upload_id });
    renderWorkflow({
      busyOtherUser: false,
      fileName: file.name,
      stage: 'read',
      percent: 12,
      message: 'File received. Starting database & model pipeline...',
      status: 'running',
      elapsedSeconds: Math.floor((Date.now() - uploadStarted) / 1000),
    });
    waitForUploadJob(false);
  } catch (err) {
    // HTTP 409 means another user's upload/retrain job holds the lock; attach UI tracker to their live job
    if (err.status === 409 && err.data?.busy && err.data?.job) {
      showStatus(uploadStatus, 'Another upload update is in progress, please wait.');
      applyJobToWorkflow(err.data.job, true);
      waitForUploadJob(true);
      return;
    }
    uploadBtn.disabled = false;
    renderWorkflow({
      busyOtherUser: false,
      fileName: file.name,
      stage: wfState.stage || 'upload',
      percent: wfState.percent || 0,
      message: err.message,
      status: 'failed',
    });
    showStatus(uploadStatus, err.message, 'error');
  }
});

deleteBtn.addEventListener('click', async () => {
  const text = productInput.value.trim();
  if (!text) return showStatus(deleteStatus, 'Type a product name or code first.', 'error');
  if (!confirm(`Delete "${text}" from the database? Its sales history will be removed. This cannot be undone.`)) return;

  deleteBtn.disabled = true;
  showStatus(deleteStatus, 'Deleting...');
  try {
    const res = await fetch(`/products/${encodeURIComponent(text)}`, { method: 'DELETE' });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(body.error || 'Delete failed.');
    selectedCode = null;
    productInput.value = '';
    hideSuggestions();
    $('result').replaceChildren();
    showStatus(deleteStatus, 'Product deleted. Retraining the model...');
    waitForJob(deleteStatus, finishDelete);
  } catch (err) {
    deleteBtn.disabled = false;
    showStatus(deleteStatus, err.message, 'error');
  }
});
