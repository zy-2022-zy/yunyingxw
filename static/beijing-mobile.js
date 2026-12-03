const root = document.getElementById("page-beijing");
const $ = id => root.querySelector("#" + id);
const apiBase = "/api/beijing-mobile";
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

function show(message, type = "info") {
  $("notice").textContent = message;
  $("notice").className = "notice show " + type;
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
  $("portalQuery").disabled = value;
  $("refreshTasks").disabled = value;
  $("submitBtn").disabled = value;
  $("managementSubmit").disabled = value;
  root.querySelectorAll("#tasks button, #pageOptions button").forEach(button => { button.disabled = value; });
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
    $("portManagementForm").reset();
    $("managementNotice").className = "notice";
    $("portQueryResults").hidden = true;
  }
  $("portManagement").hidden = false;
  $("portalQuery").setAttribute("aria-expanded", "true");
  $("portManagement").scrollIntoView({block: "nearest"});
  $("managementMainPort").focus({preventScroll: true});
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
  show(messages[action]);
  try {
    const isCapture = action === "dom";
    const taskPath = "/tasks/" + encodeURIComponent(task.task_id);
    if (isCapture && !pageId) {
      $("pagePicker").hidden = true;
      const {items} = await request(taskPath + "/pages");
      if (items.length > 1) {
        choosePage(task, items);
        show("专用 Chrome 中有多个页面，请选择要采集的页面。");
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
      show(errors ? "已采集，" + errors + " 个 Frame 读取失败，可在页面加载完成后重试。" : "采集完成，可预览、复制或下载 JSON。", errors ? "info" : "success");
      $("snapshot").scrollIntoView({block: "nearest"});
    } else {
      show(withLogNumber(result.message, result.logId), "success");
      await loadTasks();
    }
  } catch (error) {
    show(error.message, "error");
  } finally {
    setBusy(false);
  }
}

function renderPortTable(container, columns, rows, emptyMessage, rowHints = []) {
  container.replaceChildren();
  if (!rows.length) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = emptyMessage;
    container.append(empty);
    return;
  }

  const table = document.createElement("table");
  const header = table.createTHead().insertRow();
  for (const column of columns) {
    const cell = document.createElement("th");
    cell.scope = "col";
    cell.textContent = column;
    header.append(cell);
  }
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

function renderPortWorkflow(result) {
  const summaryColumns = ["主端口号", "子端口号", "导入结果", "失败原因", "管理页记录"];
  const rows = result.children.map(child => {
    const rawStatus = child.entry_statuses.filter(Boolean).join(" / ");
    const entryLabel = {failed: "导入失败", passed: "导入成功", missing: "录入页未查到", error: "录入查询未完成"}[child.entry_status];
    const managementLabels = {found: "已查到", missing: "未查到", error: "查询未完成"};
    const managementLabel = managementLabels[child.management_status] || ({
      failed: "导入失败，跳过", missing: "未查到导入记录，跳过", error: "录入查询未完成，跳过"
    }[child.entry_status] || "待确认导入结果");
    return {
      "主端口号": child.main_ports.join(" / "),
      "子端口号": child.child_port,
      "导入结果": entryLabel || rawStatus || (child.entry_statuses.length ? "录入校验状态为空" : "录入页未查到"),
      "失败原因": child.entry_error || child.failure_reasons.join(" / ") || (child.entry_status === "failed" ? "页面未返回原因" : ""),
      "管理页记录": child.management_error ? managementLabel + "：" + child.management_error : managementLabel
    };
  });
  renderPortTable($("portSummary"), summaryColumns, rows, "暂无子端口记录。");
  renderPortTable($("entryResult"), result.entry.columns, result.entry.rows,
    result.entry_error ? "录入查询未完成，详情见子端口汇总。" : "录入页暂无记录。", result.entry.row_hints);
  renderPortTable($("managementResult"), result.management?.columns || [], result.management?.rows || [],
    result.management.target_count === 0 ? "本次没有导入通过的子端口，跳过管理查询。"
      : result.management_error ? "管理页查询未完成。" : "管理页暂无记录。", result.management.row_hints);
  $("portQueryResults").hidden = false;
}

$("portManagementForm").addEventListener("submit", async event => {
  event.preventDefault();
  if (busy || !managementTaskId) return;
  const mainPort = $("managementMainPort").value.trim();
  const childPorts = [...new Set($("managementChildPorts").value.split(/[\s,，;；、]+/).filter(Boolean))];
  const notice = $("managementNotice");
  if (!mainPort && !childPorts.length) {
    notice.textContent = "请至少填写主端口号或一个子端口号。";
    notice.className = "notice show error";
    return;
  }
  setBusy(true);
  $("portQueryResults").hidden = true;
  notice.textContent = "正在查询端口信息录入，随后到管理页逐一核对导入通过的子端口…";
  notice.className = "notice show info";
  try {
    const result = await request("/tasks/" + encodeURIComponent(managementTaskId) + "/port-status/search", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({main_port: mainPort || null, child_ports: childPorts})
    });
    renderPortWorkflow(result);
    const scope = [result.main_port && "主端口号 " + result.main_port,
      result.child_ports.length && "指定子端口 " + result.child_ports.length + " 个"].filter(Boolean);
    const entryCount = "录入 " + result.entry.total + " 条";
    const managementCount = "管理核对 " + result.management.queried_count + "/"
      + result.management.target_count + " 个子端口 · 查到 " + result.management.total + " 条";
    notice.textContent = withLogNumber([...scope, entryCount, managementCount, result.entry_error, result.management_error].filter(Boolean).join(" · "), result.logId);
    notice.className = result.entry_error || result.management_error ? "notice show error" : "notice show success";
  } catch (error) {
    notice.textContent = error.status === 405
      ? "请重启本地服务，加载支持批量子端口的新版查询。"
      : error.message;
    notice.className = "notice show error";
  } finally {
    setBusy(false);
  }
});

$("refreshTasks").addEventListener("click", () => loadTasks().catch(error => show(error.message, "error")));
$("portalLogin").addEventListener("click", async () => {
  if (busy) return;
  setBusy(true);
  show("正在打开北京移动专用 Chrome…");
  try {
    const result = await request("/login", {method: "POST"});
    portalLoginTaskId = result.task_id;
    $("pagePicker").hidden = true;
    show(withLogNumber(result.message, result.logId), "success");
    await loadTasks();
  } catch (error) {
    show(error.message, "error");
  } finally {
    setBusy(false);
  }
});

$("portalQuery").addEventListener("click", async () => {
  if (busy) return;
  setBusy(true);
  try {
    const tasks = (await loadTasks()).filter(task => task.status === "waiting_manual_login");
    const portalTask = tasks.find(task => task.task_id === portalLoginTaskId)
      || tasks.find(task => task.title === "北京移动门户登录");
    if (portalTask) {
      openManagement(portalTask.task_id);
    } else {
      show("请先点击「打开北京移动登录」，在专用 Chrome 中登录并进入行业短信实名制系统。", "info");
    }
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
    show("任务已保存。连接北京移动 VPN 后，在任务列表中点击检测内网。", "success");
    await loadTasks();
  } catch (error) {
    show(error.message, "error");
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
  if (!busy) loadTasks().catch(error => show(error.message, "error"));
}

root.addEventListener("beijing-tab-shown", refreshTab);
if (root.classList.contains("active")) refreshTab();
