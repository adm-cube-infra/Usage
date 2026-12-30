"use strict";

const $ = (id) => document.getElementById(id);
const GIB = 1073741824;
const format = (value, decimals = 2) => value == null ? "N/A" :
  Number(value).toLocaleString("zh-CN", {maximumFractionDigits: decimals});
const gib = (bytes) => bytes == null ? "N/A" : format(bytes / GIB);
const dated = (us) => us ? new Date(us / 1000).toLocaleString("zh-CN", {timeZone: "Asia/Shanghai", hour12: false}) : "N/A";

function smReading(row, now) {
  const summary = row.sm_window;
  if (!summary || now < summary.end_us || now - summary.end_us > 6_000_000) return null;
  return {
    text: summary.estimated_idle ? "0%（推定空闲）" : `${format(summary.value)}%`,
    time: summary.sample_us ? dated(summary.sample_us) : "—",
  };
}

function userVram(row) {
  if (row.vram == null) return "显存 N/A";
  if (!row.vram_partial) return `${gib(row.vram)} GiB`;
  const lowerBound = Math.floor(row.vram / GIB * 100) / 100;
  return `至少 ${format(lowerBound)} GiB`;
}

const capabilities = {
  supported: "NVML 进程 SM 已读到样本",
  no_new_sample: "NVML 当前无新样本",
  unsupported: "设备接口未提供",
};
const trend = $("trend-form");
const liveUserFilter = $("live-user-filter");
const defaultExcludedUsers = JSON.parse(liveUserFilter.dataset.defaultExcludedUsers);
const colorScheme = window.matchMedia("(prefers-color-scheme: dark)");
let latest = null;
let chart = null;
let streaming = true;
let historyRequest = null;
let historyTimer;
let historyKey;
let historyInterval = 60_000;
let liveUserMode = "default";
let liveUserChoices = "";
const checkedUsers = new Set();

function rows(id, values, empty) {
  const table = $(id);
  table.replaceChildren();
  for (const value of values) {
    const row = table.insertRow();
    for (const item of value) {
      const cell = row.insertCell();
      if (item instanceof HTMLElement) cell.append(item);
      else cell.textContent = item;
    }
  }
  if (!values.length) {
    const cell = table.insertRow().insertCell();
    cell.colSpan = table.closest("table").tHead.rows[0].cells.length;
    cell.textContent = empty;
  }
}

function selectChoices(select, choices, caption) {
  const selected = select.value;
  const existing = [...select.options].slice(1).map((item) => [item.value, item.text]);
  if (JSON.stringify(existing) === JSON.stringify(choices)) return;
  select.replaceChildren(new Option(caption, ""));
  for (const [value, label] of choices) select.add(new Option(label, value));
  select.value = choices.some(([value]) => value === selected) ? selected : "";
}

function userSelected(user) {
  if (liveUserMode === "default") return user.uid !== 0 && !defaultExcludedUsers.includes(user.name);
  if (liveUserMode === "all") return true;
  return checkedUsers.has(user.id);
}

function renderUserChoices(choices, selected) {
  const list = $("live-user-options");
  const signature = JSON.stringify(choices);
  if (signature !== liveUserChoices) {
    liveUserChoices = signature;
    list.replaceChildren(...choices.map(([id, text]) => {
      const label = document.createElement("label");
      label.className = "check";
      const input = document.createElement("input");
      input.type = "checkbox";
      input.value = id;
      label.append(input, text);
      return label;
    }));
  }
  for (const input of list.querySelectorAll("input")) input.checked = selected.has(input.value);
  $("live-user-count").textContent = `已选 ${selected.size}/${choices.length}`;
}

function loginStatus(online) {
  if (online == null) return "N/A";
  const badge = document.createElement("span");
  badge.className = online ? "login-status is-online" : "login-status is-offline";
  badge.textContent = online ? "在线" : "离线";
  return badge;
}

function current(payload, key) {
  return payload.stale || payload.providers[key]?.stale ? null : payload.live[key];
}

function hostUsage(used, total, unit, scale = 1) {
  if (!Number.isFinite(used) || !Number.isFinite(total) || total < 0) return "N/A";
  const amount = `${format(used / scale)} / ${format(total / scale)} ${unit}`;
  return total ? `${amount}（${format(100 * used / total)}%）` : amount;
}

