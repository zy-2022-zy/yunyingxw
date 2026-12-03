const root = document.getElementById("page-beijing");
const $ = id => root.querySelector("#" + id);
const apiBase = "/api/beijing-mobile";
const defaultMainQueryLimit = 100;
const actions = {
  waiting_vpn: [["vpn-check", "检测内网"]],
  ready: [["open-page", "打开登录窗口"]],
  waiting_manual_login: [
    ["port-management", "查询端口信息"],
    ["dom", "采集页面 DOM"],
    ["open-page", "打开或切回 Chrome"],
    ["end-session", "结束采集会话"]
  ]
};
let busy = false;
let snapshotFilename = "";
let managementTaskId = null;
let portalLoginTaskId = null;
let portViews = [];

function show(message, type = "info", id = "notice") {
  $(id).textContent = message;
  $(id).className = "notice show " + type;
}

async function request(path, options) {
  const response = await fetch(apiBase + path, options);
  const logId = response.headers.get("X-Request-ID");
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = Array.isArray(data.detail)
      ? data.detail.map(error => error.msg).join("；")
      : data.detail;
    const error = new Error(withLogNumber(detail || "请求失败", logId));
    error.status = response.status;
    throw error;
  }
  return {...data, logId};
}

function statusText(status) {
  return ({
    waiting_vpn: "等待连接 VPN",
    ready: "内网检测通过",
    waiting_manual_login: "请登录并进入目标页面",
    running: "执行中",
    waiting_disconnect: "等待断开 VPN",
    uploading_result: "回传结果中",
    success: "完成",
    failed: "执行失败",
    result_upload_failed: "结果回传失败"
  })[status] || status;
}

function renderTask(task) {
  const row = document.createElement("div");
  row.className = "bj-task";
  const description = document.createElement("div");
  const name = document.createElement("strong");
  name.textContent = task.title;
  const metadata = document.createElement("div");
  metadata.className = "muted";
  metadata.textContent = task.task_id + " · " + new Date(task.created_at).toLocaleString();
  description.append(name, metadata);

  const controls = document.createElement("div");
  const status = document.createElement("span");
  status.className = "tag orange";
  status.textContent = statusText(task.status);
  const buttons = document.createElement("div");
  buttons.className = "actions";
  for (const [action, label] of actions[task.status] || []) {
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = label;
    button.className = action === "port-management" || (action === "open-page" && task.status === "ready") ? "btn primary" : "btn";
    button.disabled = busy;
    button.addEventListener("click", () => runAction(task, action));
    buttons.append(button);
  }
  controls.append(status, buttons);
  row.append(description, controls);
  return row;
}

async function loadTasks() {
  const {items} = await request("/tasks");
  $("taskCount").textContent = items.length + " 个任务";
  $("tasks").className = items.length ? "" : "empty";
  $("tasks").replaceChildren(...(items.length ? items.map(renderTask) : ["暂无任务"]));
  return items;
}

function setBusy(value) {
  busy = value;
  $("portalLogin").disabled = value;
  $("refreshTasks").disabled = value;
  $("submitBtn").disabled = value;
  $("fillPortRetryList").disabled = value;
  root.querySelectorAll("#portManagement :is(input, textarea, button), #tasks button, #pageOptions button")
    .forEach(control => { control.disabled = value; });
}

function readChildPorts() {
  return [...new Set($("managementChildPorts").value.split(/[\s,，;；、]+/).filter(Boolean))];
}

function choosePage(task, pages) {
  const buttons = pages.map(page => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "btn";
    button.textContent = [page.title || "未命名页面", page.url].filter(Boolean).join(" · ");
    button.addEventListener("click", () => runAction(task, "dom", page.page_id));
    return button;
  });
  $("pageOptions").replaceChildren(...buttons);
  $("pagePicker").hidden = false;
  $("pagePicker").scrollIntoView({block: "nearest"});
}

function openManagement(taskId) {
  if (managementTaskId !== taskId) {
    managementTaskId = taskId;
    $("managementNotice").textContent = "";
    $("managementNotice").className = "notice";
    $("portQueryResults").hidden = true;
  }
  $("portManagement").scrollIntoView({block: "nearest"});
  const fieldId = $("portModeChild").checked ? "managementChildPorts" : "managementMainPort";
  $(fieldId).focus({preventScroll: true});
}

