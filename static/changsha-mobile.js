const byId = (id) => document.getElementById(id);
const page = byId("page-changsha");
const base = "/api/changsha-mobile";
const modeInputs = [...byId("cs-query-mode").querySelectorAll('input[name="cs-mode"]')];
const filingForm = byId("cs-filing-form");
const importForm = byId("cs-import-result-form");
const forms = [filingForm, importForm];
const actions = forms.flatMap((form) => [...form.querySelectorAll('button[type="submit"]')]);
const names = { precheck: "本地预检", filing: "报备上报", reject: "集团驳回导出", reject_list: "集团驳回查询", import_result: "导入结果" };
const historyNames = { filing: "上报", query: "集团驳回任务" };
const filingTypes = { STANDARD: "普短 / 视频短信", "5G": "5G 短信" };
const statuses = {
  running: ["执行中", "blue"], pending: ["门户处理中", "orange"], completed: ["已完成", "green"],
  portalPending: ["待同步", "orange"], portalResults: ["批量导入结果", "blue"],
  partial: ["有异常明细", "orange"], failed: ["执行失败", "red"],
  PRECHECKED: ["校验通过", "green"], VALIDATION_FAILED: ["校验失败", "red"],
  COMPLETED: ["已处理", "green"], PROCESSING: ["门户处理中", "orange"], SUBMITTED: ["已提交", "blue"],
  SKIPPED: ["已复用结果", "blue"], FAILED: ["处理失败", "red"], PENDING: ["待提交", "orange"],
  rejected: ["部分导入失败", "orange"], allRejected: ["全部导入失败", "red"],
};
const portalStatusMessages = {
  closed: "长沙门户窗口未打开。",
  checking: "正在检查长沙门户登录状态…",
  login_required: "请在打开的长沙门户窗口完成登录。",
  expired: "长沙门户登录已失效或已退出，请重新登录后继续。",
  signed_in: "长沙门户已登录，查询会复用当前窗口。",
  unknown: "暂时无法读取长沙门户的登录状态。",
};
const clock = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", dateStyle: "short", timeStyle: "short",
});

const currentJobs = {};
const connection = { ready: null, running: false };
const saving = new Set();
const historyDialog = byId("cs-history-dialog");
let historyRequest = 0;
let historySnapshot = "";
let sending = false;
let refreshId = 0;
let refreshing = false;
let view = "filing";
let queryMode = modeInputs.find(input => input.checked)?.value ?? "gateway";
let gatewayBusy = false;
let gatewayHistoryPending = false;
let gatewayHistoryReadAt = 0;
const gatewayImportCache = new Map();
let portalSessionJob;
let portalState = "checking";
let checkingPortalState = false;

function jobKey(section = view === "query" ? "reject" : view, mode = queryMode) {
  return `${section}/${mode}`;
}

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text != null) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function statusAppearance(status, portalLabel) {
  return portalLabel ? [portalLabel, portalLabel === "处理完成" ? "green" : /异常|禁止/.test(portalLabel) ? "red" : "orange"]
    : statuses[status] ?? ["未知", ""];
}

function statusTag(status, portalLabel) {
  const [label, color] = statusAppearance(status, portalLabel);
  return node("span", label, `tag ${color}`);
}

function showMessage(message, type = "info") {
  const notice = byId("cs-notice");
  notice.textContent = message;
  notice.className = `notice cs-notice ${message ? `show ${type}` : ""}`;
}

function updateButtons() {
  for (const button of actions) {
    const mode = queryMode;
    const { ready, running } = connection;
    button.disabled = ready === false || (mode === "api" && ready !== true) || running || sending || gatewayBusy;
  }
  for (const button of page.querySelectorAll("[data-cs-retry]")) {
    button.disabled = connection.ready === false || connection.running || sending;
  }
  byId("cs-open-portal").disabled = connection.ready !== true || connection.running || sending;
  for (const button of page.querySelectorAll("#gw-task-search-button, #gw-workflow-search button[type=submit], #gw-port-info button[type=submit], [data-gw-audit]")) {
    button.disabled = gatewayBusy || sending || connection.running;
  }
}

function showModeStatus() {
  const status = byId("cs-mode-status");
  const apiMode = queryMode === "api";
  const openPortal = byId("cs-open-portal");
  status.hidden = queryMode === "gateway";
  openPortal.hidden = status.hidden || !apiMode;
  openPortal.textContent = portalState === "expired" ? "重新登录长沙门户" : "打开长沙门户";
  byId("cs-failure-export-field").hidden = !apiMode;
  byId("cs-failure-export").disabled = !apiMode;
  const sessionError = portalState !== "signed_in" && portalSessionJob?.status === "failed" ? portalSessionJob.error : "";
  const sessionProgress = portalSessionJob?.status === "running" && portalState === "closed" ? portalSessionJob.message : "";
  status.classList.toggle("error", connection.ready === false || (apiMode && Boolean(sessionError || portalState === "expired")));
  status.textContent = connection.ready === false
    ? connection.error
    : connection.ready === null ? "正在检查长沙移动运行环境…"
      : queryMode === "automation" ? "登录长沙门户后，按页面流程处理。"
        : sessionError || sessionProgress || portalStatusMessages[portalState] || portalStatusMessages.unknown;
}

async function refreshPortalSession() {
  if (queryMode !== "api" || checkingPortalState) return;
  checkingPortalState = true;
  try {
    portalState = (await request("/session")).state;
  } catch {
    portalState = "unknown";
  } finally {
    checkingPortalState = false;
    showModeStatus();
  }
}

function resetHistory() {
  showHistoryFeedback("");
  showDownloadFeedback(byId("cs-history-download-feedback"), "");
  byId("cs-history").replaceChildren();
  historySnapshot = "";
}

