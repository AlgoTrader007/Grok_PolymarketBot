/** ECharts views. The library is loaded as a classic script from /static/vendor/. */
import { money, pct, plainMoney } from "./format.js";

const charts = new Map();

const text = "#93a0b5";

function esc(value) {
  return String(value ?? "").replace(/[&<>"]/g, (ch) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[ch]));
}
const line = "#2c384a";
const green = "#3ddc97";
const red = "#ff6b7a";
const blue = "#8eb6ff";
const violet = "#c4b5fd";

function instance(id) {
  const node = document.getElementById(id);
  if (!node || !window.echarts) return null;
  let chart = charts.get(id);
  if (!chart || chart.isDisposed()) {
    chart = window.echarts.init(node, null, { renderer: "canvas" });
    charts.set(id, chart);
  }
  return chart;
}

function axis() {
  return {
    axisLine: { lineStyle: { color: line } },
    axisLabel: { color: text, fontSize: 11 },
    splitLine: { lineStyle: { color: "rgba(44,56,74,0.65)" } },
  };
}

function tip() {
  return {
    backgroundColor: "#161c27",
    borderColor: line,
    textStyle: { color: "#e8eef7", fontSize: 12 },
  };
}

function empty(title) {
  return {
    backgroundColor: "transparent",
    title: {
      text: title,
      left: "center",
      top: "middle",
      textStyle: { color: text, fontSize: 13, fontWeight: 500 },
    },
  };
}

function baseGrid(right = 48) {
  return { left: 58, right, top: 28, bottom: 32 };
}

export function resizeCharts() {
  for (const chart of charts.values()) {
    if (!chart.isDisposed()) chart.resize();
  }
}

export function renderCharts(data, handlers) {
  const onPeriod = handlers.onPeriod || (() => {});
  const onDay = handlers.onDay || (() => {});
  if (!window.echarts) return false;
  const trades = data.kpis ? data.kpis.trades : 0;
  renderCumulative(data, trades);
  renderBars("chart-pnl", data.periods, "PnL", (row) => row.pnl, true, onPeriod, trades);
  renderWinRate(data, onPeriod, trades);
  renderBars("chart-trades", data.periods, "Trades", (row) => row.trades, false, onPeriod, trades);
  renderStake(data, trades);
  renderHeatmap(data, onDay, trades);
  return true;
}

function renderCumulative(data, trades) {
  const chart = instance("chart-cum");
  if (!chart) return;
  if (!trades) {
    chart.setOption(empty("No official settlements in this range"), true);
    return;
  }
  if (data.comparison) {
    const paper = (data.comparison.paper && data.comparison.paper.curve) || [];
    const live = (data.comparison.live && data.comparison.live.curve) || [];
    chart.setOption({
      backgroundColor: "transparent",
      tooltip: { ...tip(), trigger: "axis" },
      legend: { data: ["Paper", "Live"], textStyle: { color: text }, top: 0 },
      grid: baseGrid(24),
      xAxis: { type: "time", ...axis() },
      yAxis: { type: "value", name: "PnL", nameTextStyle: { color: text }, ...axis() },
      series: [
        {
          name: "Paper",
          type: "line",
          showSymbol: paper.length < 40,
          data: paper.map((point) => [point.t, point.cumulative]),
          lineStyle: { color: blue, width: 2 },
          itemStyle: { color: blue },
        },
        {
          name: "Live",
          type: "line",
          showSymbol: live.length < 40,
          data: live.map((point) => [point.t, point.cumulative]),
          lineStyle: { color: "#f0c36a", width: 2 },
          itemStyle: { color: "#f0c36a" },
        },
      ],
    }, true);
    return;
  }
  const curve = data.curve || [];
  chart.setOption({
    backgroundColor: "transparent",
    tooltip: {
      ...tip(),
      trigger: "axis",
      formatter(items) {
        const row = items[0];
        const point = curve[row.dataIndex] || {};
        return [
          row.axisValueLabel || point.t,
          `Cumulative ${money(point.cumulative)}`,
          `Drawdown ${plainMoney(point.drawdown)}`,
          point.slug ? `${esc(point.side)} ${esc(point.result)} ${money(point.pnl)} · ${esc(point.slug)}` : "",
        ].filter(Boolean).join("<br>");
      },
    },
    legend: { data: ["Cumulative PnL", "Drawdown"], textStyle: { color: text }, top: 0 },
    grid: baseGrid(64),
    xAxis: { type: "time", ...axis() },
    yAxis: [
      { type: "value", name: "PnL", nameTextStyle: { color: text }, ...axis() },
      { type: "value", name: "DD", nameTextStyle: { color: text }, ...axis(), splitLine: { show: false } },
    ],
    series: [
      {
        name: "Cumulative PnL",
        type: "line",
        showSymbol: curve.length < 40,
        symbolSize: 7,
        data: curve.map((point) => [point.t, point.cumulative]),
        lineStyle: { color: blue, width: 2 },
        itemStyle: { color: blue },
        areaStyle: { color: "rgba(142,182,255,0.12)" },
      },
      {
        name: "Drawdown",
        type: "line",
        yAxisIndex: 1,
        showSymbol: false,
        data: curve.map((point) => [point.t, point.drawdown]),
        lineStyle: { color: violet, width: 1.5 },
        itemStyle: { color: violet },
        areaStyle: { color: "rgba(196,181,253,0.16)" },
      },
    ],
  }, true);
}

function renderBars(id, periods, name, pick, signed, onPeriod, trades) {
  const chart = instance(id);
  if (!chart) return;
  const rows = periods || [];
  if (!trades) {
    chart.setOption(empty("No official settlements in this range"), true);
    return;
  }
  chart.setOption({
    backgroundColor: "transparent",
    tooltip: {
      ...tip(),
      trigger: "axis",
      formatter(items) {
        const row = rows[items[0].dataIndex];
        if (!row) return "";
        return `${row.label}<br>${name} ${signed ? money(pick(row)) : pick(row)}<br>${row.trades} trades`;
      },
    },
    grid: baseGrid(16),
    xAxis: { type: "category", data: rows.map((row) => row.label), ...axis(), axisLabel: { color: text, fontSize: 10, hideOverlap: true } },
    yAxis: { type: "value", ...axis() },
    series: [{
      name,
      type: "bar",
      data: rows.map((row) => {
        const value = pick(row);
        const color = !signed ? blue : value >= 0 ? green : red;
        return { value, itemStyle: { color } };
      }),
    }],
  }, true);
  chart.off("click");
  chart.on("click", (params) => {
    const row = rows[params.dataIndex];
    if (row) onPeriod(row.start, row.end);
  });
}

function renderWinRate(data, onPeriod, trades) {
  const chart = instance("chart-win");
  if (!chart) return;
  const rows = data.periods || [];
  if (!trades) {
    chart.setOption(empty("No official settlements in this range"), true);
    return;
  }
  const be = data.kpis ? data.kpis.breakeven_win_rate : null;
  chart.setOption({
    backgroundColor: "transparent",
    tooltip: {
      ...tip(),
      trigger: "axis",
      formatter(items) {
        const row = rows[items[0].dataIndex];
        if (!row) return "";
        return `${row.label}<br>Win rate ${pct(row.win_rate)}<br>${row.wins}W ${row.losses}L`;
      },
    },
    grid: baseGrid(18),
    xAxis: { type: "category", data: rows.map((row) => row.label), ...axis(), axisLabel: { color: text, fontSize: 10, hideOverlap: true } },
    yAxis: {
      type: "value",
      min: 0,
      max: 1,
      ...axis(),
      axisLabel: { color: text, formatter: (value) => `${Math.round(value * 100)}%` },
    },
    series: [{
      name: "Win rate",
      type: "line",
      connectNulls: false,
      showSymbol: true,
      data: rows.map((row) => (row.trades ? row.win_rate : null)),
      lineStyle: { color: green, width: 2 },
      itemStyle: { color: green },
      markLine: be == null ? undefined : {
        symbol: "none",
        label: { formatter: "break-even", color: "#f0c36a", position: "insideEndTop" },
        lineStyle: { color: "#f0c36a", type: "dashed" },
        data: [{ yAxis: be }],
      },
    }],
  }, true);
  chart.off("click");
  chart.on("click", (params) => {
    const row = rows[params.dataIndex];
    if (row) onPeriod(row.start, row.end);
  });
}

function renderStake(data, trades) {
  const chart = instance("chart-stake");
  if (!chart) return;
  const curve = data.curve || [];
  if (!trades) {
    chart.setOption(empty("No official settlements in this range"), true);
    return;
  }
  chart.setOption({
    backgroundColor: "transparent",
    tooltip: {
      ...tip(),
      trigger: "axis",
      formatter(items) {
        const point = curve[items[0].dataIndex] || {};
        return `${items[0].axisValueLabel || point.t}<br>Staked ${plainMoney(point.stake)}`;
      },
    },
    grid: baseGrid(16),
    xAxis: { type: "time", ...axis() },
    yAxis: { type: "value", ...axis() },
    series: [{
      name: "Stake",
      type: "line",
      showSymbol: false,
      data: curve.map((point) => [point.t, point.stake]),
      lineStyle: { color: blue, width: 2 },
      areaStyle: { color: "rgba(142,182,255,0.10)" },
      itemStyle: { color: blue },
    }],
  }, true);
}

function renderHeatmap(data, onDay, trades) {
  const node = document.getElementById("chart-heat");
  const chart = instance("chart-heat");
  if (!chart || !node) return;
  const daily = data.daily || [];
  if (!trades || !daily.length) {
    node.style.height = "220px";
    chart.resize();
    chart.setOption(empty("No official settlements in this range"), true);
    return;
  }
  const years = [...new Set(daily.map((row) => row.date.slice(0, 4)))].sort();
  const peak = Math.max(1, ...daily.map((row) => Math.abs(Number(row.pnl) || 0)));
  const spanFor = (year) => {
    const rows = daily.filter((row) => row.date.startsWith(year));
    return [rows[0].date, rows[rows.length - 1].date];
  };
  node.style.height = `${168 + (years.length - 1) * 180}px`;
  chart.resize();
  chart.setOption({
    backgroundColor: "transparent",
    tooltip: {
      ...tip(),
      formatter(item) {
        const value = item.data || [];
        return `${esc(value[0])}<br>${money(value[1])}`;
      },
    },
    visualMap: {
      min: -peak,
      max: peak,
      calculable: true,
      orient: "vertical",
      right: 12,
      top: 16,
      itemWidth: 12,
      itemHeight: 110,
      textStyle: { color: text },
      inRange: { color: [red, "#1c2431", green] },
    },
    calendar: years.map((year, index) => ({
      range: spanFor(year),
      top: 8 + index * 180,
      left: 48,
      cellSize: [18, 18],
      splitLine: { lineStyle: { color: line } },
      itemStyle: { color: "#12171f", borderColor: "#0c0f14", borderWidth: 3 },
      dayLabel: { color: text, fontSize: 11 },
      monthLabel: { color: text, fontSize: 11 },
      yearLabel: { show: years.length > 1, color: text, fontSize: 12 },
    })),
    series: years.map((year, index) => ({
      type: "heatmap",
      coordinateSystem: "calendar",
      calendarIndex: index,
      data: daily.filter((row) => row.date.startsWith(year)).map((row) => [row.date, row.pnl]),
    })),
  }, true);
  chart.off("click");
  chart.on("click", (params) => {
    const value = params.data || [];
    if (value[0]) onDay(value[0]);
  });
}
