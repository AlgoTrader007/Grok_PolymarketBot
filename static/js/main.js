import { renderCharts, resizeCharts } from "./charts.js";
import {
  clock,
  duration,
  eventUrl,
  money,
  num,
  pct,
  plainMoney,
  signedPct,
  slugOk,
  timeLeft,
  tone,
} from "./format.js";

const PRESETS = [
  ["today", "Today"],
  ["yesterday", "Yesterday"],
  ["7d", "7d"],
  ["30d", "30d"],
  ["week", "This week"],
  ["month", "This month"],
  ["all", "All"],
  ["custom", "Custom"],
];

const GROUP_FOR = {
  today: "hour",
  yesterday: "hour",
  "7d": "day",
  "30d": "day",
  week: "day",
  month: "day",
  all: "week",
  custom: "day",
};

const COLUMNS = [
  ["settle_et", "Settled"],
  ["entry_et", "Entry"],
  ["slug", "Market"],
  ["side", "Side"],
  ["mode", "Mode"],
  ["result", "Result"],
  ["pnl", "PnL"],
  ["cost", "Stake"],
  ["fee", "Fee"],
  ["ask", "Entry px"],
  ["best_ask", "Best ask"],
  ["fair", "Fair"],
  ["edge", "Edge"],
  ["shares", "Shares"],
  ["secs_left", "Secs left"],
  ["price_to_beat", "To beat"],
  ["final_price", "Final"],
  ["fee_per_share", "Fee/sh"],
  ["sigma_ann", "Sigma"],
  ["settle_source", "Source"],
  ["partial", "Partial"],
  ["official", "Official"],
];

const BREAKS = [
  ["side", "Side", false],
  ["entry_price", "Entry price", false],
  ["edge", "Edge at entry", false],
  ["fair", "Fair probability", false],
  ["time_to_expiry", "Time to expiry", false],
  ["stake_rung", "Stake rung", false],
  ["hour", "Hour of entry (ET)", true],
  ["weekday", "Weekday of entry (ET)", true],
  ["mode", "Mode", false],
];

const ui = {
  preset: "today",
  start: "",
  end: "",
  group: "hour",
  groupTouched: false,
  liveOn: true,
  q: "",
  sort: "settle_et",
  dir: "desc",
  page: 1,
  pageSize: 50,
  side: "",
  result: "",
  officialOnly: true,
  focus: "",
  mode: "all",
  modeTouched: false,
};

const busy = { live: false, rest: false };
let liveTimer = 0;
let restTimer = 0;
let searchTimer = 0;

