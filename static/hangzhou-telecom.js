import { readUploadHistory, saveUploadHistory, updateUploadHistory } from "./hangzhou-query-history.js?v=query-workspace";
import { fileQuery, formatHistoryTime, rememberQuery, showQuery } from "./hangzhou-telecom-workspace.js?v=query-workspace";

const byId = id => document.getElementById("hz-" + id);
const uploadForm = byId("import-form");
const uploadInput = byId("import-file");
const importTypes = byId("import-types");
const logForm = byId("batch-form");
const dialog = byId("record-dialog");
const detailFilters = [...byId("record-filters").querySelectorAll("[data-record-filter]")];
const statuses = {
  province_processing: ["省侧处理中", "pending"],
  province_failed: ["省侧失败", "failed"],
  awaiting_group: ["待集团审核", "pending"],
  group_completed: ["集团处理完成", "approved"],
  group_failed: ["集团侧失败", "failed"],
  group_passed: ["集团通过", "approved"],
  unknown: ["待核对", "unknown"],
};
const uploadStates = {
  selected: ["已选择，待提交", "unknown"],
  submitted: ["平台已受理", "approved"],
  unconfirmed: ["待核对提交结果", "pending"],
  failed: ["提交失败", "failed"],
};
let selectedUpload;
let lastFilter;
let activeBatchQuery;
let selectedBatch;
let detailPage = 1;
let detailFilter = "all";
const detailPageSize = 20;
const detailFilterLabels = { all: "全部", success: "成功", failure: "失败" };
const isFailed = record => record.status === "province_failed" || record.status === "group_failed";

function feedback(id, message, error = false) {
  const element = byId(id);
  element.textContent = message;
  element.hidden = !message;
  element.classList.toggle("is-error", error);
}

function cell(row, value, secondary) {
  const td = row.insertCell();
  if (value instanceof Node) td.append(value);
  else td.textContent = value ?? "—";
  if (value === "") td.textContent = "—";
  if (secondary) {
    const detail = document.createElement("small");
    detail.textContent = secondary;
    td.append(detail);
  }
  return td;
}

function statusCell(row, status, secondary) {
  const [label, tone] = statuses[status] || statuses.unknown;
  const tag = document.createElement("span");
  tag.className = "hz-tag " + tone;
  tag.textContent = label;
  cell(row, tag, secondary);
}

async function post(path, payload, signal, type = "realname") {
  const options = { method: "POST", body: payload, signal };
  if (!(payload instanceof FormData)) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(payload);
  }
  const route = type === "traffic" ? "/traffic/imports" : "/imports";
  const response = await fetch("/api/hangzhou-telecom" + route + path, options);
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    let message = typeof data.detail === "string" ? data.detail : "请求参数或服务响应有误。";
    if ((response.status === 404 && path !== "/download") || response.status === 405) {
      message = "本机服务尚未加载导入接口，请重启服务。";
    }
    const error = new Error(withLogNumber(message, response.headers.get("X-Request-ID")));
    error.status = response.status;
    throw error;
  }
  return response;
}

const fileStem = name => name.replace(/\.(xlsx?|zip)$/i, "");

function setUploadType() {
  const traffic = uploadForm.elements.filing_type.value === "traffic";
  uploadInput.accept = traffic ? ".xlsx,.xls" : ".xlsx,.xls,.zip";
  byId("import-hint").textContent = traffic
    ? "使用引流号码和短链模板，支持 Excel。文件上限 50 MB。"
    : "使用子端口实名模板，支持 Excel 或包含 Excel 的 ZIP。文件上限 50 MB。";
}

function applyBatchFilter(filter) {
  byId("batch-name").value = filter.file_name || "";
  byId("batch-start").value = filter.start_at?.slice(0, 10) || "";
  byId("batch-end").value = filter.end_at?.slice(0, 10) || "";
}

function openUploadedFile(name, submittedAt, type) {
  if (type === "traffic") {
    showQuery("traffic");
    byId("traffic-view").dispatchEvent(new CustomEvent("hz-lookup-file", { detail: { name, submittedAt } }));
    return;
  }
  const filter = fileQuery(fileStem(name), "", "");
  applyBatchFilter(filter);
  showQuery("batch");
  queryBatches(filter, { remember: true, lookup: { name, submittedAt } });
}

