"use strict";
const REPO = "alicetin1905-ux/Ai-Bot";
const SOURCES = [
  [`https://api.github.com/repos/${REPO}/contents/status.json?ref=dashboard-data`, { Accept: "application/vnd.github.raw+json" }],
  [`https://raw.githubusercontent.com/${REPO}/dashboard-data/status.json`, {}],
];
const POLL_MS = 120000; // GitHub staat 60 anonieme verzoeken per uur toe
const $ = (id) => document.getElementById(id);
const prices = {}; // munt -> {last, change}
let status = null, loadProblem = "", socket = null, socketKey = "", hours = 744, lastLoad = 0;

const number = (v, digits = 2) => v.toLocaleString("nl-NL", { minimumFractionDigits: digits, maximumFractionDigits: digits });
const price = (v) => number(v, v >= 100 ? 2 : 4);
const money = (v) => status.unit === "%" ? `${number(v)}%` : `${number(v)} ${status.unit}`;
const percent = (v) => `${v > 0 ? "+" : ""}${number(v)}%`;
const time = (s) => new Date(s * 1000).toLocaleString("nl-NL", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text; // nooit innerHTML: teksten komen van buiten
  if (className) node.className = className;
  return node;
}
function setChange(node, value, text) {
  node.textContent = text;
  node.classList.toggle("up", value > 0.005);
  node.classList.toggle("down", value < -0.005);
}

async function loadStatus() {
  lastLoad = Date.now();
  let missing = false;
  for (const [url, headers] of SOURCES) {
    try {
      const response = await fetch(url, { headers, cache: "no-store" });
      if (response.status === 404) { missing = true; continue; }
      if (!response.ok) continue;
      const next = await response.json();
      if (!status || next.updated >= status.updated) status = next;
      loadProblem = "";
      connectPrices();
      render();
      return;
    } catch { /* volgende bron */ }
  }
  loadProblem = missing ? "missing" : "network";
  render();
}

function connectPrices() {
  const quote = status?.quote ?? "USDT";
  const leveraged = (status?.leverage ?? 10) > 1, market = leveraged ? "linear" : "spot";
  const host = status?.region === "global" || leveraged ? "stream.bybit.com" : "stream.bybit.eu";
  const coins = status?.coins.map((c) => c.coin) ?? ["BTC", "ETH", "SOL", "XRP"];
  const key = [host, market, quote, ...coins].join();
  if (key === socketKey) return;
  socketKey = key;
  socket?.close();
  for (const coin in prices) delete prices[coin];
  const ws = socket = new WebSocket(`wss://${host}/v5/public/${market}`);
  let ping;
  ws.onopen = () => {
    ws.send(JSON.stringify({ op: "subscribe", args: coins.map((c) => `tickers.${c}${quote}`) }));
    ping = setInterval(() => ws.send('{"op":"ping"}'), 20000);
  };
  ws.onmessage = (event) => {
    if (ws !== socket) return;
    const { topic, data } = JSON.parse(event.data);
    if (!topic?.startsWith("tickers.") || !data) return;
    const coin = topic.slice(8, -quote.length), known = prices[coin];
    // Perpetuals sturen alleen gewijzigde velden: vul aan met de vorige waarden.
    const last = Number(data.lastPrice ?? known?.last), change = data.price24hPcnt === undefined ? known?.change : Number(data.price24hPcnt) * 100;
    if (last > 0 && Number.isFinite(change)) prices[coin] = { last, change };
  };
  ws.onclose = () => {
    clearInterval(ping);
    if (ws !== socket) return;
    for (const coin in prices) delete prices[coin]; // toon geen bevroren koers als live
    setTimeout(() => { if (ws === socket) { socketKey = ""; connectPrices(); } }, 5000);
  };
}

function renderState() {
  let dot = "", text = "Botstatus laden…", notice = "";
  if (!status && loadProblem === "missing") {
    text = "Nog geen gegevens";
    notice = "De bot heeft nog niets gepubliceerd. Vul DASHBOARD_GITHUB_TOKEN in je .env in en start de bot.";
  } else if (!status && loadProblem) {
    dot = "warn"; text = "GitHub niet bereikbaar";
    notice = "De botstatus kan nu niet worden opgehaald. De pagina probeert het vanzelf opnieuw.";
  } else if (status) {
    const age = Date.now() / 1000 - status.updated;
    if (loadProblem) {
      dot = "warn"; text = `Status van ${time(status.updated)}`;
      notice = "GitHub is nu niet bereikbaar. De botgegevens kunnen verouderd zijn.";
    } else if (age > Math.max(600, 2.5 * (status.update_seconds ?? 120))) {
      dot = "bad"; text = `Offline sinds ${time(status.updated)}`;
      notice = "De bot meldt zich niet meer. Waarschijnlijk draait hij niet; dan werken stop-loss en take-profit ook niet.";
    } else {
      dot = "good"; text = `Actief, bijgewerkt ${time(status.updated)}`;
      if (status.ai_connected === false) {
        dot = "warn"; text = `Wacht op AI, bijgewerkt ${time(status.updated)}`;
        notice = "Het AI-model is nog niet gekoppeld. De bot opent daarom geen posities.";
      } else if (status.pending_order) notice = "Er staat een order open die Bybit nog niet heeft bevestigd.";
      else if (status.buying_blocked) notice = `Nieuwe posities zijn geblokkeerd: ${status.buying_blocked}.`;
    }
  }
  $("dot").className = `dot ${dot}`;
  if ($("state").textContent !== text) $("state").textContent = text;
  $("notice").hidden = !notice;
  $("notice-text").textContent = notice;
  $("mode").textContent = status ? { paper: "· paper (nepgeld)", demo: "· demo (nepgeld)", live: "· live (echt geld)" }[status.mode] + (status.leverage > 1 ? ` · ${status.leverage}x perpetuals` : "") + (status.region === "kraken" ? " · handelt op Kraken-koersen" : "") : "";
  $("frequency").textContent = (status?.update_seconds ?? 120) > 600 ? "ongeveer elk kwartier" : "ongeveer elke 2 minuten";
}