async function runAction(task, action, pageId) {
  if (busy) return;
  if (action === "port-management") {
    openManagement(task.task_id);
    return;
  }
  setBusy(true);
  const messages = {
    "vpn-check": "正在检测北京移动内网…",
    "open-page": "正在打开专用 Chrome…",
    "dom": "正在采集当前页面与子页面…",
    "end-session": "正在结束采集会话…"
  };
  show(messages[action], "info", "toolNotice");
  try {
    const isCapture = action === "dom";
    const taskPath = "/tasks/" + encodeURIComponent(task.task_id);
    if (isCapture && !pageId) {
      $("pagePicker").hidden = true;
      const {items} = await request(taskPath + "/pages");
      if (items.length > 1) {
        choosePage(task, items);
        show("专用 Chrome 中有多个页面，请选择要采集的页面。", "info", "toolNotice");
        return;
      }
      pageId = items[0].page_id;
    }
    const query = isCapture ? "?page_id=" + encodeURIComponent(pageId) : "";
    const result = await request(taskPath + "/" + action + query, {
      method: isCapture ? "GET" : "POST"
    });
    $("pagePicker").hidden = true;
    if (isCapture) {
      const errors = result.frames.filter(frame => frame.error).length;
      const capturedAt = new Date(result.captured_at);
      $("snapshotMeta").textContent = [
        task.title, result.title || result.url || "未命名页面",
        result.frame_count + " 个 Frame", capturedAt.toLocaleString()
      ].join(" · ");
      $("snapshotJson").value = JSON.stringify({task_title: task.title, ...result}, null, 2);
      snapshotFilename = "北京移动_DOM_" + task.task_id.slice(0, 8) + "_" +
        capturedAt.toISOString().replace(/[:.]/g, "-") + ".json";
      $("snapshot").hidden = false;
      $("exportStatus").textContent = "";
      show(errors ? "已采集，" + errors + " 个 Frame 读取失败，可在页面加载完成后重试。" : "采集完成，可预览、复制或下载 JSON。", errors ? "info" : "success", "toolNotice");
      $("snapshot").scrollIntoView({block: "nearest"});
    } else {
      if (action === "end-session") {
        if (task.task_id === managementTaskId) managementTaskId = null;
        if (task.task_id === portalLoginTaskId) portalLoginTaskId = null;
      }
      show(withLogNumber(result.message, result.logId), "success", "toolNotice");
      await loadTasks();
    }
  } catch (error) {
    show(error.message, "error", "toolNotice");
  } finally {
    setBusy(false);
  }
}

function renderTableEmpty(container, message) {
  const empty = document.createElement("div");
  empty.className = "empty";
  empty.textContent = message;
  container.append(empty);
}

function tableWithHeaders(columns) {
  const table = document.createElement("table");
  const header = table.createTHead().insertRow();
  for (const column of columns) {
    const cell = document.createElement("th");
    cell.scope = "col";
    cell.textContent = column;
    header.append(cell);
  }
  return table;
}

function renderPortTable(container, columns, rows, emptyMessage, rowHints = []) {
  container.replaceChildren();
  if (!rows.length) {
    renderTableEmpty(container, emptyMessage);
    return;
  }

  const table = tableWithHeaders(columns);
  const body = table.createTBody();
  for (const [index, record] of rows.entries()) {
    const row = body.insertRow();
    for (const column of columns) {
      const cell = row.insertCell();
      cell.textContent = record[column] ?? "";
      const hints = rowHints[index]?.[column];
      if (Array.isArray(hints) && hints.length) {
        const note = document.createElement("div");
        note.className = "muted";
        note.textContent = hints.join("\n");
        cell.append(note);
      }
    }
  }
  container.append(table);
}

function portView(child) {
  const entry = child.entry_status;
  const management = child.management_status;
  const entryLabels = {
    failed: ["导入失败", "failed"],
    passed: ["校验通过", "good"],
    missing: ["未查到录入", "review"],
    error: ["录入待补查", "retry"]
  };
  const managementLabels = {
    found: ["已查到", "good"],
    missing: ["未查到", "review"],
    error: ["管理待补查", "retry"]
  };
  const outcome = entry === "failed" ? "failed"
    : entry === "error" || management === "error" ? "retry"
    : entry !== "passed" || management !== "found" ? "review" : "found";
  const notes = {
    failed: child.failure_reasons.join("\n") || "录入页未返回失败原因。",
    retry: child.entry_error || child.management_error || "重试后仍未取得结果，可按子端口补查。",
    review: entry === "missing" ? "按本次条件未查到录入记录。"
      : entry === "passed" ? "录入校验通过，管理页未查到记录。"
      : "录入页校验状态：" + (child.entry_statuses.filter(Boolean).join(" / ") || "空白")
  };
  return {
    port: child.child_port,
    mainPorts: child.main_ports.join(" / "),
    entry: entryLabels[entry] || ["状态待确认", "review"],
    management: managementLabels[management] || ["未查询", "neutral"],
    note: notes[outcome] || "—",
    outcome
  };
}

function appendBadge(row, [label, color]) {
  const badge = document.createElement("span");
  badge.className = "bj-badge";
  badge.dataset.tone = color;
  badge.textContent = label;
  row.insertCell().append(badge);
}

