const root = document.getElementById("page-shanghai");
const $ = id => root.querySelector("#sh-" + id);
const navigation = [...document.querySelectorAll("#shanghai-nav [data-sh-view]")];
const api = "/api/sh/port/";
const titles = {overview: "上海移动工作台", upload: "上海移动上报", query: "上海移动状态查询", ledger: "上海移动报备台账"};
const historyKey = "sh_adhoc_history";
const adHocColumns = ["主端口", "子端口号", "端口类型", "企业名称", "操作类型", "审批状态", "状态", "同步集团时间",
  "同步网关时间", "集团回执", "网关回执", "上传时间", "失败原因"];
const ledgerColumns = ["序号", "子端口号", "端口类型", "企业名称", "操作类型", "状态", "同步集团时间", "同步网关时间",
  "集团回执", "网关回执", "失败原因", "上报时间", "查询备注", "状态历史"];
const ledgerExportColumns = ["序号", "子端口号", "主端口", "端口类型", "接入省", "接入地市", "信息报送单位", "企业名称",
  "企业签名", "操作类型", "码号使用范围", "状态", "审批状态", "失败原因", "同步集团时间", "同步网关时间", "集团回执",
  "网关回执", "上报时间", "页面上传时间", "查询备注", "最近查询时间"];

let operator;
let configuration;
let activeView = "overview";
let adHocMode = "main";
let activeAction;
let latestResult;
let ledgerRequest = 0;

function show(id, message, tone = "info") {
  const notice = $(id);
  notice.textContent = message;
  notice.className = message ? "notice show " + tone : "notice";
}

