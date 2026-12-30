"use strict";

const byId = (id) => document.getElementById(id);
const content = byId("content");
const statusLine = byId("status");
const yearSelect = byId("year");
const profileSelect = byId("profile");
const modeSelect = byId("mode");
const amounts = new Intl.NumberFormat("en", { maximumFractionDigits: 2, minimumFractionDigits: 2 });
const quantities = new Intl.NumberFormat("en", { maximumFractionDigits: 8 });
let profile = Number(localStorage.getItem("profile")) || 1;
let year;
let state;
let report;
let activeRequest = 0;
let markTarget;
let markLots = [];

function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, (char) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  })[char]);
}

function amount(value, currency) {
  return value == null ? "Unavailable" : `${amounts.format(value)} ${escapeHtml(currency)}`;
}

function signed(value, currency) {
  const style = value == null || value === 0 ? "" : value > 0 ? "gain" : "loss";
  return `<span class="${style}">${amount(value, currency)}</span>`;
}

function option(value, label) {
  return `<option value="${escapeHtml(value)}">${escapeHtml(label)}</option>`;
}

function query() {
  const params = new URLSearchParams({ profile, mode: modeSelect.value });
  if (year) params.set("year", year);
  return params;
}

async function request(path, body) {
  const response = await fetch(path, body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Tax-Report": "local" },
    body: JSON.stringify({ profile, ...body }),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "Request failed");
  return result;
}

function view() {
  const hash = location.hash.slice(1);
  return ["tax", "statements"].includes(hash) ? hash : "positions";
}