function renderPortSummary(filter) {
  const container = $("portSummary");
  container.replaceChildren();
  container.scrollTop = 0;
  const buttons = $("portResultFilters").querySelectorAll("button");
  for (const button of buttons) {
    button.setAttribute("aria-pressed", String(button.dataset.filter === filter));
  }
  const rows = filter === "all" ? portViews : portViews.filter(view => view.outcome === filter);
  if (!rows.length) {
    renderTableEmpty(container, filter === "all" ? "本次未查到子端口记录。" : "没有符合此状态的子端口。");
    return;
  }

  const table = tableWithHeaders(["子端口号", "录入校验", "管理页记录", "原因 / 说明"]);
  table.className = "bj-port-summary";
  const body = table.createTBody();
  for (const view of rows) {
    const row = body.insertRow();
    row.dataset.outcome = view.outcome;
    const identifier = row.insertCell();
    identifier.className = "bj-port-id";
    const port = document.createElement("strong");
    port.textContent = view.port;
    identifier.append(port);
    if (view.mainPorts) {
      const main = document.createElement("small");
      main.textContent = "主端口 " + view.mainPorts;
      identifier.append(main);
    }
    appendBadge(row, view.entry);
    appendBadge(row, view.management);
    const explanation = row.insertCell();
    explanation.className = "bj-result-note";
    explanation.textContent = view.note;
  }
  container.append(table);
}

$("portResultFilters").addEventListener("click", event => {
  const button = event.target.closest("button[data-filter]");
  if (button) renderPortSummary(button.dataset.filter);
});

function renderPortWorkflow(result) {
  const retryPorts = result.retry_ports || [];
  const counts = {all: result.children.length, failed: 0, retry: 0, review: 0, found: 0};
  const priority = {failed: 0, retry: 1, review: 2, found: 3};
  portViews = result.children.map(portView).sort((left, right) => priority[left.outcome] - priority[right.outcome]);
  for (const view of portViews) counts[view.outcome]++;
  for (const button of $("portResultFilters").querySelectorAll("button")) {
    button.querySelector("strong").textContent = counts[button.dataset.filter];
  }
  renderPortSummary("all");

  $("portRetrySection").hidden = retryPorts.length === 0;
  $("portRetrySection").open = retryPorts.length > 0;
  $("portRetryHeading").textContent = "待补查子端口（" + retryPorts.length + " 个）";
  $("portRetryList").value = retryPorts.join("\n");
  $("portRetryStatus").textContent = "重试后仍未查完，可将这些号码填入子端口批量查询。";
  renderPortTable($("entryResult"), result.entry.columns, result.entry.rows,
    result.entry_error ? "录入查询未完成，详情见子端口汇总。" : "录入页暂无记录。", result.entry.row_hints);
  renderPortTable($("managementResult"), result.management.columns, result.management.rows,
    result.management.target_count === 0 ? "本次没有导入通过的子端口，跳过管理查询。"
      : result.management_error ? "管理页查询未完成。" : "管理页暂无记录。", result.management.row_hints);
  $("entryResultCount").textContent = result.entry.total + " 条";
  $("managementResultCount").textContent = result.management.total + " 条";
  root.querySelectorAll(".bj-result-detail").forEach(detail => { detail.open = false; });
  $("portQueryResults").hidden = false;
  return counts;
}

$("copyPortRetryList").addEventListener("click", async () => {
  const list = $("portRetryList");
  try {
    await navigator.clipboard.writeText(list.value);
    $("portRetryStatus").textContent = "已复制待补查号码，可粘贴到子端口批量查询。";
  } catch {
    list.focus();
    list.select();
    $("portRetryStatus").textContent = "号码已选中，按 Ctrl+C 复制。";
  }
});

$("fillPortRetryList").addEventListener("click", () => {
  $("portModeChild").checked = true;
  $("managementChildPorts").value = $("portRetryList").value;
  show("已填入待补查号码，点击「开始查询」即可补查。", "info", "managementNotice");
  $("portManagement").scrollIntoView({block: "start"});
  $("managementChildPorts").focus({preventScroll: true});
});

