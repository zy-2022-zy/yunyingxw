/* 广西电信引流报备前端。
 *
 * 和集团实名共用同一个页面容器（#page-guangxi）、同一个浏览器、同一套样式，
 * 所以这里只管三个引流子视图：引流上传 / 引流查询 / 引流台账。
 *
 * 侧边栏两套菜单（data-gx-view / data-gxd-view）共用一个 nav，
 * 切换时两边都要互斥隐藏 —— 只隐藏自己那套会两套面板叠在一起。
 */

const root = document.getElementById("page-guangxi");
const $ = (id) => root.querySelector("#gxd-" + id);
const gxdNavigation = [...document.querySelectorAll("#guangxi-nav [data-gxd-view]")];
const gxNavigation = [...document.querySelectorAll("#guangxi-nav [data-gx-view]")];
const api = "/api/gx/drainage/";
const browserApi = "/api/gx/port/";
const titles = {
  upload: "广西电信引流上传",
  query: "广西电信引流查询",
  ledger: "广西电信引流台账",
};

/* 台账明细列。
 * 「综合状态」是业务视角（待审核 → 审核通过 / 审核失败），
 * 后面保留站点原始字段方便回站点核对。 */
const ledgerColumns = [
  "序号", "综合状态", "子端口号", "主端口号", "子端口企业名称",
  "企业签名", "业务大类", "业务细类", "模板名称",
  "状态", "处理状态", "审核意见", "入库时间", "状态历史",
];

/* 查询结果表列：把「匹配阶段」放最前，让用户一眼看出有没有匹配上。 */
const queryColumns = [
  "匹配阶段", "综合状态", "子端口号", "模板名称",
  "状态", "处理状态", "审核意见",
  "入库时间", "子端口企业名称", "企业签名", "状态变化",
];

let operator;
let activeView = "upload";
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

/** 切到引流的一个子视图。
 *
 * 侧边栏两套菜单共用一个 nav：切到引流时必须把实名的 section 也藏掉，
 * 否则两套面板会叠在一起。同理，实名那边点菜单时也要把引流的面板藏掉
 * （见 init 里给 gxNavigation 挂的监听）。
 */