function showView(next, focus = false) {
  if (view !== next) {
    resetHistory();
    showMessage("");
    refreshId++;
    refreshing = false;
  }
  view = next;
  const gateway = queryMode === "gateway";
  for (const input of modeInputs) input.checked = input.value === queryMode;
  byId("cs-filing").hidden = view !== "filing";
  byId("cs-query").hidden = view !== "query";
  byId("cs-gateway").hidden = !gateway;
  byId("gw-task-lookup").hidden = !gateway;
  byId("cs-gw-filing-options").hidden = !gateway;
  byId("cs-gw-filing-options").disabled = !gateway;
  byId("cs-files-hint").textContent = gateway ? "可多选 .xlsx，每个文件限 2 MB。超限文件可先本地预检拆分。"
    : "可多选同一类型的 .xlsx，单文件最大 200 MB。超出门户 5,000 条或 2 MB 自动拆分。";
  updateQueryType();
  byId("cs-history-heading").textContent = "最近 10 次" + historyNames[view];
  showModeStatus();
  updateButtons();
  if (gateway) {
    void refreshGateway();
    if (byId("gw-advanced").open) void loadGatewayEndpoints();
  }
  for (const button of document.querySelectorAll("[data-cs-view]")) {
    const current = button.dataset.csView === view;
    button.classList.toggle("active", current);
    if (current) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  const heading = byId(`cs-${view}-heading`);
  byId("crumb").textContent = heading.textContent;
  if (focus) {
    window.scrollTo(0, 0);
    heading.focus({ preventScroll: true });
  }
}

function updateQueryType() {
  const isStandard = byId("cs-query-type").value === "STANDARD";
  const gateway = queryMode === "gateway";
  const kind = byId("gw-query-kind");
  const portOption = kind.querySelector('option[value="ports"]');
  portOption.hidden = portOption.disabled = !isStandard;
  if (!isStandard && kind.value === "ports") kind.value = "imports";
  const ports = gateway && kind.value === "ports";
  const workflow = gateway && kind.value === "workflow";
  byId("gw-query-kind-field").hidden = !gateway;
  byId("gw-port-info").hidden = !ports;
  byId("cs-batch-lookup").hidden = ports;
  byId("cs-batch-lookup-title").textContent = workflow ? "上传文件查流程" : "批量导入结果";
  byId("gw-task-search").hidden = workflow;
  byId("gw-workflow-search").hidden = !workflow;
  byId("cs-import-result-form").hidden = workflow;
  byId("cs-import-failures").hidden = gateway;
  byId("cs-details-panel").hidden = view === "query";
  byId("cs-history-panel").hidden = view === "query";
}

async function request(endpoint, options, prefix = base) {
  const response = await fetch(prefix + endpoint, { cache: "no-store", ...options });
  const payload = await response.json().catch(() => null);
  if (response.ok && payload) return payload;
  throw responseError(response, payload);
}

function responseError(response, payload) {
  const detail = payload?.detail;
  if (detail && typeof detail === "object" && detail.code === "session_expired") {
    // 任何网关调用判定会话失效时，立刻刷新状态面板让「重新登录」提示出现。
    queueMicrotask(() => void refreshGateway());
  }
  const message = typeof detail === "string" ? detail : detail?.message;
  const logId = response.headers.get("X-Request-ID");
  const text = typeof message === "string" ? message : `请求失败（HTTP ${response.status}）`;
  const error = new Error(logId ? `${text}\n日志编号：${logId}` : text);
  error.status = response.status;
  error.logId = logId;
  return error;
}

function showHistoryFeedback(message, failed = false) {
  const feedback = byId("cs-history-feedback");
  feedback.hidden = !message;
  feedback.textContent = message;
  feedback.classList.toggle("error", failed);
}

function showDownloadFeedback(feedback, message, type = "info") {
  feedback.textContent = message;
  feedback.className = message ? `notice show ${type}` : "notice";
  if (!message) delete feedback.dataset.activeDownload;
}

async function saveResult(jobId, index, feedback) {
  const key = `${jobId}/${index}`;
  if (saving.has(key)) return;
  const setDisabled = (disabled) => page.querySelectorAll(`[data-download-key="${key}"]`).forEach(button => {
    button.disabled = disabled;
  });
  saving.add(key);
  setDisabled(true);
  feedback.dataset.activeDownload = key;
  showDownloadFeedback(feedback, "正在保存到本机文件…");
  try {
    const { filename } = await request(`/downloads/changsha-mobile/${key}`, { method: "POST" }, "/api/local-storage");
    if (feedback.dataset.activeDownload === key) {
      showDownloadFeedback(feedback, `已保存 ${filename}。可在「本机文件 → 打开下载目录」查看。`, "success");
    }
  } catch (error) {
    if (feedback.dataset.activeDownload === key) showDownloadFeedback(feedback, error.message, "error");
  } finally {
    saving.delete(key);
    setDisabled(false);
  }
}

function downloadButton(jobId, file, index, feedback, text = file.label) {
  const button = node("button", text, "btn");
  button.type = "button";
  button.title = "保存 " + file.label + " 到本机文件";
  if (text !== file.label) button.setAttribute("aria-label", text + " " + file.label);
  button.dataset.downloadKey = `${jobId}/${index}`;
  button.disabled = saving.has(button.dataset.downloadKey);
  button.addEventListener("click", () => saveResult(jobId, index, feedback));
  return button;
}

function renderHistory(jobs) {
  const snapshot = JSON.stringify(jobs);
  if (historySnapshot === snapshot) return;
  historySnapshot = snapshot;
  const container = byId("cs-history");
  if (!jobs.length) {
    container.replaceChildren(node("div", `暂无${historyNames[view]}记录。`, "empty"));
    return;
  }
  const wrapper = node("div", null, "table-wrap");
  wrapper.tabIndex = 0;
  wrapper.setAttribute("role", "region");
  wrapper.setAttribute("aria-labelledby", "cs-history-heading");
  const table = node("table");
  const header = table.createTHead().insertRow();
  const columns = view === "filing" ? ["报备文件", "报备类型", "上报时间", "状态", "导入成功 / 失败", "操作"]
    : ["查询条件", "查询时间", "状态", "结果条数", "操作"];
  for (const text of columns) {
    const column = node("th", text);
    column.scope = "col";
    header.append(column);
  }
  const body = table.createTBody();
  for (const job of jobs) {
    const tr = body.insertRow();
    const description = job.kind === "filing"
      ? (job.files[0] ?? "—") + (job.files.length > 1 ? ` 等 ${job.files.length} 个文件` : "")
      : job.start ? `${job.start} 至 ${job.end}` : job.batchId ?? "批次续查";
    const descriptionCell = tr.insertCell();
    descriptionCell.textContent = description;
    if (job.gatewayReceipt && job.request_id) descriptionCell.append(node("div", `日志编号：${job.request_id}`, "cs-help"));
    if (view === "filing") tr.insertCell().textContent = filingTypes[job.filingType] ?? "—";
    tr.insertCell().textContent = clock.format(new Date(job.created_at));
    tr.insertCell().append(statusTag(job.status, job.portalLabel));
    tr.insertCell().textContent = job.kind === "filing" ? counts(job.filingSummary)
      : job.kind === "import_result" ? counts(job.importResult) : job.queryTotal ?? job.summary?.actualRows ?? "—";
    const button = node("button", "查看详情", "btn");
    button.type = "button";
    button.setAttribute("aria-label", `查看${names[job.kind]} ${description} ${clock.format(new Date(job.created_at))}`);
    if (!job.gatewayReceipt) button.setAttribute("aria-haspopup", "dialog");
    button.dataset.jobId = job.id;
    button.addEventListener("click", () => job.gatewayReceipt
      ? lookupBatch(job.batchId, job.filingType) : openHistory(job));
    const controls = node("div", null, "cs-history-actions");
    controls.append(button);
    if (job.gatewayReceipt && job.filingType === "STANDARD" && job.portalLabel === "处理完成" && job.filingSummary?.succeeded > 0) {
      controls.append(filingRejectButton(job.batchId));
    }
    const files = job.artifacts ?? [];
    const feedback = byId("cs-history-download-feedback");
    if (files.length === 1) controls.append(downloadButton(job.id, files[0], 0, feedback, "下载结果"));
    if (files.length > 1) {
      const options = node("details");
      const list = node("div", null, "cs-download-options");
      list.append(...files.map((file, index) => downloadButton(job.id, file, index, feedback)));
      options.append(node("summary", "下载结果", "btn"), list);
      controls.append(options);
    }
    tr.insertCell().append(controls);
  }
  wrapper.append(table);
  const focused = document.activeElement?.dataset.jobId;
  container.replaceChildren(wrapper);
  if (focused) container.querySelector(`[data-job-id="${focused}"]`)?.focus({ preventScroll: true });
}

function counts(row) {
  return row?.succeeded == null && row?.failed == null ? "—" : `${row.succeeded ?? "—"} / ${row.failed ?? "—"}`;
}

function detailSummary(job) {
  const summary = [];
  if (job.status === "running") summary.push(job.message || "正在启动任务。");
  const start = job.range?.start ?? job.start;
  const end = job.range?.end ?? job.end;
  if (start) {
    const dateLabel = job.queryBasis === "created" || job.portType === "5g" ? "门户创建时间"
      : job.kind === "reject" ? "原查询日期" : "驳回时间";
    summary.push(`${dateLabel} ${start} 至 ${end}`);
  }
  if (job.filingType) summary.push(`报备类型 ${filingTypes[job.filingType] ?? "—"}`);
  if (job.batchId) summary.push(`${job.kind === "filing" ? "本地批次" : "门户批次号"} ${job.batchId}`);
  if (job.importResult) {
    const result = job.importResult;
    summary.push(`${result.taskName} · ${result.status} · 共 ${result.total ?? "—"} 条，导入成功 ${result.succeeded ?? "—"} 条，导入失败 ${result.failed ?? "—"} 条。`);
  }
  if (job.failureExportBatchId) summary.push(`失败明细导出批次号 ${job.failureExportBatchId}`);
  if (job.rejectPage) {
    const result = job.rejectPage;
    if (result.page) summary.push(`门户报告共 ${result.total} 条，第 ${result.page} 页，当前页 ${result.records.length} 条。`);
    else if (result.reportedTotal != null && result.reportedTotal !== result.records.length) {
      summary.push(`门户报告总数 ${result.reportedTotal} 条，实际取回 ${result.records.length} 条。`);
    } else summary.push(`已取回 ${result.records.length} 条集团驳回记录。`);
  }
  if (job.summary) summary.push(`共 ${job.summary.actualRows} 条，工作表「${job.summary.sheet}」。`);
  if (job.passed != null) summary.push(`共 ${job.total} 个文件，校验通过 ${job.passed} 个，失败 ${job.failed} 个。`);
  if (job.completed != null) summary.push(`共 ${job.total} 个文件，已处理 ${job.completed} 个，复用 ${job.skipped} 个，处理失败 ${job.failed} 个。`);
  if (job.filingSummary) summary.push(`已出结果：通过 ${job.filingSummary.succeeded} 条，导入失败 ${job.filingSummary.failed} 条。`);
  if (job.status === "pending") summary.push(job.kind === "import_result"
    ? "门户仍在处理，可按同一批次号再次查询。"
    : "门户仍在处理。可点击「继续原任务」按原批次查询。");
  if (job.error) summary.push(job.error);
  if (job.request_id) summary.push(`日志编号：${job.request_id}`);
  if (job.externalChecks?.length) summary.push(`需由门户或主数据核验：${job.externalChecks.join("；")}`);
  return summary.join("\n");
}

function createDetail(container, heading, badge, prefix = "") {
  container.append(byId("cs-job-detail-template").content.cloneNode(true));
  const part = (name) => container.querySelector(`[data-cs-part="${name}"]`);
  const downloadFeedback = part("download-feedback");
  let shownJob = "";
  let preview = null;

  function closeResult(focus = false) {
    const trigger = preview && part("rows").querySelector(`[data-result-file="${preview.index}"]`);
    preview = null;
    part("preview").hidden = true;
    if (focus) trigger?.focus({ preventScroll: true });
  }

  async function showResult(jobId, index, name, pageNumber = 1) {
    const current = { jobId, index, name, page: pageNumber };
    preview = current;
    part("preview").hidden = false;
    part("result-heading").textContent = name + " · 上报结果";
    part("result-status").textContent = "正在读取上报明细…";
    part("port-wrap").hidden = true;
    part("result-page").hidden = true;
    part("result-heading").focus();
    try {
      const result = await request(`/jobs/${jobId}/results/${index}?page=${pageNumber}`);
      if (current !== preview) return;
      part("port-rows").replaceChildren(...result.rows.map((row) => {
        const tr = node("tr");
        tr.insertCell().textContent = row.port ?? "—";
        tr.insertCell().textContent = row.signature ?? "—";
        tr.insertCell().append(node("span", row.result, row.result === "失败" ? "tag red" : "tag green"));
        tr.insertCell().textContent = row.reason ?? "—";
        return tr;
      }));
      part("port-wrap").hidden = !result.rows.length;
      part("result-page").hidden = pageNumber === 1 && !result.has_more;
      part("result-prev").disabled = pageNumber === 1;
      part("result-next").disabled = !result.has_more;
      part("result-status").textContent = result.rows.length ? `第 ${result.page} 页 · ${result.rows.length} 条` : "该页暂无记录。";
    } catch (error) {
      if (current === preview) part("result-status").textContent = error.message;
    }
  }

  function clear() {
    shownJob = "";
    badge.hidden = true;
    container.hidden = true;
    closeResult();
    showDownloadFeedback(downloadFeedback, "");
  }

  function render(job) {
    if (shownJob !== job.id) clear();
    shownJob = job.id;
    container.hidden = false;
    heading.textContent = prefix + names[job.kind] + "详情";
    const [label, color] = statusAppearance(job.status, job.portalLabel);
    badge.hidden = job.status === "portalResults" && !job.portalLabel;
    badge.textContent = label;
    badge.className = `tag ${color}`;
    const message = detailSummary(job);
    if (part("summary").textContent !== message) part("summary").textContent = message;
    const rejectPage = job.rejectPage;
    const rejectWrap = part("reject-wrap");
    rejectWrap.hidden = !rejectPage?.records.length;
    if (rejectPage?.records.length) {
      const table = node("table");
      const header = table.createTHead().insertRow();
      header.append(...rejectPage.columns.map(column => node("th", column)));
      const body = table.createTBody();
      for (const record of rejectPage.records) {
        body.insertRow().append(...rejectPage.columns.map(column => node("td", record[column])));
      }
      rejectWrap.replaceChildren(table);
    }
    part("rows-wrap").hidden = !job.rows?.length;
    part("rows").replaceChildren(...(job.rows ?? []).map((row) => {
      const tr = node("tr");
      tr.insertCell().textContent = row.name;
      const status = row.failed > 0 && row.status === "COMPLETED"
        ? row.succeeded === 0 ? "allRejected" : "rejected" : row.status;
      tr.insertCell().append(statusTag(status, row.portalLabel));
      tr.insertCell().textContent = row.batchId ?? "—";
      tr.insertCell().textContent = row.count ?? "—";
      tr.insertCell().textContent = counts(row);
      const note = tr.insertCell();
      note.textContent = row.error ?? "";
      if (row.request_id) note.append(node("div", `日志编号：${row.request_id}`, "cs-help"));
      if (!row.error && !row.request_id) note.textContent = "—";
      const action = tr.insertCell();
      if (row.resultFile != null) {
        const button = node("button", "查看上报结果", "btn");
        button.type = "button";
        button.dataset.resultFile = row.resultFile;
        button.addEventListener("click", () => showResult(job.id, row.resultFile, row.name));
        action.append(button);
      }
      if (row.batchId && job.kind === "filing") {
        const button = node("button", "查询导入结果", "btn");
        button.type = "button";
        button.addEventListener("click", () => lookupBatch(row.batchId, job.filingType));
        action.append(button);
      }
      if (job.mode === "gateway" && job.filingType === "STANDARD" && row.batchId
          && row.portalLabel === "处理完成" && row.succeeded > 0) {
        action.append(filingRejectButton(row.batchId));
      }
      return tr;
    }));
    const resultActions = (job.artifacts ?? []).map((file, index) => downloadButton(job.id, file, index, downloadFeedback));
    if (job.can_retry) {
      const retry = node("button", "继续原任务", "btn primary");
      retry.dataset.csRetry = "";
      retry.type = "button";
      retry.addEventListener("click", () => startJob(`/jobs/${job.id}/retry`, { method: "POST" }));
      resultActions.push(retry);
    }
    part("actions").replaceChildren(...resultActions);
    updateButtons();
  }

  part("result-close").addEventListener("click", () => closeResult(true));
  for (const [name, offset] of [["result-prev", -1], ["result-next", 1]]) {
    part(name).addEventListener("click", () => {
      if (preview) showResult(preview.jobId, preview.index, preview.name, preview.page + offset);
    });
  }
  return { render, clear };
}

const currentHeading = byId("cs-details-heading");
const currentDetail = createDetail(byId("cs-current-detail"), currentHeading, byId("cs-detail-status"));
const historyHeading = byId("cs-history-detail-heading");
const historyDetail = createDetail(byId("cs-history-detail"), historyHeading, byId("cs-history-detail-status"), "历史");
const batchHeading = byId("cs-batch-result-heading");
const batchDetail = createDetail(byId("cs-batch-result"), batchHeading, byId("cs-batch-result-status"));

function renderBatchLookup() {
  const job = currentJobs[jobKey("import_result")];
  batchHeading.hidden = !job;
  if (job) batchDetail.render(job);
  else batchDetail.clear();
}

function renderCurrent() {
  if (view === "query") renderBatchLookup();
  const job = currentJobs[jobKey()];
  const empty = byId("cs-current-empty");
  empty.hidden = Boolean(job);
  if (job) {
    currentDetail.render(job);
  } else {
    currentDetail.clear();
    currentHeading.textContent = (view === "query" ? "集团驳回" : names.filing) + "详情";
    empty.textContent = view === "filing" ? "本次尚未提交报备。" : "本次尚未发起查询。";
  }
}

async function openHistory(entry) {
  const token = ++historyRequest;
  const feedback = byId("cs-history-detail-feedback");
  historyDetail.clear();
  historyHeading.textContent = "历史" + names[entry.kind] + "详情";
  feedback.hidden = false;
  feedback.textContent = "正在读取任务详情…";
  if (!historyDialog.open) historyDialog.showModal();
  try {
    const job = await request(`/jobs/${entry.id}`);
    if (token !== historyRequest || !historyDialog.open) return;
    historyDetail.render(job);
    feedback.hidden = true;
  } catch (error) {
    if (token === historyRequest && historyDialog.open) feedback.textContent = error.message;
  }
}

async function refresh(manual = false) {
  const token = ++refreshId;
  const mode = queryMode;
  const key = jobKey(view, mode);
  const button = byId("cs-refresh");
  if (!manual && refreshing) showHistoryFeedback("");
  refreshing = true;
  button.disabled = manual;
  button.textContent = manual ? "刷新中…" : "刷新";
  if (manual) showHistoryFeedback("正在刷新记录…");
  void refreshPortalSession();
  try {
    const kind = view === "query" ? "import_result" : "filing";
    const { ready: available, jobs, running: active } = await request(`/jobs?kind=${kind}&mode=${mode}`);
    if (token !== refreshId) return;
    const environmentError = "长沙移动工作进程未就绪，请按项目 README 完成安装和构建。";
    if (view === "filing" && !available) showMessage(environmentError, "error");
    if (view === "filing" && available && connection.ready === false) showMessage("");
    connection.ready = available;
    connection.running = active;
    connection.error = environmentError;
    showModeStatus();
    const history = mode === "gateway" && view === "filing" ? await readGatewayHistory() : jobs;
    if (token !== refreshId) return;
    if (view === "filing") renderHistory(history);
    updateButtons();
    if (manual) showHistoryFeedback(`已刷新，共 ${history.length} 条记录。`);
    if (mode === "api" && portalSessionJob?.status === "running") {
      const pending = portalSessionJob;
      const job = await request(`/jobs/${pending.id}`);
      if (token === refreshId && portalSessionJob === pending) {
        portalSessionJob = job;
        showModeStatus();
      }
    }
    const keys = view === "query" ? [jobKey("import_result", mode)] : [key];
    for (const taskKey of keys) {
      const current = currentJobs[taskKey];
      if (current?.status !== "running") continue;
      const job = await request(`/jobs/${current.id}`);
      if (token === refreshId && currentJobs[taskKey] === current) {
        currentJobs[taskKey] = job;
        renderCurrent();
      }
    }
  } catch (error) {
    if (token === refreshId) {
      if (manual) showHistoryFeedback(error.message, true);
      else showMessage(error.message, "error");
    }
  } finally {
    if (token === refreshId) {
      refreshing = false;
      button.disabled = false;
      button.textContent = "刷新";
    }
  }
}

async function startJob(endpoint, options, prefix = base) {
  const mode = queryMode;
  if (sending || connection.running || connection.ready === false || (mode === "api" && connection.ready !== true)) return;
  const historyToken = historyDialog.open ? historyRequest : null;
  sending = true;
  updateButtons();
  showMessage("正在创建任务…");
  try {
    const job = await request(endpoint, options, prefix);
    if (job.kind === "session") {
      portalSessionJob = job;
      connection.running = job.status === "running";
      showMessage("");
      showModeStatus();
      await refresh();
      return;
    }
    const jobView = job.kind.startsWith("reject") ? "reject" : job.kind === "import_result" ? "import_result" : "filing";
    currentJobs[jobKey(jobView, job.mode || mode)] = job;
    connection.running = job.status === "running";
    showMessage("");
    if (historyDialog.open && historyToken === historyRequest) historyDialog.close();
    if ((view === "filing" ? jobView === "filing" : jobView !== "filing") && queryMode === (job.mode || mode)) renderCurrent();
    await refresh();
  } catch (error) {
    if (historyDialog.open && historyToken === historyRequest) {
      showMessage("");
      const feedback = byId("cs-history-detail-feedback");
      feedback.hidden = false;
      feedback.textContent = error.message;
    } else {
      showMessage(error.message, "error");
    }
  } finally {
    sending = false;
    updateButtons();
  }
}

filingForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const kind = event.submitter?.value || "precheck";
  const body = new FormData(filingForm);
  if (kind === "filing") {
    const fileCount = body.getAll("files").length;
    const label = filingTypes[body.get("filing_type")];
    const note = body.get("filing_type") === "5G" ? "\n变更时，门户可能同步更新同码普短真实端口。" : "";
    if (!window.confirm(`确认提交 ${fileCount} 个${label}报备文件？${note}`)) return;
  }
  if (queryMode === "gateway" && kind !== "precheck") {
    void gatewayUpload(body, kind === "filing");
    return;
  }
  body.delete("images");
  body.set("mode", queryMode);
  startJob(`/files/${kind}`, { method: "POST", body });
});

importForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const { batch_id, export_batch_id } = Object.fromEntries(new FormData(importForm));
  const download_failures = event.submitter?.value === "failures";
  if (queryMode === "gateway") {
    void gatewayAuditBatch(batch_id, byId("cs-query-type").value);
    return;
  }
  startJob("/import-result", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      batch_id, download_failures, mode: queryMode,
      export_batch_id: download_failures && queryMode === "api" ? export_batch_id?.trim() || undefined : undefined,
    }),
  });
});

byId("cs-query-type").addEventListener("change", () => {
  updateQueryType();
  clearGatewayBatchSearch();
});
byId("gw-query-kind").addEventListener("change", () => {
  clearGatewayBatchSearch();
  updateQueryType();
});

for (const button of document.querySelectorAll("[data-cs-view]")) {
  button.addEventListener("click", () => {
    if (historyDialog.open) historyDialog.close();
    showView(button.dataset.csView, true);
    renderCurrent();
    refresh();
  });
}
historyDialog.addEventListener("close", () => {
  if (historyDialog.open) return;
  historyRequest++;
  historyDetail.clear();
});
byId("cs-refresh").addEventListener("click", () => refresh(true));
byId("cs-open-portal").addEventListener("click", () => startJob("/session", { method: "POST" }));
byId("cs-query-mode").addEventListener("change", (event) => {
  if (event.target.name !== "cs-mode") return;
  queryMode = event.target.value;
  resetHistory();
  showMessage("");
  if (historyDialog.open) historyDialog.close();
  showView(view);
  renderCurrent();
  void refresh();
});
page.addEventListener("changsha-tab-shown", () => { showView(view); refresh(); });
setInterval(() => {
  if (!page.classList.contains("active") || gatewayBusy) return;
  if (queryMode === "gateway") void refreshGateway();
  const historyPoll = queryMode === "gateway" && view === "filing" && gwToken && gatewayHistoryPending
    && Date.now() - gatewayHistoryReadAt >= 12000;
  const needsPoll = historyPoll || connection.running || currentJobs[jobKey()]?.status === "running"
    || (queryMode === "api" && portalSessionJob?.status === "running");
  if (needsPoll && !sending && !refreshing) refresh();
  else if (!needsPoll) void refreshPortalSession();
}, 3000);

