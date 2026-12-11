import { fileQuery, formatHistoryTime, rememberQuery, showQuery } from "./hangzhou-telecom-workspace.js?v=query-workspace";

const byId = name => document.getElementById("hz-traffic-" + name);
const form = byId("form");
const submit = form.querySelector('button[type="submit"]');
const prev = byId("prev");
const next = byId("next");
const detail = byId("detail");
const refreshButton = byId("detail-refresh");
const detailDownload = byId("detail-download");
const detailPageSize = 20;
let lastFilter;
let activeQuery;
let currentDetail;
let detailPage;
let detailRequest;
let displayedResult;
let displayedTime;

function feedback(text, error = false) {
  const message = byId("message");
  message.textContent = text;
  message.classList.toggle("is-error", error);
  message.hidden = !text;
}

async function request(action, params, signal) {
  const route = action === "query" ? "/imports/query" : "/traffic/imports/" + action;
  const response = await fetch("/api/hangzhou-telecom" + route, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(params),
    signal,
  });
  if (response.ok) return response;
  const payload = await response.json().catch(() => ({}));
  throw new Error(withLogNumber(typeof payload.detail === "string" ? payload.detail : "引流批次请求失败。", response.headers.get("X-Request-ID")));
}

function batchKey(batch) {
  return { file_name: batch.file_name, operated_at: batch.operated_at.replace(" ", "T") };
}

function detailFeedback(text, error = false) {
  const message = byId("detail-feedback");
  message.textContent = text;
  message.classList.toggle("is-error", error);
  message.hidden = !text;
}

function noFailureDetails(batch) {
  if (batch.province_log_message) return batch.province_log_message;
  if (batch.has_province_log) return "省侧日志中暂无失败明细。";
  if (batch.province_status === "执行完成") return "平台未返回省侧错误文件。";
  return "暂无失败明细，可稍后刷新批次。";
}

async function download(batch, button, reportError = feedback) {
  button.disabled = true;
  try {
    const response = await request("download", batchKey(batch));
    const encodedName = response.headers.get("Content-Disposition")?.split("filename*=UTF-8''")[1];
    const link = document.createElement("a");
    link.download = encodedName ? decodeURIComponent(encodedName) : "引流处理日志.csv";
    const url = URL.createObjectURL(await response.blob());
    link.href = url;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) {
    reportError(error.message, true);
  } finally {
    button.disabled = false;
  }
}

function render(result, time) {
  displayedResult = result;
  displayedTime = time;
  const body = byId("rows");
  body.replaceChildren();
  for (const batch of result.records) {
    const row = body.insertRow();
    const file = row.insertCell();
    file.textContent = batch.file_name || "—";
    if (batch.operator) {
      const operator = document.createElement("small");
      operator.textContent = batch.operator;
      file.append(operator);
    }
    row.insertCell().textContent = batch.operated_at || "—";
    row.insertCell().textContent = batch.province_status || "待核对";
    const errors = batch.province_errors || [];
    const errorCell = row.insertCell();
    errorCell.textContent = errors.length ? `${errors.length} 条失败记录` : noFailureDetails(batch);
    if (errors.length) {
      const summary = document.createElement("small");
      summary.textContent = errors[0].reason || "平台未填写具体失败原因";
      errorCell.append(summary);
    }
    const action = row.insertCell();
    if (batch.file_name && batch.operated_at) {
      const button = document.createElement("button");
      button.className = "btn";
      button.type = "button";
      button.textContent = "查看结果";
      button.addEventListener("click", () => openDetail(batch));
      action.append(button);
    }
    if (batch.has_province_log) {
      const button = document.createElement("button");
      button.className = "btn";
      button.type = "button";
      button.textContent = "下载日志";
      button.addEventListener("click", () => download(batch, button));
      action.append(button);
    } else if (!action.hasChildNodes()) {
      action.textContent = "—";
    }
  }
  const source = time ? `历史结果 · ${formatHistoryTime(time)} · ` : "";
  byId("count").textContent = `${source}第 ${result.page} 页 · ${result.records.length} 个批次`;
  byId("table").hidden = !result.records.length;
  byId("results").hidden = false;
  prev.disabled = Boolean(time) || result.page <= 1;
  next.disabled = Boolean(time) || !result.possibly_has_more;
  feedback(result.records.length ? "" : "本页没有符合条件的引流批次。");
}

function renderDetail(page) {
  const errors = currentDetail.province_errors || [];
  const pages = Math.max(1, Math.ceil(errors.length / detailPageSize));
  detailPage = Math.max(1, Math.min(page, pages));
  const start = (detailPage - 1) * detailPageSize;
  const body = byId("detail-rows");
  body.replaceChildren();
  for (const error of errors.slice(start, start + detailPageSize)) {
    const row = body.insertRow();
    row.insertCell().textContent = error.row_number ?? "—";
    row.insertCell().textContent = [error.cport, error.pport].filter(Boolean).join(" / ") || "—";
    row.insertCell().textContent = error.field || "—";
    row.insertCell().textContent = error.reason || "平台未填写错误原因";
  }
  const wrap = byId("detail-table");
  wrap.hidden = !errors.length;
  wrap.scrollTop = 0;
  byId("detail-pager").hidden = !errors.length;
  byId("detail-count").textContent = `第 ${detailPage} / ${pages} 页 · 共 ${errors.length} 条`;
  byId("detail-prev").disabled = detailPage <= 1;
  byId("detail-next").disabled = detailPage >= pages;
}