async function renderUploads() {
  const entries = await readUploadHistory();
  const body = byId("import-history-rows");
  body.replaceChildren();
  byId("import-history-table").hidden = !entries.length;
  byId("import-history-feedback").textContent = entries.length ? "" : "暂无导入文件记录。";
  for (const entry of entries) {
    const row = body.insertRow();
    cell(row, entry.fileName);
    cell(row, entry.type === "traffic" ? "引流号码和短链" : "实名报备");
    cell(row, formatHistoryTime(entry.time));
    const [label, tone] = uploadStates[entry.status] || uploadStates.unconfirmed;
    const badge = document.createElement("span");
    badge.className = "hz-tag " + tone;
    badge.textContent = label;
    cell(row, badge);
    const action = row.insertCell();
    const names = entry.excelFiles?.length ? entry.excelFiles : [entry.fileName];
    const button = document.createElement("button");
    button.type = "button";
    button.className = "btn";
    button.textContent = "查看";
    button.setAttribute("aria-label", "查看 " + entry.fileName + " 的报备结果");
    if (names.length === 1) {
      button.addEventListener("click", () => openUploadedFile(names[0], entry.submittedAt, entry.type));
    } else {
      const select = document.createElement("select");
      select.setAttribute("aria-label", "选择 " + entry.fileName + " 中的 Excel");
      for (const name of names) select.add(new Option(name));
      action.append(select);
      button.addEventListener("click", () => openUploadedFile(select.value, entry.submittedAt, entry.type));
    }
    action.classList.add("hz-import-history-action");
    action.append(button);
  }
}

function uploadStorageError() {
  byId("import-history-feedback").textContent = "浏览器无法保存或读取导入文件记录。";
}

uploadInput.addEventListener("change", () => {
  const file = uploadInput.files[0];
  const type = uploadForm.elements.filing_type.value;
  selectedUpload = file ? saveUploadHistory({ fileName: file.name, time: Date.now(), status: "selected", type }) : undefined;
  selectedUpload?.then(renderUploads).catch(uploadStorageError);
});

importTypes.addEventListener("change", () => {
  uploadInput.value = "";
  selectedUpload = undefined;
  feedback("import-feedback", "");
  setUploadType();
});
setUploadType();

function updateUpload(selection, fields) {
  selection?.then(key => updateUploadHistory(key, fields)).then(renderUploads).catch(uploadStorageError);
}

uploadForm.addEventListener("submit", async event => {
  event.preventDefault();
  const file = uploadInput.files[0];
  const submit = uploadForm.querySelector('button[type="submit"]');
  const type = uploadForm.elements.filing_type.value;
  if (!file || submit.disabled) return;
  if (type === "traffic" && !/\.xlsx?$/i.test(file.name)) {
    feedback("import-feedback", "请上传引流号码和短链的 Excel 模板文件。", true);
    return;
  }
  if (file.size > 50 * 1024 * 1024) {
    feedback("import-feedback", "上传文件不能超过 50 MB。", true);
    return;
  }
  const label = type === "traffic" ? "引流" : "实名";
  if (!window.confirm("确认将 " + file.name + " 作为" + label + "报备提交到杭州电信正式平台？")) return;
  const payload = new FormData(uploadForm);
  payload.delete("filing_type");
  const selection = selectedUpload;
  updateUpload(selection, { status: "unconfirmed" });
  submit.disabled = true;
  uploadInput.disabled = true;
  importTypes.disabled = true;
  feedback("import-feedback", "正在提交平台导入请求…");
  try {
    const response = await post("", payload, undefined, type);
    const receipt = await response.json();
    const excelFiles = type === "traffic" ? [receipt.file_name] : receipt.excel_files;
    feedback("import-feedback", withLogNumber(
      "平台已受理导入，共 " + excelFiles.length + " 个 Excel 文件。在最近导入文件中点「查看」可查询处理状态。",
      response.headers.get("X-Request-ID"),
    ));
    updateUpload(selection, { status: "submitted", excelFiles, submittedAt: receipt.submitted_at });
    uploadInput.value = "";
    selectedUpload = undefined;
  } catch (error) {
    updateUpload(selection, { status: !error.status || error.status >= 500 ? "unconfirmed" : "failed" });
    const message = error.status ? error.message : "未收到提交回执，请先查导入日志，再决定是否重新提交。";
    feedback("import-feedback", message, true);
  } finally {
    submit.disabled = false;
    uploadInput.disabled = false;
    importTypes.disabled = false;
  }
});

function countResults(batch) {
  const counts = new Map();
  for (const record of batch.records) {
    counts.set(record.status, (counts.get(record.status) || 0) + 1);
  }
  return counts;
}