// ---- 接口网关：门户登录 → 平台认证 → 带 Token 调数据接口 ----
const gwBase = "/api/gateway/changsha";
let gwToken = "";
let gatewayStatusRequest = 0;

function gwHeaders(json = true) {
  return { ...(json ? { "Content-Type": "application/json" } : {}), ...(gwToken ? { Authorization: `Bearer ${gwToken}` } : {}) };
}

function gatewayNotice(id, message, type = "info") {
  const notice = byId(id);
  notice.textContent = message;
  notice.className = message ? `notice show ${type}` : "notice";
}

function setGatewayBusy(busy) {
  gatewayBusy = busy;
  byId("gw-login").disabled = busy;
  updateButtons();
}

async function checkGatewayAuthorization(headers) {
  if (!headers.Authorization) return "missing";
  try {
    await request("/endpoints", { headers }, gwBase);
    return "valid";
  } catch (error) {
    return error.status === 401 ? "invalid" : "unknown";
  }
}

async function refreshGateway() {
  const currentRequest = ++gatewayStatusRequest;
  const headers = gwHeaders();
  const box = byId("gw-status");
  const badge = byId("gw-state-badge");
  const alert = byId("gw-session-alert");
  const login = byId("gw-login");
  try {
    const state = await request("/auth/status", {}, gwBase);
    const sessionState = state.portal_session_state;
    const signedIn = sessionState === "signed_in";
    const expired = sessionState === "expired";
    const warning = state.session_warning || "";
    const authorization = signedIn ? await checkGatewayAuthorization(headers) : "missing";
    if (currentRequest !== gatewayStatusRequest || headers.Authorization !== gwHeaders().Authorization) return;
    const ready = authorization === "valid";
    login.textContent = expired ? "重新登录" : state.worker_upgrade_pending ? "连接新版门户"
      : signedIn && !ready ? "重新连接工作台" : "登录长沙门户";

    badge.textContent = signedIn
      ? (warning ? "连接待确认" : "已登录")
      : expired ? "登录已失效"
      : sessionState === "login_required" ? "待登录"
      : sessionState === "closed" ? "未打开" : "待确认登录";
    badge.className = `tag ${signedIn && !warning ? "green" : expired ? "red" : "orange"}`;
    box.textContent = state.worker_upgrade_pending ? "长沙工作进程已更新。请在新版门户窗口完成登录，当前门户窗口可继续保留。"
      : expired
      ? "门户会话暂不可用。"
      : warning && signedIn
        ? `门户连接检测暂未通过（${warning}）。可刷新状态，或重试查询。`
        : signedIn && ready
          ? "网关就绪，可以上报或查询。"
          : signedIn && authorization === "unknown" ? "门户已登录，暂时无法核验工作台授权。请刷新状态。"
          : signedIn ? "门户已登录，点击「重新连接工作台」获取当前页面的授权。"
            : sessionState === "closed" ? "点击「登录长沙门户」打开登录窗口。" : state.hint;

    if (expired || authorization === "invalid") {
      alert.hidden = false;
      alert.className = "notice show error";
      alert.textContent = authorization === "invalid"
        ? "当前页面的工作台授权已失效。请点击「重新连接工作台」后重试。"
        : "请点击「重新登录」，在长沙门户窗口完成短信验证。";
      if (byId("gw-notice").classList.contains("success")) gatewayNotice("gw-notice", "");
    } else {
      alert.hidden = true;
      alert.className = "notice";
      alert.textContent = "";
    }
    byId("gw-logout").disabled = !state.platform_token_issued;
  } catch (error) {
    if (currentRequest !== gatewayStatusRequest) return;
    badge.textContent = "状态不可用";
    badge.className = "tag red";
    box.textContent = `读取状态失败：${error.message}`;
    alert.hidden = false;
    alert.className = "notice show error";
    alert.textContent = "无法读取门户会话状态。请检查工作台服务是否运行，或点击「刷新状态」。";
  }
}