function h(tag, props, children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value == null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = String(value);
    else if (key.startsWith("on") && typeof value === "function") node.addEventListener(key.slice(2).toLowerCase(), value);
    else node.setAttribute(key, String(value));
  }
  for (const child of children || []) {
    if (child == null || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function fill(id, ...nodes) {
  const host = document.getElementById(id);
  if (host) host.replaceChildren(...nodes.filter(Boolean));
  return host;
}

function qs(extra) {
  const params = new URLSearchParams();
  params.set("preset", ui.preset);
  if (ui.preset === "custom") {
    if (ui.start) params.set("start", ui.start);
    if (ui.end) params.set("end", ui.end);
  }
  params.set("group", ui.group);
  params.set("mode", ui.mode || "all");
  if (extra) {
    if (ui.q) params.set("q", ui.q);
    params.set("sort", ui.sort);
    params.set("dir", ui.dir);
    params.set("page", String(ui.page));
    params.set("page_size", String(ui.pageSize));
    if (ui.side) params.set("side", ui.side);
    if (ui.result) params.set("result", ui.result);
    params.set("official", ui.officialOnly ? "1" : "0");
  }
  return params.toString();
}

async function getJson(url) {
  const response = await fetch(url, { headers: { Accept: "application/json" } });
  let body = {};
  try {
    body = await response.json();
  } catch (_err) {
    body = {};
  }
  if (!response.ok || body.ok === false) {
    throw new Error(body.error || `Request failed (${response.status})`);
  }
  return body;
}

function arm() {
  window.clearInterval(liveTimer);
  window.clearInterval(restTimer);
  if (!ui.liveOn) return;
  liveTimer = window.setInterval(refreshLive, 2000);
  restTimer = window.setInterval(refreshRest, 15000);
}

async function refreshLive() {
  if (busy.live) return;
  busy.live = true;
  try {
    renderLive(await getJson("/api/live"));
  } catch (err) {
    bannerError(err);
  } finally {
    busy.live = false;
  }
}

async function refreshRest() {
  if (busy.rest) return;
  busy.rest = true;
  try {
    const [analytics, trades, skips] = await Promise.all([
      getJson(`/api/analytics?${qs(false)}`),
      getJson(`/api/trades?${qs(true)}`),
      getJson(`/api/skips?${qs(false)}`),
    ]);
    renderAnalytics(analytics);
    renderTrades(trades);
    renderSkips(skips);
    renderBanners(analytics, skips);
  } catch (err) {
    bannerError(err);
  } finally {
    busy.rest = false;
  }
}

function bannerError(err) {
  const host = document.getElementById("banners");
  if (!host) return;
  host.replaceChildren(h("div", { class: "banner error", text: err.message || "The dashboard could not load." }));
}

function renderBanners(analytics, skips) {
  const nodes = [];
  const files = (analytics && analytics.files) || {};
  if (files.trades_csv && files.trades_csv.exists === false) {
    nodes.push(h("div", { class: "banner warn", text: "logs/trades.csv is missing. Official PnL stays empty until the bot writes a settlement." }));
  }
  if (files.trades_csv && files.trades_csv.using_last_good) {
    nodes.push(h("div", { class: "banner warn", text: "Showing the last trades.csv read that succeeded. A later read was locked or incomplete." }));
  }
  if (files.trades_csv && files.trades_csv.error && !files.trades_csv.using_last_good) {
    nodes.push(h("div", { class: "banner error", text: `trades.csv could not be read (${files.trades_csv.error}).` }));
  }
  const unknown = Number(analytics && analytics.unknown_in_range) || 0;
  if (unknown && ui.mode !== "unknown" && ui.mode !== "all") {
    nodes.push(h("div", { class: "banner warn", text: `${unknown} settlement(s) with mode unknown are excluded from this view and from the ladder bankroll.` }));
  }
  const skipFiles = (skips && skips.files) || {};
  if (skipFiles.events_jsonl && skipFiles.events_jsonl.exists === false && skipFiles.skips_jsonl && skipFiles.skips_jsonl.exists === false) {
    nodes.push(h("div", { class: "banner", text: "Skip logs are missing (logs/events.jsonl and logs/events/skips.jsonl). Skip counts stay at zero." }));
  }
  fill("banners", ...nodes);
}

function badge(text, kind) {
  return h("span", { class: `badge ${kind || ""}`, text: text || "—" });
}

function modeBadge(mode) {
  const value = mode || "unknown";
  if (value === "paper") return badge("paper", "live-on");
  if (value === "live" || String(value).startsWith("live")) return badge(value, "mode-live");
  if (value === "unknown") return badge("unknown", "warn");
  return badge(value, "warn");
}

function renderLive(data) {
  const host = document.getElementById("live-body");
  if (!host) return;
  const clockNode = document.getElementById("clock");
  if (clockNode) clockNode.textContent = data.now_et ? clock(data.now_et) : "Eastern Time";
  if (data.missing) {
    host.replaceChildren(h("div", { class: "card empty", text: "Waiting for logs/state.json. Start the bot with python bot.py. This page does not start it and does not place orders." }));
    return;
  }
  const secs = Number(data.secs_left);
  const width = Number.isFinite(secs) ? Math.max(0, Math.min(100, (secs / 300) * 100)) : 0;
  const metrics = [
    ["Spot", num(data.spot, 2)],
    ["TWAP60", num(data.twap, 2)],
    ["Price to beat", num(data.price_to_beat, 2)],
    ["Sigma", data.sigma_ann == null ? "—" : `${num(data.sigma_ann, 3)} ${data.sigma_src || ""}`.trim()],
    ["Model", data.model || "—"],
    ["Feed lag", data.feed_lag == null ? "—" : `${num(data.feed_lag, 1)}s`],
  ];
  const fresh = data.fresh
    ? badge(`fresh ${num(data.age_s, 1)}s`, "good")
    : badge(data.age_s == null ? (data.stale_reason || "stale") : `stale ${num(data.age_s, 0)}s`, "warn");
  const feedKind = String(data.feed_status || "").toLowerCase().includes("live") ? "good" : "warn";
  host.replaceChildren(h("div", { class: "live-grid" }, [
    h("div", { class: "live-main" }, [
      h("div", { class: "card" }, [
        h("div", { class: "slug-row" }, [
          h("div", {}, [
            h("div", { class: "slug", text: data.slug || "—" }),
            h("div", { class: "hint", text: `updated ${data.updated_et ? clock(data.updated_et) : "—"} · pid ${data.pid ?? "—"} · up ${duration(data.uptime_s)}` }),
          ]),
          h("div", { class: "badges" }, [
            modeBadge(data.mode),
            data.kill ? badge("kill", "bad") : badge("kill off", "good"),
            fresh,
            badge(`${data.feed_source || "feed"} ${data.feed_status || ""}`.trim(), feedKind),
          ]),
        ]),
        h("div", { class: "countdown" }, [
          h("div", { class: "left", text: timeLeft(data.secs_left) }),
          h("div", { class: "bar" }, [h("span", { style: `width:${width}%` })]),
          h("div", { class: "hint", text: "left in window" }),
        ]),
        h("div", { class: "metrics" }, metrics.map(([label, value]) => h("div", { class: "metric" }, [
          h("div", { class: "k", text: label }),
          h("div", { class: "v", text: value }),
        ]))),
        data.blocked && data.blocked !== "—" ? h("div", { class: "blocked", text: `Blocked: ${data.blocked}` }) : null,
        data.live_reason ? h("div", { class: "hint", text: `Live reason: ${data.live_reason}` }) : null,
        data.using_last_good ? h("div", { class: "hint", text: "State file: showing the last read that succeeded." }) : null,
      ]),
      h("div", { class: "card" }, [
        h("h3", { class: "mini-title", text: "Sides" }),
        sideTable(data.sides || []),
      ]),
    ]),
    h("div", { class: "stack" }, [
      h("div", { class: "card" }, [
        h("h3", { class: "mini-title", text: "Open positions" }),
        positionTable(data),
      ]),
      h("div", { class: "card" }, [
        h("h3", { class: "mini-title", text: "Ladder" }),
        ladderBlock(data),
      ]),
    ]),
  ]));
}

function sideTable(sides) {
  if (!sides.length) return h("div", { class: "empty", text: "No side quote in the latest state." });
  return h("table", {}, [
    h("thead", {}, [h("tr", {}, ["Side", "Fair", "Bid", "Ask", "Size", "Fee/sh", "Edge", "Book age", "Status"].map((label) => h("th", { text: label })))]),
    h("tbody", {}, sides.map((row) => h("tr", {}, [
      h("td", { text: row.side }),
      h("td", { class: "num", text: num(row.fair, 3) }),
      h("td", { class: "num", text: num(row.bid, 2) }),
      h("td", { class: "num", text: num(row.ask, 2) }),
      h("td", { class: "num", text: num(row.ask_size, 1) }),
      h("td", { class: "num", text: num(row.fee_ps, 4) }),
      h("td", { class: `num ${Number(row.edge) >= 0.05 ? "good" : ""}`, text: num(row.edge, 3) }),
      h("td", { class: "num", text: row.book_age == null ? "—" : `${num(row.book_age, 1)}s` }),
      h("td", { text: row.status || "—" }),
    ]))),
  ]);
}

function positionTable(data) {
  const rows = data.open_positions || [];
  if (!rows.length) return h("div", { class: "empty", text: "No open position. Settlement is still pending only while a fill is unresolved." });
  const note = data.unrealized == null
    ? `${data.unmarked_positions || 0} position(s) have no mark, so unrealized PnL is not shown.`
    : `Unrealized ${money(data.unrealized)} on ${data.marked_positions} marked position(s).`;
  return h("div", {}, [
    h("div", { class: "hint", text: note }),
    h("table", {}, [
      h("thead", {}, [h("tr", {}, ["Market", "Side", "Mode", "Shares", "VWAP", "Fee", "Fair", "Edge", "Mark", "Unrealized", "Entry"].map((label) => h("th", { text: label })))]),
      h("tbody", {}, rows.map((row) => h("tr", {}, [
        h("td", {}, [marketLink(row.slug)]),
        h("td", { text: row.side }),
        h("td", {}, [modeBadge(row.mode)]),
        h("td", { class: "num", text: num(row.shares, 2) }),
        h("td", { class: "num", text: num(row.ask_vwap, 3) }),
        h("td", { class: "num", text: plainMoney(row.fee_usd) }),
        h("td", { class: "num", text: num(row.fair_prob, 3) }),
        h("td", { class: "num", text: num(row.edge, 3) }),
        h("td", { class: "num", text: num(row.mark, 2) }),
        h("td", { class: `num ${tone(row.unrealized)}`, text: money(row.unrealized) }),
        h("td", { text: row.entry_et ? clock(row.entry_et) : "—" }),
      ]))),
    ]),
  ]);
}

function ladderBlock(data) {
  const ladder = data.ladder;
  if (!ladder) {
    return h("div", { class: "empty", text: data.ladder_enabled ? "Ladder is on, but this state file has no ladder decision yet." : "Ladder off. Entries use the fixed stake from config." });
  }
  const lines = [
    ["State", ladder.state || "—"],
    ["Stake", plainMoney(ladder.stake_usd, 0)],
    ["Bankroll", plainMoney(ladder.bankroll)],
    ["Peak", plainMoney(ladder.peak)],
    ["Drawdown", pct(ladder.drawdown)],
    ["Settled", ladder.settled_since_start == null ? "—" : String(ladder.settled_since_start)],
    ["Unknown excluded", ladder.unknown_excluded == null ? "0" : String(ladder.unknown_excluded)],
  ];
  const reasons = Array.isArray(ladder.reasons) ? ladder.reasons.filter(Boolean) : [];
  return h("div", {}, [
    ...lines.map(([label, value]) => h("div", { class: "fee-line" }, [h("span", { text: label }), h("b", { text: value })])),
    reasons.length ? h("div", { class: "hint", text: reasons.join(" · ") }) : h("div", { class: "hint", text: "No ladder adjustment on the latest decision." }),
  ]);
}

function marketLink(slug) {
  const url = eventUrl(slug);
  if (!url) return h("span", { text: slug || "—" });
  return h("a", { href: url, target: "_blank", rel: "noopener noreferrer", text: slug });
}

function renderAnalytics(data) {
  if (data.start) {
    const start = document.getElementById("start");
    const end = document.getElementById("end");
    if (start && document.activeElement !== start) start.value = data.start;
    if (end && document.activeElement !== end) end.value = data.end || "";
    ui.start = data.start;
    ui.end = data.end || "";
  }
  const range = document.getElementById("range-label");
  const label = data.mode && data.mode !== "all" ? data.mode : "all modes";
  if (range) {
    const span = data.start ? `${data.start} → ${data.end}` : "All settlements";
    range.textContent = `${span} · ${data.group} · ${label} · Eastern Time`;
  }
  renderKpis(data.kpis || {});
  renderComparison(data.comparison);
  renderBreakdowns(data.breakdowns || {});
  const ok = renderCharts(data, {
    onPeriod(start, end) { applyCustom(start, end); },
    onDay(day) { applyCustom(day, day); },
  });
  if (!ok) {
    const note = document.getElementById("chart-note");
    if (note) note.textContent = "Chart library failed to load from /static/vendor/echarts.min.js.";
  }
}

function kpiCard(label, value, sub, toneClass, onClick) {
  const props = { class: `kpi ${toneClass || ""}`.trim() };
  if (onClick) {
    props.onClick = onClick;
    props.type = "button";
    props.title = "Show this trade";
  }
  return h(onClick ? "button" : "div", props, [
    h("div", { class: "k", text: label }),
    h("div", { class: "v", text: value }),
    h("div", { class: "s", text: sub || "" }),
  ]);
}

function renderComparison(comparison) {
  const host = document.getElementById("compare");
  if (!host) return;
  if (!comparison) {
    host.replaceChildren();
    return;
  }
  const card = (name, block) => {
    const kpis = (block && block.kpis) || {};
    return h("div", { class: "card" }, [
      h("h3", { class: "mini-title", text: name }),
      h("div", { class: "fee-line" }, [h("span", { text: "Net" }), h("b", { text: money(kpis.net) })]),
      h("div", { class: "fee-line" }, [h("span", { text: "Trades" }), h("b", { text: String(kpis.trades ?? 0) })]),
      h("div", { class: "fee-line" }, [h("span", { text: "Win rate" }), h("b", { text: pct(kpis.win_rate) })]),
      h("div", { class: "fee-line" }, [h("span", { text: "Fees" }), h("b", { text: plainMoney(kpis.fees) })]),
    ]);
  };
  host.replaceChildren(h("div", { class: "compare-grid" }, [
    card("Paper", comparison.paper),
    card("Live", comparison.live),
  ]));
}

function renderKpis(kpis) {
  const unreal = kpis.unrealized == null
    ? "official settlements only"
    : `open mark ${money(kpis.unrealized)} (not in this range)`;
  const factor = kpis.profit_factor_infinite ? "∞" : num(kpis.profit_factor, 2);
  const cards = [
    kpiCard("Net PnL", money(kpis.net), unreal, tone(kpis.net)),
    kpiCard("Trades", String(kpis.trades ?? 0), `${kpis.wins || 0}W · ${kpis.losses || 0}L`),
    kpiCard("Win rate", pct(kpis.win_rate), `break-even ${pct(kpis.breakeven_win_rate)} · ${signedPct(kpis.win_rate_edge)}`),
    kpiCard("ROI", pct(kpis.roi), `on ${plainMoney(kpis.stake)} staked`, tone(kpis.roi)),
    kpiCard("Fees", plainMoney(kpis.fees), kpis.stake ? `${pct(kpis.fees / kpis.stake)} of stake` : "no stake"),
    kpiCard("Staked", plainMoney(kpis.stake), "sum of cost"),
    kpiCard("Avg win", money(kpis.avg_win), "winning trades", kpis.avg_win == null ? "" : "good"),
    kpiCard("Avg loss", money(kpis.avg_loss), "losing trades", kpis.avg_loss == null ? "" : "bad"),
    kpiCard("Profit factor", factor, "gross win / gross loss"),
    kpiCard("Expectancy", money(kpis.expectancy), "net per trade", tone(kpis.expectancy)),
    kpiCard("Max win", kpis.max_win ? money(kpis.max_win.pnl) : "—", kpis.max_win ? kpis.max_win.slug : "no win", kpis.max_win ? "good" : "", kpis.max_win ? () => focusTrade(kpis.max_win) : null),
    kpiCard("Max loss", kpis.max_loss ? money(kpis.max_loss.pnl) : "—", kpis.max_loss ? kpis.max_loss.slug : "no loss", kpis.max_loss ? "bad" : "", kpis.max_loss ? () => focusTrade(kpis.max_loss) : null),
    kpiCard("Max drawdown", plainMoney(kpis.max_drawdown), kpis.max_drawdown_pct == null ? "no positive peak" : `${pct(kpis.max_drawdown_pct)} of peak`, kpis.max_drawdown ? "bad" : ""),
    kpiCard("Streak", (kpis.streak && kpis.streak.label) || "—", `best ${kpis.longest_win_streak || 0} wins / ${kpis.longest_loss_streak || 0} losses`),
  ];
  fill("kpis", ...cards);
}

function focusTrade(trade) {
  if (!trade) return;
  ui.focus = trade.id || "";
  ui.q = trade.slug || "";
  ui.officialOnly = true;
  ui.page = 1;
  ui.sort = "settle_et";
  ui.dir = "desc";
  const search = document.getElementById("q");
  if (search) search.value = ui.q;
  const official = document.getElementById("official");
  if (official) official.checked = true;
  refreshTrades().then(() => {
    const row = document.querySelector("tr.focus");
    if (row) row.scrollIntoView({ block: "center", behavior: "smooth" });
    else document.getElementById("trades")?.scrollIntoView({ block: "start" });
  });
}

function renderBreakdowns(boards) {
  const fees = boards.fees || {};
  const cards = BREAKS.map(([key, title, bars]) => {
    const rows = boards[key] || [];
    return h("div", { class: "card" }, [
      h("h3", { class: "mini-title", text: title }),
      bars ? hourBars(rows) : breakTable(rows, key),
    ]);
  });
  cards.push(h("div", { class: "card" }, [
    h("h3", { class: "mini-title", text: "Fees" }),
    h("div", { class: "fee-line" }, [h("span", { text: "Total" }), h("b", { text: plainMoney(fees.total) })]),
    h("div", { class: "fee-line" }, [h("span", { text: "Average" }), h("b", { text: plainMoney(fees.average) })]),
    h("div", { class: "fee-line" }, [h("span", { text: "Of stake" }), h("b", { text: pct(fees.pct_of_stake) })]),
    h("div", { class: "fee-line" }, [h("span", { text: "Per share" }), h("b", { text: plainMoney(fees.per_share, 4) })]),
    ...(fees.by_side || []).map((row) => h("div", { class: "fee-line" }, [
      h("span", { text: row.label }),
      h("b", { text: plainMoney(row.fees) }),
    ])),
  ]));
  fill("breakdowns", ...cards);
}

function breakTable(rows, key) {
  const shown = rows.filter((row) => row.trades);
  if (!shown.length) return h("div", { class: "empty", text: "No trades in this range." });
  return h("table", {}, [
    h("thead", {}, [h("tr", {}, ["Bucket", "N", "Win", "PnL"].map((label) => h("th", { text: label })))]),
    h("tbody", {}, shown.map((row) => h("tr", {}, [
      h("td", {}, [key === "side"
        ? h("button", { class: "ghost", type: "button", text: row.label, onClick: () => filterSide(row.key) })
        : h("span", { text: row.label })]),
      h("td", { class: "num", text: String(row.trades) }),
      h("td", { class: "num", text: pct(row.win_rate, 0) }),
      h("td", { class: `num ${tone(row.pnl)}`, text: money(row.pnl) }),
    ]))),
  ]);
}

function hourBars(rows) {
  const peak = Math.max(1, ...rows.map((row) => Math.abs(Number(row.pnl) || 0)));
  if (!rows.some((row) => row.trades)) return h("div", { class: "empty", text: "No trades in this range." });
  return h("div", { class: "bars" }, rows.map((row) => {
    const height = Math.round((Math.abs(Number(row.pnl) || 0) / peak) * 100);
    const color = row.pnl > 0 ? "var(--green)" : row.pnl < 0 ? "var(--red)" : "var(--line)";
    const short = /^\d{2}$/.test(row.key) ? String(Number(row.key)) : String(row.label).slice(0, 2);
    return h("div", { class: "bar-col", title: `${row.label}: ${money(row.pnl)} · ${row.trades} trades` }, [
      h("i", { style: `height:${Math.max(height, row.trades ? 8 : 2)}%;background:${color}` }),
      h("span", { text: short }),
    ]);
  }));
}

function filterSide(side) {
  ui.side = side;
  ui.page = 1;
  const select = document.getElementById("side");
  if (select) select.value = side;
  refreshTrades();
  document.getElementById("trades")?.scrollIntoView({ block: "start" });
}

function cell(row, key) {
  if (key === "slug") return marketLink(row.slug);
  if (key === "mode") return modeBadge(row.mode || "unknown");
  if (key === "result") {
    const kind = row.result === "WIN" ? "win" : row.result === "LOSS" ? "loss" : "";
    return h("span", { class: `pill ${kind}`, text: row.result || "—" });
  }
  if (key === "pnl") return h("span", { class: tone(row.pnl), text: money(row.pnl) });
  if (key === "settle_et" || key === "entry_et") return document.createTextNode(clock(row[key]));
  if (key === "cost" || key === "fee") return document.createTextNode(plainMoney(row[key]));
  if (key === "official") return document.createTextNode(row.official ? "yes" : "no");
  if (["ask", "best_ask", "fair", "edge", "shares", "sigma_ann", "price_to_beat", "final_price"].includes(key)) {
    return document.createTextNode(num(row[key], key === "shares" ? 2 : 3));
  }
  if (key === "fee_per_share") return document.createTextNode(num(row[key], 4));
  if (key === "secs_left") return document.createTextNode(num(row[key], 0));
  return document.createTextNode(row[key] == null || row[key] === "" ? "—" : String(row[key]));
}

function renderTrades(data) {
  const head = h("tr", {}, COLUMNS.map(([key, label]) => h("th", {}, [
    h("button", {
      type: "button",
      text: `${label}${ui.sort === key ? (ui.dir === "asc" ? " ↑" : " ↓") : ""}`,
      onClick: () => sortBy(key),
    }),
  ])));
  const bodyRows = (data.trades || []).map((row) => h("tr", { class: row.id === ui.focus ? "focus" : "" },
    COLUMNS.map(([key]) => h("td", { class: ["pnl", "cost", "fee", "ask", "fair", "edge", "shares"].includes(key) ? "num" : "" }, [cell(row, key)]))));
  const table = h("table", {}, [h("thead", {}, [head]), h("tbody", {}, bodyRows.length ? bodyRows : [h("tr", {}, [h("td", { colspan: String(COLUMNS.length), class: "empty", text: "No trades match this range and filter." })])])]);
  const wrap = h("div", { class: "table-wrap trades" }, [table]);
  const from = data.total ? (data.page - 1) * data.page_size + 1 : 0;
  const to = data.total ? Math.min(data.total, from + (data.trades || []).length - 1) : 0;
  const pager = h("div", { class: "pager" }, [
    h("button", { type: "button", text: "Previous", disabled: data.page <= 1, onClick: () => turn(data.page - 1) }),
    h("span", { text: data.total ? `${from}–${to} of ${data.total}` : "0 trades" }),
    h("button", { type: "button", text: "Next", disabled: data.page >= data.pages, onClick: () => turn(data.page + 1) }),
    h("a", { href: `/api/trades.csv?${qs(true)}`, text: "Export CSV" }),
  ]);
  fill("trade-table", wrap, pager);
}

function renderSkips(data) {
  const reasons = data.reasons || [];
  const peak = Math.max(1, ...reasons.map((row) => row.count || 0));
  const files = data.files || {};
  const missing = files.events_jsonl && !files.events_jsonl.exists && files.skips_jsonl && !files.skips_jsonl.exists;
  const reasonCard = h("div", { class: "card" }, [
    h("h3", { class: "mini-title", text: `Skip reasons · ${data.lines || 0} lines` }),
    missing ? h("div", { class: "empty", text: "Neither events.jsonl nor skips.jsonl is present." }) : null,
    ...reasons.map((row) => h("div", { class: "reason-row" }, [
      h("span", { text: row.reason }),
      h("div", { class: "reason-track" }, [h("span", { style: `width:${Math.round((row.count / peak) * 100)}%` })]),
      h("strong", { text: String(row.count) }),
    ])),
  ]);
  const types = (data.event_types || []).slice(0, 12);
  const anomalies = data.anomalies || [];
  const side = h("div", { class: "stack" }, [
    h("div", { class: "card" }, [
      h("h3", { class: "mini-title", text: "Event types" }),
      types.length ? h("div", {}, types.map((row) => h("div", { class: "fee-line" }, [
        h("span", { text: row.type }),
        h("b", { text: String(row.count) }),
      ]))) : h("div", { class: "empty", text: "No events in this range." }),
    ]),
    h("div", { class: "card" }, [
      h("h3", { class: "mini-title", text: "Recent anomalies" }),
      anomalies.length ? h("div", {}, anomalies.slice(-8).reverse().map((row) => h("div", { class: "hint", text: `${row.ts || "—"} · ${row.type}${row.slug ? ` · ${row.slug}` : ""}` }))) : h("div", { class: "empty", text: "No anomalies in this range." }),
    ]),
  ]);
  fill("skips", h("div", { class: "skip-layout" }, [reasonCard, side]));
}

function sortBy(key) {
  if (ui.sort === key) ui.dir = ui.dir === "asc" ? "desc" : "asc";
  else {
    ui.sort = key;
    ui.dir = "desc";
  }
  ui.page = 1;
  refreshTrades();
}

function turn(page) {
  ui.page = Math.max(1, page);
  refreshTrades();
}

async function refreshTrades() {
  try {
    renderTrades(await getJson(`/api/trades?${qs(true)}`));
  } catch (err) {
    bannerError(err);
  }
}

function applyCustom(start, end) {
  ui.preset = "custom";
  ui.start = start;
  ui.end = end;
  ui.page = 1;
  syncPreset();
  const startInput = document.getElementById("start");
  const endInput = document.getElementById("end");
  if (startInput) startInput.value = start;
  if (endInput) endInput.value = end;
  refreshRest();
}

function syncPreset() {
  document.querySelectorAll("[data-preset]").forEach((button) => {
    button.setAttribute("aria-pressed", button.getAttribute("data-preset") === ui.preset ? "true" : "false");
  });
  const group = document.getElementById("group");
  if (group) group.value = ui.group;
}

function choosePreset(preset) {
  ui.preset = preset;
  ui.page = 1;
  if (!ui.groupTouched && GROUP_FOR[preset]) ui.group = GROUP_FOR[preset];
  syncPreset();
  if (preset === "custom" && (!ui.start || !ui.end)) return;
  refreshRest();
}

function wire() {
  const presets = document.getElementById("presets");
  PRESETS.forEach(([id, label]) => {
    presets.append(h("button", {
      type: "button",
      text: label,
      "data-preset": id,
      "aria-pressed": id === ui.preset ? "true" : "false",
      onClick: () => choosePreset(id),
    }));
  });
  document.getElementById("group").addEventListener("change", (event) => {
    ui.group = event.target.value;
    ui.groupTouched = true;
    refreshRest();
  });
  document.getElementById("start").addEventListener("change", (event) => {
    ui.start = event.target.value;
    ui.preset = "custom";
    ui.page = 1;
    syncPreset();
    if (ui.start && ui.end) refreshRest();
  });
  document.getElementById("end").addEventListener("change", (event) => {
    ui.end = event.target.value;
    ui.preset = "custom";
    ui.page = 1;
    syncPreset();
    if (ui.start && ui.end) refreshRest();
  });
  document.getElementById("live-toggle").addEventListener("change", (event) => {
    ui.liveOn = event.target.checked;
    arm();
  });
  document.getElementById("refresh").addEventListener("click", () => {
    refreshLive();
    refreshRest();
  });
  document.getElementById("q").addEventListener("input", (event) => {
    ui.q = event.target.value.trim();
    ui.page = 1;
    window.clearTimeout(searchTimer);
    searchTimer = window.setTimeout(refreshTrades, 250);
  });
  document.getElementById("side").addEventListener("change", (event) => {
    ui.side = event.target.value;
    ui.page = 1;
    refreshTrades();
  });
  document.getElementById("result").addEventListener("change", (event) => {
    ui.result = event.target.value;
    ui.page = 1;
    refreshTrades();
  });
  document.getElementById("official").addEventListener("change", (event) => {
    ui.officialOnly = event.target.checked;
    ui.page = 1;
    refreshTrades();
  });
  document.getElementById("page-size").addEventListener("change", (event) => {
    ui.pageSize = Number(event.target.value) || 50;
    ui.page = 1;
    refreshTrades();
  });
  document.getElementById("mode").addEventListener("change", (event) => {
    ui.mode = event.target.value || "all";
    ui.modeTouched = true;
    ui.page = 1;
    refreshRest();
  });
  window.addEventListener("resize", resizeCharts);
}

async function boot() {
  wire();
  try {
    const meta = await getJson("/api/meta");
    const mode = document.getElementById("config-mode");
    if (mode) {
      const live = meta.config && meta.config.live_enabled;
      mode.textContent = live ? "live requested in config" : "paper by default";
    }
    const picked = meta.default_mode || "all";
    if (!ui.modeTouched && ["all", "paper", "live", "unknown", "compare"].includes(picked)) {
      ui.mode = picked;
      const select = document.getElementById("mode");
      if (select) select.value = picked;
    }
  } catch (err) {
    bannerError(err);
  }
  await refreshLive();
  await refreshRest();
  arm();
}

boot();
