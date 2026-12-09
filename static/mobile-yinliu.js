import {saveWorkbenchDownload} from "/local-storage.js";

const byId = id => document.getElementById(id);
const api = "/api/mobile-yinliu";
const page = byId("page-mobile-yinliu");
const uploadForm = byId("my-upload-form");
const queryForm = byId("my-query-form");
const networkSelect = byId("my-network");
const workspaceSelect = byId("my-workspace");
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
const historyRows = byId("my-query-history-rows");
const statusFilters = [...document.querySelectorAll("#my-query-result [data-my-audit-filter]")];
const auditTones = new Map([["已生效", "green"], ["已驳回", "red"], ["待审核", "orange"]]);
const selectedStatuses = new Set();
const rowsPerPage = 50;
let busy = false;
let authenticated = false;
let connectedNetwork = null;
let activeAccount = "";
let queryResult = null;
let resultPage = 0;
let recentLoad = 0;
let historyLoad = 0;

function notice(id, text, kind = "info") {
  const element = byId(id);
  element.textContent = text;
  element.className = text ? "notice show " + kind : "notice";
}

function isConnected() {
  return authenticated && activeAccount && connectedNetwork === networkSelect.value;
}

function updateControls() {
  const connected = isConnected();
  openButton.disabled = busy;
  refreshButton.disabled = busy;
  networkSelect.disabled = busy;
  workspaceSelect.disabled = busy || !connected || workspaceSelect.options.length < 2;
  queryMode.disabled = busy;
  queryStart.disabled = busy || queryMode.value !== "time";
  queryEnd.disabled = busy || queryMode.value !== "time";
  queryPorts.disabled = busy || queryMode.value !== "port";
  const fileMode = queryMode.value === "file";
  queryFile.disabled = busy || !fileMode;
  queryFile.required = fileMode && manualFile.open;
  for (const button of recentRows.querySelectorAll("button")) button.disabled = busy || !connected;
  for (const button of historyRows.querySelectorAll("button")) button.disabled = busy || !connected;
  queryDownload.disabled = busy || !connected || !queryResult?.query_id;
  for (const button of statusFilters) button.disabled = busy;
  byId("my-upload-submit").disabled = busy || !connected;
  const submit = byId("my-query-submit");
  submit.hidden = fileMode && !manualFile.open;
  submit.disabled = busy || !connected;
}

async function showSession(data, followBrowser) {
  const changed = connectedNetwork !== data.network || activeAccount !== data.account;
  authenticated = data.authenticated;
  connectedNetwork = data.network;
  activeAccount = data.account || "";
  if (followBrowser && data.open) networkSelect.value = connectedNetwork;
  const options = (data.workspaces || []).slice();
  if (activeAccount && !options.includes(activeAccount)) options.unshift(activeAccount);
  workspaceSelect.replaceChildren(...(activeAccount ? [] : [new Option("请先登录门户", "")]),
    ...options.map(account => new Option(account, account)));
  workspaceSelect.value = activeAccount;
  if (changed) {
    uploadForm.reset();
    queryFile.value = "";
    queryPorts.value = "";
    queryStart.value = "";
    queryEnd.value = "";
    clearQueryResult();
    notice("my-upload-notice", "");
    notice("my-query-notice", "");
  }
  if (!data.open) notice("my-session-notice", "请打开门户 Chrome。");
  else if (!data.authenticated) notice("my-session-notice", "请在专用 Chrome 中完成登录。");
  else if (connectedNetwork !== networkSelect.value) notice("my-session-notice", "点击「打开门户 Chrome」切换访问入口。");
  else {
    const account = data.account ? "。当前报备公司 " + data.account : "";
    notice("my-session-notice", "自服务平台已登录" + account + "。", "success");
  }
  await refreshRecentImports();
  await refreshRecentQueries();
}

async function request(path, options = {}) {
  const response = await fetch(api + path, {cache: "no-store", ...options});
  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    const message = typeof data.detail === "string" ? data.detail : "操作失败，请检查输入或服务日志。";
    throw new Error(withLogNumber(message, response.headers.get("X-Request-ID")));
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
    await showSession(await (await request("/session")).json(), followBrowser);
  });
}