async function loadGatewayEndpoints() {
  const box = byId("gw-endpoints");
  try {
    const result = await request("/endpoints", { headers: gwHeaders() }, gwBase);
    const known = (result.known || []).map((item) => `${item.convenience ? item.convenience + " → " : ""}${item.method} ${item.path}`);
    const observed = (result.observed || []).map((item) => `${item.method} ${item.path}`);
    box.textContent = `常用接口：\n${known.join("\n")}\n\n门户页面实际调用过的接口：\n${observed.join("\n") || "暂无，可点「发现门户接口」"}`;
  } catch (error) {
    box.textContent = `接口清单需先签发 Token（${error.message}）`;
  }
}

async function gatewayLogin() {
  if (gatewayBusy) return;
  const reconnect = byId("gw-login").textContent === "重新连接工作台";
  setGatewayBusy(true);
  gatewayNotice("gw-notice", reconnect ? "正在复用门户会话，重新获取工作台授权…"
    : "请在长沙门户窗口完成登录，登录后可返回工作台操作。");
  try {
    const result = await request("/auth/login", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ wait_seconds: 660 }),
    }, gwBase);
    gwToken = result.token;
    gatewayNotice("gw-notice", "");
    if (view === "filing" && queryMode === "gateway") void refresh();
  } catch (error) {
    gatewayNotice("gw-notice", `登录失败：${error.message}`, "error");
  } finally {
    setGatewayBusy(false);
    void refreshGateway();
    if (byId("gw-advanced").open) void loadGatewayEndpoints();
  }
}

async function gatewayLogout() {
  try {
    await request("/auth/logout", { method: "POST", headers: gwHeaders() }, gwBase);
    gwToken = "";
    gatewayNotice("gw-notice", "工作台 Token 已撤销。", "success");
    if (view === "filing" && queryMode === "gateway") void refresh();
  } catch (error) {
    gatewayNotice("gw-notice", `撤销失败：${error.message}`, "error");
  }
  void refreshGateway();
}

async function gatewayDiscover() {
  gatewayNotice("gw-notice", "正在读取门户接口清单…");
  try {
    const result = await request("/discover", {
      method: "POST", headers: gwHeaders(),
      body: JSON.stringify({ hash: "#/portReport/portfolio" }),
    }, gwBase);
    const list = (result.observed || []).map((item) => `${item.method} ${item.path} [${(item.param_names || []).join(", ")}]`);
    gatewayNotice("gw-notice", `发现 ${list.length} 个门户接口，已列入清单。`, "success");
  } catch (error) {
    gatewayNotice("gw-notice", `读取失败：${error.message}`, "error");
  }
  void refreshGateway();
  void loadGatewayEndpoints();
}

async function gatewayCall() {
  const resultBox = byId("gw-result");
  const path = byId("gw-endpoint").value.trim();
  let params = {};
  try {
    const raw = byId("gw-params").value.trim();
    if (raw) params = JSON.parse(raw);
  } catch {
    gatewayNotice("gw-notice", "查询参数不是合法 JSON。", "error");
    return;
  }
  resultBox.textContent = "请求中…";
  try {
    const result = await request("/portal-request", {
      method: "POST", headers: gwHeaders(),
      body: JSON.stringify({ method: "GET", path, params }),
    }, gwBase);
    resultBox.textContent = JSON.stringify(result, null, 2);
  } catch (error) {
    resultBox.textContent = `调用失败：${error.message}`;
  }
}

