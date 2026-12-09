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

const selection = { filing: "", reject: "" };
let shownJob = "";
let preview = null;
let ready = null;
let running = false;
let sending = false;
let refreshId = 0;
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
  for (const button of actions) button.disabled = ready === false || sending || running;
  const retry = byId("cs-retry");
  if (retry) retry.disabled = ready === false || sending || running;
}

function showView(next, focus = false) {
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

async function request(endpoint, options) {
  const response = await fetch(base + endpoint, options);
  const payload = await response.json().catch(() => null);
  if (response.ok && payload) return payload;
  const message = payload?.detail;
  const logId = response.headers.get("X-Request-ID");
  const error = typeof message === "string" ? message : `请求失败（HTTP ${response.status}）`;
  throw new Error(logId ? `${error}\n日志编号：${logId}` : error);
}

function renderHistory(jobs) {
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
    button.setAttribute("aria-pressed", String(job.id === selection[view]));
    button.dataset.jobId = job.id;
    tr.insertCell().append(button);
  }
  wrapper.append(table);
  const focused = document.activeElement?.dataset.jobId;
  container.replaceChildren(wrapper);
  if (focused) container.querySelector(`[data-job-id="${focused}"]`)?.focus({ preventScroll: true });
}

function counts(row) {
  return row?.succeeded == null && row?.failed == null ? "—" : `${row.succeeded ?? "—"} / ${row.failed ?? "—"}`;
}

function closeResult(focus = false) {
  const trigger = preview && byId("cs-rows").querySelector(`[data-result-file="${preview.index}"]`);
  preview = null;
  byId("cs-result-detail").hidden = true;
  if (focus) trigger?.focus({ preventScroll: true });
}

async function showResult(jobId, index, name, pageNumber = 1, focus = false) {
  const current = { jobId, index, name, page: pageNumber };
  preview = current;
  byId("cs-result-detail").hidden = false;
  byId("cs-result-heading").textContent = name + " · 上报结果";
  byId("cs-result-status").textContent = "正在读取上报明细…";
  byId("cs-port-wrap").hidden = true;
  byId("cs-result-page").hidden = true;
  if (focus) byId("cs-result-heading").focus();
  try {
    const result = await request(`/jobs/${jobId}/results/${index}?page=${pageNumber}`);
    if (current !== preview) return;
    byId("cs-port-rows").replaceChildren(...result.rows.map((row) => {
      const tr = node("tr");
      tr.insertCell().textContent = row.port ?? "—";
      tr.insertCell().textContent = row.signature ?? "—";
      tr.insertCell().append(node("span", row.result, row.result === "失败" ? "tag red" : "tag green"));
      tr.insertCell().textContent = row.reason ?? "—";
      return tr;
    }));
    byId("cs-port-wrap").hidden = !result.rows.length;
    byId("cs-result-page").hidden = pageNumber === 1 && !result.has_more;
    byId("cs-result-prev").disabled = pageNumber === 1;
    byId("cs-result-next").disabled = !result.has_more;
    byId("cs-result-status").textContent = result.rows.length ? `第 ${result.page} 页 · ${result.rows.length} 条` : "该页暂无记录。";
  } catch (error) {
    if (current === preview) byId("cs-result-status").textContent = error.message;
  }
}

function renderDetail(job) {
  if (shownJob !== job.id) closeResult();
  shownJob = job.id;
  byId("cs-details-panel").hidden = false;
  byId("cs-details-heading").textContent = names[job.kind] + "详情";
  byId("cs-detail-status").replaceWith(Object.assign(statusTag(job.status), { id: "cs-detail-status" }));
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
  const message = summary.join("\n");
  if (byId("cs-detail-summary").textContent !== message) byId("cs-detail-summary").textContent = message;
  byId("cs-rows-wrap").hidden = !job.rows?.length;
  byId("cs-rows").replaceChildren(...(job.rows ?? []).map((row) => {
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
      button.addEventListener("click", () => showResult(job.id, row.resultFile, row.name, 1, true));
      action.append(button);
    }
    return tr;
  }));
  const links = job.artifacts.map((file) => {
    const link = node("a", file.label, "btn");
    link.href = file.url;
    link.download = "";
    return link;
  });
  if (job.can_retry) {
    const retry = node("button", "继续原任务", "btn primary");
    retry.id = "cs-retry";
    retry.type = "button";
    retry.addEventListener("click", () => startJob(`/jobs/${job.id}/retry`, { method: "POST" }));
    links.push(retry);
  }
  if (job.kind === "reject" && job.batchId && job.status === "failed") {
    const resume = node("button", "填写原批次号", "btn");
    resume.type = "button";
    resume.addEventListener("click", () => {
      showView("reject", true);
      byId("cs-start").value = start ?? "";
      byId("cs-end").value = end ?? "";
      byId("cs-batch").value = job.batchId;
    });
    links.push(resume);
  }
  byId("cs-result-actions").replaceChildren(...links);
  updateButtons();
}

async function refresh(id = selection[view]) {
  const token = ++refreshId;
  try {
    const { ready: available, jobs, running: active } = await request(`/jobs?kind=${view}`);
    if (token !== refreshId) return;
    if (!available && ready !== false) showMessage("长沙移动工作进程未就绪，请按项目 README 完成安装和构建。", "error");
    if (available && ready === false) showMessage("");
    ready = available;
    running = active;
    selection[view] = id || jobs[0]?.id || "";
    renderHistory(jobs);
    updateButtons();
    if (selection[view]) {
      const job = await request(`/jobs/${selection[view]}`);
      if (token === refreshId) renderDetail(job);
    }
  } catch (error) {
    if (token === refreshId) showMessage(error.message, "error");
  }
}

async function startJob(endpoint, options) {
  if (sending || running) return;
  sending = true;
  updateButtons();
  showMessage("正在创建任务…");
  try {
    const job = await request(endpoint, options);
    const jobView = job.kind === "reject" ? "reject" : "filing";
    selection[jobView] = job.id;
    running = job.status === "running";
    showMessage("");
    if (view === jobView) renderDetail(job);
    await refresh();
  } catch (error) {
    showMessage(error.message, "error");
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
    byId("cs-details-panel").hidden = true;
    closeResult();
    showView(button.dataset.csView, true);
    refresh();
  });
}
byId("cs-result-close").addEventListener("click", () => closeResult(true));
for (const [id, offset] of [["cs-result-prev", -1], ["cs-result-next", 1]]) {
  byId(id).addEventListener("click", () => {
    if (preview) showResult(preview.jobId, preview.index, preview.name, preview.page + offset, true);
  });
}
byId("cs-history").addEventListener("click", (event) => {
  const id = event.target.closest("[data-job-id]")?.dataset.jobId;
  if (id) refresh(id);
});
byId("cs-refresh").addEventListener("click", () => refresh());
page.addEventListener("changsha-tab-shown", () => { showView(view); refresh(); });
if (page.classList.contains("active")) { showView(view); refresh(); }
setInterval(() => {
  if (running && !sending && page.classList.contains("active")) refresh();
}, 3000);