async function submitPortQuery(event) {
  event.preventDefault();
  if (busy) return;
  const form = event.currentTarget;
  const childMode = form.id === "portChildForm";
  const mainPort = childMode ? null : $("managementMainPort").value.trim();
  const childPorts = childMode ? readChildPorts() : [];
  const maxRows = childMode ? null : Number($("managementMaxRows").value || defaultMainQueryLimit);
  if (childMode ? !childPorts.length : !mainPort) {
    show(childMode ? "请填写至少一个子端口号。" : "请填写主端口号。", "error", "managementNotice");
    return;
  }
  if (maxRows !== null && (!Number.isSafeInteger(maxRows) || maxRows < 1)) {
    show("最多查询条数请输入正整数。", "error", "managementNotice");
    return;
  }
  setBusy(true);
  const submit = form.querySelector("button[type=submit]");
  submit.textContent = "查询中…";
  $("portQueryResults").hidden = true;
  show("正在查询录入和管理信息。遇到单条超时会先查其他号码，最后再补查。", "info", "managementNotice");
  try {
    let taskId = managementTaskId || portalLoginTaskId;
    if (!taskId) {
      const {items} = await request("/tasks");
      taskId = items.find(task => task.status === "waiting_manual_login" && task.title === "北京移动门户登录")?.task_id;
    }
    if (!taskId) {
      show("请先打开门户 Chrome，登录并进入行业短信实名制系统，再开始查询。", "warning", "managementNotice");
      $("portalLogin").scrollIntoView({block: "nearest"});
      return;
    }
    const result = await request("/tasks/" + encodeURIComponent(taskId) + "/port-status/search/bounded", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({main_port: mainPort, child_ports: childPorts, max_rows: maxRows})
    });
    const counts = renderPortWorkflow(result);
    const scope = [result.main_port && "主端口号 " + result.main_port,
      result.child_ports.length && "指定子端口 " + result.child_ports.length + " 个"].filter(Boolean).join(" · ");
    const entryCount = result.entry.limited
      ? "已达到上限，查询录入记录前 " + result.entry.total + " 条（共 " + result.entry.source_total + " 条）"
      : "录入 " + result.entry.total + " 条";
    const managementCount = "管理页查到 " + counts.found + " 个子端口";
    $("portResultScope").textContent = [scope, entryCount, managementCount].join(" · ");
    const status = counts.retry ? "查询结束，部分子端口待补查。"
      : counts.failed || counts.review ? "查询结束，请查看结果中标出的子端口。"
      : counts.all ? "查询完成。" : "查询完成，未查到记录。";
    const warning = counts.failed || counts.retry || counts.review;
    show(withLogNumber(status, result.logId), warning ? "warning" : "info", "managementNotice");
    if (root.classList.contains("active")) {
      $("portResultsHeading").focus({preventScroll: true});
      $("portResultsHeading").scrollIntoView({block: "start"});
    }
  } catch (error) {
    const message = error.status === 405
      ? "请重启本地服务，加载支持条数上限和补查的新版查询。"
      : error.message;
    show(message, "error", "managementNotice");
  } finally {
    setBusy(false);
    submit.textContent = "开始查询";
  }
}

$("portManagementForm").addEventListener("submit", submitPortQuery);
$("portChildForm").addEventListener("submit", submitPortQuery);

$("refreshTasks").addEventListener("click", () => loadTasks().catch(error => show(error.message, "error", "toolNotice")));
$("portalLogin").addEventListener("click", async () => {
  if (busy) return;
  setBusy(true);
  show("正在打开北京移动专用 Chrome…");
  try {
    const result = await request("/login", {method: "POST"});
    portalLoginTaskId = result.task_id;
    managementTaskId = null;
    $("pagePicker").hidden = true;
    show(withLogNumber(result.message, result.logId), "success");
    await loadTasks();
  } catch (error) {
    show(error.message, "error");
  } finally {
    setBusy(false);
  }
});

$("taskForm").addEventListener("submit", async event => {
  event.preventDefault();
  if (busy) return;
  setBusy(true);
  try {
    const task = {title: $("title").value, system_url: $("systemUrl").value};
    const businessData = $("bjPayload").value.trim();
    if (businessData) {
      try {
        task.payload = JSON.parse(businessData);
      } catch {
        throw new Error("业务数据必须是有效 JSON。");
      }
    }
    await request("/tasks", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(task)
    });
    show("任务已保存。连接北京移动 VPN 后，在任务列表中点击检测内网。", "success", "toolNotice");
    await loadTasks();
  } catch (error) {
    show(error.message, "error", "toolNotice");
  } finally {
    setBusy(false);
  }
});

$("copyDom").addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText($("snapshotJson").value);
    $("exportStatus").textContent = "已复制 JSON。";
  } catch {
    $("snapshotJson").focus();
    $("snapshotJson").select();
    $("exportStatus").textContent = "已选中 JSON，请按 Ctrl+C 复制。";
  }
});

$("downloadDom").addEventListener("click", () => {
  const blob = new Blob([$("snapshotJson").value], {type: "application/json;charset=utf-8"});
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = snapshotFilename;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
});

function refreshTab() {
  if (!busy) loadTasks().catch(error => show(error.message, "error", "toolNotice"));
}

root.addEventListener("beijing-tab-shown", refreshTab);
if (root.classList.contains("active")) refreshTab();