async function gatewayTask(status, message, action, requireToken = true) {
  if (gatewayBusy) return;
  if (requireToken && !gwHeaders().Authorization) {
    gatewayNotice(status, `请先点击「${byId("gw-login").textContent}」。`, "error");
    return;
  }
  setGatewayBusy(true);
  gatewayNotice(status, message);
  try {
    await action();
  } catch (error) {
    const message = requireToken && error.status === 401 && error.message.includes("平台 API Token")
      ? `当前页面的工作台授权已失效，请在页面顶部重新连接工作台后重试。${error.logId ? `\n日志编号：${error.logId}` : ""}`
      : error.message;
    gatewayNotice(status, message, "error");
    if (requireToken) void refreshGateway();
  } finally {
    setGatewayBusy(false);
  }
}

function gatewayTable(columns, rows) {
  const wrapper = node("div", null, "table-wrap gw-table");
  wrapper.tabIndex = 0;
  const table = node("table");
  const header = table.createTHead().insertRow();
  for (const column of columns) {
    const cell = node("th", column);
    cell.scope = "col";
    header.append(cell);
  }
  const body = table.createTBody();
  for (const values of rows) {
    const row = body.insertRow();
    for (const value of values) {
      const cell = row.insertCell();
      if (value instanceof Node) cell.append(value);
      else cell.textContent = value ?? "—";
    }
  }
  wrapper.append(table);
  return wrapper;
}

const gatewayDetailColumns = ["子端口号", "信息报送单位", "时间", "状态", "错误原因"];

function gatewayResultTone(status) {
  if (/失败|驳回|异常结束|禁止导入/.test(status)) return "red";
  if (/成功|通过|处理完成/.test(status)) return "green";
  if (/待|处理中|上报中|排队/.test(status)) return "orange";
  return "";
}

function gatewayDetailTable(records) {
  const rows = records.map(row => {
    const tags = node("div", null, "cs-result-states");
    for (const state of row.states) tags.append(node("span", state, `tag ${gatewayResultTone(state)}`));
    const reason = row.reason ? node("span", row.reason, "cs-result-reason") : null;
    return [row.port, row.unit || null, row.time || null, tags, reason];
  });
  const table = gatewayTable(gatewayDetailColumns, rows);
  table.classList.add("cs-query-detail");
  table.querySelectorAll("tbody tr").forEach((row, index) => {
    const tones = records[index].states.map(gatewayResultTone);
    if (tones.includes("red")) row.dataset.outcome = "error";
    else if (tones.at(-1) === "green") row.dataset.outcome = "success";
  });
  return table;
}

function gatewayDetailExport(records, downloadStatus, label = "下载结果") {
  const rows = records.map(row => [row.port, row.unit || null, row.time || null, row.states.join(" → "), row.reason || null]);
  return gatewayExportButton("query_detail", rows, downloadStatus, label);
}

const portStatusFilters = {
  success: new Set(["12", "21", "40", "41", "42"]),
  rejected: new Set(["13", "30", "31", "32"]),
  pending: new Set(["10", "11"]),
};

function portStatusMatches(row, filter) {
  if (!filter) return true;
  if (Object.values(portStatusFilters).some(codes => codes.has(String(row.statusCode)))) {
    return portStatusFilters[filter].has(String(row.statusCode));
  }
  if (filter === "success") return /成功|通过/.test(row.status);
  if (filter === "rejected") return /驳回/.test(row.status);
  return row.status === "待审核" || row.status === "申诉待审核";
}

function showGatewayPortResults(results, records) {
  const pageSize = 20;
  const toolbar = node("div", null, "toolbar gw-result-actions");
  const field = node("div", null, "field");
  const label = node("label", "状态筛选");
  label.htmlFor = "gw-port-status-filter";
  const filter = node("select", null, "btn");
  filter.id = label.htmlFor;
  for (const [value, text] of [["", "全部状态"], ["success", "成功"], ["rejected", "驳回"], ["pending", "待审核"]]) {
    const option = node("option", text);
    option.value = value;
    filter.append(option);
  }
  field.append(label, filter);
  const download = node("div");
  toolbar.append(field, download);
  const downloadStatus = node("p", null, "notice");
  downloadStatus.id = "gw-port-download-status";
  downloadStatus.setAttribute("role", "status");
  const table = node("div");
  const pager = node("nav", null, "gw-port-pager");
  pager.setAttribute("aria-label", "端口查询结果分页");
  const previous = node("button", "上一页", "btn");
  const next = node("button", "下一页", "btn");
  previous.type = next.type = "button";
  const summary = node("span", null, "cs-help");
  summary.setAttribute("role", "status");
  pager.append(previous, summary, next);
  results.append(toolbar, downloadStatus, table, pager);

  let matching = records;
  let pageNumber = 1;
  function renderPage() {
    const totalPages = Math.max(1, Math.ceil(matching.length / pageSize));
    const offset = (pageNumber - 1) * pageSize;
    const last = Math.min(offset + pageSize, matching.length);
    table.replaceChildren(matching.length ? gatewayDetailTable(matching.slice(offset, last)) : node("p", "当前状态下没有匹配记录。", "empty"));
    previous.disabled = pageNumber === 1;
    next.disabled = pageNumber === totalPages;
    summary.textContent = matching.length ? `第 ${pageNumber} / ${totalPages} 页，显示 ${offset + 1}–${last} 条，共 ${matching.length} 条` : "共 0 条";
  }
  function applyFilter() {
    matching = records.filter(row => portStatusMatches(row, filter.value));
    pageNumber = 1;
    gatewayNotice(downloadStatus.id, "");
    const button = gatewayDetailExport(matching, downloadStatus.id, "导出筛选结果");
    button.disabled = !matching.length;
    download.replaceChildren(button);
    renderPage();
  }
  filter.addEventListener("change", applyFilter);
  previous.addEventListener("click", () => { pageNumber--; renderPage(); });
  next.addEventListener("click", () => { pageNumber++; renderPage(); });
  applyFilter();
}

async function gatewayAuditResult(job, progress) {
  while (job.status === "running") {
    if (job.message) progress(job.message);
    await new Promise(resolve => setTimeout(resolve, 900));
    job = await request(`/batch-audit/${job.id}`, { headers: gwHeaders() }, gwBase);
  }
  if (!job.batchAudit) {
    const error = job.error || "没有收到批次查询结果。";
    const message = error.includes("handlers[job.kind]")
      ? "当前长沙工作进程仍在运行旧版。请重载工作台服务并连接新版门户后再次查询。" : error;
    throw new Error(job.request_id ? `${message}\n日志编号：${job.request_id}` : message);
  }
  return job.batchAudit;
}

function filingRejectButton(taskId) {
  const button = node("button", "查看集团驳回原因", "btn");
  button.type = "button";
  button.dataset.gwAudit = "";
  button.setAttribute("aria-haspopup", "dialog");
  button.addEventListener("click", () => void showFilingRejectReasons(taskId));
  return button;
}