function showHostUsage(id, used, total, unit, scale = 1) {
  const target = $(id);
  const [amount, percent] = hostUsage(used, total, unit, scale).split("（");
  target.textContent = amount;
  if (percent) {
    const detail = document.createElement("small");
    detail.textContent = "（" + percent;
    target.append(detail);
  }
}

function deviceMemory(device) {
  return device.effective_vram ?? {used: device.vram, capacity: device.capacity};
}

function renderHostGpu(devices, complete) {
  const gpuUsed = complete && devices.every((d) => Number.isFinite(d.busy))
    ? devices.reduce((sum, d) => sum + d.busy, 0) / 100 : null;
  showHostUsage("host-gpu", gpuUsed, devices.length, "卡");

  const memories = complete ? devices.map(deviceMemory) : [];
  const validMemory = memories.length > 0 &&
    memories.every((memory) => Number.isFinite(memory.used) && memory.capacity > 0);
  const used = validMemory ? memories.reduce((sum, memory) => sum + memory.used, 0) : null;
  const capacity = validMemory ? memories.reduce((sum, memory) => sum + memory.capacity, 0) : null;
  showHostUsage("host-vram", used, capacity, "GiB", GIB);
}

function render(payload) {
  latest = payload;
  const globalStale = payload.stale;
  $("snapshot-time").textContent = "最近快照 " + dated(payload.at_us) + (globalStale ? " · 已过期" : "");
  $("live-warning").hidden = !globalStale;
  $("live-warning").textContent = globalStale ? "采集器快照已过期，当前指标暂不可用。" : "";
  const cpu = current(payload, "cpu");
  const ram = current(payload, "ram");
  const cronRam = current(payload, "cron_ram");
  const login = payload.providers.login;
  const users = payload.users;
  const labels = Object.fromEntries(users.map((user) => [user.id, user.name]));
  const gpuSources = ["nvidia", "metax"].filter((key) => key in payload.providers || key in payload.live);
  const gpu = gpuSources.flatMap((key) =>
    (payload.live[key]?.devices || []).map((device) => ({...device, stale: !current(payload, key)})));
  const userChoices = users.map((user) => [user.id, `${user.name} · ${user.uid}`]);
  const selected = new Set(users.filter(userSelected).map((user) => user.id));
  renderUserChoices(userChoices, selected);
  selectChoices($("trend-user"), userChoices, "整机 / 整卡");
  selectChoices($("trend-device"), gpu.map((d) => [d.id, `GPU ${d.index} · ${d.model} · ${d.pci}`]), "请选择");
  const coresUsed = cpu?.value == null ? null : cpu.value * cpu.capacity / 100_000;
  showHostUsage("host-cpu", coresUsed, cpu?.capacity, "核");
  showHostUsage("host-ram", ram?.value, ram?.capacity, "GiB", GIB);
  showHostUsage("host-swap", ram?.swap?.value, ram?.swap?.capacity, "GiB", GIB);
  renderHostGpu(gpu, gpu.length > 0 && gpuSources.every((key) => current(payload, key)?.devices?.length));
  const loginUnavailable = globalStale || !login || login.stale;
  const online = loginUnavailable ? "N/A" : users.filter((user) => user.online).length;
  $("online-count").textContent = `${online} / ${users.length}`;
  $("db-state").textContent = globalStale ? "N/A" :
    ({ok: "正常", unavailable: "暂不可用", starting: "连接中"}[payload.writer.db] || "N/A");
  const queueNotes = [];
  if (payload.spool.pending > 0) queueNotes.push(
    `${payload.spool.pending} 批待写入 · ${format(payload.spool.bytes / 1048576)} MiB`);
  if (payload.spool_errors) queueNotes.push("持久化异常");
  $("spool-state").textContent = queueNotes.join(" · ");
  $("spool-state").hidden = queueNotes.length === 0;
  rows("users", users.filter((user) => selected.has(user.id)).map((user) => {
    const cpuRow = cpu?.users[user.id];
    const ramRow = ram?.users[user.id];
    const cronRamRow = cronRam?.users[user.id];
    const devices = gpu.filter((d) => !d.stale).flatMap((d) =>
      d.users.filter((item) => item.identity === user.id).map((item) => {
        const reading = smReading(item, payload.at_us);
        let utilization = item.inferred == null ? "利用率 N/A" : `独占推断 ${format(item.inferred)}%`;
        if (reading) {
          utilization = `SM ${reading.text}`;
        } else if (d.vendor === "NVIDIA") {
          const processes = d.processes.filter((p) => p.identity === user.id);
          if (processes.length > 1) {
            utilization = processes.map((p) =>
              `PID ${p.pid} · ${smReading(p, payload.at_us)?.text ?? "N/A"}`).join("，");
          }
        }
        return `GPU ${d.index} · ${userVram(item)} · ${utilization}`;
      }));
    const notes = [];
    if (user.state === "review") notes.push("身份待核对");
    if (user.outside_processes) notes.push(`${user.outside_processes} 个进程在用户 slice 外`);
    if (cpuRow?.cron_value != null) notes.push("已补计 cron CPU");
    const cpuFlags = cpuRow?.flags || 0;
    if (cpuRow?.value == null) {
      if (cpuFlags & (8 | 32)) notes.push("CPU 暂无有效样本");
      else if (cpuFlags & 16) notes.push("CPU 建立基线中");
    }
    return [user.name, user.uid, loginStatus(loginUnavailable ? null : user.online),
      cpuRow?.value == null ? "N/A" : format(cpuRow.value / 1000000), gib(ramRow?.value),
      cronRamRow?.value == null ? "N/A" : format(cronRamRow.value / GIB, 3),
      devices.join("；") || (gpu.length && gpu.every((d) => d.complete && !d.stale) ? "未观察到占用" : "N/A"),
      notes.join("；") || "—"];
  }), users.length ? "请选择要查看的用户。" : "暂无纳入统计的用户。");
  rows("devices", gpu.map((d) => {
    const {used, capacity, reserved} = deviceMemory(d);
    return [
      `${d.index} · ${d.model}`, d.pci, d.stale ? "N/A" : format(d.busy),
      d.stale || !(capacity > 0) ? "N/A" : hostUsage(used, capacity, "GiB", GIB),
      d.stale ? "N/A" : gib(reserved),
      d.stale ? "N/A" : gib(d.unattributed_vram),
      d.stale ? "快照过期" : capabilities[d.quality.process_utilization] || d.quality.process_utilization,
    ];
  }), "暂无 GPU 设备快照。");
  const filterProcesses = liveUserMode === "custom" && selected.size < users.length;
  rows("processes", gpu.filter((d) => !d.stale).flatMap((d) => d.processes.filter((p) =>
    !filterProcesses || selected.has(p.identity)).map((p) => {
    const reading = smReading(p, payload.at_us);
    return [`${d.index} · ${d.model}`, p.pid, labels[p.identity] || "未归属",
      gib(p.vram), reading?.text ?? "N/A", reading?.time ?? "—"];
  })), "暂无符合筛选条件的 GPU 进程。");
  rows("health", Object.entries(payload.providers).map(([key, p]) => [key, p.error ||
    (globalStale || p.stale ? "过期" : "正常"), `${p.interval} s`, `${format(p.latency_us / 1000)} ms`, dated(p.at_us)]),
  "暂无 Provider 状态。");
}

