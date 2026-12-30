"use strict";
(() => {
  const key = "cube-theme",
    root = document.documentElement;
  const system = matchMedia("(prefers-color-scheme: dark)");
  let mode;
  function apply(value) {
    mode = ["dark", "light"].includes(value) ? value : "system";
    root.dataset.themeMode = mode;
    root.dataset.theme =
      mode === "system" ? (system.matches ? "dark" : "light") : mode;
    document
      .querySelectorAll("button[data-theme-mode]")
      .forEach((b) =>
        b.setAttribute("aria-pressed", String(b.dataset.themeMode === mode)),
      );
    window.dispatchEvent(new Event("cube-theme"));
  }
  try {
    apply(localStorage.getItem(key));
  } catch {
    apply("system");
  }
  system.addEventListener("change", () => {
    if (mode === "system") apply(mode);
  });
  window.addEventListener("storage", (e) => {
    if (e.key === key) apply(e.newValue);
  });
  document.addEventListener("DOMContentLoaded", () => {
    for (const b of document.querySelectorAll("button[data-theme-mode]")) {
      b.onclick = () => {
        apply(b.dataset.themeMode);
        try {
          localStorage.setItem(key, mode);
        } catch {}
      };
    }
    apply(mode);
  });
})();

document.addEventListener("DOMContentLoaded", () => {
  const group = document.querySelector("[data-modules]");
  if (!group) return;
  const pages = Array.from(group.querySelectorAll(":scope > [data-pane]"));
  const bar = document.createElement("div");
  bar.className = "module-bar";
  bar.setAttribute("role", "group");
  bar.setAttribute("aria-label", "切换视图");
  group.prepend(bar);
  const storageKey = "cube-usage-" + group.dataset.modules;
  function select(key) {
    const active = pages.find((x) => x.dataset.pane === key) || pages[0];
    pages.forEach((page) => (page.hidden = page !== active));
    for (const b of bar.children)
      b.setAttribute(
        "aria-pressed",
        String(b.dataset.view === active.dataset.pane),
      );
    try {
      sessionStorage.setItem(storageKey, active.dataset.pane);
    } catch {}
    window.dispatchEvent(new Event("cube-pane"));
  }
  for (const page of pages) {
    const b = document.createElement("button");
    const k = page.dataset.pane;
    b.type = "button";
    b.dataset.view = k;
    b.textContent = page.dataset.label;
    b.onclick = () => {
      if (location.hash !== "#" + k) location.hash = k;
      else select(k);
    };
    bar.append(b);
    if (!["owners", "accounts"].includes(k)) continue;
    const items = Array.from(
      page.querySelectorAll(k === "owners" ? ".owner-row" : ":scope > details"),
    );
    const tools = document.createElement("div");
    tools.className = "search-tools";
    tools.innerHTML =
      '<input type="search" aria-label="筛选记录"><span aria-live="polite"></span><button class="outline" type="button">上一页</button><button class="outline" type="button">下一页</button>';
    page.querySelector(".secondary").after(tools);
    const [input, count, prev, next] = tools.children;
    input.placeholder =
      k === "owners" ? "搜索节点、用户名、UID 或 UUID" : "搜索账户名或 Cube ID";
    let index = 0;
    function render() {
      const text = input.value.trim().toLowerCase();
      const matches = items.filter((item) => {
        const info =
          k === "owners"
            ? item.textContent + item.querySelector("[name=subject]").value
            : item.querySelector("summary").textContent +
              (item.querySelector(".secondary")?.textContent || "");
        return info.toLowerCase().includes(text);
      });
      const size = k === "owners" ? 5 : 8;
      const visible = new Set(matches.slice(index * size, (index + 1) * size));
      items.forEach((item) => (item.hidden = !visible.has(item)));
      count.textContent = matches.length
        ? index +
          1 +
          " / " +
          Math.ceil(matches.length / size) +
          " 页 · " +
          matches.length +
          " 条"
        : "无匹配记录";
      prev.disabled = !index;
      next.disabled = (index + 1) * size >= matches.length;
    }
    input.oninput = () => {
      index = 0;
      render();
    };
    prev.onclick = () => {
      index--;
      render();
    };
    next.onclick = () => {
      index++;
      render();
    };
    render();
  }
  let fallback;
  try {
    fallback = sessionStorage.getItem(storageKey);
  } catch {}
  select(location.hash.slice(1) || fallback);
  window.addEventListener("hashchange", () => select(location.hash.slice(1)));
});

