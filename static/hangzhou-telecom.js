const byId = id => document.getElementById("hz-" + id);
const uploadForm = byId("report-view");
const logForm = byId("batch-form");
const dialog = byId("record-dialog");
const followButton = byId("import-follow");
const headings = {
  report: ["子端口实名报备", "上传平台模板后，在导入日志查看省侧和集团处理结果。"],
  query: ["端口导入日志", "按批次核对实名报备结果，查看失败原因和原始日志。"],
  live: ["运营商查询", "从杭州电信平台查询子端口和审核失败记录。"],
};
const statuses = {
  province_processing: ["省侧处理中", "pending"],
  province_failed: ["省侧失败", "failed"],
  awaiting_group: ["待集团审核", "pending"],
  group_completed: ["集团处理完成", "approved"],
  group_failed: ["集团失败", "failed"],
  group_passed: ["集团通过", "approved"],
  unknown: ["待核对", "unknown"],
};
let follow;
let lastFilter;
let busy = false;
let selectedBatch;

function showView(view, focus = true) {
  for (const name of Object.keys(headings)) byId(name + "-view").hidden = name !== view;
  const title = byId("title");
  [title.textContent, byId("description").textContent] = headings[view];
  for (const button of document.querySelectorAll("#hangzhou-nav [data-hz-view]")) {
    const active = button.dataset.hzView === view;
    button.classList.toggle("active", active);
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  if (focus) {
    window.scrollTo(0, 0);
    title.focus({ preventScroll: true });
  }
}

function feedback(id, message, error = false) {
  const element = byId(id);
  element.textContent = message;
  element.hidden = !message;
  element.classList.toggle("is-error", error);
}

function cell(row, value, secondary) {
  const td = row.insertCell();
  td.textContent = value || "—";
  if (secondary) {
    const detail = document.createElement("small");
    detail.textContent = secondary;
    td.append(detail);
  }
  return td;
}

function statusCell(row, status) {
  const [label, tone] = statuses[status] || statuses.unknown;
  const tag = document.createElement("span");
  tag.className = "hz-tag " + tone;
  tag.textContent = label;
  row.insertCell().append(tag);
}

async function post(path, payload) {
  const options = { method: "POST", body: payload };
  if (!(payload instanceof FormData)) {
    options.headers = { "Content-Type": "application/json" };
    options.body = JSON.stringify(payload);
  }
  const response = await fetch("/api/hangzhou-telecom/imports" + path, options);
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

function todayInChina() {
  return new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Shanghai", dateStyle: "short" }).format(new Date());
}

function proposeLookup(day, excelFiles) {
  const name = excelFiles.length === 1 ? excelFiles[0].replace(/\.(xlsx|xls)$/i, "") : "";
  follow = { day, name };
  followButton.textContent = name ? "按文件名查日志" : "查看当日导入日志";
  followButton.hidden = false;
}

uploadForm.addEventListener("submit", async event => {
  event.preventDefault();
  const file = byId("import-file").files[0];
  const submit = uploadForm.querySelector('button[type="submit"]');
  if (!file || submit.disabled) return;
  if (file.size > 50 * 1024 * 1024) {
    feedback("import-feedback", "上传文件不能超过 50 MB。", true);
    return;
  }
  if (!window.confirm("确认将 " + file.name + " 提交到杭州电信正式平台？")) return;
  submit.disabled = true;
  followButton.hidden = true;
  feedback("import-feedback", "正在提交平台导入请求…");
  try {
    const response = await post("", new FormData(uploadForm));
    const receipt = await response.json();
    feedback("import-feedback", withLogNumber(
      "平台已受理导入，共 " + receipt.excel_files.length + " 个 Excel 文件。请通过导入日志核对处理结果。",
      response.headers.get("X-Request-ID"),
    ));
    proposeLookup(receipt.submitted_at.slice(0, 10), receipt.excel_files);
    uploadForm.reset();
  } catch (error) {
    if (!error.status || error.status >= 500) {
      proposeLookup(todayInChina(), /\.(xlsx|xls)$/i.test(file.name) ? [file.name] : []);
    }
    const message = error.status ? error.message : "未收到提交回执，请先查导入日志，再决定是否重新提交。";
    feedback("import-feedback", message, true);
  } finally {
    submit.disabled = false;
  }
});

followButton.addEventListener("click", () => {
  byId("batch-name").value = follow.name;
  byId("batch-start").value = follow.day;
  byId("batch-end").value = follow.day;
  showView("query");
  logForm.requestSubmit();
});

function batchDetails(batch) {
  selectedBatch = batch;
  byId("record-title").textContent = batch.file_name || "批次详情";
  const counts = new Map();
  for (const record of batch.records) {
    counts.set(record.status, (counts.get(record.status) || 0) + 1);
  }
  const summary = Array.from(counts, ([status, count]) => (statuses[status] || statuses.unknown)[0] + " " + count + " 条");
  byId("record-summary").textContent = [batch.operated_at, ...summary].filter(Boolean).join(" · ");
  feedback("record-message", batch.warnings.join("\n"), true);
  const table = byId("record-rows");
  table.replaceChildren();
  for (const record of batch.records) {
    const row = table.insertRow();
    cell(row, record.row_number);
    cell(row, record.cport, record.pport);
    statusCell(row, record.status);
    cell(row, record.province_reason, record.province_field);
    cell(row, record.group_reason, record.group_field);
  }
  byId("record-table").hidden = !batch.records.length;
  byId("record-empty").hidden = Boolean(batch.records.length);
  byId("download-province").hidden = !batch.province_file;
  byId("download-group").hidden = !batch.group_file;
  dialog.showModal();
}

async function queryBatches(filter) {
  if (busy) return;
  busy = true;
  const submit = logForm.querySelector('button[type="submit"]');
  submit.disabled = true;
  byId("batch-results").hidden = true;
  feedback("batch-feedback", "正在查询导入日志…");
  try {
    const response = await post("/query", filter);
    const result = await response.json();
    const table = byId("batch-rows");
    table.replaceChildren();
    for (const batch of result.records) {
      const row = table.insertRow();
      cell(row, batch.file_name, batch.operator);
      cell(row, batch.operated_at);
      cell(row, batch.province_status);
      cell(row, batch.group_status);
      statusCell(row, batch.status);
      const detail = document.createElement("button");
      detail.type = "button";
      detail.className = "btn";
      detail.textContent = "查看明细";
      detail.addEventListener("click", () => batchDetails(batch));
      row.insertCell().append(detail);
    }
    byId("batch-count").textContent = "第 " + result.page + " 页 · " + result.records.length + " 个批次";
    byId("batch-table").hidden = !result.records.length;
    byId("batch-prev").disabled = result.page <= 1;
    byId("batch-next").disabled = !result.possibly_has_more;
    byId("batch-results").hidden = false;
    feedback("batch-feedback", result.records.length ? "" : "平台本页暂无符合条件的导入日志。");
    lastFilter = filter;
  } catch (error) {
    feedback("batch-feedback", error.status ? error.message : "无法查询导入日志，请检查本机服务。", true);
  } finally {
    submit.disabled = false;
    busy = false;
  }
}

logForm.addEventListener("submit", event => {
  event.preventDefault();
  const start = byId("batch-start").value;
  const end = byId("batch-end").value;
  if (Boolean(start) !== Boolean(end) || (start && end < start)) {
    feedback("batch-feedback", "请填写完整的操作日期，结束日期不能早于开始日期。", true);
    return;
  }
  queryBatches({
    file_name: byId("batch-name").value.trim() || null,
    start_at: start ? start + "T00:00:00" : null,
    end_at: end ? end + "T23:59:59" : null,
    page: 1,
    rows: 10,
  });
});

for (const [name, offset] of [["prev", -1], ["next", 1]]) {
  byId("batch-" + name).addEventListener("click", () => queryBatches({ ...lastFilter, page: lastFilter.page + offset }));
}

for (const stage of ["province", "group"]) {
  const button = byId("download-" + stage);
  button.addEventListener("click", async () => {
    const batch = selectedBatch;
    button.disabled = true;
    try {
      const response = await post("/download", {
        file_name: batch.file_name,
        operated_at: batch.operated_at.replace(" ", "T"),
        stage,
      });
      const url = URL.createObjectURL(await response.blob());
      const download = document.createElement("a");
      download.href = url;
      download.download = batch[stage + "_file"];
      download.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error) {
      if (selectedBatch === batch) feedback("record-message", error.status ? error.message : "下载失败，请检查本机服务。", true);
    } finally {
      button.disabled = false;
    }
  });
}

for (const button of document.querySelectorAll("#hangzhou-nav [data-hz-view]")) {
  button.addEventListener("click", () => showView(button.dataset.hzView));
}

const today = todayInChina();
byId("batch-start").value = today;
byId("batch-end").value = today;
showView("report", false);
