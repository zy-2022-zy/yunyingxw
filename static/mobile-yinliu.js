const byId = id => document.getElementById(id);
const api = "/api/mobile-yinliu";
const page = byId("page-mobile-yinliu");
const uploadForm = byId("my-upload-form");
const queryForm = byId("my-query-form");
const networkSelect = byId("my-network");
const openButton = byId("my-open");
const refreshButton = byId("my-refresh");
const views = [...document.querySelectorAll("#mobile-yinliu-nav [data-my-view]")];
const queryFile = byId("my-query-excel");
const manualFile = byId("my-manual-file");
const recentRows = byId("my-recent-rows");
const queryMode = byId("my-query-mode");
const queryPorts = byId("my-query-ports");
const queryStart = byId("my-query-start");
const queryEnd = byId("my-query-end");
const queryDownload = byId("my-query-download");
const taskTime = byId("my-task-time");
const rowsPerPage = 50;
let busy = false;
let authenticated = false;
let connectedNetwork = null;
let queryResult = null;
let resultPage = 0;
let recentLoad = 0;
let selectedUpload = null;

function notice(id, text, kind = "info") {
  const element = byId(id);
  element.textContent = text;
  element.className = text ? "notice show " + kind : "notice";
}

function updateControls() {
  const connected = authenticated && connectedNetwork === networkSelect.value;
  openButton.disabled = busy;
  refreshButton.disabled = busy;
  networkSelect.disabled = busy;
  queryMode.disabled = busy;
  queryStart.disabled = busy || queryMode.value !== "time";
  queryEnd.disabled = busy || queryMode.value !== "time";
  const fileMode = queryMode.value === "file";
  const choosingTask = !byId("my-task-field").hidden;
  queryFile.disabled = busy || !fileMode;
  queryFile.required = fileMode && manualFile.open && !selectedUpload;
  taskTime.disabled = busy || !fileMode || !choosingTask;
  for (const button of recentRows.querySelectorAll("button")) button.disabled = busy || !connected;
  byId("my-upload-submit").disabled = busy || !connected;
  const submit = byId("my-query-submit");
  submit.hidden = fileMode && !manualFile.open && !choosingTask;
  submit.disabled = busy || !connected;
}

function showSession(data, followBrowser) {
  authenticated = data.authenticated;
  connectedNetwork = data.network;
  if (followBrowser && data.open) networkSelect.value = connectedNetwork;
  if (!data.open) notice("my-session-notice", "请打开门户 Chrome。");
  else if (!data.authenticated) notice("my-session-notice", "请在专用 Chrome 中完成登录并选择地区账号。");
  else if (connectedNetwork !== networkSelect.value) notice("my-session-notice", "点击「打开门户 Chrome」切换访问入口。");
  else {
    const account = data.account ? "。当前账号 " + data.account : "";
    notice("my-session-notice", "自服务平台已登录" + account + "。提交或查询前请确认门户已选中目标地区。", "success");
  }
  refreshRecentImports();
}

async function request(path, options = {}) {
  const response = await fetch(api + path, {cache: "no-store", ...options});
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(typeof data.detail === "string" ? data.detail : "操作失败，请检查输入或服务日志。");
  }
  return response;
}

function jsonPost(data) {
  return {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)};
}

async function run(id, message, callback) {
  if (busy) return;
  busy = true;
  updateControls();
  notice(id, message);
  try {
    await callback();
  } catch (error) {
    notice(id, error.message, "error");
  } finally {
    busy = false;
    updateControls();
  }
}

function refresh(followBrowser = false) {
  return run("my-session-notice", "正在检查登录状态…", async () => {
    showSession(await (await request("/session")).json(), followBrowser);
  });
}

openButton.addEventListener("click", () => run("my-session-notice", "正在打开门户 Chrome…", async () => {
  const response = await request("/session", jsonPost({network: networkSelect.value}));
  showSession(await response.json(), true);
}));
refreshButton.addEventListener("click", () => refresh());
networkSelect.addEventListener("change", () => {
  updateControls();
  if (connectedNetwork !== networkSelect.value) {
    notice("my-session-notice", "点击「打开门户 Chrome」进入所选入口。");
    refreshRecentImports();
  } else {
    refresh();
  }
});

