const byId = (id) => document.getElementById(id);
const page = byId("page-changsha");
const base = "/api/changsha-mobile";
const forms = [byId("cs-filing-form"), byId("cs-reject-form")];
const actions = forms.flatMap((form) => [...form.querySelectorAll('button[type="submit"]')]);
const names = { precheck: "本地预检", filing: "报备上报", reject: "集团驳回查询" };
const statuses = {
  running: ["执行中", "blue"], pending: ["门户处理中", "orange"], completed: ["已完成", "green"],
  partial: ["有异常明细", "orange"], failed: ["执行失败", "red"],
  PRECHECKED: ["校验通过", "green"], VALIDATION_FAILED: ["校验失败", "red"],
  COMPLETED: ["已处理", "green"], PROCESSING: ["门户处理中", "orange"], SUBMITTED: ["已提交", "blue"],
  SKIPPED: ["已复用结果", "blue"], FAILED: ["处理失败", "red"], PENDING: ["待提交", "orange"],
  rejected: ["有驳回", "orange"], allRejected: ["全部驳回", "red"],
};
const clock = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", dateStyle: "short", timeStyle: "short",
});

const currentJobs = {};
const saving = new Set();
const historyDialog = byId("cs-history-dialog");
let historyRequest = 0;
let historySnapshot = "";
let ready = null;
let running = false;
let sending = false;
let refreshId = 0;
let refreshing = false;
let view = "filing";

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
  const disabled = ready === false || sending || running;
  for (const button of actions) button.disabled = disabled;
  for (const button of page.querySelectorAll("[data-cs-retry]")) button.disabled = disabled;
}

function showView(next, focus = false) {
  if (view !== next) {
    showHistoryFeedback("");
    showDownloadFeedback(byId("cs-history-download-feedback"), "");
    byId("cs-history").replaceChildren();
    historySnapshot = "";
  }
  view = next;
  byId("cs-filing").hidden = view !== "filing";
  byId("cs-reject").hidden = view !== "reject";
  byId("cs-history-heading").textContent = view === "filing" ? "最近 10 次上报" : "最近 10 次驳回查询";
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
    container.replaceChildren(node("div", view === "filing" ? "暂无正式上报记录。" : "暂无集团驳回查询记录。", "empty"));
    return;
  }
  const wrapper = node("div", null, "table-wrap");
  wrapper.tabIndex = 0;
  wrapper.setAttribute("role", "region");
  wrapper.setAttribute("aria-labelledby", "cs-history-heading");
  const table = node("table");
  const header = table.createTHead().insertRow();
  const columns = view === "filing"
    ? ["报备文件", "上报时间", "状态", "通过 / 驳回", "操作"]
    : ["查询条件", "查询时间", "状态", "导出条数", "操作"];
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
    tr.insertCell().textContent = clock.format(new Date(job.created_at));
    tr.insertCell().append(statusTag(job.status));
    tr.insertCell().textContent = job.kind === "filing" ? counts(job.filingSummary) : job.summary?.actualRows ?? "—";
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
  if (start) summary.push(`驳回时间 ${start} 至 ${end}`);
  if (job.batchId) summary.push(`${job.kind === "reject" ? "门户批次号" : "本地批次"} ${job.batchId}`);
  if (job.summary) summary.push(`共 ${job.summary.actualRows} 条，工作表「${job.summary.sheet}」。`);
  if (job.passed != null) summary.push(`共 ${job.total} 个文件，校验通过 ${job.passed} 个，失败 ${job.failed} 个。`);
  if (job.completed != null) summary.push(`共 ${job.total} 个文件，已处理 ${job.completed} 个，复用 ${job.skipped} 个，处理失败 ${job.failed} 个。`);
  if (job.filingSummary) summary.push(`已出结果：通过 ${job.filingSummary.succeeded} 条，驳回 ${job.filingSummary.failed} 条。`);
  if (job.status === "pending") summary.push("门户仍在处理。可点击「继续原任务」按原批次查询。");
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
      const retry = node("button", "继续原任务", "btn primary");
      retry.dataset.csRetry = "";
      retry.type = "button";
      retry.addEventListener("click", () => startJob(`/jobs/${job.id}/retry`, { method: "POST" }));
      resultActions.push(retry);
    }
    if (job.kind === "reject" && job.batchId && job.status === "failed") {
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

function renderCurrent() {
  const job = currentJobs[view];
  const empty = byId("cs-current-empty");
  empty.hidden = Boolean(job);
  if (job) {
    currentDetail.render(job);
  } else {
    currentDetail.clear();
    currentHeading.textContent = view === "filing" ? "报备上报详情" : "集团驳回查询详情";
    empty.textContent = view === "filing" ? "本次尚未提交报备。" : "本次尚未执行集团驳回查询。";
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
  const button = byId("cs-refresh");
  if (!manual && refreshing) showHistoryFeedback("");
  refreshing = true;
  button.disabled = manual;
  button.textContent = manual ? "刷新中…" : "刷新";
  if (manual) showHistoryFeedback("正在刷新记录…");
  try {
    const { ready: available, jobs, running: active } = await request(`/jobs?kind=${view}`);
    if (token !== refreshId) return;
    if (!available && ready !== false) showMessage("长沙移动工作进程未就绪，请按项目 README 完成安装和构建。", "error");
    if (available && ready === false) showMessage("");
    ready = available;
    running = active;
    renderHistory(jobs);
    updateButtons();
    if (manual) showHistoryFeedback(`已刷新，共 ${jobs.length} 条记录。`);
    const current = currentJobs[view];
    if (current?.status === "running") {
      const job = await request(`/jobs/${current.id}`);
      if (token === refreshId && currentJobs[view] === current) {
        currentJobs[view] = job;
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
  if (sending || running) return;
  const historyToken = historyDialog.open ? historyRequest : null;
  sending = true;
  updateButtons();
  showMessage("正在创建任务…");
  try {
    const job = await request(endpoint, options);
    const jobView = job.kind === "reject" ? "reject" : "filing";
    currentJobs[jobView] = job;
    running = job.status === "running";
    showMessage("");
    if (historyDialog.open && historyToken === historyRequest) historyDialog.close();
    if (view === jobView) renderCurrent();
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
  startJob(`/files/${kind}`, { method: "POST", body: new FormData(forms[0]) });
});

forms[1].addEventListener("submit", (event) => {
  event.preventDefault();
  const { start, end, batch_id } = Object.fromEntries(new FormData(forms[1]));
  const resultsOnly = event.submitter?.value !== "export";
  if (Boolean(start) !== Boolean(end) || (start && start > end) || (!start && (!resultsOnly || !batch_id))) {
    showMessage("请填写有效的日期范围。仅续查时也可以只填写完整批次号。", "error");
    return;
  }
  if (!resultsOnly && batch_id) {
    showMessage("填写批次号后请点击「仅续查已有批次」。", "error");
    return;
  }
  startJob("/group-reject", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ start: start || null, end: end || null, batch_id: batch_id || null, results_only: resultsOnly }),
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
page.addEventListener("changsha-tab-shown", () => { showView(view); refresh(); });
if (page.classList.contains("active")) { showView(view); refresh(); }
setInterval(() => {
  const needsPoll = running || currentJobs[view]?.status === "running";
  if (needsPoll && !sending && !refreshing && page.classList.contains("active")) refresh();
}, 3000);
