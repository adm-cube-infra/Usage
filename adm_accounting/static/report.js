"use strict";

const presets = document.querySelector(".report-presets");
const reportForm = presets.form;
const reportFields = reportForm.elements;
const deviceGroup = reportForm.querySelector("[data-report-devices]");

function updateDeviceGroup() {
  if (!deviceGroup) return;
  const gpuScope = reportFields.scope.selectedOptions[0]?.hasAttribute("data-gpu-scope");
  const visible = Boolean(gpuScope && reportForm.querySelector("[data-gpu-metric]:checked"));
  deviceGroup.hidden = !visible;
  deviceGroup.disabled = !visible;
}

for (const button of document.querySelectorAll("[data-check-all]")) {
  button.addEventListener("click", () => {
    const checked = button.dataset.checkAll === "true";
    for (const option of button.closest("fieldset").querySelectorAll("input[type=checkbox]")) {
      option.checked = checked;
    }
    updateDeviceGroup();
  });
}

reportForm.addEventListener("change", (event) => {
  if (event.target.matches('[name="scope"], [data-gpu-metric]')) updateDeviceGroup();
});
updateDeviceGroup();

const pageSize = document.getElementById("report-page-size");
pageSize?.addEventListener("change", () => pageSize.form.requestSubmit());

function markdownRow(cells) {
  const values = [...cells].map(cell => cell.textContent.trim()
    .replace(/\s*[\r\n]+\s*/g, " ").replace(/[\\|*_\[\]<>`]/g, "\\$&"));
  return `| ${values.join(" | ")} |`;
}

document.getElementById("copy-report")?.addEventListener("click", async () => {
  const sections = [...document.querySelectorAll("#report-results .report-period")].map(section => {
    const table = section.querySelector("table");
    const heading = section.querySelector("h3");
    const header = table.tHead.rows[0].cells;
    const separator = `| ${Array.from(header, () => "---").join(" | ")} |`;
    const rows = [...table.tBodies[0].rows].map(row => markdownRow(row.cells));
    const content = [markdownRow(header), separator, ...rows].join("\n");
    return heading ? `### ${heading.textContent.trim()}\n\n${content}` : content;
  });
  const status = document.getElementById("copy-report-status");
  try {
    await navigator.clipboard.writeText(sections.join("\n\n"));
    status.textContent = "已复制为 Markdown";
  } catch {
    status.textContent = "复制失败，请检查浏览器剪贴板权限";
  }
});

const reportClock = new Intl.DateTimeFormat("en-GB", {
  timeZone: presets.dataset.zone, year: "numeric", month: "2-digit", day: "2-digit",
});

function reportToday() {
  const parts = Object.fromEntries(reportClock.formatToParts(Date.now()).map(({type, value}) => [type, value]));
  // Keep date arithmetic independent of the browser's time zone.
  return new Date(Date.UTC(parts.year, Number(parts.month) - 1, parts.day));
}

function setReportDate(name, date) {
  const input = reportFields.namedItem(name);
  const value = date.toISOString().slice(0, 10);
  if (input._flatpickr) input._flatpickr.setDate(value);
  else input.value = value;
}

presets.addEventListener("click", (event) => {
  const button = event.target.closest("button[data-days], button[data-months]");
  if (!button) return;
  const end = reportToday();
  const start = new Date(end);
  // Count today as the last included date.
  start.setUTCDate(start.getUTCDate() + 1);
  if (button.dataset.days) {
    start.setUTCDate(start.getUTCDate() - Number(button.dataset.days));
  } else {
    const day = start.getUTCDate();
    start.setUTCDate(1);
    start.setUTCMonth(start.getUTCMonth() - Number(button.dataset.months));
    const lastDay = new Date(Date.UTC(start.getUTCFullYear(), start.getUTCMonth() + 1, 0)).getUTCDate();
    start.setUTCDate(Math.min(day, lastDay));
  }
  setReportDate("start", start);
  setReportDate("end", end);
  for (const name of ["workdays", "workhours"]) {
    reportFields.namedItem(name).checked = reportFields.namedItem(`preset_${name}`).checked;
  }
});

