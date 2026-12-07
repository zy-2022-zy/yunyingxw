const byId = id => document.getElementById(id);
const api = "/api/mobile-yinliu";
const page = byId("page-mobile-yinliu");
const uploadForm = byId("my-upload-form");
const queryForm = byId("my-query-form");
const networkSelect = byId("my-network");
const openButton = byId("my-open");
const refreshButton = byId("my-refresh");
const views = [...document.querySelectorAll("#mobile-yinliu-nav [data-my-view]")];
let busy = false;
let authenticated = false;
let connectedNetwork = null;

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
  byId("my-upload-submit").disabled = busy || !connected;
  byId("my-query-submit").disabled = busy || !connected;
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
  if ([...form.values()].some(file => file.size === 0 || file.size > 50 * 1024 * 1024)) {
    notice("my-upload-notice", "请选择非空文件，每个文件最多 50 MB。", "error");
    return;
  }
  run("my-upload-notice", "正在导入并核对上传结果，请保持专用 Chrome 打开…", async () => {
    const response = await request("/import", {method: "POST", body: form});
    const data = await response.json();
    const counts = "总计 " + data.total + " 条，成功 " + data.success + " 条，失败 " + data.failed + " 条。";
    const summary = [data.status, data.filename, data.time].join(" · ") + "\n" + counts;
    let audit = "";
    if (data.pending_visible !== null) {
      audit = "\n在报备列表当前页核对到 " + data.pending_visible + " 条本批次子端口的待审核记录。";
    } else if (Number(String(data.success).replaceAll(",", "")) > 0) {
      audit = "\n本次已取得上传结果，请在关键信息报备列表核对审核状态。";
    }
    const kind = data.status === "处理完成" ? "success" : data.status === "部分成功" ? "info" : "error";
    notice("my-upload-notice", summary + audit, kind);
    if (data.status !== "处理失败") uploadForm.reset();
  });
});

function downloadName(response) {
  const disposition = response.headers.get("Content-Disposition") || "";
  const utf8Name = disposition.match(/filename\*=UTF-8''([^;]+)/i);
  if (utf8Name) return decodeURIComponent(utf8Name[1]);
  return disposition.match(/filename="([^"]+)"/i)?.[1] || "关键信息报备表.xlsx";
}

queryForm.addEventListener("submit", event => {
  event.preventDefault();
  const start = byId("my-start").value;
  const end = byId("my-end").value;
  if (start > end) {
    notice("my-query-notice", "结束日期不能早于开始日期。", "error");
    return;
  }
  run("my-query-notice", "正在查询已生效记录并等待本次导出处理完成…", async () => {
    const response = await request("/export", jsonPost({start, end}));
    const filename = downloadName(response);
    const url = URL.createObjectURL(await response.blob());
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    notice("my-query-notice", "已生成并开始下载 " + filename + "。", "success");
  });
});

const shanghaiDate = new Intl.DateTimeFormat("en-CA", {
  timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit",
});
const now = Date.now();
byId("my-start").value = shanghaiDate.format(now - 2 * 86400000);
byId("my-end").value = shanghaiDate.format(now);
page.addEventListener("mobile-yinliu-tab-shown", () => refresh(true));
if (page.classList.contains("active")) refresh(true);