async function showFilingRejectReasons(taskId) {
  const dialog = byId("gw-filing-reject-dialog");
  const results = byId("gw-filing-reject-results");
  const status = "gw-filing-reject-status";
  if (!dialog.open) dialog.showModal();
  results.replaceChildren();
  await gatewayTask(status, "正在查找本批次的集团驳回原因…", async () => {
    const job = await request("/batch-audit", {
      method: "POST", headers: gwHeaders(), body: JSON.stringify({ task_id: taskId, view: "audit" }),
    }, gwBase);
    const batch = await gatewayAuditResult(job, note => gatewayNotice(status, note));
    if (!batch.ready) {
      gatewayNotice(status, `批次状态 ${batch.state}。`);
      return;
    }
    const rows = batch.rows.filter(row => row.statusCode === "31" || row.status === "集团驳回")
      .map(row => ({ port: row.port, unit: row.unit, time: row.updatedAt, states: [row.status], reason: row.note }));
    gatewayNotice(status, rows.length ? `查到 ${rows.length} 条集团驳回记录。` : "本批次已核对的子端口暂无集团驳回记录。");
    if (rows.length) results.replaceChildren(gatewayDetailTable(rows));
  });
}

function lookupBatch(batchId, filingType) {
  if (historyDialog.open) historyDialog.close();
  const type = byId("cs-query-type");
  if (filingTypes[filingType] && type.value !== filingType) {
    type.value = filingType;
    clearGatewayBatchSearch();
  }
  if (queryMode === "gateway") byId("gw-query-kind").value = "imports";
  showView("query", true);
  renderCurrent();
  const field = byId("cs-import-batch");
  field.value = batchId;
  field.focus();
  importForm.requestSubmit();
  if (queryMode === "gateway") void refresh();
}

async function readGatewayHistory() {
  gatewayHistoryReadAt = Date.now();
  if (!gwHeaders().Authorization) return [];
  const task = currentJobs[jobKey("filing", "gateway")];
  const files = (task?.rows ?? []).filter(row => row.batchId);
  const params = new URLSearchParams();
  for (const file of files) if (!gatewayImportCache.get(file.batchId)?.final) params.append("batch_id", file.batchId);
  const { records, summaries } = await request(`/filing-history?${params}`, { headers: gwHeaders() }, gwBase);
  for (const [batchId, summary] of Object.entries(summaries ?? {})) gatewayImportCache.set(batchId, summary);
  for (const record of records) if (record.import_result) gatewayImportCache.set(record.batch_id, record.import_result);
  const label = summary => summary?.task_status_name || (summary?.task_status ? `门户状态 ${summary.task_status}` : undefined);
  gatewayHistoryPending = [...records.map(record => record.batch_id), ...files.map(row => row.batchId)]
    .some(id => !gatewayImportCache.get(id)?.final);
  for (const file of files) {
    const summary = gatewayImportCache.get(file.batchId);
    if (summary) Object.assign(file, { portalLabel: label(summary), count: summary.total, succeeded: summary.succeeded, failed: summary.failed });
  }
  if (task?.status === "portalResults" && files.length === 1) task.portalLabel = files[0].portalLabel;
  if (files.length && files.every(row => gatewayImportCache.get(row.batchId)?.final)
      && byId("cs-notice").textContent.startsWith("正在同步")) gatewayNotice("cs-notice", "");
  if (files.length && view === "filing" && queryMode === "gateway") renderCurrent();
  return records.map(record => {
    const summary = gatewayImportCache.get(record.batch_id);
    return {
      id: record.batch_id, kind: "filing", status: "portalPending", gatewayReceipt: true, portalLabel: label(summary),
      request_id: record.request_id,
      files: [record.file_name], batchId: record.batch_id, created_at: record.submitted_at, filingSummary: summary,
      filingType: record.filing_type ?? (/5g/i.test(record.file_name) ? "5G" : "STANDARD"),
    };
  });
}
function gatewayExportButton(kind, rows, status, label) {
  const button = node("button", label, "btn");
  button.type = "button";
  button.addEventListener("click", () => void gatewayTask(status, "正在生成 Excel…", async () => {
    const response = await fetch(`${gwBase}/result-files`, {
      method: "POST", headers: gwHeaders(), body: JSON.stringify({ kind, rows }),
    });
    if (!response.ok) {
      throw responseError(response, await response.json().catch(() => null));
    }
    const name = response.headers.get("Content-Disposition")?.split("filename*=UTF-8''")[1];
    if (!name) throw new Error("工作台未返回下载文件名。");
    const { filename } = await request("/downloads/changsha-mobile", {
      method: "POST", headers: { "Content-Type": "application/octet-stream", "X-Download-Name": name },
      body: await response.blob(),
    }, "/api/local-storage");
    gatewayNotice(status, `已保存 ${filename}。可在「本机文件 → 打开下载目录」查看。`, "success");
  }));
  return button;
}

function clearGatewayBatchSearch() {
  for (const section of ["search", "audit"]) {
    const results = byId(`gw-task-${section}-results`);
    results.replaceChildren();
    results.hidden = true;
    gatewayNotice(`gw-task-${section}-status`, "");
  }
}

function currentGatewayQuery(filingType, kind) {
  return queryMode === "gateway" && byId("cs-query-type").value === filingType && byId("gw-query-kind").value === kind;
}

async function gatewaySearchTasks(name, filingType, file) {
  const kind = file ? "workflow" : "imports";
  clearGatewayBatchSearch();
  const status = "gw-task-search-status";
  let single;
  await gatewayTask(status, "正在按文件名读取门户导入任务…", async () => {
    const params = new URLSearchParams({ task_name: name, filing_type: filingType });
    const { records } = await request(`/import-batch-search?${params}`, { headers: gwHeaders() }, gwBase);
    if (!currentGatewayQuery(filingType, kind) || (file && byId("gw-workflow-file").files[0] !== file)) return;
    gatewayNotice(status, records.length ? "请选择对应的上报任务。" : "没有找到匹配的导入任务。");
    if (!records.length) return;
    const rows = records.map(task => {
      const state = task.task_status_name || (task.task_status ? `门户状态 ${task.task_status}` : "待同步");
      const button = node("button", file ? "查询此批次流程" : "查看导入结果", "btn");
      button.type = "button";
      button.dataset.gwAudit = "";
      button.addEventListener("click", () => void gatewayAuditBatch(task.task_id, filingType, file));
      return [task.task_name, task.created_at, task.task_id, state, counts(task), button];
    });
    const results = byId("gw-task-search-results");
    results.replaceChildren(gatewayTable(["任务名称", "上报时间", "门户批次号", "导入状态", "成功 / 失败", "操作"], rows));
    results.hidden = false;
    if (file && records.length === 1) single = records[0].task_id;
  });
  if (single && currentGatewayQuery(filingType, kind) && byId("gw-workflow-file").files[0] === file) {
    await gatewayAuditBatch(single, filingType, file);
  }
}

byId("gw-task-search").addEventListener("submit", event => {
  event.preventDefault();
  const name = byId("gw-task-name").value.trim();
  if (!name) {
    gatewayNotice("gw-task-search-status", "请输入报备文件名。", "error");
    return;
  }
  void gatewaySearchTasks(name, byId("cs-query-type").value);
});

byId("gw-workflow-file").addEventListener("change", clearGatewayBatchSearch);
byId("gw-workflow-search").addEventListener("submit", event => {
  event.preventDefault();
  const file = byId("gw-workflow-file").files[0];
  if (!file || !file.size || file.size > 2 * 1024 * 1024 || !/\.xlsx$/i.test(file.name)) {
    gatewayNotice("gw-task-search-status", "请选择非空且不超过 2 MB 的 .xlsx 报备文件。", "error");
    return;
  }
  void gatewaySearchTasks(file.name, byId("cs-query-type").value, file);
});