function showDetail(batch, page) {
  currentDetail = batch;
  byId("detail-file").textContent = batch.file_name;
  byId("detail-status").textContent = ["省侧状态 " + (batch.province_status || "待核对"), batch.operated_at].filter(Boolean).join(" · ");
  const message = byId("detail-message");
  message.textContent = batch.province_errors?.length ? "" : noFailureDetails(batch);
  message.hidden = !message.textContent;
  detail.toggleAttribute("data-paginated", (batch.province_errors?.length || 0) > detailPageSize);
  detailDownload.hidden = !batch.has_province_log;
  renderDetail(page);
}

function openDetail(batch) {
  detailFeedback("");
  showDetail(batch, 1);
  if (!detail.open) detail.showModal();
}

refreshButton.addEventListener("click", async () => {
  const batch = currentDetail;
  const controller = new AbortController();
  detailRequest = controller;
  refreshButton.disabled = true;
  detailFeedback("正在查询此批次的最新省侧结果…");
  try {
    const response = await request("details", batchKey(batch), controller.signal);
    const refreshed = await response.json();
    if (detailRequest !== controller || !detail.open) return;
    showDetail(refreshed, detailPage);
    if (displayedResult && !displayedTime) {
      const records = displayedResult.records.map(item => item.file_name === batch.file_name && item.operated_at === batch.operated_at ? refreshed : item);
      render({ ...displayedResult, records });
    }
    detailFeedback("已刷新省侧结果。");
  } catch (error) {
    if (detailRequest === controller) detailFeedback(error instanceof TypeError ? "无法连接本机服务。" : error.message, true);
  } finally {
    if (detailRequest === controller) {
      refreshButton.disabled = false;
      detailRequest = undefined;
    }
  }
});

detail.addEventListener("close", () => {
  detailRequest?.abort();
  detailRequest = undefined;
  refreshButton.disabled = false;
});
detailDownload.addEventListener("click", () => download(currentDetail, detailDownload, detailFeedback));
byId("detail-review").addEventListener("click", () => {
  detail.close();
  showQuery("traffic-review");
  byId("review-heading").focus();
});

async function query(filter, { remember = false, lookup } = {}) {
  activeQuery?.abort();
  const controller = new AbortController();
  activeQuery = controller;
  submit.disabled = true;
  byId("results").hidden = true;
  feedback("正在查询引流批次…");
  try {
    const response = await request("query", { ...filter, task_type: "traffic" }, controller.signal);
    const result = await response.json();
    if (activeQuery !== controller) return;
    if (result.task_type !== "traffic") throw new Error("本机服务尚未加载按任务类型查询的接口，请使用更新后的服务。");
    lastFilter = filter;
    render(result);
    if (remember) rememberQuery("traffic", filter, result);
    if (lookup && !result.possibly_has_more && result.records.length === 1) {
      const batch = result.records[0];
      const name = lookup.name.replace(/\.xlsx?$/i, "").toLowerCase();
      const reported = batch.file_name.replace(/\.xlsx?$/i, "").toLowerCase();
      const exact = reported === name || (reported.startsWith(name) && /^(?:_\d+)?__13$/.test(reported.slice(name.length)));
      const current = !lookup.submittedAt || Date.parse(batch.operated_at.replace(" ", "T") + "+08:00") >= Date.parse(lookup.submittedAt);
      if (exact && !current) feedback("查到同名历史批次，本次上传仍待核对。请按操作时间确认批次。");
      if (exact && current && !byId("view").hidden
        && !document.getElementById("hz-query-view").hidden && document.getElementById("page-hangzhou").classList.contains("active")) {
        openDetail(batch);
      }
    } else if (lookup && !result.records.length && !result.possibly_has_more) {
      feedback("平台暂未返回该文件的引流批次。已提交的文件可稍后重新查询。");
    }
  } catch (error) {
    if (activeQuery === controller) feedback(error instanceof TypeError ? "无法连接本机服务。" : error.message, true);
  } finally {
    if (activeQuery === controller) {
      submit.disabled = false;
      activeQuery = undefined;
    }
  }
}

form.addEventListener("submit", event => {
  event.preventDefault();
  try {
    query(fileQuery(byId("name").value, byId("start").value, byId("end").value), { remember: true });
  } catch (error) {
    feedback(error.message, true);
  }
});

for (const [button, offset] of [[prev, -1], [next, 1]]) {
  button.addEventListener("click", () => query({ ...lastFilter, page: lastFilter.page + offset }));
}
byId("detail-prev").addEventListener("click", () => renderDetail(detailPage - 1));
byId("detail-next").addEventListener("click", () => renderDetail(detailPage + 1));

byId("view").addEventListener("hz-lookup-file", ({ detail: lookup }) => {
  byId("name").value = lookup.name;
  byId("start").value = "";
  byId("end").value = "";
  query(fileQuery(lookup.name, "", ""), { remember: true, lookup });
});

byId("view").addEventListener("hz-restore-query", ({ detail: entry }) => {
  activeQuery?.abort();
  activeQuery = undefined;
  submit.disabled = false;
  byId("name").value = entry.filter.file_name || "";
  byId("start").value = entry.filter.start_at?.slice(0, 10) || "";
  byId("end").value = entry.filter.end_at?.slice(0, 10) || "";
  render(entry.result, entry.time);
});
