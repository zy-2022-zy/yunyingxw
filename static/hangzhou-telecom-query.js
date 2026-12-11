import { formatHistoryTime, rememberQuery } from "./hangzhou-telecom-workspace.js?v=query-workspace";

const byId = name => document.getElementById("hz-live-" + name);
const form = byId("form");
const submitButton = form.querySelector('button[type="submit"]');
const previousButton = byId("prev");
const nextButton = byId("next");
let lastFilter;
let activeQuery;

function feedback(text, isError = false) {
  const message = byId("message");
  message.textContent = text;
  message.classList.toggle("is-error", isError);
  message.hidden = !text;
}

function createCell(row, title, subtitle) {
  const cell = row.insertCell();
  const label = document.createElement("strong");
  label.textContent = title || "—";
  cell.append(label);
  if (subtitle) {
    const secondary = document.createElement("small");
    secondary.textContent = subtitle;
    cell.append(secondary);
  }
}

function renderResult(result, filter, time) {
  const failures = result.kind === "failures";
  const body = byId("body");
  body.replaceChildren();
  byId("reason-head").hidden = !failures;
  for (const record of result.records) {
    const row = body.insertRow();
    createCell(row, record.cport, record.pport);
    createCell(row, record.company_name, record.signature);
    row.insertCell().textContent = record.created_at || "—";
    if (failures) row.insertCell().textContent = record.failure_reason || "平台未提供原因";
  }
  byId("table-wrap").hidden = result.records.length === 0;
  const label = failures ? "审核失败记录" : "子端口记录";
  const ports = filter.cport ? filter.pport + " / " + filter.cport : filter.pport;
  const source = time ? "历史结果 · " + formatHistoryTime(time) + " · " : "";
  byId("count").textContent = source +
    label + " · " + ports + " · 第 " + result.page + " 页 · " + result.records.length + " 条";
  previousButton.disabled = Boolean(time) || result.page <= 1;
  nextButton.disabled = Boolean(time) || !result.possibly_has_more;
  byId("results").hidden = false;
  if (!result.records.length) feedback("平台本页没有返回符合条件的记录。");
}

async function query(filter, remember = false) {
  activeQuery?.abort();
  const controller = new AbortController();
  activeQuery = controller;
  submitButton.disabled = true;
  byId("results").hidden = true;
  feedback("正在查询杭州电信平台…");
  let logId;
  try {
    const response = await fetch("/api/hangzhou-telecom/query", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(filter),
      signal: controller.signal,
    });
    logId = response.headers.get("X-Request-ID");
    if (response.status === 404 || response.status === 405) {
      throw new Error("本机服务尚未加载杭州电信查询接口，请重启服务。");
    }
    const result = await response.json().catch(() => ({}));
    if (activeQuery !== controller) return;
    if (!response.ok) {
      throw new Error(typeof result.detail === "string" ? result.detail : "查询参数有误，请检查主端口和子端口。");
    }
    feedback("");
    renderResult(result, filter);
    if (logId) feedback(withLogNumber(result.records.length ? "查询完成。" : "平台本页没有返回符合条件的记录。", logId));
    lastFilter = filter;
    if (remember) rememberQuery("live", filter, result);
  } catch (error) {
    if (activeQuery === controller) feedback(withLogNumber(error instanceof TypeError ? "无法连接本机服务，请检查服务状态。" : error.message, logId), true);
  } finally {
    if (activeQuery === controller) {
      submitButton.disabled = false;
      activeQuery = undefined;
    }
  }
}

form.addEventListener("submit", event => {
  event.preventDefault();
  const data = new FormData(form);
  query({
    kind: data.get("kind"),
    pport: data.get("pport"),
    cport: data.get("cport") || null,
    page: 1,
    rows: 10,
  }, true);
});
byId("view").addEventListener("hz-restore-query", ({ detail: entry }) => {
  activeQuery?.abort();
  activeQuery = undefined;
  submitButton.disabled = false;
  byId("kind").value = entry.filter.kind;
  byId("pport").value = entry.filter.pport;
  byId("cport").value = entry.filter.cport || "";
  feedback("");
  renderResult(entry.result, entry.filter, entry.time);
});
previousButton.addEventListener("click", () => query({ ...lastFilter, page: lastFilter.page - 1 }));
nextButton.addEventListener("click", () => query({ ...lastFilter, page: lastFilter.page + 1 }));