for (const button of views) {
  button.addEventListener("click", () => {
    for (const item of views) {
      const active = item === button;
      item.classList.toggle("active", active);
      if (active) item.setAttribute("aria-current", "page");
      else item.removeAttribute("aria-current");
      byId(item.getAttribute("aria-controls")).hidden = !active;
    }
    if (button.dataset.myView === "query" && queryMode.value === "file" && !busy) refreshRecentImports();
  });
}

uploadForm.addEventListener("submit", event => {
  event.preventDefault();
  const form = new FormData(uploadForm);
  if (!form.get("proof").name) form.delete("proof");
  if ([...form.values()].some(file => file.size === 0 || file.size > 50 * 1024 * 1024)) {
    notice("my-upload-notice", "请选择非空文件，每个文件最多 50 MB。", "error");
    return;
  }
  run("my-upload-notice", "正在提交报备。较大的证明 ZIP 可能需要几分钟，请保持专用 Chrome 打开…", async () => {
    const response = await request("/import", {method: "POST", body: form});
    const data = await response.json();
    const pending = data.status === "待确认";
    const next = data.history_saved ? "可从「最近 10 次上传」核对上传结果。"
      : "可手动选择原始 Excel 核对上传结果。";
    const detail = pending ? " 提交待确认。门户暂未返回回执，请稍后核对本次任务。" : " 已提交。";
    notice("my-upload-notice", data.filename + detail + next, pending ? "info" : "success");
    if (!pending) uploadForm.reset();
    if (data.history_saved) await refreshRecentImports();
  });
});

async function refreshRecentImports() {
  const load = ++recentLoad;
  const table = byId("my-recent-uploads");
  const status = byId("my-recent-status");
  table.hidden = true;
  recentRows.replaceChildren();
  status.hidden = false;
  if (!authenticated || connectedNetwork !== networkSelect.value) {
    status.textContent = "登录门户后可查看最近上传。";
    return;
  }

  status.textContent = "正在读取最近上传…";
  try {
    const {items} = await (await request("/imports")).json();
    if (load !== recentLoad) return;
    if (!items.length) {
      status.textContent = "当前账号暂无通过本工具保存的上传记录。";
      return;
    }

    for (const item of items) {
      const row = recentRows.insertRow();
      const fileCell = row.insertCell();
      fileCell.textContent = item.filename;
      if (item.status === "待确认") {
        const pending = document.createElement("span");
        pending.className = "tag orange";
        pending.textContent = "待确认";
        fileCell.append(" ", pending);
      }
      row.insertCell().textContent = new Date(item.uploaded_at).toLocaleString("zh-CN", {
        hour12: false, timeZone: "Asia/Shanghai",
      });
      const button = document.createElement("button");
      button.type = "button";
      button.className = "btn";
      button.textContent = "查询";
      button.setAttribute("aria-label", "查询 " + item.filename);
      button.addEventListener("click", () => {
        if (busy) return;
        selectedUpload = item.upload_id;
        manualFile.open = false;
        selectTasks([]);
        queryBySavedUpload();
      });
      row.insertCell().append(button);
    }
    table.hidden = false;
    status.hidden = true;
    updateControls();
  } catch (error) {
    if (load === recentLoad) status.textContent = "最近上传读取失败。" + error.message;
  }
}

function selectTasks(tasks) {
  taskTime.replaceChildren(new Option("请选择操作时间", ""));
  for (const task of tasks) {
    taskTime.add(new Option([task.time, task.status, task.total === null ? null : task.total + " 条"]
      .filter(Boolean).join(" · "), task.time));
  }
  byId("my-task-field").hidden = !tasks.length;
  taskTime.required = Boolean(tasks.length);
  updateControls();
}