function exactDate(value) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return undefined;
  const [year, month, day] = value.split("-").map(Number);
  const date = new Date(year, month - 1, day);
  if (date.getFullYear() === year && date.getMonth() === month - 1 && date.getDate() === day) return date;
  return undefined;
}

function focusPickerOnArrow(picker, target) {
  picker.input.addEventListener("keydown", (event) => {
    if (event.key !== "ArrowDown") return;
    event.preventDefault();
    picker.open();
    target().focus();
  });
}

const calendarDayMs = 86_400_000;
const calendarWeekMs = 7 * calendarDayMs;
const calendarLimitStart = Date.UTC(2000, 0, 1);
const calendarLimitEnd = Date.UTC(9999, 11, 31);
const calendarFirstWeek = Date.UTC(1999, 11, 27);
const calendarLastWeek = Math.floor((calendarLimitEnd - calendarFirstWeek) / calendarWeekMs);

function addContinuousCalendar(picker) {
  const viewport = document.createElement("div");
  viewport.className = "report-calendar-viewport";
  const grid = document.createElement("div");
  grid.className = "report-calendar-grid";
  viewport.append(grid);
  picker.daysContainer.hidden = true;
  picker.daysContainer.before(viewport);
  const weekHeight = parseFloat(getComputedStyle(viewport).getPropertyValue("--calendar-week-height"));
  grid.style.height = `${(calendarLastWeek + 1) * weekHeight}px`;
  const weeks = new Map();
  const weekOf = (date) => Math.floor((date - calendarFirstWeek) / calendarWeekMs);
  const centerDay = () => calendarFirstWeek +
    Math.floor((viewport.scrollTop + viewport.clientHeight / 2) / weekHeight) * calendarWeekMs + 3 * calendarDayMs;
  let today;
  let lastView;
  let selecting = false;
  let renderFrame = 0;

  function createWeek(index) {
    const row = document.createElement("div");
    row.className = "report-calendar-week";
    row.style.top = `${index * weekHeight}px`;
    for (let column = 0; column < 7; column++) {
      const day = calendarFirstWeek + index * calendarWeekMs + column * calendarDayMs;
      const date = new Date(day);
      const button = document.createElement("button");
      button.type = "button";
      button.tabIndex = -1;
      button.className = "flatpickr-day";
      button.dataset.day = day;
      button.textContent = String(date.getUTCDate());
      button.disabled = day < calendarLimitStart || day > calendarLimitEnd;
      button.setAttribute("aria-label", `${date.getUTCFullYear()}年${date.getUTCMonth() + 1}月${date.getUTCDate()}日`);
      row.append(button);
    }
    weeks.set(index, row);
    return row;
  }

  function render() {
    if (!picker.isOpen) return;
    const middle = new Date(centerDay());
    const year = middle.getUTCFullYear();
    const month = middle.getUTCMonth();
    const monthStart = Date.UTC(year, month, 1);
    const monthEnd = Date.UTC(year, month + 1, 1);
    if (picker.currentYear !== year || picker.currentMonth !== month) {
      picker.jumpToDate(new Date(year, month, 1));
    }
    const selected = picker.selectedDates[0];
    const chosen = selected && Date.UTC(selected.getFullYear(), selected.getMonth(), selected.getDate());
    const first = Math.max(0, Math.floor(viewport.scrollTop / weekHeight) - 2);
    const last = Math.min(calendarLastWeek, Math.ceil((viewport.scrollTop + viewport.clientHeight) / weekHeight) + 2);
    const view = `${first}:${last}:${monthStart}:${chosen}:${today}`;
    if (lastView === view) return;
    lastView = view;

    for (const [index, row] of weeks) {
      if (index >= first && index <= last) continue;
      row.remove();
      weeks.delete(index);
    }
    let nextRow = grid.firstElementChild;
    for (let index = first; index <= last; index++) {
      const row = weeks.get(index) || createWeek(index);
      if (row === nextRow) nextRow = row.nextElementSibling;
      else grid.insertBefore(row, nextRow);
      for (const button of row.children) {
        const day = Number(button.dataset.day);
        button.classList.toggle("prevMonthDay", day < monthStart);
        button.classList.toggle("nextMonthDay", day >= monthEnd);
        button.classList.toggle("today", day === today);
        button.classList.toggle("selected", day === chosen);
        button.setAttribute("aria-pressed", String(day === chosen));
      }
    }
  }

  function showMonth(year, month) {
    viewport.scrollTop = Math.max(0, weekOf(Date.UTC(year, month, 1))) * weekHeight;
    render();
  }

  function showHeaderMonth() {
    if (picker.isOpen && !selecting) showMonth(picker.currentYear, picker.currentMonth);
  }

  picker.config.onOpen.push(() => {
    today = reportToday().getTime();
    showHeaderMonth();
  });
  picker.config.onMonthChange.push(showHeaderMonth);
  picker.config.onYearChange.push(showHeaderMonth);
  viewport.addEventListener("scroll", () => {
    if (renderFrame) return;
    renderFrame = requestAnimationFrame(() => {
      renderFrame = 0;
      render();
    });
  }, {passive: true});

  function selectDay(day) {
    selecting = true;
    try {
      picker.setDate(new Date(day).toISOString().slice(0, 10), true);
    } finally {
      selecting = false;
    }
    render();
  }

  viewport.addEventListener("click", (event) => {
    const button = event.target.closest("button[data-day]:enabled");
    if (button) selectDay(Number(button.dataset.day));
  });
  const findDay = (day) => grid.querySelector(`button[data-day="${day}"]`);
  focusPickerOnArrow(picker, () => grid.querySelector(".selected") || findDay(centerDay()));
  const daySteps = {ArrowLeft: -1, ArrowRight: 1, ArrowUp: -7, ArrowDown: 7};
  viewport.addEventListener("keydown", (event) => {
    const button = event.target.closest("button[data-day]");
    if (!button) return;
    if (event.key === "Enter") event.stopPropagation();
    const step = daySteps[event.key];
    if (step === undefined) return;
    event.preventDefault();
    event.stopPropagation();
    const day = Math.max(calendarLimitStart, Math.min(calendarLimitEnd, Number(button.dataset.day) + step * calendarDayMs));
    const top = weekOf(day) * weekHeight;
    if (top < viewport.scrollTop) viewport.scrollTop = top;
    if (top + weekHeight > viewport.scrollTop + viewport.clientHeight) {
      viewport.scrollTop = top + weekHeight - viewport.clientHeight;
    }
    render();
    findDay(day)?.focus({preventScroll: true});
  });

  for (const [selector, label] of [[".flatpickr-prev-month", "上个月"], [".flatpickr-next-month", "下个月"]]) {
    const arrow = picker.calendarContainer.querySelector(selector);
    arrow.setAttribute("aria-label", label);
    arrow.setAttribute("role", "button");
    arrow.tabIndex = 0;
    arrow.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        arrow.click();
      }
    });
  }

  return {
    viewport,
    selectToday() {
      const date = reportToday();
      today = date.getTime();
      selectDay(today);
      showMonth(date.getUTCFullYear(), date.getUTCMonth());
    },
  };
}

