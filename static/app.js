"use strict";
const $ = (s) => document.querySelector(s);
const esc = (v) =>
  String(v ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
const format = (v, max = 1) =>
  v == null
    ? "—"
    : Number(v).toLocaleString("ru-RU", { maximumFractionDigits: max });
const shortDate = (v) =>
  v
    ? new Intl.DateTimeFormat("ru-RU", {
        day: "numeric",
        month: "short",
        timeZone: "UTC",
      })
        .format(new Date(v + "T00:00:00Z"))
        .replace(".", "")
    : "—";
const fullDate = (v) =>
  v
    ? new Intl.DateTimeFormat("ru-RU", {
        day: "numeric",
        month: "short",
        year: "numeric",
        timeZone: "UTC",
      })
        .format(new Date(v + "T00:00:00Z"))
        .replace(" г.", "")
    : "—";
let state,
  market = "Все",
  status = "all",
  kind = "",
  busy = false;
const screenName = () => (location.hash === "#audit" ? "audit" : "stock");
const tone = (s) =>
  s === "empty"
    ? "critical"
    : ["critical", "risk", "quiet", "blocked", "ok"].includes(s)
      ? s
      : "quiet";
const pill = (s) =>
  `<span class="pill ${tone(s)}">${esc(state.status_names[s])}</span>`;
const marketChip = (r) =>
  `<span class="market ${r.market === "WB" ? "wb" : "oz"}">${esc(r.market)}</span>`;
const skuCell = (r, i) =>
  `<div class="sku-cell">${marketChip(r)}<button class="sku-btn" data-detail="${i}"><span class="sku-name">${esc(r.name)}</span><span class="minor">${esc(r.sku)} · приоритет ${esc(r.priority)}</span></button></div>`;
const kpi = (label, value, detail, style) =>
  `<div class="kpi ${style}"><div class="kpi-label">${label}</div><div class="kpi-value">${value}</div><div class="kpi-foot">${detail}</div></div>`;
const coverCell = (r) =>
  r.cover == null
    ? '<span class="muted">—</span>'
    : `<span class="cover">${format(r.cover)} дн.</span><div class="meter ${tone(r.status)}"><i style="width:${Math.max(3, Math.min(100, (r.cover / (r.lead_days + r.reserve_days || 1)) * 65))}%"></i></div>`;
let toastTimer;
function tell(s) {
  $("#toast").textContent = s;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => ($("#toast").textContent = ""), 4500);
}
async function request(path, data) {
  const options = data
    ? {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(data),
      }
    : {};
  const res = await fetch(path, options);
  const value = await res.json();
  if (!res.ok) throw Error(value.error || `HTTP ${res.status}`);
  return value;
}
function render() {
  const screen = screenName();
  const audit = screen === "audit";
  document.querySelectorAll("nav button").forEach((b) => {
    b.classList.toggle("active", b.dataset.screen === screen);
    b.setAttribute(
      "aria-current",
      b.dataset.screen === screen ? "page" : "false",
    );
  });
  $("#crumb").textContent = audit ? "Сверка и журнал" : "Контроль остатков";
  $("#title").textContent = audit ? "Сверка и журнал" : "Остатки и пополнение";
  $("#eyebrow").textContent = audit
    ? "Контроль источников"
    : "Планирование поставок";
  $("#subtitle").textContent = audit
    ? "Проверка количества по SKU и история уведомлений."
    : `Расчёт на начало дня по продажам с ${shortDate(state.start)} по ${shortDate(state.end)}.`;
  $("#as-of").textContent = fullDate(state.as_of);
  $("#mode").innerHTML =
    state.mode === "demo"
      ? "<i></i>Демо · синтетические данные"
      : "<i></i>Рабочие выгрузки";
  $("#screen").innerHTML = audit ? auditScreen() : stockScreen();
}
function stockScreen() {
  const n = state.items.length,
    c = state.counts;
  const filtered = state.items
    .map((r, i) => [r, i])
    .filter(
      ([r]) =>
        (market === "Все" || r.market === market) &&
        (status === "all" || r.status === status),
    );
  const rows = filtered
    .map(
      ([r, i]) =>
        `<tr><td>${skuCell(r, i)}</td><td class="num">${format(r.stock)}<span class="minor">шт.</span></td><td class="num">${format(r.velocity, 2)}<span class="minor">шт./день</span></td><td>${coverCell(r)}</td><td>${shortDate(r.order_by)}<span class="minor">${r.order_qty > 0 ? format(r.order_qty) + " шт." : r.status === "blocked" ? "проверка" : ["quiet", "empty"].includes(r.status) ? "нет спроса" : "—"}</span></td><td>${pill(r.status)}</td></tr>`,
    )
    .join("");
  const alertSummary = c.blocked
    ? `Проверить источники по ${c.blocked} SKU`
    : "Все контрольные суммы совпали";
  const alertDetail = c.blocked
    ? "Прогноз по спорным строкам приостановлен."
    : `Остатки и продажи подтверждены независимой выгрузкой по ${n} SKU.`;
  return `<section class="kpis">${kpi("Приоритетные SKU", n, "В текущем наборе правил", "meta")}${kpi("Дефицит", c.critical + (c.empty || 0), c.empty ? "Включая пустые склады" : "Запас короче срока поставки", "critical")}${kpi("Пора заказать", c.risk, "Запас в пределах резерва", "risk")}${kpi("Прошли сверку", `${n - c.blocked}<small> / ${n}</small>`, "Остатки и продажи", "ok")}</section>
 <section class="panel"><div class="panel-head"><div><h2>Очередь пополнения</h2><p>Сначала позиции, которые требуют внимания</p></div><div class="controls"><div class="seg" aria-label="Площадка">${["Все", "WB", "Ozon"].map((m) => `<button data-market="${m}" class="${m === market ? "selected" : ""}" aria-pressed="${m === market}">${m}</button>`).join("")}</div><select class="select" id="status-filter" aria-label="Статус"><option value="all">Все статусы</option>${Object.entries(
   state.status_names,
 )
   .map(
     ([v, t]) =>
       `<option value="${v}" ${v === status ? "selected" : ""}>${esc(t)}</option>`,
   )
   .join(
     "",
   )}</select><a class="export" href="/report.csv" download><i>↓</i> CSV</a></div></div><div class="tablewrap"><table><thead><tr><th>Товар / SKU</th><th>Остаток</th><th>Скорость</th><th>Покрытие</th><th>Заказать до</th><th>Статус</th></tr></thead><tbody>${rows || '<tr><td class="empty" colspan="6">Нет позиций с выбранными параметрами.</td></tr>'}</tbody></table></div><div class="table-foot"><span>Показано ${filtered.length} из ${n} SKU</span><span>Горизонт продаж · 7 дней</span></div></section>
 <section class="bottomline"><div class="line-pair"><span class="call-icon" aria-hidden="true">${c.blocked ? "!" : "✓"}</span><div><strong>${alertSummary}</strong><p>${alertDetail}</p></div></div><button class="text-btn" data-screen="audit">Открыть сверку →</button></section>`;
}
function auditScreen() {
  const rows = state.items
    .map(
      (r, i) =>
        `<tr><td>${skuCell(r, i)}</td><td>${format(r.stock)} / ${format(r.control_stock)}</td><td>${format(r.sales)} / ${format(r.control_sales)}</td><td>${r.issues.length ? `<span class="warntext">${esc(r.issues.join(" · "))}</span>` : '<span class="goodtext">Совпадает</span>'}</td></tr>`,
    )
    .join("");
  const src = state.sources
    .map(
      (s) =>
        `<div class="source"><span class="format">CSV</span><h3>${esc(s.title)}</h3><p title="${esc(s.filename)}">${esc(s.filename)} · строк ${s.count}</p>${s.unmatched ? `<p class="warntext">Вне списка SKU: ${s.unmatched}</p>` : ""}<button class="upload" data-file="${s.kind}">Заменить файл</button></div>`,
    )
    .join("");
  const deliveries = {
    simulated: "Локальная имитация",
    pending: "Ожидает отправки",
    sending: "Требует сверки",
    sent: "Доставлено",
    rejected: "Доставка отклонена",
    unknown: "Требует сверки",
    cancelled: "Отменено",
  };
  const logs = state.log
    .map(
      (r) =>
        `<div class="entry">${pill(r.level)}<div><strong>${esc(r.market)} · ${esc(r.sku)}</strong><p>${esc(r.body.split("\n").slice(2).join(" · "))}</p>${r.detail ? `<p>${esc(r.detail)}</p>` : ""}</div><span class="scope">${esc(deliveries[r.delivery] || r.delivery)} · ${shortDate(r.as_of)}</span></div>`,
    )
    .join("");
  return `<section class="panel"><div class="panel-head"><div><h2>Источники расчёта</h2><p>Замена файла сразу обновляет прогноз и результаты сверки</p></div></div><div class="source-list">${src}</div></section>
 <div class="audit-grid"><section class="panel"><div class="panel-head"><div><h2>Сверка по SKU</h2><p>В каждой паре указаны основная выгрузка и независимый контроль, шт.</p></div><span class="scope">Совпало ${state.items.length - state.counts.blocked} из ${state.items.length}</span></div><div class="tablewrap"><table><thead><tr><th>Товар / SKU</th><th>Остатки / контроль</th><th>Продажи / контроль</th><th>Проверка</th></tr></thead><tbody>${rows}</tbody></table></div></section>
 <section class="panel"><div class="panel-head"><div><h2>Журнал уведомлений</h2><p>Одно сообщение при появлении или смене уровня риска</p></div><button class="primary" id="simulate">Проверить оповещения</button></div><div class="journal">${logs || '<p class="empty">Пока нет сообщений.</p>'}</div></section></div>`;
}
function detail(i) {
  const r = state.items[i],
    d = $("#drawer-body"),
    max = Math.max(1, ...r.series.map((x) => x.units || 0));
  const cells = [
    ["Доступный остаток", format(r.stock) + " шт."],
    [
      "Скорость продаж",
      r.velocity == null ? "—" : format(r.velocity, 2) + " шт./день",
    ],
    ["Срок поставки", format(r.lead_days) + " дн."],
    ["Страховой резерв", format(r.reserve_days) + " дн."],
    ["Заказать до", fullDate(r.order_by)],
    [
      "Ориентир заказа",
      r.order_qty == null ? "—" : format(r.order_qty) + " шт.",
    ],
  ];
  d.innerHTML = `<h2>${esc(r.name)}</h2><div class="dialog-sub">${marketChip(r)}<span class="minor">${esc(r.sku)} · приоритет ${esc(r.priority)}</span>${pill(r.status)}</div>${r.issues.length ? `<div class="alert">${esc(r.issues.join(" · "))}</div>` : ""}<div class="detail-grid">${cells.map(([k, v]) => `<div><small>${k}</small><strong>${v}</strong></div>`).join("")}</div><h3>Продажи за 7 дней, шт.</h3><div class="chart">${r.series.map((x) => `<div class="bar"><span>${format(x.units)}</span><i style="height:${Math.max(2, ((x.units || 0) / max) * 39)}px"></i><span>${esc(x.day.slice(8))}.${esc(x.day.slice(5, 7))}</span></div>`).join("")}</div><p class="note">${r.status === "blocked" ? "Расчёт возобновится после сверки источников." : r.status === "empty" ? "Склад пуст. Продаж за полный период нет, объём заказа и дата исчерпания не определены." : r.status === "quiet" ? "За полный период продаж не было. Оценка даты исчерпания недоступна." : `Ожидаемое исчерпание запаса — ${fullDate(r.depletion)}. Заказ покрывает поставку, резерв и цикл пополнения ${r.cycle_days} дн.`}</p>`;
  $("#drawer").showModal();
}
async function action(path, data, notice) {
  if (busy) return;
  busy = true;
  try {
    state = await request(path, data);
    render();
    tell(typeof notice === "function" ? notice(state) : notice);
  } catch (e) {
    tell(e.message);
  } finally {
    busy = false;
  }
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (!b) return;
  if (b.dataset.screen) {
    location.hash = b.dataset.screen === "audit" ? "audit" : "stock";
    return;
  }
  if (b.dataset.market) {
    market = b.dataset.market;
    render();
    return;
  }
  if (b.dataset.detail !== undefined) {
    detail(+b.dataset.detail);
    return;
  }
  if (b.dataset.file) {
    kind = b.dataset.file;
    $("#file-picker").value = "";
    $("#file-picker").click();
    return;
  }
  if (b.classList.contains("close")) {
    b.closest("dialog").close();
    return;
  }
  if (b.id === "date-opener") {
    $("#day-form").elements.day.value = state.as_of;
    $("#date-dialog").showModal();
    return;
  }
  if (b.id === "simulate")
    action(
      "/api/simulate",
      {},
      (s) => `Локальная проверка. Новых сообщений: ${s.created}.`,
    );
});
document.addEventListener("change", (e) => {
  if (e.target.id === "status-filter") {
    status = e.target.value;
    render();
  }
});
$("#file-picker").addEventListener("change", async (e) => {
  const f = e.target.files[0];
  if (!f) return;
  if (f.size > 8000000) {
    tell("Размер CSV превышает 8 МБ");
    return;
  }
  await action(
    "/api/import",
    { files: { [kind]: { filename: f.name, text: await f.text() } } },
    "Файл загружен, расчёт обновлён.",
  );
});
$("#day-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const day = e.currentTarget.elements.day.value;
  $("#date-dialog").close();
  await action("/api/day", { day }, "Дата расчёта обновлена.");
});
window.addEventListener("hashchange", () => {
  if (state) render();
});
request("/api/view")
  .then((s) => {
    state = s;
    render();
  })
  .catch((e) => {
    $("#screen").textContent = e.message;
  });