function renderResultPage() {
  if (!queryResult) return;
  const {rows, audit_checked: checked, mode} = queryResult;
  const direct = mode === "port";
  const tbody = byId("my-query-rows");
  const first = resultPage * rowsPerPage;
  const content = document.createDocumentFragment();
  for (const row of rows.slice(first, first + rowsPerPage)) {
    const tr = document.createElement("tr");
    let values = row;
    if (mode !== "time") {
      const audit = row.upload_status === "上传成功" ? row.audit_status || (checked ? "未查到" : "待查询") : "—";
      values = direct ? [row.port, row.signature, row.upload_status, audit, row.audit_time, row.note]
        : [row.row, row.port, row.signature, row.upload_status, row.upload_failure, audit];
    }
    values.forEach(value => {
      tr.insertCell().textContent = value || "—";
    });
    content.append(tr);
  }
  tbody.replaceChildren(content);
  byId("my-query-pagination").hidden = rows.length <= rowsPerPage;
  byId("my-query-prev").disabled = resultPage === 0;
  byId("my-query-next").disabled = first + rowsPerPage >= rows.length;
  byId("my-query-page").textContent = "第 " + (resultPage + 1) + " 页，共 " + Math.ceil(rows.length / rowsPerPage) + " 页";
}

function renderQuery(data) {
  const task = data.task;
  const direct = data.mode === "port";
  const byTime = data.mode === "time";
  const summary = byTime ? (data.rows.length ? "查到 " + data.rows.length + " 条审核记录。" : "")
    : direct ? "已查询 " + data.port_count + " 个子端口。上传状态按成功显示。"
    : task ? [data.filename, task.status, task.time].filter(Boolean).join(" · ") : data.filename;
  const stageMessage = {
    not_found: "上传中心暂未显示这份文件，可稍后再次查询。",
    select_task: "上传中心有多个同名任务，请选择本次上传的操作时间。",
    processing: "文件仍在处理中，完成后可再次查询。",
    unknown: "门户状态暂未进入审核查询阶段，可稍后刷新。",
  }[data.stage];
  if (data.stage === "select_task") selectTasks(data.tasks);
  const detail = [stageMessage, ...data.messages].filter(Boolean);
  const range = data.audit_range ? "报备时间 " + data.audit_range.start + " 至 " + data.audit_range.end : "";
  const kind = data.stage === "mismatch" || task?.status === "处理失败" ? "error"
    : data.stage === "finished" && !detail.length ? "success" : "info";
  notice("my-query-notice", [summary, range, ...detail].filter(Boolean).join("\n"), kind);
  if (!data.rows.length) return;
  queryResult = data;
  resultPage = 0;
  const headings = byTime ? data.columns : direct ? ["子端口号", "签名", "上传状态", "审核状态", "报备时间", "备注"]
    : ["原表行号", "子端口号", "签名", "上传状态", "上传失败原因", "审核状态"];
  byId("my-query-columns").replaceChildren(...headings.map(name => {
    const heading = document.createElement("th");
    heading.scope = "col";
    heading.textContent = name;
    return heading;
  }));
  const metrics = byTime ? [] : direct ? [
    ["子端口", data.port_count],
    ["未查到", data.rows.filter(row => row.note).length],
  ] : [
    ["原表", data.rows.length],
    ["上传成功", task?.success ?? data.rows.filter(row => row.upload_status === "上传成功").length],
    ["上传失败", task?.failed ?? data.rows.filter(row => row.upload_status === "上传失败").length],
  ];
  const auditCounts = new Map();
  const auditIndex = byTime ? headings.indexOf("审核状态") : -1;
  for (const row of data.rows) {
    const audit = byTime ? row[auditIndex] : row.audit_status;
    if (audit) auditCounts.set(audit, (auditCounts.get(audit) || 0) + 1);
  }
  metrics.push(...auditCounts);
  byId("my-query-summary").replaceChildren(...metrics.map(([name, value]) => {
    const metric = document.createElement("span");
    metric.className = "mini";
    const count = document.createElement("b");
    count.textContent = value;
    metric.append(count, name);
    return metric;
  }));
  const result = byId("my-query-result");
  result.dataset.mode = data.mode || "file";
  result.hidden = false;
  renderResultPage();
}

queryFile.addEventListener("change", () => {
  selectedUpload = null;
  selectTasks([]);
  clearQueryResult();
  notice("my-query-notice", "");
});
manualFile.addEventListener("toggle", () => {
  if (manualFile.open && selectedUpload) {
    selectedUpload = null;
    selectTasks([]);
    clearQueryResult();
    notice("my-query-notice", "");
  }
  updateControls();
});
byId("my-query-prev").addEventListener("click", () => {
  resultPage -= 1;
  renderResultPage();
});
byId("my-query-next").addEventListener("click", () => {
  resultPage += 1;
  renderResultPage();
});