function showView(view, focus = false) {
  activeView = view;
  for (const button of gxdNavigation) {
    const current = button.dataset.gxdView === view;
    const section = $(button.dataset.gxdView);
    if (section) section.hidden = !current;
    button.classList.toggle("active", current);
    if (current) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  for (const button of gxNavigation) {
    button.classList.remove("active");
    button.removeAttribute("aria-current");
    const section = root.querySelector("#gx-" + button.dataset.gxView);
    if (section) section.hidden = true;
  }
  const heading = root.querySelector("#gx-heading");
  if (heading) heading.textContent = titles[view] || "广西电信引流";
  const crumb = document.getElementById("crumb");
  if (crumb) crumb.textContent = titles[view] || "广西电信引流";
  if (focus) {
    window.scrollTo(0, 0);
    if (heading) heading.focus({ preventScroll: true });
  }
  if (operator && view === "ledger") loadLedger();
}

/** 把引流面板全部藏掉（实名那边切菜单时调用）。 */
function hideAll() {
  for (const button of gxdNavigation) {
    const section = $(button.dataset.gxdView);
    if (section) section.hidden = true;
    button.classList.remove("active");
    button.removeAttribute("aria-current");
  }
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
    sPending: summary["待审核"],
    sPassed: summary["审核通过"],
    sFailed: summary["审核失败"],
    sUnfinal: summary["未终态"],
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

/** 状态彩色标签。
 *
 * 引流的状态比实名简单：状态列只有「审核通过 / 审核失败」两种终态，
 * 空值就是还在待审核。「处理状态」（已处理/未处理）是附属信息，
 * 用中性色别抢主信息。
 */
const GREEN = ["审核通过", "已处理"];
const RED = ["审核失败"];
const AMBER = ["待审核", "未处理"];

function statusTag(value) {
  const text = String(value ?? "").trim();
  if (!text || text === "-") return '<span class="tag">—</span>';
  if (GREEN.includes(text)) return '<span class="tag green">' + esc(text) + "</span>";
  if (RED.includes(text)) return '<span class="tag red">' + esc(text) + "</span>";
  if (AMBER.includes(text)) return '<span class="tag orange">' + esc(text) + "</span>";
  return '<span class="tag blue">' + esc(text) + "</span>";
}

function stageTag(value) {
  const text = String(value ?? "").trim();
  if (!text) return '<span class="tag">未匹配</span>';
  return '<span class="tag green">' + esc(text) + "</span>";
}

function valueCell(key, value) {
  if (key === "综合状态" || key === "状态" || key === "处理状态") return statusTag(value);
  if (key === "匹配阶段") return stageTag(value);
  if (key === "状态变化") return value ? '<span class="tag green">已更新</span>' : "—";
  if (key === "状态历史") {
    const text = String(value ?? "").trim();
    return text ? '<span class="gxd-history">' + esc(text) + "</span>" : "—";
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
    target.textContent = "暂无引流台账记录。";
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
      remove.className = "btn gxd-ledger-delete";
      remove.textContent = "删除此文件台账";
      remove.disabled = Boolean(activeAction);
      remove.addEventListener("click", () => {
        if (activeAction) return;
        const filename = file["文件名"];
        if (!window.confirm(`确定删除引流台账中的「${filename}」及其 ${rows.length} 条明细？`)) return;
        runAction("ledgerNotice", "正在删除引流台账记录…", async () => {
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
      controls.className = "gxd-ledger-controls";
      controls.append(remove);

      const table = document.createElement("div");
      renderTable(
        table,
        makeColumns(ledgerColumns),
        rows.map((row) => ({
          ...row,
          状态历史: (row["状态历史"] || [])
            .map((item) => {
              const parts = [item["时间"], item["状态"]].filter(Boolean);
              const from = item["来源"];
              return from ? parts.join(" → ") + "（" + from + "）" : parts.join(" → ");
            })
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
      if (summary) summary.textContent = "引流台账读取失败。" + error.message;
    }
  }
}

/** 渲染本次查询情况。引流只有一步，所以不叫「阶段」。 */
function renderStages(results) {
  const panel = $("stagePanel");
  const view = $("stageView");
  if (!panel || !view) return;
  const files = (results || []).filter((r) => !r["错误"] && (r["阶段"] || []).length);
  if (!files.length) {
    panel.hidden = true;
    view.replaceChildren();
    return;
  }
  panel.hidden = false;

  const blocks = files.map((res) => {
    const box = document.createElement("div");
    box.className = "gxd-stage-file";
    const head = document.createElement("div");
    head.className = "gxd-stage-head";
    head.textContent =
      res["文件名"] + " · 查询日期 " + (res["查询日期"] || "—") +
      " · 台账 " + (res["台账明细数"] ?? 0) + " 条";
    box.append(head);

    const list = document.createElement("ol");
    list.className = "gxd-stage-list";
    (res["阶段"] || []).forEach((stage) => {
      const item = document.createElement("li");
      const name = document.createElement("strong");
      name.textContent = stage["阶段"];
      const detail = document.createElement("span");
      detail.textContent =
        "页面查到 " + (stage["页面查到行数"] ?? 0) + " 行，" +
        "台账 " + (stage["本阶段目标数"] ?? 0) + " 条，" +
        "匹配 " + (stage["匹配数"] ?? 0) + " 条，" +
        "状态变化 " + (stage["状态变化数"] ?? 0) + " 条" +
        (stage["未匹配页面行"]
          ? "（另有 " + stage["未匹配页面行"] + " 行是同日其它批次，已排除）"
          : "");
      item.append(name, detail);
      list.append(item);
    });
    box.append(list);

    if (res["未匹配台账明细"]) {
      const warn = document.createElement("div");
      warn.className = "gxd-stage-warn";
      warn.textContent =
        "有 " + res["未匹配台账明细"] + " 条明细页面上查不到（可能数据被删或日期不对）";
      box.append(warn);
    }

    // 键冲突：同一天同一子端口有多条记录，双键只能配到第一条 —— 必须让用户看见
    const conflicts = res["键冲突"] || [];
    if (conflicts.length) {
      const warn = document.createElement("div");
      warn.className = "gxd-stage-warn";
      const ports = conflicts.map((c) => c["子端口号"]).join("、");
      warn.textContent =
        "⚠️ 有 " + conflicts.length + " 个子端口在同一天出现多条记录（" + ports + "），" +
        "按「入库日期 + 子端口号」匹配只能配到第一条，其余明细拿到的是同一个状态，请人工核对。";
      box.append(warn);
    }
    return box;
  });

  view.replaceChildren(...blocks);
}

function renderResult(data, label) {
  latestResult = data;
  const rows = data.rows || [];
  const resultHeading = $("resultHeading");
  if (resultHeading) resultHeading.textContent = label + "明细";
  const recordCount = $("recordCount");
  if (recordCount) recordCount.textContent = rows.length + " 条";
  show("resultNotice", withLogNumber(data.message || `共 ${rows.length} 条`, data.logId), "success");
  const columns = label.includes("查询") ? makeColumns(queryColumns) : operator.result_columns;
  renderTable($("recordsTable"), columns, rows, "本次操作没有明细。");
  renderStages(data.results);
  showView("ledger");
}

function setActionsEnabled() {
  for (const name of ["uploadBtn", "queryBtn"]) {
    const el = $(name);
    if (el) el.disabled = Boolean(activeAction) || !operator;
  }
  for (const button of root.querySelectorAll(".gxd-ledger-delete")) {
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
  // 带「已等待 N 秒」—— 只靠后端 hint 会让用户以为卡死而反复点。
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

async function submitUpload(event) {
  event.preventDefault();
  const form = $("uploadForm");
  if (!form) return;
  const fileInput = form.querySelector('input[name="excel_file"]');
  if (!fileInput || !fileInput.files || !fileInput.files.length) {
    show("uploadNotice", "请先选择要上传的引流报备文件。", "error");
    return;
  }
  const body = new FormData(form);
  await runAction("uploadNotice", "正在导入引流文件并登记台账…", async () => {
    // 唤醒失败由正式业务接口继续诊断登录状态。
    await request(browserApi + "browser-wakeup", {}, { timeout: 60_000 }).catch(() => undefined);
    const data = await request(api + "batch-import", { method: "POST", body });
    show("uploadNotice", withLogNumber(data.message, data.logId), "success");
    renderResult(data, "引流上报");
  });
}

async function submitQuery(event) {
  event.preventDefault();
  const form = $("queryForm");
  if (!form) return;
  const filename = (form.querySelector('input[name="filename"]')?.value || "").trim();
  await runAction("queryNotice", "正在按入库时间查询引流状态并回填台账…", async () => {
    await request(browserApi + "browser-wakeup", {}, { timeout: 60_000 }).catch(() => undefined);
    const query = filename ? "?" + new URLSearchParams({ filename }) : "";
    const data = await request(api + "sync-status" + query);
    show("queryNotice", withLogNumber(data.message, data.logId), "success");
    renderResult(data, "引流查询");
  });
}

async function init() {
  try {
    const data = await request("/api/operators", {}, { timeout: 10_000 });
    operator = (data.operators || []).find((item) => item.id === "gx_drainage");
  } catch {
    operator = null;
  }
  if (!operator) {
    show("uploadNotice", "读取引流配置失败，请刷新页面重试。", "error");
    setActionsEnabled();
    return;
  }
  renderFields($("uploadFields"), operator.upload_fields || []);
  renderFields($("queryFields"), operator.query_fields || []);
  renderStatistics({});
  setActionsEnabled();

  for (const button of gxdNavigation) {
    button.addEventListener("click", () => showView(button.dataset.gxdView, true));
  }
  // 实名那边点菜单时要把引流面板藏掉 —— 两套菜单共用一个 nav，
  // 各自只隐藏自己那套会两套面板叠在一起。
  for (const button of gxNavigation) {
    button.addEventListener("click", hideAll);
  }
  $("uploadForm")?.addEventListener("submit", submitUpload);
  $("queryForm")?.addEventListener("submit", submitQuery);
  $("refreshLedger")?.addEventListener("click", loadLedger);

  // 默认停在引流上传，用户点了菜单才切 —— 不主动抢实名的视图。
  hideAll();
}

// 切回广西电信 Tab 时，如果上次停在引流视图就恢复它。
root.addEventListener("guangxi-tab-shown", () => {
  const onDrainage = gxdNavigation.some(
    (button) => button.classList.contains("active")
  );
  if (onDrainage && operator) showView(activeView);
});

init();