async function live() {
  if (!streaming) return;
  try {
    const response = await fetch("/monitor/api/live?node=" + encodeURIComponent(document.querySelector(".node-tabs [aria-current]").href.split("node=")[1]), {cache: "no-store"});
    if (response.status === 401 || response.status === 403) {
      streaming = false;
      window.location.assign("/?next=/monitor/");
      return;
    }
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.reason || payload.error || "暂时无法读取实时数据。");
    render(payload);
  } catch (error) {
    if (latest) render({...latest, stale: true});
    $("live-warning").hidden = false;
    $("live-warning").textContent = error.message;
  } finally {
    if (streaming) window.setTimeout(live, 1500);
  }
}

async function refreshHistory() {
  window.clearTimeout(historyTimer);
  historyRequest?.abort();
  const type = trend.elements.metric.value;
  const hostMetric = ["cpu", "ram", "ram_legacy", "cron_ram"].includes(type);
  trend.elements.device.disabled = hostMetric;
  trend.elements.user.disabled = type === "device_busy";
  const data = new URLSearchParams(new FormData(trend));
  const key = data.toString();
  if (historyKey !== key) {
    chart?.destroy();
    chart = null;
    historyKey = key;
  }
  const status = $("trend-status");
  if (!hostMetric && !data.get("device")) {
    status.textContent = "请选择 GPU 设备。";
    return;
  }
  if (["sm", "combined", "exclusive", "ram_legacy", "cron_ram"].includes(type) && !data.get("user")) {
    status.textContent = "请选择用户。";
    return;
  }

  const request = new AbortController();
  historyRequest = request;
  if (!chart) status.textContent = "正在查询历史数据";
  try {
    const response = await fetch("/monitor/api/history?" + key + "&node=" + encodeURIComponent(document.querySelector(".node-tabs [aria-current]").href.split("node=")[1]), {signal: request.signal});
    if (response.status === 401 || response.status === 403) {
      request.abort();
      window.location.assign("/?next=/monitor/");
      return;
    }
    const body = await response.json();
    if (request.signal.aborted) return;
    if (!response.ok) throw new Error(body.error || "查询历史趋势失败。");
    historyInterval = body.cadence * 1000;
    drawHistory(body);
    const detail = body.points.some(([, value]) => value != null)
      ? "空白表示无有效观测" : "当前范围暂无有效历史样本";
    status.textContent = `每 ${body.cadence / 60} 分钟自动刷新 · ${detail}`;
  } catch (error) {
    if (!request.signal.aborted) status.textContent = error.message;
  } finally {
    if (!request.signal.aborted) historyTimer = window.setTimeout(refreshHistory, historyInterval);
  }
}