function renderDetailPage(page) {
  const batchRecords = selectedBatch.records;
  const records = detailFilter === "success" ? batchRecords.filter(record => record.status === "group_passed")
    : detailFilter === "failure" ? batchRecords.filter(isFailed)
    : batchRecords;
  const pages = Math.max(1, Math.ceil(records.length / detailPageSize));
  detailPage = Math.max(1, Math.min(page, pages));
  const start = (detailPage - 1) * detailPageSize;
  const end = Math.min(start + detailPageSize, records.length);
  const table = byId("record-rows");
  table.replaceChildren();
  for (const record of records.slice(start, end)) {
    const row = table.insertRow();
    cell(row, record.row_number);
    cell(row, record.cport, record.pport);
    cell(row, record.signature);
    cell(row, record.business_type);
    cell(row, record.purpose);
    statusCell(row, record.status);
    const stage = record.status === "province_failed" ? "province" : record.status === "group_failed" ? "group" : null;
    const reason = stage ? record.failure_reason || record[stage + "_reason"] || "平台未提供具体原因" : "";
    const field = stage ? record.failure_field || record[stage + "_field"] : "";
    cell(row, reason, field ? "字段 " + field : "");
  }
  const scrollPanel = byId("record-table");
  scrollPanel.hidden = !records.length;
  scrollPanel.scrollTop = 0;
  const empty = byId("record-empty");
  empty.hidden = Boolean(records.length);
  empty.textContent = batchRecords.length ? "没有符合当前筛选的明细。" : "平台没有返回可逐条核对的明细。";
  byId("record-page-info").textContent = records.length
    ? "第 " + detailPage + " / " + pages + " 页 · " + (start + 1) + "–" + end + " 条，共 " + records.length + " 条"
    : "共 0 条";
  byId("record-prev").disabled = detailPage === 1;
  byId("record-next").disabled = detailPage === pages;
}

function batchDetails(batch) {
  selectedBatch = batch;
  byId("record-file").textContent = batch.file_name || "未命名批次";
  const counts = countResults(batch);
  const summary = Array.from(counts, ([status, count]) => (statuses[status] || statuses.unknown)[0] + " " + count + " 条");
  byId("record-summary").textContent = [batch.operated_at, ...summary].filter(Boolean).join(" · ");
  const warnings = [...batch.warnings];
  if (batch.records.length && !batch.records.some(record => "signature" in record)) {
    warnings.push("这份结果未保存签名、业务类型和具体用途。重新查询后可读取原日志中的字段。");
  }
  feedback("record-message", warnings.join("\n"), Boolean(batch.warnings.length));
  const filterCounts = {
    all: batch.records.length,
    success: counts.get("group_passed") || 0,
    failure: (counts.get("province_failed") || 0) + (counts.get("group_failed") || 0),
  };
  for (const button of detailFilters) {
    const name = button.dataset.recordFilter;
    button.textContent = detailFilterLabels[name] + " " + filterCounts[name];
    button.setAttribute("aria-pressed", String(name === "all"));
  }
  detailFilter = "all";
  dialog.toggleAttribute("data-paginated", batch.records.length > detailPageSize);
  renderDetailPage(1);
  byId("download-province").hidden = !batch.province_file;
  byId("download-group").hidden = !batch.group_file;
  byId("download-province").disabled = false;
  byId("download-group").disabled = false;
  byId("export-processed").disabled = !batch.records.length;
  dialog.showModal();
}

byId("record-prev").addEventListener("click", () => renderDetailPage(detailPage - 1));
byId("record-next").addEventListener("click", () => renderDetailPage(detailPage + 1));
for (const button of detailFilters) {
  button.addEventListener("click", () => {
    detailFilter = button.dataset.recordFilter;
    for (const filter of detailFilters) filter.setAttribute("aria-pressed", String(filter === button));
    renderDetailPage(1);
  });
}

function renderBatchResults(result, timestamp) {
  const table = byId("batch-rows");
  table.replaceChildren();
  for (const batch of result.records) {
    const row = table.insertRow();
    cell(row, batch.file_name, batch.operator);
    cell(row, batch.operated_at);
    cell(row, batch.province_status);
    cell(row, batch.group_status);
    const counts = countResults(batch);
    const failures = ["province_failed", "group_failed"].filter(status => counts.has(status))
      .map(status => statuses[status][0] + " " + counts.get(status) + " 条");
    statusCell(row, batch.status, failures.join(" · "));
    const detail = document.createElement("button");
    detail.type = "button";
    detail.className = "btn";
    detail.textContent = "查看明细";
    detail.addEventListener("click", () => batchDetails(batch));
    row.insertCell().append(detail);
  }
  const source = timestamp ? "历史结果 · " + formatHistoryTime(timestamp) + " · " : "";
  byId("batch-count").textContent = source + "第 " + result.page + " 页 · " + result.records.length + " 个批次";
  byId("batch-table").hidden = !result.records.length;
  byId("batch-prev").disabled = Boolean(timestamp) || result.page <= 1;
  byId("batch-next").disabled = Boolean(timestamp) || !result.possibly_has_more;
  byId("batch-results").hidden = false;
  feedback("batch-feedback", result.records.length ? "" : "本页暂无符合条件的子端口导入日志。");
}