function keepCalendarScrollInside(picker, viewport, footer) {
  function forwardWheel(event) {
    if (event.ctrlKey || !event.deltaY) return;
    event.preventDefault();
    const unit = [1, 16, viewport.clientHeight][event.deltaMode];
    viewport.scrollTop += event.deltaY * unit;
  }

  for (const part of [picker.monthNav, picker.weekdayContainer, footer]) {
    part.addEventListener("wheel", forwardWheel, {passive: false});
  }
  if (!CSS.supports("overscroll-behavior-y", "none")) {
    viewport.addEventListener("wheel", (event) => {
      const limit = viewport.scrollHeight - viewport.clientHeight;
      if ((event.deltaY < 0 && viewport.scrollTop <= 0) ||
          (event.deltaY > 0 && viewport.scrollTop >= limit - 1)) event.preventDefault();
    }, {passive: false});
  }
}

function createTimeWheel(label, size) {
  const column = document.createElement("div");
  const caption = document.createElement("div");
  caption.className = "report-time-wheel-label";
  caption.textContent = label;
  caption.setAttribute("aria-hidden", "true");
  const track = document.createElement("div");
  track.className = "report-time-wheel-track";
  const wheel = document.createElement("div");
  wheel.className = "report-time-wheel";
  wheel.tabIndex = 0;
  wheel.setAttribute("role", "spinbutton");
  wheel.setAttribute("aria-label", label);
  wheel.setAttribute("aria-valuemin", "0");
  wheel.setAttribute("aria-valuemax", String(size - 1));
  for (let index = 0; index < 3 * size; index++) {
    const row = document.createElement("div");
    row.className = "report-time-wheel-row";
    row.textContent = String(index % size).padStart(2, "0");
    row.dataset.index = index;
    row.setAttribute("aria-hidden", "true");
    wheel.append(row);
  }
  track.append(wheel);
  column.append(caption, track);

  const rowHeight = () => wheel.firstElementChild.offsetHeight;
  const centerIndex = () => Math.round(wheel.scrollTop / rowHeight());
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  let activeRow;

  function highlight() {
    const index = centerIndex();
    const row = wheel.children[index];
    if (!row || row === activeRow) return;
    activeRow?.classList.remove("is-current");
    row.classList.add("is-current");
    activeRow = row;
    wheel.setAttribute("aria-valuenow", String(index % size));
  }

  function setValue(value) {
    wheel.scrollTop = (size + value) * rowHeight();
    highlight();
  }

  function settle() {
    const height = rowHeight();
    if (!height) return;
    const index = centerIndex();
    const centerCopy = size + index % size;
    // Keep another copy of the values on either side for the next gesture.
    if (centerCopy !== index) wheel.scrollTop += (centerCopy - index) * height;
    const top = centerCopy * height;
    if (Math.abs(wheel.scrollTop - top) > 0.5) {
      wheel.scrollTo({top, behavior: reducedMotion.matches ? "auto" : "smooth"});
    }
    highlight();
  }

  let settleTimer;
  const supportsScrollEnd = "onscrollend" in wheel;
  function settleAfterPause() {
    clearTimeout(settleTimer);
    settleTimer = setTimeout(() => {
      settleTimer = undefined;
      settle();
    }, 140);
  }

  wheel.addEventListener("wheel", settleAfterPause, {passive: true});
  wheel.addEventListener("scroll", () => {
    highlight();
    if (!supportsScrollEnd || settleTimer !== undefined) settleAfterPause();
  }, {passive: true});
  if (supportsScrollEnd) wheel.addEventListener("scrollend", () => {
    if (settleTimer === undefined) settle();
  });

  wheel.addEventListener("click", (event) => {
    const row = event.target.closest(".report-time-wheel-row");
    if (!row) return;
    wheel.focus({preventScroll: true});
    wheel.scrollTo({top: Number(row.dataset.index) * rowHeight(), behavior: reducedMotion.matches ? "auto" : "smooth"});
  });

  const keySteps = {ArrowUp: -1, ArrowDown: 1, PageUp: -5, PageDown: 5};
  wheel.addEventListener("keydown", (event) => {
    const step = keySteps[event.key];
    if (step === undefined) return;
    event.preventDefault();
    event.stopPropagation();
    setValue((centerIndex() + step + size) % size);
  });

  return {column, wheel, setValue, value: () => centerIndex() % size};
}

