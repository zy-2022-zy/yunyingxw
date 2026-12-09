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
};
const clock = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", dateStyle: "short", timeStyle: "short",
});

let selectedId = "";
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
    container.replaceChildren(node("div", "暂无长沙移动任务。", "empty"));
    return;
  }
  const wrapper = node("div", null, "table-wrap");
  wrapper.tabIndex = 0;
  wrapper.setAttribute("role", "region");
  wrapper.setAttribute("aria-label", "最近任务列表");
  const table = node("table");
  const header = table.createTHead().insertRow();
  for (const text of ["任务", "创建时间", "状态", "操作"]) {
    const column = node("th", text);
    column.scope = "col";
    header.append(column);
  }
  for (const job of jobs) {
    const row = table.tBodies[0] ?? table.createTBody();
    const tr = row.insertRow();
    tr.insertCell().textContent = names[job.kind];
    tr.insertCell().textContent = clock.format(new Date(job.created_at));
    tr.insertCell().append(statusTag(job.status));
    const button = node("button", "查看详情", "btn");
    button.type = "button";
    button.setAttribute("aria-label", `查看${names[job.kind]} ${clock.format(new Date(job.created_at))}`);
    button.dataset.jobId = job.id;
    tr.insertCell().append(button);
  }
  wrapper.append(table);
  const focused = document.activeElement?.dataset.jobId;
  container.replaceChildren(wrapper);
  if (focused) container.querySelector(`[data-job-id="${focused}"]`)?.focus({ preventScroll: true });
}

function renderDetail(job) {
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
  if (job.status === "pending") summary.push("门户仍在处理。可点击「继续原任务」按原批次查询。");
  if (job.error) summary.push(job.error);
  if (job.externalChecks?.length) summary.push(`需由门户或主数据核验：${job.externalChecks.join("；")}`);
  const message = summary.join("\n");
  if (byId("cs-detail-summary").textContent !== message) byId("cs-detail-summary").textContent = message;
  byId("cs-rows-wrap").hidden = !job.rows?.length;
  byId("cs-rows").replaceChildren(...(job.rows ?? []).map((row) => {
    const tr = node("tr");
    tr.insertCell().textContent = row.name;
    tr.insertCell().append(statusTag(row.status));
    tr.insertCell().textContent = row.batchId ?? "—";
    tr.insertCell().textContent = row.count ?? "—";
    tr.insertCell().textContent = row.succeeded == null ? "—" : `${row.succeeded} / ${row.failed ?? "—"}`;
    tr.insertCell().textContent = row.error ?? "—";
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

async function refresh(id = selectedId) {
  const token = ++refreshId;
  try {
    const { ready: available, jobs } = await request("/jobs");
    if (token !== refreshId) return;
    if (!available && ready !== false) showMessage("长沙移动工作进程未就绪，请按项目 README 完成安装和构建。", "error");
    if (available && ready === false) showMessage("");
    ready = available;
    running = jobs.some((job) => job.status === "running");
    renderHistory(jobs);
    updateButtons();
    selectedId = id || jobs[0]?.id || "";
    if (selectedId) {
      const job = await request(`/jobs/${selectedId}`);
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
    selectedId = job.id;
    running = job.status === "running";
    showMessage("");
    renderDetail(job);
    await refresh(job.id);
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
  button.addEventListener("click", () => showView(button.dataset.csView, true));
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
