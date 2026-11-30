"use strict";

const element = id => document.getElementById(id);
const count = value => Number.isSafeInteger(value) && value >= 0;
const metricKeys = ["queued", "in_progress", "waiting_delivery", "needs_reconciliation",
    "total_requests", "returned_to_sub2api", "failed", "canceled"];
const currentKeys = metricKeys.slice(0, 4);
const reasons = {
    delivery_rejected: "图片交付被拒绝",
    sub2api_response_failed: "Sub2API 响应失败",
    sub2api_delivery_unconfirmed: "交付超时（未获确认）",
    deadline_expired: "任务超过截止时间",
    auth_unavailable: "Codex 账号认证不可用",
    quota_exhausted: "Codex 额度不足",
    codex_turn_timed_out: "已确认 Codex 执行超时",
    codex_image_generation_failed: "已确认 Codex 生图失败",
    unrecorded: "原因未记录",
};
const statusLabels = {
    loading: "正在读取",
    fresh: "统计已连接",
    stale: "数据已过期",
    unavailable: "统计不可用，请检查本机配置和 404token Bridge 连接",
};
const bindingLabels = {
    bound: "节点已绑定",
    pending: "继续绑定",
    unbound: "绑定节点",
    unconfigured: "绑定未配置",
    unavailable: "绑定状态待核验",
};
const shanghaiTime = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", dateStyle: "short", timeStyle: "medium", hourCycle: "h23",
});
let snapshot = null;
let lastSuccess = null;
let readStatus = "loading";
let pending = false;
let pollTimer;
let bindingPending = false;
let lastBindingState;

function dateTime(value) {
    const timestamp = Date.parse(value);
    return Number.isFinite(timestamp) ? shanghaiTime.format(timestamp) : "—";
}

function duration(seconds) {
    if (!count(seconds)) return "—";
    if (seconds < 60) return seconds + " 秒";
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return minutes + " 分 " + seconds % 60 + " 秒";
    const hours = Math.floor(minutes / 60);
    return hours + " 小时 " + minutes % 60 + " 分";
}

function renderStatus() {
    const stale = lastSuccess && Date.now() - Date.parse(lastSuccess) >= 15000;
    const state = readStatus === "fresh" && stale ? "stale" : readStatus;
    const status = element("status");
    if (status.dataset.state !== state) {
        status.dataset.state = state;
        status.textContent = statusLabels[state];
    }
    element("last-success").textContent = dateTime(lastSuccess);
    const worker = { available: "在线", busy: "忙碌", attention: "需处理", offline: "离线", unknown: "未知" };
    const observed = state === "fresh" ? worker[snapshot?.service?.worker] ?? "未知" : "状态待确认";
    element("provider-worker").textContent = " · Worker " + observed;
}

function renderCounters() {
    const metrics = snapshot?.metrics ?? {};
    for (const key of metricKeys) {
        element(key).textContent = count(metrics[key]) ? metrics[key] : "—";
    }
    const other = element("other");
    other.hidden = !count(metrics.other) || metrics.other === 0;
    other.textContent = other.hidden ? "" : " · 其他状态 " + metrics.other;
    const complete = currentKeys.every(key => count(metrics[key]));
    const total = currentKeys.reduce((sum, key) => sum + (metrics[key] ?? 0), 0);
    element("current-summary").textContent = !complete ? "待完成 —" :
        total === 0 ? "当前没有待完成任务" : "待完成 " + total + " 项";
    const activity = snapshot?.activity;
    element("queued-age").textContent = "最久 " + duration(activity?.oldest_queued_seconds);
    element("running-age").textContent = "最久 " + duration(activity?.oldest_in_progress_seconds);
    element("activity-note").hidden = !snapshot || Boolean(activity);
    element("binding").textContent = snapshot?.binding_id ?? "";
    element("tracking-since").textContent = snapshot && !snapshot.tracking_since ?
        "暂无记录" : dateTime(snapshot?.tracking_since);
}

function chartCell(value, maximum, style) {
    const cell = document.createElement("td");
    const bar = document.createElement("div");
    bar.className = "bar " + style;
    const meter = document.createElement("meter");
    meter.max = maximum;
    meter.value = value;
    meter.setAttribute("aria-hidden", "true");
    const number = document.createElement("span");
    number.textContent = value;
    bar.append(meter, number);
    cell.append(bar);
    return cell;
}