openButton.addEventListener("click", () => run("my-session-notice", "正在打开门户 Chrome…", async () => {
  const response = await request("/session", jsonPost({network: networkSelect.value}));
  await showSession(await response.json(), true);
}));
refreshButton.addEventListener("click", () => refresh());
workspaceSelect.addEventListener("change", () => {
  const account = workspaceSelect.value;
  workspaceSelect.value = activeAccount;
  if (!account || account === activeAccount) return;
  run("my-session-notice", "正在切换报备公司…", async () => {
    try {
      await showSession(await (await request("/workspace", jsonPost({account}))).json());
    } catch (error) {
      const current = await request("/session").then(response => response.json()).catch(() => null);
      if (current) {
        await showSession(current);
        if (isConnected() && activeAccount === account) return;
      } else {
        authenticated = false;
        clearQueryResult();
        await refreshRecentImports();
        await refreshRecentQueries();
      }
      throw error;
    }
  });
});
networkSelect.addEventListener("change", () => {
  updateControls();
  if (connectedNetwork !== networkSelect.value) {
    notice("my-session-notice", "点击「打开门户 Chrome」进入所选入口。");
    refreshRecentImports();
    refreshRecentQueries();
    clearQueryResult();
    notice("my-query-notice", "");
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
    notice("my-upload-notice", withLogNumber(data.filename + detail + next, response.headers.get("X-Request-ID")),
      pending ? "info" : "success");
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
  if (!isConnected()) {
    status.textContent = "登录门户后可查看最近上传。";
    return;
  }

  status.textContent = "正在读取最近上传…";
  try {
    const {items} = await (await request("/imports")).json();
    if (load !== recentLoad) return;
    if (!items.length) {
      status.textContent = "当前公司暂无通过本工具保存的上传记录。";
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
        manualFile.open = false;
        queryOriginal("/imports/" + encodeURIComponent(item.upload_id) + "/query?result_view=true", {method: "POST"}, true);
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

async function refreshRecentQueries() {
  const load = ++historyLoad;
  const status = byId("my-query-history-status");
  const table = byId("my-query-history-table");
  table.hidden = true;
  historyRows.replaceChildren();
  status.hidden = false;
  if (!isConnected()) {
    status.textContent = "登录门户后可查看查询历史。";
    return;
  }

  status.textContent = "正在读取查询历史…";
  try {
    const {items} = await (await request("/query-history")).json();
    if (load !== historyLoad) return;
    if (!items.length) {
      status.textContent = "当前公司暂无查询记录。";
      return;
    }
    for (const item of items) {
      const row = historyRows.insertRow();
      const time = new Date(item.queried_at).toLocaleString("zh-CN", {hour12: false, timeZone: "Asia/Shanghai"});
      for (const value of [time, item.mode_name, item.condition, item.row_count]) row.insertCell().textContent = value;
      const button = document.createElement("button");
      button.className = "btn";
      button.type = "button";
      button.textContent = "查看结果";
      button.setAttribute("aria-label", "查看结果 " + item.condition);
      button.addEventListener("click", () => run("my-query-notice", "正在读取查询结果…", async () => {
        const response = await request("/query-history/" + encodeURIComponent(item.query_id));
        renderQuery(await response.json(), response.headers.get("X-Request-ID"), time);
        byId("my-query-result").scrollIntoView({block: "nearest"});
      }));
      row.insertCell().append(button);
    }
    table.hidden = false;
    status.hidden = true;
    updateControls();
  } catch (error) {
    if (load === historyLoad) status.textContent = "查询历史读取失败。" + error.message;
  }
}

function renderResultPage() {
  if (!queryResult) return;
  const {columns, rows} = queryResult;
  const auditIndex = columns.indexOf("审核状态");
  const filtered = selectedStatuses.size ? rows.filter(row => selectedStatuses.has(row[auditIndex])) : rows;
  const tbody = byId("my-query-rows");
  const first = resultPage * rowsPerPage;
  const content = document.createDocumentFragment();
  for (const row of filtered.slice(first, first + rowsPerPage)) {
    const tr = document.createElement("tr");
    row.forEach((value, index) => {
      const cell = tr.insertCell();
      if (index === auditIndex && auditTones.has(value)) {
        const tag = document.createElement("span");
        tag.className = "tag " + auditTones.get(value);
        tag.textContent = value;
        cell.append(tag);
        return;
      }
      switch (columns[index]) {
      case "驳回原因": cell.className = "my-rejection-reason"; break;
      case "驳回原因总结": cell.className = "my-rejection-summary"; break;
      case "报备链接":
      case "示例链接": cell.className = "my-report-link"; break;
      case "子端口号": cell.className = "my-port"; break;
      case "报备时间": cell.className = "my-report-time"; break;
      }
      cell.textContent = value || "—";
    });
    content.append(tr);
  }
  if (!filtered.length) {
    const empty = document.createElement("tr");
    const cell = empty.insertCell();
    cell.colSpan = columns.length;
    cell.className = "empty";
    cell.textContent = selectedStatuses.size ? "没有符合当前筛选的记录。" : "没有查询结果。";
    content.append(empty);
  }
  tbody.replaceChildren(content);
  byId("my-query-count").textContent = "显示 " + filtered.length + " / " + rows.length + " 条";
  byId("my-query-pagination").hidden = filtered.length <= rowsPerPage;
  byId("my-query-prev").disabled = resultPage === 0;
  byId("my-query-next").disabled = first + rowsPerPage >= filtered.length;
  byId("my-query-page").textContent = "第 " + (resultPage + 1) + " 页，共 " + Math.ceil(filtered.length / rowsPerPage) + " 页";
}

function renderQuery(data, logId, historyTime = "") {
  queryResult = data;
  resultPage = 0;
  selectedStatuses.clear();
  const condition = [data.mode_name, data.condition, historyTime].filter(Boolean).join(" · ");
  notice("my-query-notice", withLogNumber([condition, ...data.messages].join("\n"), logId));
  notice("my-query-export-notice", "");
  byId("my-query-columns").replaceChildren(...data.columns.map(name => {
    const heading = document.createElement("th");
    heading.scope = "col";
    heading.textContent = name;
    return heading;
  }));
  const statusColumn = data.columns.indexOf("审核状态");
  for (const button of statusFilters) {
    const status = button.dataset.myAuditFilter;
    const count = data.rows.filter(row => row[statusColumn] === status).length;
    button.textContent = count + " " + status;
    button.setAttribute("aria-pressed", "false");
  }
  byId("my-query-result").hidden = false;
  renderResultPage();
  updateControls();
}

for (const button of statusFilters) {
  button.addEventListener("click", () => {
    const status = button.dataset.myAuditFilter;
    if (selectedStatuses.has(status)) selectedStatuses.delete(status);
    else selectedStatuses.add(status);
    button.setAttribute("aria-pressed", String(selectedStatuses.has(status)));
    resultPage = 0;
    renderResultPage();
  });
}

queryDownload.addEventListener("click", () => run("my-query-export-notice", "正在生成 Excel…", async () => {
  const filters = new URLSearchParams();
  for (const status of selectedStatuses) filters.append("status", status);
  const response = await request("/query-history/" + encodeURIComponent(queryResult.query_id) + "/excel?" + filters);
  const disposition = response.headers.get("Content-Disposition") || "";
  const filename = disposition.match(/filename\*=UTF-8''([^;]+)/i);
  const name = filename ? decodeURIComponent(filename[1]) : "移动集团引流查询结果.xlsx";
  await saveWorkbenchDownload(await response.blob(), name, "mobile-yinliu");
  notice("my-query-export-notice", "");
}));

queryFile.addEventListener("change", () => {
  clearQueryResult();
  notice("my-query-notice", "");
});
manualFile.addEventListener("toggle", updateControls);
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
  updateControls();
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
  queryOriginal("/query?result_view=true", {method: "POST", body: form});
}

function queryOriginal(path, options, fromHistory = false) {
  run("my-query-notice", "正在查询上传任务、审核状态及驳回原因…", async () => {
    clearQueryResult();
    const response = await request(path, options);
    renderQuery(await response.json(), response.headers.get("X-Request-ID"));
    if (fromHistory) await refreshRecentImports();
    await refreshRecentQueries();
  });
}

function clearQueryResult() {
  queryResult = null;
  byId("my-query-result").hidden = true;
  updateControls();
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
    queryByFile();
    return;
  }
  const params = mode === "port" ? {ports: queryPorts.value.split(/[\s,，、;；]+/).filter(Boolean)}
    : {start: queryStart.value, end: queryEnd.value};
  if (mode === "port" && !params.ports.length) {
    notice("my-query-notice", "请填写子端口号。", "error");
    return;
  }
  if (mode === "time" && (!params.start || !params.end || params.start > params.end)) {
    notice("my-query-notice", "请填写完整的报备日期范围，结束日期不能早于开始日期。", "error");
    return;
  }
  const progress = mode === "port" ? "正在逐个查询子端口审核状态及驳回原因…"
    : "正在按时间查询审核记录、导出 Excel 并读取驳回原因…";
  run("my-query-notice", progress, async () => {
    clearQueryResult();
    const response = await request("/direct-query?result_view=true", jsonPost(params));
    renderQuery(await response.json(), response.headers.get("X-Request-ID"));
    await refreshRecentQueries();
  });
});

setQueryMode();
page.addEventListener("mobile-yinliu-tab-shown", () => refresh(true));
window.addEventListener("focus", () => {
  if (page.classList.contains("active")) refresh();
});
if (page.classList.contains("active")) refresh(true);