function addTimeWheels(picker) {
  const panel = document.createElement("div");
  panel.className = "report-time-wheels";
  const wheels = [["时", 24], ["分", 60], ["秒", 60]].map(([label, size]) => createTimeWheel(label, size));
  panel.append(...wheels.map(({column}) => column));
  picker.timeContainer.hidden = true;
  picker.timeContainer.before(panel);
  focusPickerOnArrow(picker, () => wheels[0].wheel);
  const read = () => wheels.map(({value}) => String(value()).padStart(2, "0")).join(":");
  let baseline;

  function reset(values) {
    wheels.forEach(({setValue}, index) => setValue(Number(values[index])));
    baseline = read();
  }

  picker.config.onOpen.push(() => reset([picker.hourElement.value, picker.minuteElement.value, picker.secondElement.value]));
  picker.input.addEventListener("input", () => {
    if (!picker.isOpen) return;
    const entered = /^([01]\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?$/.exec(picker.input.value.trim());
    if (entered) reset([entered[1], entered[2], entered[3] || "00"]);
  });

  function valueToConfirm() {
    const scrolled = read();
    if (scrolled !== baseline) return scrolled;
    const entered = picker.input.value.trim();
    const selected = picker.selectedDates[0];
    const previous = selected ? picker.formatDate(selected, picker.config.dateFormat) : "";
    return entered === previous ? scrolled : entered;
  }
  return {panel, valueToConfirm};
}

function addPickerActions(_dates, _value, picker) {
  const isTime = picker.config.noCalendar;
  const timeWheels = isTime ? addTimeWheels(picker) : null;
  const calendar = isTime ? null : addContinuousCalendar(picker);
  const footer = document.createElement("div");
  footer.className = "report-picker-footer";
  const confirm = () => picker.setDate(isTime ? timeWheels.valueToConfirm() : picker.input.value.trim(), true);
  const actions = isTime ? [["清空", () => picker.clear(), true]] : [["今天", calendar.selectToday, false]];
  actions.push(["确定", confirm, true]);
  for (const [label, apply, close] of actions) {
    const button = document.createElement("button");
    button.type = "button";
    if (label !== "确定") button.className = "outline";
    button.textContent = label;
    button.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") event.stopPropagation();
    });
    button.addEventListener("click", () => {
      apply();
      if (close) {
        picker.input.focus();
        picker.close();
      }
    });
    footer.append(button);
  }
  picker.calendarContainer.append(footer);
  if (calendar) keepCalendarScrollInside(picker, calendar.viewport, footer);
  timeWheels?.panel.addEventListener("keydown", (event) => {
    if (event.key !== "Enter") return;
    event.preventDefault();
    event.stopPropagation();
    footer.lastElementChild.click();
  });
}

