"use strict";
(() => {
  const key = "cube-theme",
    root = document.documentElement;
  const system = matchMedia("(prefers-color-scheme: dark)");
  let mode;
  function apply(value) {
    mode = ["dark", "light"].includes(value) ? value : "system";
    root.dataset.theme =
      mode === "system" ? (system.matches ? "dark" : "light") : mode;
    document
      .querySelectorAll("[data-theme-mode]")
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
  const paths = {
    cube: "M12 2 22 7.5v9L12 22 2 16.5v-9ZM2 7.5 12 13l10-5.5M12 13v9M7 5l10 5.5",
    system: "M3 4h18v13H3zM8 21h8m-4-4v4",
    light:
      "M17 12a5 5 0 1 1-10 0 5 5 0 1 1 10 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5",
    dark: "M21 14A9.5 9.5 0 0 1 10 3 9.5 9.5 0 1 0 21 14Z",
    grid: "M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
    server: "M3 3h18v7H3zM3 14h18v7H3zM6 6.5h1m-1 11h1m5-11h5m-5 11h5",
    terminal: "M3 4h18v16H3zM7 9l3 3-3 3m6 0h4",
    shield: "M12 2 4 5v6c0 6 5 9 8 11 3-2 8-5 8-11V5ZM8.5 11.5 11 14l5-5",
    user: "M16 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0M4 21v-2a6 6 0 0 1 6-5h4a6 6 0 0 1 6 5v2",
    usage: "M3 3v18h18M8 16v-5m5 5V6m5 10V9",
    ai: "M12 2q1 9 10 10-9 1-10 10-1-9-10-10 9-1 10-10ZM19 2v5m-2.5-2.5h5",
    overleaf: "M20 3C6 3 2 9 5 16c7 5 16 1 15-13ZM3 21 15 9",
    key: "M21 8a5 5 0 1 1-10 0 5 5 0 1 1 10 0ZM12 12 3 21m2-2 3 3m0-6 2 2",
    report: "M5 2h10l4 4v16H5zM9 10h6m-6 4h6m-6 4h4",
    monitor: "M2 12h5l3-8 4 16 3-8h5",
    settings:
      "M3 6h5m4 0h9M3 12h10m4 0h4M3 18h3m4 0h11M8 4h4v4H8zm5 6h4v4h-4zm-7 6h4v4H6z",
    arrow: "M5 12h14m-6-6 6 6-6 6",
    history: "M3 11a9 9 0 1 1 2 7M3 5v6h6m3-4v6l3 2",
  };
  window.cubeIcon = (name) =>
    '<svg class="glyph" aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="' +
    (paths[name] || paths.cube) +
    '"/></svg>';
  document.addEventListener("DOMContentLoaded", () => {
    document
      .querySelectorAll("[data-icon]")
      .forEach((el) =>
        el.insertAdjacentHTML("afterbegin", cubeIcon(el.dataset.icon)),
      );
    for (const bar of document.querySelectorAll(".themes")) {
      for (const [value, label] of Object.entries({
        system: "跟随系统",
        light: "浅色",
        dark: "深色",
      })) {
        const b = document.createElement("button");
        b.type = "button";
        b.dataset.themeMode = value;
        b.title = label;
        b.setAttribute("aria-label", label);
        b.innerHTML = cubeIcon(value);
        b.onclick = () => {
          apply(value);
          try {
            localStorage.setItem(key, value);
          } catch {}
        };
        bar.append(b);
      }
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