function setViewControls(page) {
  const titles = { positions: "Portfolio", tax: "Tax report", statements: "Broker statements" };
  byId("page-title").textContent = titles[page];
  byId("year-control").hidden = page !== "tax";
  byId("fx-control").hidden = page === "statements";
  byId("upload-link").hidden = page === "statements";
  for (const link of document.querySelectorAll("nav a")) {
    if (link.dataset.view === page) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
}

async function refresh(message = "") {
  const requestId = ++activeRequest;
  const page = view();
  setViewControls(page);
  content.setAttribute("aria-busy", "true");
  statusLine.textContent = message || "Loading…";
  try {
    const nextState = await request(`/state?profile=${profile}`);
    if (requestId !== activeRequest) return;
    if (!nextState.profiles.some((item) => item.id === profile)) {
      profile = nextState.profiles[0].id;
      return refresh();
    }
    state = nextState;
    profileSelect.innerHTML = state.profiles.map((item) => option(item.id, item.name)).join("");
    profileSelect.value = profile;
    // Statements and conflict resolution need only local records.
    const nextReport = await request(`/report?${query()}${page === "statements" ? "&metadata=1" : ""}`);
    if (requestId !== activeRequest) return;
    report = nextReport;
    if (page !== "statements") {
      year = report.year;
      yearSelect.innerHTML = report.years.map((item) => option(item, item)).join("");
      yearSelect.value = year;
    }
    render(page);
    statusLine.textContent = message;
  } catch (error) {
    if (requestId === activeRequest) {
      content.replaceChildren();
      statusLine.textContent = error.message;
    }
  } finally {
    if (requestId === activeRequest) content.setAttribute("aria-busy", "false");
  }
}

function panel(title, body) {
  return `<section class="panel"><h2>${title}</h2>${body}</section>`;
}

function table(headers, rows, empty) {
  if (!rows.length) return `<p class="muted">${empty || "No records for this period."}</p>`;
  return `<div class="table-wrap"><table><thead><tr>${headers.map((header) =>
    `<th scope="col">${header}</th>`).join("")}</tr></thead><tbody>${rows.map((row) =>
    `<tr>${row.map((cell) => `<td>${cell}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
}

function warnings(items, missing = [], sources = {}) {
  const rows = items.map((w) => [w.day, w.account, w.symbol, w.reason].map(escapeHtml));
  for (const [currency, period] of missing) rows.push([escapeHtml(period), "", escapeHtml(currency), "Exchange rate unavailable"]);
  const links = Object.entries(sources).map(([label, url]) =>
    `<a href="${escapeHtml(url)}" target="_blank" rel="noreferrer">${escapeHtml(label)}</a>`);
  if (!rows.length && !links.length) return "";
  return `<section class="panel"><h2>Sources and review</h2>
    ${links.length ? `<p>Exchange rates · ${links.join(" · ")}</p>` : ""}
    ${rows.length ? table(["Date or year", "Account", "Instrument or currency", "Issue"], rows) : ""}
    </section>`;
}

function positionRows(positions) {
  if (!positions.length) return '<p class="muted">No open positions at this cutoff.</p>';
  return positions.map((position) => {
    const rows = position.lots.map((lot) => {
      const index = markLots.push(lot) - 1;
      return [
        escapeHtml(lot.account), lot.opened || "Unknown", quantities.format(lot.quantity),
        amount(lot.opening_gross, lot.currency), amount(lot.opening_fee, lot.opening_fee_currency),
        lot.marked ? `${amount(lot.price, lot.currency)} · ${lot.marked} · ${lot.mark_source}` : "Unavailable",
        amount(lot.market, lot.currency), amount(lot.market_czk, "CZK"),
        signed(lot.pl, lot.currency), signed(lot.czk, "CZK"), escapeHtml(lot.status),
        `<button data-mark="${index}" type="button">Set price</button>`,
      ];
    });
    return `<details><summary><span class="line-item">
      <span>${escapeHtml(position.symbol)}<small>${position.asset_class} · ${position.side}</small></span>
      <span>${quantities.format(position.quantity)} <small>Quantity</small></span>
      <span class="line-amount">${signed(position.pl, position.currency)}<small>Unrealized P/L</small></span>
      <span class="line-amount">${signed(position.czk, "CZK")}<small>${position.incomplete ? "Incomplete" : "Unrealized P/L"}</small></span>
      </span></summary>${table([
        "Account", "Opened", "Quantity", "Opening cash flow", "Opening fee", "Price mark",
        "Market value", "Market value CZK", "P/L", "P/L CZK", "Status", "",
      ], rows)}</details>`;
  }).join("");
}

function closedRows(groups) {
  if (!groups.length) return '<p class="muted">No lots closed in this tax year.</p>';
  return groups.map((lots) => {
    const [first] = lots;
    const rows = lots.map((lot) => [
      lot.opened || "Unknown", lot.day, quantities.format(lot.lot_quantity),
      amount(lot.opening_gross, lot.currency), amount(lot.opening_fee, lot.opening_fee_currency),
      amount(lot.closing_gross, lot.currency), amount(lot.closing_fee, lot.fee_currency),
      amount(lot.closing_czk, "CZK"), signed(lot.pl, lot.currency), signed(lot.czk, "CZK"),
      escapeHtml(lot.status),
    ]);
    const net = (field) => lots.some((lot) => lot[field] == null) ? null :
      lots.reduce((sum, lot) => sum + lot[field], 0);
    return `<details><summary><span class="line-item">
      <span>${escapeHtml(first.symbol)}<small>${first.asset_class} · ${first.side}</small></span>
      <span>${escapeHtml(first.account)}<small>${lots.length} ${lots.length === 1 ? "lot" : "lots"}</small></span>
      <span class="line-amount">${signed(net("pl"), first.currency)}<small>Closed P/L</small></span>
      <span class="line-amount">${signed(net("czk"), "CZK")}<small>Closed P/L</small></span>
      </span></summary>${table([
        "Opened", "Closed", "Quantity", "Opening cash flow", "Opening fee", "Closing cash flow",
        "Closing fee", "Net closing CZK", "P/L", "P/L CZK", "Tax status",
      ], rows)}</details>`;
  }).join("");
}

function renderTax() {
  const original = (values) => Object.entries(values).map(([currency, value]) => signed(value, currency)).join("<br>") || "—";
  const reviews = report.incomplete ? '<p class="warning">Incomplete totals · see Sources and review</p>' : "";
  const totals = report.totals.map((row) => [
    row.asset_class, original(row.original), signed(row.czk, "CZK") + (row.pl_incomplete ? "<br><small>Incomplete</small>" : ""),
    original(row.taxable_original), signed(row.taxable_czk, "CZK") + (row.incomplete ? "<br><small>Incomplete</small>" : ""),
    amount(row.taxable_base_czk, "CZK"),
  ]);
  const shorts = report.short_flows.map((flow) => [
    flow.cash_day, escapeHtml(flow.symbol), escapeHtml(flow.account), flow.reason,
    quantities.format(flow.cash_quantity), amount(flow.cash_gross, flow.currency),
    amount(flow.cash_fee, flow.fee_currency), signed(flow.amount, flow.currency), signed(flow.czk, "CZK"),
  ]);
  return `<div class="cards">
    ${panel("Taxable profit summary", `<div class="metric">${amount(report.taxable_czk, "CZK")}</div>${reviews}`)}
    ${panel("Tax year", `<div class="metric">${report.year}</div><p class="muted">Through ${report.cutoff}</p>
      <a href="/tax.csv?${escapeHtml(query())}">Download tax CSV</a>`)}
    </div>
    ${panel("Asset class totals", table(["Asset class", "Closed P/L", "Closed P/L CZK",
      "Taxable net", "Taxable net CZK", "Taxable profit CZK"], totals))}
    ${panel("Closed positions", closedRows(report.closed))}
    ${panel("Open shorts at cutoff", positionRows(report.short_positions))}
    ${panel("Short cash flows", table(["Date", "Instrument", "Account", "Cash flow", "Quantity",
      "Gross", "Fee", "Net", "Net CZK"], shorts))}
    ${warnings(report.warnings, report.missing_rates, report.sources)}`;
}

function renderConflicts() {
  if (!report.conflicts.length) return "";
  return panel("Transaction conflicts", report.conflicts.map((item, index) => {
    const first = item.variants[0].event;
    const variants = item.variants.map((variant) => {
      const { event, files } = variant;
      const fields = Object.entries(event).filter(([, value]) => value != null && value !== "");
      return `<article><strong>${files.map(escapeHtml).join(", ")}</strong>
        <pre>${fields.map(([name, value]) => `${escapeHtml(name.replaceAll("_", " "))}  ${escapeHtml(value)}`).join("\n")}</pre>
        <button type="button" data-conflict="${index}" data-selection="${variant.id}">
          ${item.decision === variant.id ? "Selected" : "Use this record"}</button></article>`;
    }).join("");
    return `<details ${item.decision ? "" : "open"}>
      <summary>${escapeHtml(first.symbol)} · ${first.day} · ${escapeHtml(first.account)} ·
        ${item.decision === "exclude" ? "Excluded" : item.decision ? "Resolved" : "Needs review"}</summary>
      <div class="conflict-options">${variants}</div>
      <div class="actions"><button type="button" data-conflict="${index}" data-selection="exclude">Exclude all</button>
      ${item.decision ? `<button type="button" data-conflict="${index}" data-selection="">Clear decision</button>` : ""}</div>
      </details>`;
  }).join(""));
}

function renderStatements() {
  const rows = state.uploads.map((item) => [
    escapeHtml(item.filename), escapeHtml(item.broker), item.accounts.map(escapeHtml).join("<br>"),
    item.start ? `${item.start} · ${item.end}` : "Unavailable",
    item.warnings.map(escapeHtml).join("<br>") || "—",
    `<button type="button" data-remove="${item.id}">Remove</button>`,
  ]);
  const upload = `<form id="upload-form" class="stack">
    <label>Broker CSV files <input type="file" name="files" accept=".csv,text/csv" multiple required></label>
    <label>Account for files without an account ID <input name="account" list="accounts" maxlength="100" placeholder="Required for Fio files"></label>
    <datalist id="accounts">${state.accounts.map((account) => option(account.split(" / ").slice(1).join(" / "), account)).join("")}</datalist>
    <small>IB Activity Statement and Fio trade history CSV. Group files for the same Fio account in one upload.</small>
    <div><button class="primary" type="submit">Import files</button></div>
    </form>`;
  return panel("Upload statements", upload) + panel("Import history",
    table(["File", "Broker", "Accounts", "Period or activity range", "Warnings", ""], rows, "No statements uploaded.")) +
    renderConflicts();
}

function render(page) {
  markLots = [];
  if (page === "statements") {
    byId("subtitle").textContent = "Import and review your local statement history.";
    content.innerHTML = renderStatements();
  } else if (page === "tax") {
    byId("subtitle").textContent = report.year_to_date ? "Year to date" : `Calendar year ${report.year}`;
    content.innerHTML = renderTax();
  } else {
    byId("subtitle").textContent = state.uploads.length ? `Positions through ${report.current_cutoff}` : "";
    content.innerHTML = state.uploads.length ? panel("Open positions", positionRows(report.positions)) +
      warnings(report.current_warnings, report.missing_rates, report.sources) :
      '<section class="panel empty"><h2>No statements uploaded</h2><p>Upload an IB Activity Statement or Fio trade history CSV to see your positions.</p></section>';
  }
}

function fileData(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.addEventListener("load", () => resolve(reader.result.split(",", 2)[1]));
    reader.addEventListener("error", () => reject(new Error("Could not read the file")));
    reader.readAsDataURL(file);
  });
}

async function upload(event) {
  const form = event.target;
  const files = Array.from(form.elements.files.files);
  const account = form.elements.account.value;
  const uploadProfile = profile;
  const button = form.querySelector("button");
  const results = [];
  button.disabled = true;
  for (const file of files) {
    statusLine.textContent = `Importing ${file.name}…`;
    try {
      if (file.size > 20 * 1024 * 1024) throw new Error("Maximum file size is 20 MiB");
      const result = await request("/uploads", { filename: file.name, account, profile: uploadProfile, content: await fileData(file) });
      results.push(`${file.name}: ${result.saved ? "imported" : "already imported"}`);
    } catch (error) {
      results.push(`${file.name}: ${error.message}`);
    }
  }
  await refresh(results.join(" · "));
}

content.addEventListener("submit", (event) => {
  if (event.target.id !== "upload-form") return;
  event.preventDefault();
  upload(event);
});

content.addEventListener("click", async (event) => {
  const button = event.target.closest("button");
  if (!button) return;
  const { mark, remove, conflict, selection } = button.dataset;
  try {
    if (mark !== undefined) {
      markTarget = markLots[Number(mark)];
      const form = byId("mark-form");
      form.reset();
      form.querySelector(".form-error").textContent = "";
      byId("mark-instrument").textContent = `${markTarget.symbol} · ${markTarget.account} · ${markTarget.currency}`;
      const now = new Date();
      const today = new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
      form.elements.day.max = today;
      form.elements.day.value = view() === "tax" ? report.cutoff : today;
      byId("mark-dialog").showModal();
    } else if (remove && confirm("Remove this statement and rebuild the reports?")) {
      await request("/remove-upload", { id: remove });
      await refresh("Statement removed.");
    } else if (conflict !== undefined) {
      await request("/resolve", { id: report.conflicts[Number(conflict)].id, selection });
      await refresh("Conflict decision saved.");
    }
  } catch (error) {
    statusLine.textContent = error.message;
  }
});

for (const button of document.querySelectorAll("[data-close]")) {
  button.addEventListener("click", () => button.closest("dialog").close());
}

byId("new-profile").addEventListener("click", () => {
  const form = byId("profile-form");
  form.reset();
  form.querySelector(".form-error").textContent = "";
  byId("profile-dialog").showModal();
});

for (const [formId, action] of [["profile-form", "/profiles"], ["mark-form", "/mark"]]) {
  byId(formId).addEventListener("submit", async (event) => {
    event.preventDefault();
    const form = event.target;
    const errorLine = form.querySelector(".form-error");
    const button = form.querySelector(".primary");
    button.disabled = true;
    try {
      const fields = Object.fromEntries(new FormData(form));
      const result = await request(action, action === "/mark" ? { ...markTarget, ...fields } : fields);
      if (result.id) {
        profile = result.id;
        localStorage.setItem("profile", profile);
        year = undefined;
      }
      form.closest("dialog").close();
      await refresh(action === "/mark" ? "Price mark saved." : "Profile created.");
    } catch (error) {
      errorLine.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  });
}

profileSelect.addEventListener("change", () => {
  profile = Number(profileSelect.value);
  localStorage.setItem("profile", profile);
  year = undefined;
  refresh();
});
yearSelect.addEventListener("change", () => { year = Number(yearSelect.value); refresh(); });
modeSelect.addEventListener("change", () => refresh());
window.addEventListener("hashchange", () => refresh());
refresh();