function renderReasons(days) {
    const counts = new Map();
    for (const day of days) {
        for (const [key, value] of Object.entries(day.failure_reasons ?? {})) {
            if (count(value) && value > 0 && Object.hasOwn(reasons, key)) {
                counts.set(key, (counts.get(key) ?? 0) + value);
            }
        }
    }
    const rows = [...counts].sort((a, b) => b[1] - a[1]);
    const list = element("reasons");
    list.replaceChildren();
    for (const [key, value] of rows) {
        const term = document.createElement("dt");
        const total = document.createElement("dd");
        term.textContent = reasons[key];
        total.textContent = value;
        list.append(term, total);
    }
    const message = element("failure-message");
    message.hidden = rows.length > 0;
    message.textContent = "所选范围内无确认失败。";
}

function renderHistory() {
    const range = Number(element("range").value);
    const days = snapshot?.history?.days;
    const selected = Array.isArray(days) ? days.slice(-range) : [];
    const chart = element("chart");
    const message = element("history-message");
    chart.hidden = selected.length === 0;
    element("failures").hidden = chart.hidden;
    message.hidden = !chart.hidden;
    if (!snapshot) {
        message.textContent = readStatus === "loading" ? "正在读取历史统计。" : "暂无可读取的历史数据。";
    } else if (!Array.isArray(days)) {
        message.textContent = "历史与失败原因等待统计服务更新。";
    } else if (selected.length === 0) {
        message.textContent = "尚无可统计的历史记录。";
    }
    element("coverage").textContent = "按北京时间接收日归组，结果会随任务完成更新。" +
        (selected.length > 0 && selected.length < range ? " 首次记录以前的日期无历史。" : "");
    if (chart.hidden) return;

    const top = chart.scrollTop;
    const left = chart.scrollLeft;
    const maximum = Math.max(1, ...selected.map(day => day.received));
    const rows = selected.map(day => {
        const row = document.createElement("tr");
        const date = document.createElement("th");
        date.scope = "row";
        date.textContent = day.date;
        row.append(date, chartCell(day.received, maximum, ""),
            chartCell(day.returned, maximum, "success"), chartCell(day.failed, maximum, "failure"));
        return row;
    });
    element("days").replaceChildren(...rows);
    chart.scrollTop = top;
    chart.scrollLeft = left;
    renderReasons(selected);
}

async function refresh() {
    if (pending) return;
    pending = true;
    window.clearTimeout(pollTimer);
    element("refresh").setAttribute("aria-busy", "true");
    try {
        const response = await fetch("/api/provider-stats", {
            cache: "no-store", signal: AbortSignal.timeout(12000),
        });
        if (!response.ok) throw new Error("Provider stats fetch failed.");
        const result = await response.json();
        readStatus = result.status;
        snapshot = result.snapshot;
        lastSuccess = result.last_success_at;
    } catch {
        readStatus = snapshot ? "stale" : "unavailable";
    } finally {
        element("refresh").removeAttribute("aria-busy");
        pending = false;
        pollTimer = window.setTimeout(refresh, 5000);
    }
    renderStatus();
    renderCounters();
    renderHistory();
}

async function refreshBinding() {
    const link = element("node-binding-link");
    if (!link || bindingPending) return;
    bindingPending = true;
    let state = "unavailable";
    try {
        const response = await fetch("/api/node-binding-status", {
            cache: "no-store", signal: AbortSignal.timeout(12000),
        });
        if (response.ok) {
            const result = await response.json();
            if (Object.hasOwn(bindingLabels, result.state)) state = result.state;
        }
    } catch {
        // A failed status read does not imply the node is unbound.
    } finally {
        bindingPending = false;
    }
    const label = state === "unavailable" && lastBindingState === "bound" ?
        "已绑定 · 待核验" : bindingLabels[state];
    if (state !== "unavailable") lastBindingState = state;
    const status = element("node-binding-status");
    if (status.textContent !== label) status.textContent = label;
    link.dataset.state = state;
}

function refreshAll() {
    refreshBinding();
    return refresh();
}

element("refresh").addEventListener("click", refreshAll);
element("range").addEventListener("change", renderHistory);
window.renderBridgeRefreshProviderStats = refreshAll;
window.setInterval(renderStatus, 1000);
if (element("node-binding-link")) {
    window.setInterval(refreshBinding, 60000);
    window.addEventListener("pageshow", event => { if (event.persisted) refreshBinding(); });
}
refreshAll();