if (window.flatpickr) {
  const locale = {...window.flatpickr.l10ns.zh, firstDayOfWeek: 1,
    yearAriaLabel: "年份", monthAriaLabel: "月份", hourAriaLabel: "小时", minuteAriaLabel: "分钟"};
  // The calendar lives under body and must not float away from a scrolling input.
  const scrollArea = document.querySelector(".page-scroll");
  const pickerOptions = {
    locale, disableMobile: true, allowInput: true,
    onOpen: (_, __, picker) => {
      scrollArea.addEventListener("scroll", picker.close, {once: true});
    },
    onClose: (_, __, picker) => {
      scrollArea.removeEventListener("scroll", picker.close);
    },
  };
  const today = reportToday().toISOString().slice(0, 10);
  window.flatpickr(".report-range input[type=date]", {
    ...pickerOptions, dateFormat: "Y-m-d", ariaDateFormat: "Y年n月j日", now: today,
    minDate: "2000-01-01", maxDate: "9999-12-31", parseDate: exactDate,
    closeOnSelect: false, onReady: addPickerActions,
  });
  window.flatpickr(".report-range input[type=time]", {
    ...pickerOptions, enableTime: true, noCalendar: true, enableSeconds: true,
    time_24hr: true, dateFormat: "H:i:S", onReady: addPickerActions,
  });
}