function setQueryMode() {
  const mode = queryMode.value;
  for (const [value, id, fields] of [
    ["file", "my-file-fields", []],
    ["port", "my-port-fields", [queryPorts]],
    ["time", "my-time-fields", [queryStart, queryEnd]],
  ]) {
    const active = mode === value;
    byId(id).hidden = !active;
    for (const field of fields) {
      field.disabled = !active;
      field.required = active;
    }
  }
  selectedUpload = null;
  selectTasks([]);
  clearQueryResult();
  notice("my-query-notice", "");
}

function queryByFile() {
  const form = new FormData(queryForm);
  const file = form.get("excel");
  if (!file.size || file.size > 50 * 1024 * 1024) {
    notice("my-query-notice", "请选择非空的原始文件，文件最多 50 MB。", "error");
    return;
  }
  queryOriginal("/query", {method: "POST", body: form});
}

function queryBySavedUpload() {
  const operationTime = taskTime.disabled ? null : taskTime.value || null;
  queryOriginal("/imports/" + encodeURIComponent(selectedUpload) + "/query", jsonPost({operation_time: operationTime}));
}

function queryOriginal(path, options) {
  run("my-query-notice", "正在查询上传任务及审核状态…", async () => {
    clearQueryResult();
    const data = await (await request(path, options)).json();
    renderQuery(data);
    if (selectedUpload && data.task && data.stage !== "mismatch") await refreshRecentImports();
  });
}

function clearQueryResult() {
  const previous = queryDownload.getAttribute("href");
  if (previous) URL.revokeObjectURL(previous);
  queryDownload.removeAttribute("href");
  queryDownload.hidden = true;
  queryResult = null;
  byId("my-query-result").hidden = true;
}

async function renderTimeQuery(response, params) {
  const type = response.headers.get("Content-Type") || "";
  let data;
  if (type.startsWith("multipart/form-data")) {
    const parts = await response.formData();
    data = JSON.parse(parts.get("preview"));
    queryDownload.href = URL.createObjectURL(parts.get("excel"));
    queryDownload.download = data.filename;
    queryDownload.hidden = false;
  } else if (type.startsWith("application/json")) {
    data = await response.json();
  } else {
    throw new Error("当前服务尚未提供日期查询列表，请重启报备程序后再试。");
  }
  const message = data.error || (data.rows.length ? "" : "所选报备日期内没有审核记录。");
  renderQuery({
    ...data, mode: "time", stage: "finished", messages: message ? [message] : [],
    audit_range: {start: params.start + " 00:00:00", end: params.end + " 23:59:59"},
  });
}

queryMode.addEventListener("change", setQueryMode);
for (const field of [queryStart, queryEnd]) {
  field.addEventListener("change", () => {
    clearQueryResult();
    notice("my-query-notice", "");
  });
}
queryForm.addEventListener("submit", event => {
  event.preventDefault();
  const mode = queryMode.value;
  if (mode === "file") {
    if (selectedUpload) queryBySavedUpload();
    else queryByFile();
    return;
  }
  const params = mode === "port" ? {ports: queryPorts.value.split(/[\s,，、;；]+/).filter(Boolean)}
    : {start: queryStart.value, end: queryEnd.value, include_preview: true};
  if (mode === "port" && !params.ports.length) {
    notice("my-query-notice", "请填写子端口号。", "error");
    return;
  }
  if (mode === "time" && (!params.start || !params.end || params.start > params.end)) {
    notice("my-query-notice", "请填写完整的报备日期范围，结束日期不能早于开始日期。", "error");
    return;
  }
  const progress = mode === "port" ? "正在逐个查询子端口审核状态…" : "正在按时间过滤审核记录并等待导出…";
  run("my-query-notice", progress, async () => {
    clearQueryResult();
    const response = await request("/direct-query", jsonPost(params));
    if (mode === "port") {
      renderQuery(await response.json());
    } else {
      await renderTimeQuery(response, params);
    }
  });
});

setQueryMode();
page.addEventListener("mobile-yinliu-tab-shown", () => refresh(true));
if (page.classList.contains("active")) refresh(true);