function renderNumbers() {
  const coins = status?.coins ?? ["BTC", "ETH", "SOL", "XRP"].map((coin) => ({ coin }));
  const leverage = status?.leverage ?? 1;
  let equity = status?.cash, invested = 0;
  $("coins").replaceChildren(...coins.map((c) => {
    const live = prices[c.coin], current = live?.last ?? c.bid;
    const card = element("div", undefined, "card");
    const head = element("div", undefined, "row");
    const change = element("span", undefined, "num");
    if (live) setChange(change, live.change, `${percent(live.change)} 24u`);
    else { change.textContent = current ? "niet live" : ""; change.className = "label"; }
    head.append(element("h2", c.coin), change);
    card.append(head, element("div", current ? price(current) : "–", "mid num"));
    if (status) {
      const list = element("dl"), value = c.amount * current;
      equity += value;
      invested += Math.abs(value);
      const add = (name, content, delta) => {
        const dd = element("dd", content, "num");
        if (delta !== undefined) setChange(dd, delta, content);
        list.append(element("dt", name), dd);
      };
      if (c.amount) {
        const direction = c.amount > 0 ? 1 : -1;
        const result = (current / c.entry_price - 1) * 100 * direction;
        if (leverage > 1) add("Richting", direction > 0 ? "Long" : "Short");
        add("Positie", money(Math.abs(value)));
        if (leverage > 1) add("Marge", money(Math.abs(value) / leverage));
        add(leverage > 1 ? "Instap" : "Aankoop", price(c.entry_price));
        add("Stop-loss", price(c.exits.stop));
        c.exits.targets.forEach((t) => add(`TP (${number(t.close_pct, 0)}%)`, price(t.price)));
        if (c.exits.trailing_pct) {
          const active = c.exits.trailing_stop;
          add(`Trailing ${number(c.exits.trailing_pct, 1)}%`, active ? price(active) : `vanaf ${price(c.exits.trailing_start)}`);
        }
        if (c.liquidation_price) add("Liquidatie", price(c.liquidation_price));
        add("Resultaat", percent(result), result);
      } else add("Positie", "geen");
      card.append(list);
    }
    return card;
  }));
  if (!status) return;
  const change = (id, base) => {
    const difference = equity - base, pct = (equity / base - 1) * 100;
    setChange($(id), pct, status.unit === "%" ? percent(pct) : `${difference > 0 ? "+" : ""}${number(difference)} (${percent(pct)})`);
  };
  $("equity").textContent = money(equity);
  $("cash-label").textContent = leverage > 1 ? "Vrije marge" : "Cash";
  $("cash").textContent = money(equity - invested / leverage);
  change("total", status.budget);
  change("today", status.day_start_equity);
}

function renderDetails() {
  if (!status) { $("chart").replaceChildren(element("p", "Nog geen gegevens.", "empty")); }
  else drawChart();
  const decision = status?.decision;
  $("decision-time").textContent = decision ? time(decision.time) : "";
  $("decision").className = decision?.text ? "" : "empty";
  $("decision").textContent = !decision ? "Nog geen beslissing." : decision.text || "De uitleg wordt in live-modus niet openbaar gedeeld.";

  if (!status?.trades.length) { $("trades").replaceChildren(element("p", "Nog geen transacties.", "empty")); return; }
  const table = element("table"), head = element("tr"), scroll = element("div", undefined, "scroll");
  for (const [name, cls] of [["Tijd"], ["Munt"], ["Actie"], ["Prijs", "r"], ["Bedrag", "r"], ["Reden"]]) {
    const th = element("th", name, cls); th.scope = "col"; head.append(th);
  }
  table.append(head, ...[...status.trades].reverse().map((t) => {
    const row = element("tr");
    row.append(element("td", time(t.time), "num"), element("td", t.coin), element("td", { buy: "Koop", sell: "Verkoop", short: "Short openen", cover: "Short sluiten" }[t.side]),
      element("td", price(t.price), "num r"), element("td", money(t.value), "num r"), element("td", t.reason || "–", "wrap"));
    return row;
  }));
  scroll.append(table);
  $("trades").replaceChildren(scroll);
}

