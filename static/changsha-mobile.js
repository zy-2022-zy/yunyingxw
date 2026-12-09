const byId = (id) => document.getElementById(id);
const page = byId("page-changsha");
const base = "/api/changsha-mobile";
const forms = [byId("cs-filing-form"), byId("cs-reject-form"), byId("cs-import-result-form")];
const actions = forms.flatMap((form) => [...form.querySelectorAll('button[type="submit"]')]);
const names = { precheck: "本地预检", filing: "报备上报", reject: "集团驳回导出", reject_list: "集团驳回查询", import_result: "批次补查" };
const historyNames = { filing: "上报", reject: "驳回查询" };
const filingTypes = { STANDARD: "普短 / 视频短信", "5G": "5G 短信" };
const statuses = {
  running: ["执行中", "blue"], pending: ["门户处理中", "orange"], completed: ["已完成", "green"],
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
let queryMode = "automation";
let portalSessionJob;
let portalState = "checking";
let checkingPortalState = false;

function jobKey(section = view, mode = queryMode) {
  return `${section}/${mode}`;
}

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text != null) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function statusTag(status) {
  const [label, color] = statuses[status] ?? ["未知", ""];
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
    button.disabled = ready === false || (mode === "api" && (ready !== true || button.value === "filing")) || running || sending;
  }
  for (const button of page.querySelectorAll("[data-cs-retry]")) {
    button.disabled = connection.ready === false || connection.running || sending;
  }
  byId("cs-open-portal").disabled = connection.ready !== true || connection.running || sending;
}

