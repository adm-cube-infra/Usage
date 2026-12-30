"use strict";

const tableNumberFormat = /^[+-]?[\d,]+(?:\.\d+)?(?:\s*(?:GiB|%|s|ms)|\s+\/.*)?$/;
const tableCollator = new Intl.Collator("zh-CN", {numeric: true, sensitivity: "base"});

function tableCellValue(cell) {
  if (!cell) return null;
  if (cell.dataset.sortValue !== undefined) return Number(cell.dataset.sortValue);
  const value = cell.textContent.trim();
  if (!value || value === "N/A" || value === "—") return null;
  if (tableNumberFormat.test(value)) return Number.parseFloat(value.replaceAll(",", ""));
  return value;
}

function enableTableSort(table) {
  const body = table.tBodies[0];
  const headers = [...(table.tHead?.rows[0]?.cells || [])];
  if (!body || !headers.length) return;
  let natural = [...body.rows];
  let column = -1;
  let direction = 0;

  function reorder() {
    const rows = [...natural];
    if (direction) {
      const keys = new Map(rows.map((row) => [row, tableCellValue(row.cells[column])]));
      rows.sort((left, right) => {
        const a = keys.get(left);
        const b = keys.get(right);
        if (a == null) return b == null ? 0 : 1;
        if (b == null) return -1;
        const order = typeof a === "number" && typeof b === "number" ? a - b : tableCollator.compare(a, b);
        return direction * order;
      });
    }
    observer.disconnect();
    for (const row of rows) body.append(row);
    observer.observe(body, {childList: true});
  }

  const observer = new MutationObserver(() => {
    natural = [...body.rows];
    if (direction) reorder();
  });
  observer.observe(body, {childList: true});

  headers.forEach((header, index) => {
    const button = header.querySelector("button.table-sort") || document.createElement("button");
    button.type = "button";
    button.className = "table-sort";
    button.textContent = header.textContent.trim();
    button.setAttribute("aria-label", button.textContent);
    if (!button.parentNode) header.replaceChildren(button);
    button.addEventListener("click", () => {
      direction = column !== index || direction === 0 ? 1 : direction === 1 ? -1 : 0;
      column = index;
      for (const item of headers) item.removeAttribute("aria-sort");
      if (direction) header.setAttribute("aria-sort", direction === 1 ? "ascending" : "descending");
      reorder();
    });
  });
}

for (const table of document.querySelectorAll("table")) enableTableSort(table);
