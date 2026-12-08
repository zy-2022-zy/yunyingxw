/* 广西电信工作台前端。
 *
 * 四个子视图：工作台 / 上报 / 状态查询 / 报备台账，结构与上海移动对齐。
 *
 * 上报：上传集团实名报备文件 → 服务在站点「领航接口 → 集团实名」完成导入 → 写台账
 * 查询：按文件上传那天的入库时间整档筛选 → 用「入库时间 + 子端口号」双键回填
 *
 * 浏览器由服务进程持有（DETACHED_PROCESS 启动），服务不重启它就不死，
 * 不会被任何命令行会话带走。
 */

const root = document.getElementById("page-guangxi");
const $ = (id) => root.querySelector("#gx-" + id);
const navigation = [...document.querySelectorAll("#guangxi-nav [data-gx-view]")];
const api = "/api/gx/port/";
const titles = {
  overview: "广西电信工作台",
  upload: "广西电信上报",
  query: "广西电信状态查询",
  ledger: "广西电信报备台账",
};

/* 台账明细列。页面表格去掉 checkbox 后是 12 列，这里再加「状态历史」。 */
const ledgerColumns = [
  "序号", "所属主端口", "用途", "子端口号", "授权书开始时间", "授权书结束时间",
  "企业名称", "子端口签名", "入网时间", "校验状态", "入库时间", "失败原因", "状态历史",
];

let operator;
let activeView = "overview";
let activeAction;
let latestResult;
let ledgerRequest = 0;

