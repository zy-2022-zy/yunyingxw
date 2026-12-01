const root = document.getElementById("page-beijing");
const $ = id => root.querySelector("#" + id);
const taskApi = "/api/beijing-mobile/tasks";
const actions = {
  waiting_vpn: [["vpn-check", "检测内网"]],
  ready: [["open-page", "打开登录窗口"]],
  waiting_manual_login: [
    ["dom", "采集页面 DOM"],
    ["open-page", "打开或切回 Chrome"],
    ["end-session", "结束采集会话"]
  ]
};
let busy = false;
let snapshotFilename = "";

function show(message, type = "info") {
  $("notice").textContent = message;
  $("notice").className = "notice show " + type;
}

async function request(path = "", options) {
  const response = await fetch(taskApi + path, options);
  const data = await response.json();
  if (!response.ok) {
    const detail = Array.isArray(data.detail)
      ? data.detail.map(error => error.msg).join("；")
      : data.detail;
    throw new Error(detail || "请求失败");
  }
  return data;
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
    button.className = action === "dom" || action === "open-page" && task.status === "ready" ? "btn primary" : "btn";
    button.disabled = busy;
    button.addEventListener("click", () => runAction(task, action));
    buttons.append(button);
  }
  controls.append(status, buttons);
  row.append(description, controls);
  return row;
}

async function loadTasks() {
  const {items} = await request();
  $("taskCount").textContent = items.length + " 个任务";
  $("tasks").className = items.length ? "" : "empty";
  $("tasks").replaceChildren(...(items.length ? items.map(renderTask) : ["暂无任务"]));
}

function setBusy(value) {
  busy = value;
  $("refreshTasks").disabled = value;
  $("submitBtn").disabled = value;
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

async function runAction(task, action, pageId) {
  if (busy) return;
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
    const taskPath = "/" + encodeURIComponent(task.task_id);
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
      show(result.message, "success");
      await loadTasks();
    }
  } catch (error) {
    show(error.message, "error");
  } finally {
    setBusy(false);
  }
}

$("refreshTasks").addEventListener("click", () => loadTasks().catch(error => show(error.message, "error")));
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
    await request("", {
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