function drawHistory(body) {
  const formatter = new Intl.DateTimeFormat("zh-CN", {
    timeZone: body.zone || "Asia/Shanghai", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  });
  const labels = body.points.map(([at]) => formatter.format(at));
  const values = body.points.map(([, value]) => value);
  if (chart) {
    chart.data.labels = labels;
    chart.data.datasets[0].data = values;
    chart.update("none");
    return;
  }
  chart = new Chart($("history-chart"), {
    type: "line",
    data: {
      labels,
      datasets: [{data: values, borderWidth: 2, pointRadius: 0, spanGaps: false}],
    },
    options: {responsive: true, maintainAspectRatio: false, animation: false, normalized: true,
      plugins: {legend: {display: false}, tooltip: {borderWidth: 1}},
      scales: {x: {ticks: {maxTicksLimit: 8}}, y: {beginAtZero: true}}},
  });
  applyChartColors();
}

function applyChartColors() {
  if (!chart) return;
  const style = getComputedStyle(document.documentElement);
  const color = (name) => style.getPropertyValue(name).trim();
  const series = chart.data.datasets[0];
  series.borderColor = series.backgroundColor = color("--accent");
  for (const axis of ["x", "y"]) {
    const scale = chart.options.scales[axis];
    scale.ticks.color = color("--muted");
    scale.grid.color = scale.border.color = color("--line");
  }
  const tooltip = chart.options.plugins.tooltip;
  tooltip.backgroundColor = color("--surface");
  tooltip.borderColor = color("--line");
  tooltip.titleColor = tooltip.bodyColor = color("--ink");
  chart.update("none");
}

for (const button of liveUserFilter.querySelectorAll("[data-user-filter]")) {
  button.addEventListener("click", () => {
    liveUserMode = button.dataset.userFilter;
    checkedUsers.clear();
    if (latest) render(latest);
  });
}
$("live-user-options").addEventListener("change", (event) => {
  if (!latest) return;
  if (liveUserMode !== "custom") {
    for (const user of latest.users.filter(userSelected)) checkedUsers.add(user.id);
    liveUserMode = "custom";
  }
  const input = event.target;
  if (input.checked) checkedUsers.add(input.value);
  else checkedUsers.delete(input.value);
  render(latest);
});
colorScheme.addEventListener("change", applyChartColors);
window.addEventListener("cube-theme", applyChartColors);
window.addEventListener("cube-pane", () => chart?.resize());
trend.addEventListener("change", refreshHistory);
trend.addEventListener("submit", (event) => {
  event.preventDefault();
  refreshHistory();
});
live();
refreshHistory();