function esc(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function show(id, message, tone = "info") {
  const notice = $(id);
  if (!notice) return;
  notice.textContent = message || "";
  notice.className = message ? "notice show " + tone : "notice";
}

function withLogNumber(text, logId) {
  return logId ? `${text}（日志编号 ${logId}）` : text;
}

async function request(path, options = {}, { timeout = 20 * 60_000 } = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  try {
    const response = await fetch(path, { ...options, signal: controller.signal });
    const id = response.headers.get("X-Request-ID");
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = Array.isArray(data.detail)
        ? data.detail.map((item) => item.msg).join("；")
        : data.detail;
      throw new Error(withLogNumber(detail || "请求失败（HTTP " + response.status + "）", id));
    }
    return { ...data, logId: id };
  } catch (error) {
    if (controller.signal.aborted) throw new Error("请求超时，请检查广西电信门户中的当前操作。");
    if (error instanceof TypeError) throw new Error("无法连接本地服务，请确认服务正在运行。");
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

function showView(view, focus = false) {
  activeView = view;
  for (const button of navigation) {
    const current = button.dataset.gxView === view;
    const section = $(button.dataset.gxView);
    if (section) section.hidden = !current;
    button.classList.toggle("active", current);
    if (current) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  const heading = $("heading");
  if (heading) heading.textContent = titles[view];
  const crumb = document.getElementById("crumb");
  if (crumb) crumb.textContent = titles[view];
  if (focus) {
    window.scrollTo(0, 0);
    if (heading) heading.focus({ preventScroll: true });
  }
  if (operator && (view === "overview" || view === "ledger")) loadLedger();
}

function renderFields(target, fields) {
  if (!target) return;
  const controls = fields.map((field) => {
    const group = document.createElement("div");
    group.className = field.full ? "field full" : "field";
    const input = document.createElement(field.type === "select" ? "select" : "input");
    input.id = target.id + "-" + field.name;
    input.name = field.name;
    input.required = field.required;
    if (field.type === "select") {
      for (const option of field.options) input.add(new Option(option.label, option.value));
    } else {
      input.type = field.type;
      if (field.accept) input.accept = field.accept;
      if (field.placeholder) input.placeholder = field.placeholder;
    }
    const label = document.createElement("label");
    label.htmlFor = input.id;
    label.textContent = field.label;
    group.append(label, input);
    if (field.hint) {
      const hint = document.createElement("small");
      hint.className = "muted";
      hint.textContent = field.hint;
      group.append(hint);
    }
    return group;
  });
  target.replaceChildren(...controls);
}

function renderStatistics(summary = {}) {
  if (!operator) return;
  const totals = {
    sTotal: summary["明细总数"],
    sSuccess: summary["校验通过"],
    sFailed: summary["校验不通过"],
    sPending: summary["待校验"],
  };
  const cards = $("statCards");
  if (!cards) return;
  cards.innerHTML = operator.stat_cards
    .map(
      (card) =>
        '<div class="stat"><div class="stat-top">' +
        esc(card.label) +
        "</div><strong>" +
        esc(totals[card.key] ?? "—") +
        "</strong><small>" +
        esc(card.tip) +
        "</small></div>"
    )
    .join("");
}

/** 校验状态用彩色标签，一眼能分出三种。 */
function statusTag(value) {
  const text = String(value ?? "").trim();
  if (!text || text === "-") return '<span class="tag">—</span>';
  if (text === "校验通过") return '<span class="tag green">' + esc(text) + "</span>";
  if (text === "校验不通过") return '<span class="tag red">' + esc(text) + "</span>";
  return '<span class="tag blue">' + esc(text) + "</span>";
}

function valueCell(key, value) {
  if (key === "校验状态") return statusTag(value);
  if (key === "状态历史") {
    const text = String(value ?? "").trim();
    return text ? '<span class="gx-history">' + esc(text) + "</span>" : "—";
  }
  const text = String(value ?? "").trim();
  return text && text !== "-" ? esc(text) : "—";
}

function renderTable(target, columns, rows, emptyText) {
  if (!target) return;
  target.classList.toggle("empty", !rows.length);
  if (!rows.length) {
    target.textContent = emptyText;
    return;
  }
  const header = columns.map(({ label }) => '<th scope="col">' + esc(label) + "</th>").join("");
  const body = rows
    .map(
      (row) =>
        "<tr>" +
        columns.map(({ key }) => "<td>" + valueCell(key, row[key]) + "</td>").join("") +
        "</tr>"
    )
    .join("");
  target.innerHTML =
    '<div class="table-wrap"><table><thead><tr>' +
    header +
    "</tr></thead><tbody>" +
    body +
    "</tbody></table></div>";
}

function makeColumns(names) {
  return names.map((name) => ({ label: name, key: name }));
}

function renderLedger(files) {
  const target = $("ledgerView");
  if (!target) return;
  target.classList.toggle("empty", !files.length);
  if (!files.length) {
    target.textContent = "暂无台账记录。";
    return;
  }
  target.replaceChildren(
    ...files.map((file) => {
      const group = document.createElement("details");
      group.className = "file-group";
      const title = document.createElement("summary");
      title.className = "file-title";
      const rows = file["明细"] || [];
      title.textContent = [
        file["文件名"],
        rows.length + " 条",
        file["导入时间"] && "导入 " + file["导入时间"],
        file["批次入库时间"] && "入库 " + file["批次入库时间"],
        file["最近查询时间"] && "最近查询 " + file["最近查询时间"],
      ]
        .filter(Boolean)
        .join(" · ");

      const body = document.createElement("div");
      body.className = "file-body";

      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "btn gx-ledger-delete";
      remove.textContent = "删除此文件台账";
      remove.disabled = Boolean(activeAction);
      remove.addEventListener("click", () => {
        if (activeAction) return;
        const filename = file["文件名"];
        if (!window.confirm(`确定删除本地台账中的「${filename}」及其 ${rows.length} 条明细？`)) return;
        runAction("ledgerNotice", "正在删除本地台账记录…", async () => {
          const result = await request(
            api + "ledger/file?" + new URLSearchParams({ filename }),
            { method: "DELETE" },
            { timeout: 10_000 }
          );
          await loadLedger();
          show("ledgerNotice", withLogNumber(result.message, result.logId), "success");
        });
      });

      const controls = document.createElement("div");
      controls.className = "gx-ledger-controls";
      controls.append(remove);

      const table = document.createElement("div");
      renderTable(
        table,
        makeColumns(ledgerColumns),
        rows.map((row) => ({
          ...row,
          状态历史: (row["状态历史"] || [])
            .map((item) => [item["时间"], item["状态"]].filter(Boolean).join(" → "))
            .join("；"),
        })),
        "暂无明细。"
      );
      body.append(controls, table);
      group.append(title, body);
      return group;
    })
  );
}

async function loadLedger() {
  const sequence = ++ledgerRequest;
  try {
    const data = await request(api + "ledger", {}, { timeout: 10_000 });
    if (sequence !== ledgerRequest) return;
    const files = data.files || [];
    renderStatistics(data.summary || {});
    renderLedger(files);
    const summary = $("ledgerSummary");
    if (summary) {
      summary.textContent = data.message || `共 ${files.length} 个文件`;
    }
  } catch (error) {
    if (sequence === ledgerRequest) {
      const summary = $("ledgerSummary");
      if (summary) summary.textContent = "台账读取失败。" + error.message;
    }
  }
}

function renderResult(data, label) {
  latestResult = data;
  const rows = data.rows || [];
  const lastQueryTime = $("lastQueryTime");
  if (lastQueryTime) {
    lastQueryTime.textContent = new Date().toLocaleString("zh-CN", { hour12: false });
  }
  const lastTask = $("lastTask");
  if (lastTask) lastTask.textContent = label + " · " + (data.message || `共 ${rows.length} 条`);
  const resultHeading = $("resultHeading");
  if (resultHeading) resultHeading.textContent = label + "明细";
  const recordCount = $("recordCount");
  if (recordCount) recordCount.textContent = rows.length + " 条";
  show("resultNotice", withLogNumber(data.message || `共 ${rows.length} 条`, data.logId), "success");
  renderTable($("recordsTable"), operator.result_columns, rows, "本次操作没有明细。");
  renderStatistics(data.summary || {});
  if (root.classList.contains("active")) showView("ledger");
  else loadLedger();
}

function setActionsEnabled() {
  for (const name of ["uploadBtn", "queryBtn"]) {
    const el = $(name);
    if (el) el.disabled = Boolean(activeAction) || !operator;
  }
  for (const id of ["gx-openBrowser", "gx-refreshStatus"]) {
    const el = document.getElementById(id);
    if (el) el.disabled = Boolean(activeAction);
  }
  for (const button of root.querySelectorAll(".gx-ledger-delete")) {
    button.disabled = Boolean(activeAction);
  }
}

async function runAction(noticeId, progress, execute) {
  if (activeAction) return;
  const action = {};
  activeAction = action;
  setActionsEnabled();
  show(noticeId, progress);
  const startedAt = Date.now();
  // 带「已等待 N 秒」—— 只靠后端 hint 有两个坑：hint 为空时提示框不刷新
  // （用户以为卡死而反复点）；即使 hint 正常，几十秒的等待看起来仍像静止。
  const timer = setInterval(() => {
    if (activeAction !== action) return;
    const waited = Math.max(0, Math.round((Date.now() - startedAt) / 1000));
    show(noticeId, `${progress}（已等待 ${waited} 秒）`, "info");
  }, 3000);
  try {
    await execute();
  } catch (error) {
    show(noticeId, error.message, "error");
  } finally {
    clearInterval(timer);
    activeAction = undefined;
    setActionsEnabled();
  }
}

/** 轮询浏览器状态，让用户看得到「在动」。 */
async function refreshStatus() {
  const dot = $("browserDot");
  const text = $("browserText");
  if (!dot || !text) return;
  try {
    const status = await request(api + "browser-status", {}, { timeout: 5000 });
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

/** 打开浏览器：唤起 + 摆窗口 + 打开登录页。 */
async function openBrowser() {
  if (activeAction) return;
  const action = {};
  activeAction = action;
  setActionsEnabled();
  show("browserNotice", "正在打开广西电信专用 Chrome…");
  const startedAt = Date.now();
  const timer = setInterval(() => {
    if (activeAction !== action) return;
    const waited = Math.max(0, Math.round((Date.now() - startedAt) / 1000));
    show("browserNotice", `正在打开广西电信专用 Chrome…（已等待 ${waited} 秒）`, "info");
  }, 3000);
  try {
    const result = await request(api + "browser-wakeup", {}, { timeout: 120_000 });
    const pages = (result.pages || []).filter((u) => u && !u.startsWith("chrome://"));
    const detail = pages.length ? `当前页面：${pages[0]}` : "";
    show(
      "browserNotice",
      withLogNumber(
        "专用 Chrome 已打开并摆到屏幕上，请在窗口里完成登录。" + (detail ? " " + detail : ""),
        result.logId
      ),
      "success"
    );
  } catch (error) {
    show("browserNotice", "打开失败：" + error.message, "error");
  } finally {
    clearInterval(timer);
    activeAction = undefined;
    setActionsEnabled();
    refreshStatus();
  }
}

async function submitUpload(event) {
  event.preventDefault();
  const form = $("uploadForm");
  if (!form) return;
  const fileInput = form.querySelector('input[name="excel_file"]');
  if (!fileInput || !fileInput.files || !fileInput.files.length) {
    show("uploadNotice", "请先选择要上传的报备文件。", "error");
    return;
  }
  const body = new FormData(form);
  await runAction("uploadNotice", "正在导入并登记台账…", async () => {
    // 唤醒失败由正式业务接口继续诊断登录状态。
    await request(api + "browser-wakeup", {}, { timeout: 60_000 }).catch(() => undefined);
    const data = await request(api + "batch-import", { method: "POST", body });
    show("uploadNotice", withLogNumber(data.message, data.logId), "success");
    renderResult(data, "上报");
  });
}

async function submitQuery(event) {
  event.preventDefault();
  const form = $("queryForm");
  if (!form) return;
  const filename = (form.querySelector('input[name="filename"]')?.value || "").trim();
  await runAction("queryNotice", "正在按入库时间查询并回填台账…", async () => {
    await request(api + "browser-wakeup", {}, { timeout: 60_000 }).catch(() => undefined);
    const query = filename ? "?" + new URLSearchParams({ filename }) : "";
    const data = await request(api + "sync-status" + query);
    show("queryNotice", withLogNumber(data.message, data.logId), "success");
    renderResult(data, "查询");
  });
}

async function init() {
  try {
    const data = await request("/api/operators", {}, { timeout: 10_000 });
    operator = (data.operators || []).find((item) => item.id === "gx_telecom");
  } catch {
    operator = null;
  }
  if (!operator) {
    show("browserNotice", "读取运营商配置失败，请刷新页面重试。", "error");
    setActionsEnabled();
    return;
  }
  renderFields($("uploadFields"), operator.upload_fields || []);
  renderFields($("queryFields"), operator.query_fields || []);
  renderStatistics({});
  setActionsEnabled();

  for (const button of navigation) {
    button.addEventListener("click", () => showView(button.dataset.gxView, true));
  }
  $("uploadForm")?.addEventListener("submit", submitUpload);
  $("queryForm")?.addEventListener("submit", submitQuery);
  document.getElementById("gx-openBrowser")?.addEventListener("click", openBrowser);
  document.getElementById("gx-refreshStatus")?.addEventListener("click", refreshStatus);
  $("refreshLedger")?.addEventListener("click", loadLedger);

  refreshStatus();
  if (root.classList.contains("active")) showView(activeView);
}

root.addEventListener("guangxi-tab-shown", () => {
  refreshStatus();
  if (operator) showView(activeView);
});
init();