function drawChart() {
  const box = $("chart"), since = Date.now() / 1000 - hours * 3600;
  const points = [...status.history, [status.updated, status.equity]].filter(([t], i, all) => t >= since && (i === 0 || t > all[i - 1][0]));
  if (points.length < 2) { box.replaceChildren(element("p", "Nog te weinig meetpunten voor deze periode.", "empty")); return; }
  const svgNode = (tag, attributes, text) => {
    const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
    for (const name in attributes) node.setAttribute(name, attributes[name]);
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const width = box.clientWidth, height = 240, left = 64, right = 12, top = 12, bottom = 28;
  const values = points.map((p) => p[1]);
  const pad = Math.max((Math.max(...values) - Math.min(...values)) * 0.1, Math.abs(values[0]) * 0.001);
  const low = Math.min(...values) - pad, high = Math.max(...values) + pad;
  const t0 = points[0][0], t1 = points[points.length - 1][0];
  const x = (t) => left + (t - t0) / (t1 - t0) * (width - left - right);
  const y = (v) => top + (high - v) / (high - low) * (height - top - bottom);
  const svg = svgNode("svg", { viewBox: `0 0 ${width} ${height}`, role: "img", tabindex: 0,
    "aria-label": `Portefeuillewaarde van ${money(values[0])} naar ${money(values[values.length - 1])}. Pijltjestoetsen tonen losse waarden.` });
  for (let i = 0; i <= 3; i++) {
    const v = low + (high - low) * i / 3;
    svg.append(svgNode("line", { x1: left, x2: width - right, y1: y(v), y2: y(v), stroke: "var(--line)" }),
      svgNode("text", { x: left - 8, y: y(v) + 4, "text-anchor": "end" }, number(v)));
  }
  svg.append(svgNode("text", { x: left, y: height - 6 }, time(t0)), svgNode("text", { x: width - right, y: height - 6, "text-anchor": "end" }, time(t1)),
    svgNode("path", { d: points.map(([t, v], i) => `${i ? "L" : "M"}${x(t).toFixed(1)},${y(v).toFixed(1)}`).join(""), fill: "none", stroke: "var(--series)", "stroke-width": 2, "stroke-linejoin": "round" }));
  const hair = svgNode("line", { y1: top, y2: height - bottom, stroke: "var(--muted)" });
  const dot = svgNode("circle", { r: 4, fill: "var(--series)", stroke: "var(--surface)", "stroke-width": 2 });
  const cursor = svgNode("g", { visibility: "hidden" });
  cursor.append(hair, dot); svg.append(cursor);
  const tip = element("div", undefined, "tip"); tip.hidden = true;
  box.replaceChildren(svg, tip);
  let index = points.length - 1;
  const show = (i) => {
    index = Math.max(0, Math.min(points.length - 1, i));
    const [t, v] = points[index];
    hair.setAttribute("x1", x(t)); hair.setAttribute("x2", x(t));
    dot.setAttribute("cx", x(t)); dot.setAttribute("cy", y(v));
    cursor.setAttribute("visibility", "visible");
    tip.replaceChildren(element("strong", money(v), "num"), element("div", time(t), "label"));
    tip.hidden = false;
    tip.style.left = `${Math.max(0, Math.min(x(t) + 10, width - tip.offsetWidth))}px`;
  };
  const hide = () => { cursor.setAttribute("visibility", "hidden"); tip.hidden = true; };
  svg.addEventListener("pointermove", (event) => {
    const at = event.clientX - svg.getBoundingClientRect().left;
    show(points.reduce((best, p, i) => Math.abs(x(p[0]) - at) < Math.abs(x(points[best][0]) - at) ? i : best, 0));
  });
  svg.addEventListener("pointerleave", hide);
  svg.addEventListener("focus", () => show(index));
  svg.addEventListener("blur", hide);
  svg.addEventListener("keydown", (event) => {
    const step = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
    if (step) { event.preventDefault(); show(index + step); }
  });
}

function render() { renderState(); renderNumbers(); renderDetails(); }

for (const button of document.querySelectorAll(".ranges button")) {
  button.addEventListener("click", () => {
    hours = Number(button.dataset.hours);
    for (const other of document.querySelectorAll(".ranges button")) other.setAttribute("aria-pressed", other === button);
    if (status) drawChart();
  });
}
let resizeTimer;
addEventListener("resize", () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(() => status && drawChart(), 150); });
render();
connectPrices();
loadStatus();
setInterval(loadStatus, POLL_MS);
// Een app op de achtergrond staat stil: ververs zodra hij weer in beeld komt.
document.addEventListener("visibilitychange", () => {
  if (document.hidden) return;
  if (Date.now() - lastLoad > 30000) loadStatus();
  if (socket.readyState > WebSocket.OPEN) { socketKey = ""; connectPrices(); }
});
if ("serviceWorker" in navigator) navigator.serviceWorker.register("sw.js").catch(() => {});
setInterval(() => { renderState(); renderNumbers(); }, 1000);