function showModeStatus() {
  const status = byId("cs-mode-status");
  const apiMode = queryMode === "api";
  const openPortal = byId("cs-open-portal");
  openPortal.hidden = !apiMode;
  openPortal.textContent = portalState === "expired" ? "重新登录长沙门户" : "打开长沙门户";
  byId("cs-filing-api-help").hidden = !apiMode;
  byId("cs-failure-export-field").hidden = !apiMode;
  byId("cs-failure-export").disabled = !apiMode;
  byId("cs-failure-download").textContent = apiMode ? "生成或续查失败明细" : "查询并下载失败明细";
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
  if (view !== next) resetHistory();
  view = next;
  byId("cs-filing").hidden = view !== "filing";
  byId("cs-reject").hidden = view !== "reject";
  byId("cs-history-heading").textContent = "最近 10 次" + historyNames[view];
  showModeStatus();
  updateButtons();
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

async function request(endpoint, options, prefix = base) {
  const response = await fetch(prefix + endpoint, { cache: "no-store", ...options });
  const payload = await response.json().catch(() => null);
  if (response.ok && payload) return payload;
  const message = payload?.detail;
  const logId = response.headers.get("X-Request-ID");
  const error = typeof message === "string" ? message : `请求失败（HTTP ${response.status}）`;
  throw new Error(logId ? `${error}\n日志编号：${logId}` : error);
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
  const columns = view === "filing" ? ["报备文件", "报备类型", "上报时间", "状态", "通过 / 导入失败", "操作"]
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
    tr.insertCell().textContent = description;
    if (view === "filing") tr.insertCell().textContent = filingTypes[job.filingType] ?? "—";
    tr.insertCell().textContent = clock.format(new Date(job.created_at));
    tr.insertCell().append(statusTag(job.status));
    tr.insertCell().textContent = job.kind === "filing" ? counts(job.filingSummary)
      : job.kind === "import_result" ? counts(job.importResult) : job.queryTotal ?? job.summary?.actualRows ?? "—";
    const button = node("button", "查看详情", "btn");
    button.type = "button";
    button.setAttribute("aria-label", `查看${names[job.kind]} ${description} ${clock.format(new Date(job.created_at))}`);
    button.setAttribute("aria-haspopup", "dialog");
    button.dataset.jobId = job.id;
    button.addEventListener("click", () => openHistory(job));
    const controls = node("div", null, "cs-history-actions");
    controls.append(button);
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
    summary.push(`${result.taskName} · ${result.status} · 共 ${result.total ?? "—"} 条，通过 ${result.succeeded ?? "—"} 条，失败 ${result.failed ?? "—"} 条。`);
  }
  if (job.failureExportBatchId) summary.push(`失败明细导出批次号 ${job.failureExportBatchId}`);
  if (job.rejectPage) {
    const result = job.rejectPage;
    summary.push(`门户共 ${result.total} 条，第 ${result.page} 页，当前页 ${result.records.length} 条。`);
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
    const [label, color] = statuses[job.status] ?? ["未知", ""];
    badge.hidden = false;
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
      tr.insertCell().append(statusTag(status));
      tr.insertCell().textContent = row.batchId ?? "—";
      tr.insertCell().textContent = row.count ?? "—";
      tr.insertCell().textContent = counts(row);
      tr.insertCell().textContent = row.error ?? "—";
      const action = tr.insertCell();
      if (row.resultFile != null) {
        const button = node("button", "查看上报结果", "btn");
        button.type = "button";
        button.dataset.resultFile = row.resultFile;
        button.addEventListener("click", () => showResult(job.id, row.resultFile, row.name));
        action.append(button);
      }
      return tr;
    }));
    const resultActions = job.artifacts.map((file, index) => downloadButton(job.id, file, index, downloadFeedback));
    if (job.can_retry) {
      const retry = node("button", job.mode === "api" ? "续查原任务" : "继续原任务", "btn primary");
      retry.dataset.csRetry = "";
      retry.type = "button";
      retry.addEventListener("click", () => startJob(`/jobs/${job.id}/retry`, { method: "POST" }));
      resultActions.push(retry);
    }
  if (job.kind === "reject" && job.queryBasis === "created" && job.batchId && job.status === "failed") {
      const resume = node("button", "填写原批次号", "btn");
      resume.type = "button";
      resume.addEventListener("click", () => {
        if (historyDialog.open) historyDialog.close();
        byId("cs-start").value = job.range?.start ?? job.start ?? "";
        byId("cs-end").value = job.range?.end ?? job.end ?? "";
        byId("cs-batch").value = job.batchId;
        byId("cs-batch").focus();
      });
      resultActions.push(resume);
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
  if (view === "filing") renderBatchLookup();
  const job = currentJobs[jobKey()];
  const empty = byId("cs-current-empty");
  empty.hidden = Boolean(job);
  if (job) {
    currentDetail.render(job);
  } else {
    currentDetail.clear();
    currentHeading.textContent = (view === "reject" ? names.reject_list : names[view]) + "详情";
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
    const { ready: available, jobs, running: active } = await request(`/jobs?kind=${view}&mode=${mode}`);
    if (token !== refreshId) return;
    const environmentError = "长沙移动工作进程未就绪，请按项目 README 完成安装和构建。";
    if (view === "filing" && !available) showMessage(environmentError, "error");
    if (view === "filing" && available && connection.ready === false) showMessage("");
    connection.ready = available;
    connection.running = active;
    connection.error = environmentError;
    showModeStatus();
    renderHistory(jobs);
    updateButtons();
    if (manual) showHistoryFeedback(`已刷新，共 ${jobs.length} 条记录。`);
    if (mode === "api" && portalSessionJob?.status === "running") {
      const pending = portalSessionJob;
      const job = await request(`/jobs/${pending.id}`);
      if (token === refreshId && portalSessionJob === pending) {
        portalSessionJob = job;
        showModeStatus();
      }
    }
    const keys = view === "filing" ? [key, jobKey("import_result", mode)] : [key];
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

async function startJob(endpoint, options) {
  const mode = queryMode;
  if (sending || connection.running || connection.ready === false || (mode === "api" && connection.ready !== true)) return;
  const historyToken = historyDialog.open ? historyRequest : null;
  sending = true;
  updateButtons();
  showMessage("正在创建任务…");
  try {
    const job = await request(endpoint, options);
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
    if ((view === jobView || (view === "filing" && jobView === "import_result")) && queryMode === (job.mode || mode)) renderCurrent();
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

forms[0].addEventListener("submit", (event) => {
  event.preventDefault();
  const kind = event.submitter?.value === "filing" ? "filing" : "precheck";
  const body = new FormData(forms[0]);
  body.set("mode", queryMode);
  startJob(`/files/${kind}`, { method: "POST", body });
});

forms[1].addEventListener("submit", (event) => {
  event.preventDefault();
  const { start, end, batch_id, page } = Object.fromEntries(new FormData(forms[1]));
  const resultsOnly = event.submitter?.value === "resume";
  const exporting = event.submitter?.value === "export";
  if (resultsOnly ? !batch_id : !start || !end || start > end) {
    showMessage(resultsOnly ? "请填写已有真实端口导出批次号。" : "请填写有效的日期范围。", "error");
    return;
  }
  const payload = resultsOnly ? { batch_id, results_only: true }
    : exporting ? { start, end } : { start, end, page: Number(page || 1) };
  startJob(resultsOnly || exporting ? "/group-reject" : "/group-reject/list", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ ...payload, mode: queryMode }),
  });
});

forms[2].addEventListener("submit", (event) => {
  event.preventDefault();
  const { batch_id, export_batch_id } = Object.fromEntries(new FormData(forms[2]));
  const download_failures = event.submitter?.value === "failures";
  startJob("/import-result", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      batch_id, download_failures, mode: queryMode,
      export_batch_id: download_failures && queryMode === "api" ? export_batch_id?.trim() || undefined : undefined,
    }),
  });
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
  showModeStatus();
  updateButtons();
  renderCurrent();
  refresh();
});
page.addEventListener("changsha-tab-shown", () => { showView(view); refresh(); });
if (page.classList.contains("active")) { showView(view); refresh(); }
setInterval(() => {
  if (!page.classList.contains("active")) return;
  const needsPoll = connection.running || currentJobs[jobKey()]?.status === "running"
    || (queryMode === "api" && portalSessionJob?.status === "running");
  if (needsPoll && !sending && !refreshing) refresh();
  else if (!needsPoll) void refreshPortalSession();
}, 3000);