async function gatewayAuditBatch(taskId, filingType, file) {
  const status = "gw-task-audit-status";
  const results = byId("gw-task-audit-results");
  const kind = file ? "workflow" : "imports";
  await gatewayTask(status, "正在读取所选批次…", async () => {
    results.replaceChildren();
    results.hidden = true;
    byId(status).scrollIntoView({ block: "nearest" });
    let job;
    if (file) {
      const body = new FormData();
      body.set("excel", file);
      body.set("task_id", taskId);
      job = await request("/batch-audit-file", { method: "POST", headers: gwHeaders(false), body }, gwBase);
    } else {
      job = await request("/batch-audit", {
        method: "POST", headers: gwHeaders(), body: JSON.stringify({ task_id: taskId, view: "imports" }),
      }, gwBase);
    }
    const batch = await gatewayAuditResult(job, note => {
      if (currentGatewayQuery(filingType, kind)) gatewayNotice(status, note);
    });
    if (!currentGatewayQuery(filingType, kind) || (file && byId("gw-workflow-file").files[0] !== file)) return;
    const label = `${batch.name} · ${batch.createdAt || "时间未知"} · 批次 ${batch.taskId}`;
    if (!batch.ready) {
      const note = batch.terminal ? "当前批次没有可核对的逐行导入结果。" : "处理完成后可再次查询。";
      gatewayNotice(status, `${label}\n批次状态 ${batch.state}。${note}`);
      return;
    }
    const showAudit = Boolean(file) && batch.filingType !== "5G";
    const rows = batch.rows.map(row => {
      const states = [row.importResult];
      if (showAudit) states.push(row.auditResult, ...(["审核通过", "审核驳回"].includes(row.status) ? [] : [row.status]));
      return { port: row.port, unit: row.unit, time: row.importTime, states: [...new Set(states.filter(Boolean))],
        reason: row.importReason || (showAudit ? row.note : "") };
    });
    gatewayNotice(status, `${label}\n导入成功 ${batch.succeeded} 条，导入失败 ${batch.failed} 条。`, "success");
    if (!rows.length) return;
    const controls = node("div", null, "gw-actions gw-result-actions");
    const downloadStatus = node("p", null, "notice");
    downloadStatus.id = "gw-task-download-status";
    downloadStatus.setAttribute("role", "status");
    controls.append(gatewayDetailExport(rows, downloadStatus.id));
    results.append(controls, downloadStatus, gatewayDetailTable(rows));
    results.hidden = false;
  });
}

function updateGatewayPortDateFields() {
  const exactLookup = Boolean(byId("gw-real-port-no").value.trim());
  byId("gw-port-start").disabled = exactLookup;
  byId("gw-port-end").disabled = exactLookup;
}

byId("gw-real-port-no").addEventListener("input", updateGatewayPortDateFields);
updateGatewayPortDateFields();

byId("gw-port-info").addEventListener("submit", event => {
  event.preventDefault();
  const { real_port_no, start, end, port_status } = Object.fromEntries(new FormData(event.currentTarget));
  const status = "gw-port-info-status";
  if (!real_port_no && !start && !end) {
    gatewayNotice(status, "请输入子端口号或选择创建日期。", "error");
    return;
  }
  if (!real_port_no && (Boolean(start) !== Boolean(end) || (start && (start > end || start.slice(0, 7) !== end.slice(0, 7))))) {
    gatewayNotice(status, "请选择同一个月内的有效创建日期。", "error");
    return;
  }
  const results = byId("gw-port-info-results");
  void gatewayTask(status, "正在读取门户端口状态…", async () => {
    results.replaceChildren();
    results.hidden = true;
    const params = new URLSearchParams();
    if (real_port_no) params.set("real_port_no", real_port_no);
    else { params.set("start", start); params.set("end", end); }
    if (port_status) params.set("port_status", port_status);
    const { records, warning } = await request(`/port-info?${params}`, { headers: gwHeaders() }, gwBase);
    if (!currentGatewayQuery("STANDARD", "ports")) return;
    const summary = records.length ? `共查到 ${records.length} 条端口状态。` : "没有找到匹配的端口。";
    gatewayNotice(status, warning ? `${summary} ${warning}` : summary);
    if (!records.length) return;
    showGatewayPortResults(results, records.map(row => ({ ...row, states: [row.status] })));
    results.hidden = false;
  });
});

async function gatewayUpload(form, submit) {
  const files = form.getAll("files");
  const images = form.get("images");
  if (files.length > 200 || files.some(file => !file.size || file.size > 2 * 1024 * 1024)) {
    showMessage("请选择 1 到 200 个非空的 .xlsx 文件，每个文件限 2 MB。超限文件可先本地预检拆分。", "error");
    return;
  }
  if (images?.size && files.length > 1) {
    showMessage("带图片附件时请一次提交一个报备文件。", "error");
    return;
  }
  const filingType = form.get("filing_type");
  const task = { id: String(Date.now()), kind: "filing", mode: "gateway", filingType, rows: [], status: "running" };
  const key = jobKey("filing", "gateway");
  await gatewayTask("cs-notice", submit ? "正在提交报备…" : "正在验证上传…", async () => {
    currentJobs[key] = task;
    const render = () => {
      if (view === "filing" && queryMode === "gateway") renderCurrent();
    };
    let stopped = false;
    for (const [index, file] of files.entries()) {
      task.message = `正在处理第 ${index + 1} / ${files.length} 个文件。`;
      render();
      if (stopped) {
        task.rows.push({ name: file.name, status: "FAILED", error: "前一个文件未取得明确结果，本文件尚未发起请求。" });
        continue;
      }
      const body = new FormData();
      body.set("excel", file);
      body.set("filing_type", filingType);
      body.set("dry_run", String(!submit));
      if (images?.size) body.set("images", images);
      for (const flag of ["update_if_exist", "add_if_absent"]) {
        if (form.has(flag)) body.set(flag, form.get(flag));
      }
      try {
        const result = await request("/filing-files", { method: "POST", headers: gwHeaders(false), body }, gwBase);
        const accepted = submit ? result.submitted && result.batch_id : !result.submitted && result.dry_run;
        if (!accepted) throw new Error("网关回执缺少本次操作的结果，请核对门户后再试。");
        task.rows.push({
          name: file.name, batchId: result.batch_id, status: submit ? "portalPending" : "PRECHECKED",
          request_id: result.request_id,
          error: result.history_saved === false ? "未保存到历史记录，请保留门户批次号。" : undefined,
        });
      } catch (error) {
        task.rows.push({ name: file.name, status: "FAILED", error: error.message });
        stopped = [401, 403, 409].includes(error.status) || (submit && (!error.status || error.status >= 500));
      }
    }
    const succeeded = task.rows.filter(row => row.status !== "FAILED").length;
    task.status = succeeded === files.length ? (submit ? "portalResults" : "completed") : succeeded ? "partial" : "failed";
    gatewayNotice("cs-notice", submit ? (succeeded ? `正在同步 ${succeeded} 个文件的门户导入结果。` : "未取得门户导入批次。")
      : `上传验证完成，${succeeded} / ${files.length} 个文件通过。`, succeeded === files.length ? "success" : "error");
    render();
    if (stopped && queryMode === "gateway") void refreshGateway();
    if (submit && view === "filing" && queryMode === "gateway") void refresh();
  });
}

byId("gw-refresh").addEventListener("click", () => {
  void refreshGateway();
  if (byId("gw-advanced").open) void loadGatewayEndpoints();
});
byId("gw-advanced").addEventListener("toggle", () => {
  if (byId("gw-advanced").open) void loadGatewayEndpoints();
});
byId("gw-login").addEventListener("click", () => void gatewayLogin());
byId("gw-logout").addEventListener("click", () => void gatewayLogout());
byId("gw-discover").addEventListener("click", () => void gatewayDiscover());
byId("gw-call").addEventListener("click", () => void gatewayCall());
if (page.classList.contains("active")) {
  showView(view);
  renderCurrent();
  void refresh();
}