// Anchor the server clock to the response, independent of device clock skew.
(() => {
  let anchor, timer;
  const server = new Intl.DateTimeFormat("sv-SE", {
    timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  });
  const pad = n => String(n).padStart(2, "0");
  function localStamp(d) {
    const offset = -d.getTimezoneOffset();
    const mins = Math.abs(offset) % 60;
    const zone = "UTC" + (offset < 0 ? "−" : "+") + Math.floor(Math.abs(offset) / 60) +
      (mins ? ":" + pad(mins) : "");
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) +
      " " + [d.getHours(), d.getMinutes(), d.getSeconds()].map(pad).join(":") + " " + zone;
  }
  function tick() {
    clearTimeout(timer);
    const clock = document.querySelector(".site-foot .server-clock");
    if (!clock || document.hidden) return;
    const now = new Date();
    const local = document.querySelector(".site-foot .local-clock");
    const remote = anchor === undefined ? null : anchor + performance.now();
    const value = remote === null ? "—" : server.format(remote);
    clock.textContent = "服务器 " + value + " CST (UTC+8)";
    local.textContent = "本地 " + localStamp(now);
    // Wake when either clock rolls over, even if network latency placed
    // the two second boundaries a few milliseconds apart.
    const next = 1000 - Math.max(now.getMilliseconds(), remote % 1000);
    timer = setTimeout(tick, Math.ceil(next) + 2);
  }
  function sync(ms) {
    if (Number(ms) > 0) anchor = Number(ms) - performance.now();
    tick();
  }
  window.cubeClockResponse = response => sync(response.headers.get("X-Cube-Time"));
  document.addEventListener("DOMContentLoaded", () => {
    const ms = Number(document.querySelector(".server-clock")?.dataset.epoch);
    const navigation = performance.getEntriesByType("navigation")[0];
    if (ms > 0 && !anchor) anchor = ms - (navigation?.responseStart || performance.now());
    tick();
  });
  document.addEventListener("visibilitychange", tick);
  window.addEventListener("pageshow", tick);
  window.addEventListener("pagehide", () => clearTimeout(timer));
})();

document.addEventListener("DOMContentLoaded", () => {
  const nav = document.querySelector(".top-nav");
  const current = nav?.querySelector("[aria-current]");
  if (current && nav.scrollWidth > nav.clientWidth)
    nav.scrollLeft += current.getBoundingClientRect().left - nav.getBoundingClientRect().left - (nav.clientWidth - current.offsetWidth) / 2;
  const narrow = matchMedia("(max-width:700px)");
  for (const box of document.querySelectorAll(".table-scroll")) {
    const table = box.querySelector("table");
    if (!table?.tHead || !table.tBodies.length) continue;
    const head = Array.from(table.tHead.rows[0].cells, c => c.textContent.trim());
    const pin = head.findIndex(label => ["用户名","计算账号","用户"].includes(label));
    if (pin < 0) continue;
    const report = !!box.closest(".report-period");
    const extra = head.map((label, i) => report && i !== pin &&
      (label === "UID" || label === "身份状态" || /覆盖|质量|最小|cron |峰值 %|GiB·小时/.test(label)));
    const compact = extra.some(Boolean) && extra.filter(v => !v).length > 1;
    function decorate(row) {
      if (row.cells.length !== head.length) return;
      const cell = row.cells[pin];
      if (cell.classList.contains("pin-cell")) return;
      cell.classList.add("pin-cell");
      if (report && row.parentElement === table.tBodies[0]) {
        const button = document.createElement("button");
        button.type = "button";
        button.className = "row-details";
        button.textContent = cell.textContent;
        button.setAttribute("aria-haspopup", "dialog");
        button.title = "查看全部指标";
        cell.replaceChildren(button);
        button.onclick = () => {
          const dialog = document.createElement("dialog");
          dialog.className = "metric-details";
          dialog.setAttribute("aria-label","用户指标");
          dialog.innerHTML = '<div><strong></strong><button type="button" class="outline" autofocus>关闭</button></div><dl></dl>';
          dialog.querySelector("strong").textContent = cell.textContent;
          const list = dialog.querySelector("dl");
          head.forEach((name,i) => {
            if (i === pin) return;
            const dt = document.createElement("dt"), dd = document.createElement("dd");
            dt.textContent = name;
            dd.textContent = row.cells[i].textContent;
            list.append(dt, dd);
          });
          dialog.querySelector("button").onclick = () => dialog.close();
          dialog.onclose = () => dialog.remove();
          document.body.append(dialog);
          dialog.showModal();
        };
      }
      if (compact) extra.forEach((hide,i) => {if (hide) row.cells[i].classList.add("extra-metric");});
    }
    box.dataset.pin = head[pin];
    for (const row of table.rows) decorate(row);
    const tools = document.createElement("div");
    tools.className = "table-tools";
    const hint = document.createElement("span");
    hint.textContent = "↔ 横向滚动查看更多";
    const toggle = document.createElement("button");
    toggle.type = "button";
    toggle.className = "outline";
    tools.append(hint,toggle);
    box.before(tools);
    box.classList.toggle("compact-data",compact);
    function update() {
      const active = box.classList.contains("compact-data");
      toggle.hidden = !compact || !narrow.matches || !table.tBodies[0].querySelector(".pin-cell");
      toggle.textContent = active ? "全部指标" : "精简显示";
      toggle.setAttribute("aria-expanded",String(!active));
      hint.hidden = box.scrollWidth <= box.clientWidth + 1;
      tools.hidden = !box.clientWidth || (toggle.hidden && hint.hidden);
    }
    toggle.onclick = () => {box.classList.toggle("compact-data");update();};
    new MutationObserver(changes => {
      for (const change of changes) for (const row of change.addedNodes)
        if (row.nodeName === "TR") decorate(row);
      update();
    }).observe(table.tBodies[0], {childList:true});
    const resize = new ResizeObserver(update);
    resize.observe(box);
    resize.observe(table);
    narrow.addEventListener("change",update);
    update();
  }
});