function matchesFilename(batch, expectedName) {
  const name = fileStem(batch.file_name).toLowerCase();
  const expected = fileStem(expectedName).toLowerCase();
  if (name === expected) return true;
  // The carrier can append a numeric import suffix before the Excel extension.
  return name.startsWith(expected) && /^(?:_\d+)?__3$/.test(name.slice(expected.length));
}

async function queryBatches(filter, { remember = false, lookup } = {}) {
  activeBatchQuery?.abort();
  const controller = new AbortController();
  activeBatchQuery = controller;
  const submit = logForm.querySelector('button[type="submit"]');
  submit.disabled = true;
  byId("batch-results").hidden = true;
  feedback("batch-feedback", "正在查询导入日志…");
  try {
    const response = await post("/query", filter, controller.signal);
    const result = await response.json();
    if (activeBatchQuery !== controller) return;
    renderBatchResults(result);
    lastFilter = filter;
    if (remember) rememberQuery("batch", filter, result);
    if (lookup) {
      const matches = result.records.filter(batch => matchesFilename(batch, lookup.name));
      const batch = matches[0];
      const current = !lookup.submittedAt || (batch && Date.parse(batch.operated_at.replace(" ", "T") + "+08:00") >= Date.parse(lookup.submittedAt));
      if (matches.length === 1 && current && !result.possibly_has_more && !byId("query-view").hidden && !byId("batch-view").hidden
        && document.getElementById("page-hangzhou").classList.contains("active")) {
        batchDetails(batch);
      } else if (matches.length === 1 && !current && !result.possibly_has_more) {
        feedback("batch-feedback", "查到同名历史批次，本次上传仍待核对。可按操作时间查看明细。");
      } else if (result.records.length) {
        feedback("batch-feedback", "请按文件名和操作时间确认批次，再点「查看明细」。");
      } else if (!result.possibly_has_more) {
        feedback("batch-feedback", "平台暂未返回该文件的导入批次。已提交的文件可稍后重新查询。");
      }
    }
  } catch (error) {
    if (activeBatchQuery === controller) feedback("batch-feedback", error.status ? error.message : "无法查询导入日志，请检查本机服务。", true);
  } finally {
    if (activeBatchQuery === controller) {
      submit.disabled = false;
      activeBatchQuery = undefined;
    }
  }
}

byId("batch-view").addEventListener("hz-restore-query", ({ detail: entry }) => {
  activeBatchQuery?.abort();
  activeBatchQuery = undefined;
  logForm.querySelector('button[type="submit"]').disabled = false;
  applyBatchFilter(entry.filter);
  renderBatchResults(entry.result, entry.time);
});

logForm.addEventListener("submit", event => {
  event.preventDefault();
  try {
    queryBatches(fileQuery(fileStem(byId("batch-name").value.trim()), byId("batch-start").value, byId("batch-end").value), { remember: true });
  } catch (error) {
    feedback("batch-feedback", error.message, true);
  }
});

for (const [name, offset] of [["prev", -1], ["next", 1]]) {
  byId("batch-" + name).addEventListener("click", () => queryBatches({ ...lastFilter, page: lastFilter.page + offset }));
}

async function downloadBatchFile(button, path, payload, filename) {
  const batch = selectedBatch;
  button.disabled = true;
  try {
    const response = await post(path, payload);
    const url = URL.createObjectURL(await response.blob());
    const download = document.createElement("a");
    download.href = url;
    download.download = filename;
    download.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) {
    if (selectedBatch === batch) feedback("record-message", error.status ? error.message : "下载失败，请检查本机服务。", true);
  } finally {
    if (selectedBatch === batch) button.disabled = false;
  }
}

for (const stage of ["province", "group"]) {
  const button = byId("download-" + stage);
  button.addEventListener("click", () => {
    const batch = selectedBatch;
    downloadBatchFile(button, "/download", {
      file_name: batch.file_name,
      operated_at: batch.operated_at.replace(" ", "T"),
      stage,
    }, batch[stage + "_file"]);
  });
}
const exportButton = byId("export-processed");
exportButton.addEventListener("click", () => {
  const batch = selectedBatch;
  const stem = (batch.file_name || "杭州电信").replace(/\.(xls|xlsx)$/i, "");
  downloadBatchFile(exportButton, "/export", batch, stem + "_加工明细.xlsx");
});

renderUploads().catch(uploadStorageError);
