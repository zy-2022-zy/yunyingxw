/* 广西电信工作台前端。
 *
 * 当前阶段只有一个核心能力：**打开广西电信专用 Chrome**。
 * 点一下按钮，服务就把浏览器唤起来、把窗口摆到眼前、打开登录页。
 * 浏览器由服务进程持有，服务不重启它就不死——不会被任何命令行会话带走。
 *
 * 业务主流程（实名报备）还在摸站点步骤，等 CLI 跑通后往这里接。
 */

const $ = (id) => document.getElementById(id);
const root = $("page-guangxi");
if (root) {
  const api = "/api/gx/port/";

  let activeAction = null;

  function show(id, text, kind = "info") {
    const el = $(id);
    if (!el) return;
    el.textContent = text || "";
    el.className = "notice " + (text ? kind : "");
    el.hidden = !text;
  }

  function withLogNumber(text, logId) {
    return logId ? `${text}（日志编号 ${logId}）` : text;
  }

  async function request(path, options = {}) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), options.timeout || 120000);
    try {
      const response = await fetch(path, { ...options, signal: controller.signal });
      const logId = response.headers.get("X-Request-ID");
      const data = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(data.detail || "请求失败");
      data.logId = logId;
      return data;
    } finally {
      clearTimeout(timer);
    }
  }

  function setActionsEnabled() {
    const busy = Boolean(activeAction);
    for (const id of ["gx-openBrowser", "gx-refreshStatus"]) {
      const el = $(id);
      if (el) el.disabled = busy;
    }
  }

  /** 轮询浏览器状态，让用户看得到「在动」。 */
  async function refreshStatus() {
    const dot = $("gx-browserDot");
    const text = $("gx-browserText");
    if (!dot || !text) return;
    try {
      const status = await request(api + "browser-status", { timeout: 5000 });
      const ready = status.cdp_ready || status.browser_connected;
      dot.className = "dot " + (ready ? "ok" : "off");
      text.textContent = ready
        ? "专用 Chrome 已就绪"
        : "专用 Chrome 未启动（点右侧按钮打开）";
    } catch {
      dot.className = "dot off";
      text.textContent = "浏览器状态读取失败";
    }
  }

  /**
   * 打开浏览器：唤起 + 摆窗口 + 打开登录页。
   * 期间轮询状态，带上「已等待 N 秒」，免得用户以为卡死。
   */
  async function openBrowser() {
    if (activeAction) return;
    const action = {};
    activeAction = action;
    setActionsEnabled();
    show("gx-browserNotice", "正在打开广西电信专用 Chrome…");
    const startedAt = Date.now();
    const timer = setInterval(() => {
      if (activeAction !== action) return;
      const waited = Math.max(0, Math.round((Date.now() - startedAt) / 1000));
      show("gx-browserNotice", `正在打开广西电信专用 Chrome…（已等待 ${waited} 秒）`, "info");
    }, 3000);
    try {
      const result = await request(api + "browser-wakeup", { timeout: 120000 });
      const pages = (result.pages || []).filter((u) => u && !u.startsWith("chrome://"));
      const detail = pages.length ? `当前页面：${pages[0]}` : "";
      show(
        "gx-browserNotice",
        withLogNumber(
          "专用 Chrome 已打开并摆到屏幕上，请在窗口里完成登录。" + (detail ? " " + detail : ""),
          result.logId
        ),
        "success"
      );
    } catch (err) {
      show("gx-browserNotice", "打开失败：" + err.message, "error");
    } finally {
      clearInterval(timer);
      activeAction = null;
      setActionsEnabled();
      refreshStatus();
    }
  }

  $("gx-openBrowser")?.addEventListener("click", openBrowser);
  $("gx-refreshStatus")?.addEventListener("click", refreshStatus);

  function showTab() {
    refreshStatus();
  }

  root.addEventListener("guangxi-tab-shown", showTab);
  if (root.classList.contains("active")) showTab();
}