async function request(path, options = {}, {timeout = 20 * 60_000, binary = false} = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeout);
  try {
    const response = await fetch(path, {...options, signal: controller.signal});
    const id = response.headers.get("X-Request-ID");
    if (binary && response.ok) return await response.blob();
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const detail = Array.isArray(data.detail) ? data.detail.map(item => item.msg).join("；") : data.detail;
      throw new Error(withLogNumber(detail || "请求失败（HTTP " + response.status + "）", id));
    }
    return {...data, logId: id};
  } catch (error) {
    if (controller.signal.aborted) throw new Error("请求超时，请检查上海移动门户中的当前操作。");
    if (error instanceof TypeError) throw new Error("无法连接本地服务，请确认服务正在运行。");
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

function showView(view, focus = false) {
  activeView = view;
  for (const button of navigation) {
    const current = button.dataset.shView === view;
    $(button.dataset.shView).hidden = !current;
    button.classList.toggle("active", current);
    if (current) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  $("heading").textContent = titles[view];
  document.getElementById("crumb").textContent = titles[view];
  if (focus) {
    window.scrollTo(0, 0);
    $("heading").focus({preventScroll: true});
  }
  if (operator && (view === "overview" || view === "ledger")) loadLedger();
}

function renderFields(target, fields) {
  const controls = fields.map(field => {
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
  const counts = summary.status_counts || {};
  const totals = {sTotal: summary.total, sSuccess: counts["同步成功"], sFailed: counts["上传失败"], sPending: summary.query_target_count};
  $("statCards").innerHTML = operator.stat_cards.map(card => '<div class="stat"><div class="stat-top">' + esc(card.label)
    + "</div><strong>" + esc(totals[card.key] ?? "—") + "</strong><small>" + esc(card.tip) + "</small></div>").join("");
}

function valueCell(key, value) {
  if (["同步集团时间", "同步网关时间", "集团回执", "网关回执"].includes(key)) {
    const text = String(value ?? "").trim();
    if (!text) return '<span class="tag" title="尚未同步">空</span>';
    const failed = key.endsWith("回执") && !/SUCCESS/i.test(text);
    return '<span class="tag ' + (failed ? "red" : "green") + '">' + esc(text) + "</span>";
  }
  return ["状态", "审批状态"].includes(key) ? tag(value) : esc(value ?? "—") || "—";
}

function renderTable(target, columns, rows, emptyText) {
  target.classList.toggle("empty", !rows.length);
  if (!rows.length) {
    target.textContent = emptyText;
    return;
  }
  const header = columns.map(({label}) => '<th scope="col">' + esc(label) + "</th>").join("");
  const body = rows.map(row => "<tr>" + columns.map(({key}) => '<td class="' + (key === "状态历史" ? "sh-status-history" : "")
    + '">' + valueCell(key, row[key]) + "</td>").join("") + "</tr>").join("");
  target.innerHTML = '<div class="table-wrap"><table><thead><tr>' + header + "</tr></thead><tbody>" + body + "</tbody></table></div>";
}

function makeColumns(names) {
  return names.map(name => ({label: name, key: name}));
}

function renderLedger(files) {
  const target = $("ledgerView");
  target.classList.toggle("empty", !files.length);
  if (!files.length) {
    target.textContent = "暂无台账记录。";
    return;
  }
  target.replaceChildren(...files.map(file => {
    const group = document.createElement("details");
    group.className = "file-group";
    const title = document.createElement("summary");
    title.className = "file-title";
    const rows = file["明细"] || [];
    title.textContent = [file["文件名"], rows.length + " 条", file["导入时间"], file["授权书"] && "授权书 " + file["授权书"]]
      .filter(Boolean).join(" · ");
    const body = document.createElement("div");
    body.className = "file-body";
    const button = document.createElement("button");
    button.type = "button";
    button.className = "btn";
    button.textContent = "导出此文件台账";
    button.disabled = !rows.length;
    button.addEventListener("click", () => exportXlsx(ledgerExportColumns, rows, String(file["文件名"] || "台账").replace(/\.xlsx?$/i, "") + "-台账"));
    const remove = document.createElement("button");
    remove.type = "button";
    remove.className = "btn sh-ledger-delete";
    remove.textContent = "删除此文件台账";
    remove.disabled = Boolean(activeAction);
    remove.addEventListener("click", () => {
      if (activeAction) return;
      const filename = file["文件名"];
      if (!window.confirm(`确定删除本地台账中的「${filename}」及其 ${rows.length} 条明细？`)) return;
      runAction("ledgerNotice", "正在删除本地台账记录…", async () => {
        const result = await request(api + "ledger/file?" + new URLSearchParams({filename}), {method: "DELETE"}, {timeout: 10_000});
        await loadLedger();
        show("ledgerNotice", withLogNumber(result.message, result.logId), "success");
      });
    });
    const controls = document.createElement("div");
    controls.className = "sh-ledger-controls";
    controls.append(button, remove);
    const table = document.createElement("div");
    renderTable(table, makeColumns(ledgerColumns), rows.map(row => ({
      ...row, 状态历史: (row["状态历史"] || []).map(item => [item["时间"], item["状态"]].filter(Boolean).join(" → ")).join("；"),
    })), "暂无明细。");
    body.append(controls, table);
    group.append(title, body);
    return group;
  }));
}

async function loadLedger() {
  const sequence = ++ledgerRequest;
  try {
    const data = await request(api + "ledger", {}, {timeout: 10_000});
    if (sequence !== ledgerRequest) return;
    const files = data.files || [];
    const summary = data.summary || {};
    renderStatistics(summary);
    renderLedger(files);
    $("ledgerSummary").textContent = data.message || ("共 " + files.length + " 个文件");
  } catch (error) {
    if (sequence === ledgerRequest) $("ledgerSummary").textContent = "台账读取失败。" + error.message;
  }
}

function renderResult(data, label) {
  latestResult = data;
  const rows = data.rows || [];
  $("lastQueryTime").textContent = new Date().toLocaleString("zh-CN", {hour12: false});
  $("lastTask").textContent = label + " · " + (data.message || "共 " + rows.length + " 条");
  $("resultHeading").textContent = label + "明细";
  $("recordCount").textContent = rows.length + " 条";
  show("resultNotice", withLogNumber(data.message || "共 " + rows.length + " 条", data.logId), "success");
  $("exportBtn").disabled = !rows.length;
  renderTable($("recordsTable"), operator.result_columns, rows, "本次操作没有明细。");
  if (root.classList.contains("active")) showView("ledger");
  else loadLedger();
}

function setActionsEnabled() {
  for (const name of ["uploadBtn", "queryBtn", "adHocBtn"]) $(name).disabled = Boolean(activeAction) || !operator;
  $("openBrowser").disabled = Boolean(activeAction);
  for (const button of root.querySelectorAll(".sh-ledger-delete")) button.disabled = Boolean(activeAction);
}

async function runAction(noticeId, progress, execute) {
  if (activeAction) return;
  const action = {};
  activeAction = action;
  setActionsEnabled();
  show(noticeId, progress);
  const startedAt = Date.now();
  // 轮询阶段提示，并带上「已等待 N 秒」。
  // 只靠后端 hint 有两个坑：hint 为空时提示框不刷新（用户登录完了界面
  // 却一直挂着「请填写登录账号」，以为卡死而反复点查询）；即使 hint 正常，
  // 一段几十秒的等待在外观上仍然像静止。带上秒数，用户能看出它在动。
  const timer = setInterval(async () => {
    try {
      const status = await request(api + "browser-status", {}, {timeout: 3500});
      if (activeAction !== action) return;
      const waited = Math.max(0, Math.round((Date.now() - startedAt) / 1000));
      const text = status.busy ? (status.hint || status.stage || "") : "";
      if (!text || text === "空闲") return;
      show(noticeId, text + "（已等待 " + waited + " 秒）", "warning");
    } catch {}
  }, 4000);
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

function wakeBrowser() {
  return request(api + "browser-wakeup", {}, {timeout: 60_000});
}

async function prepareBrowser() {
  // 唤醒失败由正式业务接口继续诊断登录状态。
  await wakeBrowser().catch(() => undefined);
}

function setAdHocMode(mode) {
  adHocMode = mode;
  const main = mode === "main";
  $("adHocMainField").hidden = !main;
  $("adHocSubField").hidden = main;
  $(main ? "adHocSub" : "adHocMain").value = "";
  $("adHocHint").textContent = main ? "查询该主端口下的全部记录。" : "查询该子端口的页面状态。";
  for (const button of $("adHocMode").querySelectorAll("button")) {
    const active = button.dataset.mode === mode;
    button.classList.toggle("active", active);
    button.setAttribute("aria-pressed", String(active));
  }
}

function readHistory() {
  try {
    const records = JSON.parse(localStorage.getItem(historyKey) || "[]");
    return Array.isArray(records) ? records : [];
  } catch {
    return [];
  }
}

function renderHistory() {
  const buttons = readHistory().map(record => {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "btn";
    const mode = record.main_port ? "main" : "sub";
    const number = record.main_port || record.sub_port;
    button.textContent = [mode === "main" ? "主 " + number : "子 " + number, record.total + " 条", record.time].join(" · ");
    button.addEventListener("click", () => {
      if (activeAction) return;
      setAdHocMode(mode);
      $(mode === "main" ? "adHocMain" : "adHocSub").value = number;
      $("adHocForm").requestSubmit();
    });
    return button;
  });
  $("adHocHistory").className = "sh-history";
  $("adHocHistory").replaceChildren(...buttons);
}

async function exportXlsx(headers, rows, filename) {
  show("exportNotice", "");
  try {
    const blob = await request(api + "export/xlsx", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({headers, rows, filename: filename + ".xlsx"}),
    }, {binary: true});
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename + ".xlsx";
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  } catch (error) {
    show("exportNotice", "导出失败。" + error.message, "error");
  }
}

async function initialize() {
  const {operators} = await request("/api/operators", {}, {timeout: 10_000});
  operator = operators.find(item => item.id === "sh_mobile");
  if (!operator) throw new Error("上海移动接口未注册。");
  renderFields($("uploadFields"), operator.upload_fields);
  renderFields($("queryFields"), operator.query_fields);
  renderStatistics();
  renderHistory();
  setActionsEnabled();
}

function showTab() {
  showView(activeView);
  if (!configuration) {
    configuration = initialize().then(() => {
      show("configNotice", "");
      if (activeView === "overview" || activeView === "ledger") loadLedger();
    }).catch(error => {
      show("configNotice", error.message, "error");
      configuration = undefined;
    });
  }
}

for (const button of navigation) button.addEventListener("click", () => showView(button.dataset.shView, true));
root.addEventListener("shanghai-tab-shown", showTab);
if (root.classList.contains("active")) showTab();

$("openBrowser").addEventListener("click", () => runAction("browserNotice", "正在打开上海移动专用 Chrome…", async () => {
  const result = await wakeBrowser();
  show("browserNotice", withLogNumber("已打开专用 Chrome，请在门户完成登录。", result.logId), "success");
}));

$("uploadForm").addEventListener("submit", event => {
  event.preventDefault();
  if (!operator || activeAction) return;
  const data = new FormData(event.currentTarget);
  if ([data.get("excel_file"), data.get("attachment_file")].some(file => file?.size > 50 * 1024 * 1024)) {
    show("uploadNotice", "单文件最大 50 MB。", "error");
    return;
  }
  runAction("uploadNotice", "正在打开浏览器并准备导入。", async () => {
    await prepareBrowser();
    const result = await request(operator.upload_path, {method: "POST", body: data});
    show("uploadNotice", withLogNumber(result.message, result.logId), "success");
    renderResult(result, "上传");
  });
});
$("uploadForm").addEventListener("reset", () => {
  if (!activeAction) show("uploadNotice", "");
});

$("queryForm").addEventListener("submit", event => {
  event.preventDefault();
  if (!operator || activeAction) return;
  const filename = String(new FormData(event.currentTarget).get("filename") || "").trim();
  const search = filename ? "?" + new URLSearchParams({filename}) : "";
  runAction("queryNotice", "正在打开浏览器，按审批状态导出并核对台账。", async () => {
    await prepareBrowser();
    const data = await request(operator.query_path + search, {method: operator.query_method});
    show("queryNotice", withLogNumber(data.message, data.logId), "success");
    renderResult(data, "状态查询");
  });
});

$("adHocMode").addEventListener("click", event => {
  const button = event.target.closest("[data-mode]");
  if (button && !activeAction) setAdHocMode(button.dataset.mode);
});
$("adHocClear").addEventListener("click", () => {
  if (activeAction) return;
  $("adHocMain").value = $("adHocSub").value = "";
  $("adHocResult").replaceChildren();
  show("adHocNotice", "");
});
$("adHocForm").addEventListener("submit", event => {
  event.preventDefault();
  if (!operator || activeAction) return;
  const main = adHocMode === "main";
  const number = $(main ? "adHocMain" : "adHocSub").value.trim();
  if (!number) {
    show("adHocNotice", main ? "请填写主端口号。" : "请填写子端口号。", "error");
    return;
  }
  const filters = main ? {main_port: number} : {sub_port: number};
  runAction("adHocNotice", "正在打开浏览器并查询端口。", async () => {
    await prepareBrowser();
    const data = await request(operator.ad_hoc_path + "?" + new URLSearchParams(filters), {}, {timeout: 30 * 60_000});
    const rows = data.rows || [];
    renderTable($("adHocResult"), makeColumns(adHocColumns), rows, "页面未查到记录。");
    const history = [{...filters, total: rows.length, time: new Date().toLocaleString("zh-CN", {hour12: false})}, ...readHistory()];
    try { localStorage.setItem(historyKey, JSON.stringify(history.slice(0, 20))); } catch {}
    renderHistory();
    show("adHocNotice", withLogNumber(data.message || "查询完成。", data.logId), "success");
  });
});

$("refreshLedger").addEventListener("click", loadLedger);
$("exportBtn").addEventListener("click", () => {
  if (latestResult?.rows?.length) exportXlsx(operator.result_columns.map(column => column.label), latestResult.rows, "上海移动报备核验结果");
});
