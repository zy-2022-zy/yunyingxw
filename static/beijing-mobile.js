import {downloadNotice, saveWorkbenchDownload} from "/local-storage.js";

const root = document.getElementById("page-beijing");
const $ = id => root.querySelector("#" + id);
const reportNavButtons = document.querySelectorAll("#beijing-nav [data-bj-view]");
const apiBase = "/api/beijing-mobile";
const defaultMainQueryLimit = 100;
const chinaMonthFormatter = new Intl.DateTimeFormat("zh-CN", {timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit"});
let busy = false;
let portalLoginTaskId = null;
let portViews = [];
let historyLoad = 0;
let followCurrentMonth = true;

function chinaMonth(offset = 0) {
  const parts = chinaMonthFormatter.formatToParts(new Date());
  const year = Number(parts.find(part => part.type === "year").value);
  const month = Number(parts.find(part => part.type === "month").value);
  return new Date(Date.UTC(year, month - 1 + offset, 1)).toISOString().slice(0, 7);
}

function updateMonthShortcuts() {
  const value = $("bjEntryYear").value + "-" + $("bjEntryMonth").value;
  $("bjEntryCurrentMonth").setAttribute("aria-pressed", String(value === chinaMonth()));
  $("bjEntryPreviousMonth").setAttribute("aria-pressed", String(value === chinaMonth(-1)));
}

function setEntryMonth(offset = 0) {
  const [year, month] = chinaMonth(offset).split("-");
  $("bjEntryYear").value = year;
  $("bjEntryMonth").value = month;
  updateMonthShortcuts();
}

function entryMonthEdited() {
  followCurrentMonth = false;
  updateMonthShortcuts();
}

setEntryMonth();
$("bjEntryYear").addEventListener("input", entryMonthEdited);
$("bjEntryMonth").addEventListener("change", entryMonthEdited);
$("bjEntryCurrentMonth").addEventListener("click", () => {
  followCurrentMonth = true;
  setEntryMonth();
});
$("bjEntryPreviousMonth").addEventListener("click", () => {
  followCurrentMonth = false;
  setEntryMonth(-1);
});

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

function setBusy(value) {
  busy = value;
  $("portalLogin").disabled = value;
  $("fillPortRetryList").disabled = value;
  root.querySelectorAll(".bj-month-filter :is(input, select, button), #portManagement :is(input, textarea, button), #bjImportView form :is(input, button), #bjRecentImports :is(input, button)")
    .forEach(control => { control.disabled = value; });
}

function showReportView(view, focus = false) {
  $("bjImportView").hidden = view !== "import";
  $("bjQueryView").hidden = view !== "query";
  for (const button of reportNavButtons) {
    const active = button.dataset.bjView === view;
    button.classList.toggle("active", active);
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  const heading = $("bjPageHeading");
  heading.textContent = view === "import" ? "北京移动端口报备" : "北京移动端口查询";
  document.getElementById("crumb").textContent = heading.textContent;
  if (focus) {
    window.scrollTo(0, 0);
    heading.focus({preventScroll: true});
  }
}

for (const button of reportNavButtons) {
  button.addEventListener("click", () => {
    showReportView(button.dataset.bjView, true);
    if (button.dataset.bjView === "query") refreshRecentImports();
  });
}

async function activePortalTask() {
  if (portalLoginTaskId) return portalLoginTaskId;
  const {portal_task_id, items} = await request("/tasks");
  return portal_task_id || items.find(task => task.status === "waiting_manual_login" && task.title === "北京移动门户登录")?.task_id;
}

function readChildPorts() {
  return [...new Set($("managementChildPorts").value.split(/[\s,，;；、]+/).filter(Boolean))];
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

function portWorkbookLink(workbookId, filename) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "btn bj-workbook-download";
  button.textContent = "下载回填文件";
  button.setAttribute("aria-label", "下载回填文件 " + filename);
  button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      const response = await fetch(apiBase + "/port-workbooks/" + encodeURIComponent(workbookId));
      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw new Error(withLogNumber(data.detail || "下载回填文件失败", response.headers.get("X-Request-ID")));
      }
      await saveWorkbenchDownload(await response.blob(), filename, "beijing-mobile");
    } catch (error) {
      downloadNotice(error.message);
    } finally {
      button.disabled = false;
    }
  });
  return button;
}

async function refreshRecentImports() {
  const load = ++historyLoad;
  const feedback = $("bjRecentImportsStatus");
  const container = $("bjRecentImports");
  try {
    const {items} = await request("/port-imports");
    if (load !== historyLoad) return;
    container.hidden = !items.length;
    feedback.hidden = items.length > 0;
    if (!items.length) {
      feedback.textContent = "暂无上传记录。";
      return;
    }

    const table = tableWithHeaders(["文件名", "上传时间", "子端口", "提交状态"]);
    const body = table.createTBody();
    const labels = {submitted: ["已提交", "good"], unconfirmed: ["待确认", "retry"], failed: ["提交失败", "failed"]};
    for (const item of items) {
      const row = body.insertRow();
      const file = document.createElement("div");
      file.className = "bj-history-file";
      const name = document.createElement("span");
      name.textContent = item.filename;
      const button = document.createElement("button");
      button.type = "button";
      button.className = "btn";
      button.textContent = "查询";
      button.setAttribute("aria-label", "查询 " + item.filename);
      button.disabled = busy;
      file.append(name);
      const legacyName = document.createElement("input");
      if (!item.portal_filename) {
        legacyName.className = "bj-legacy-file-name";
        legacyName.type = "text";
        legacyName.maxLength = 255;
        legacyName.disabled = busy;
        legacyName.placeholder = "填门户文件名";
        legacyName.setAttribute("aria-label", "门户文件名 · " + item.filename);
        file.append(legacyName);
      }
      button.addEventListener("click", () => {
        const portalFilename = item.portal_filename || legacyName.value.trim();
        if (!portalFilename) {
          show("这条旧记录需要填写「文件历史查询」中显示的完整文件名。", "warning", "bjRecentQueryNotice");
          legacyName.focus();
          return;
        }
        runPortQuery(button, "/port-import-status/file-history", {upload_id: item.upload_id, portal_filename: portalFilename}, item.filename);
      });
      file.append(button);
      if (item.workbook_id) file.append(portWorkbookLink(item.workbook_id, item.filename));
      row.insertCell().append(file);
      row.insertCell().textContent = new Date(item.uploaded_at).toLocaleString("zh-CN", {hour12: false});
      row.insertCell().textContent = item.child_port_count + " 个";
      appendBadge(row, labels[item.status]);
    }
    container.replaceChildren(table);
  } catch (error) {
    if (load !== historyLoad) return;
    feedback.hidden = false;
    feedback.textContent = error.status === 404 || error.status === 405
      ? "请重启本地服务，加载上传记录。" : "上传记录读取失败。";
  }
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
    history_passed: ["文件导入成功", "good"],
    passed: ["校验通过", "good"],
    missing: ["未查到录入", "review"],
    error: ["录入待补查", "retry"]
  };
  const managementLabels = {
    found: ["已查到", "good"],
    missing: ["未查到", "review"],
    error: ["管理待补查", "retry"]
  };
  const reportLabels = {success: ["报备成功", "good"], failed: ["报备失败", "failed"], review: ["审核中", "review"]};
  const awaitingSync = management === "missing" && child.report_status === "review";
  const outcome = entry === "failed" ? "failed"
    : entry === "error" || management === "error" ? "retry"
    : child.report_status === "failed" ? "report-failed"
    : child.report_status === "success" ? "success" : "review";
  const notes = {
    failed: child.failure_reasons.join("\n") || "录入页未返回失败原因。",
    "report-failed": (child.report_failure_reasons || []).join("\n") || "门户未返回报备失败原因。",
    retry: child.entry_error || child.management_error || "重试后仍未取得结果，可按子端口补查。",
    review: awaitingSync ? "管理页复查后仍暂无数据，等待门户同步记录。"
      : child.report_status === "review" ? "等待审核或上报结果。"
      : entry === "missing" ? "按本次条件未查到录入记录。"
      : "录入页校验状态：" + (child.entry_statuses.filter(Boolean).join(" / ") || "空白")
  };
  return {
    port: child.child_port,
    mainPorts: child.main_ports.join(" / "),
    entry: entryLabels[entry] || ["状态待确认", "review"],
    management: awaitingSync ? ["待审核", "review"]
      : reportLabels[child.report_status] || managementLabels[management] || ["未查询", "neutral"],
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

  const table = tableWithHeaders(["子端口号", "录入结果", "报备状态", "原因 / 说明"]);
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
  const counts = {all: result.children.length, failed: 0, "report-failed": 0, success: 0, retry: 0, review: 0};
  const priority = {failed: 0, "report-failed": 1, retry: 2, review: 3, success: 4};
  portViews = result.children.map(portView).sort((left, right) => priority[left.outcome] - priority[right.outcome]);
  for (const view of portViews) counts[view.outcome]++;
  for (const button of $("portResultFilters").querySelectorAll("button")) {
    button.querySelector("strong").textContent = counts[button.dataset.filter];
  }
  renderPortSummary("all");
  const history = result.file_history;
  const statusOnly = Boolean(history && (history.state !== "completed" || history.message && !result.children.length));
  $("portResultFilters").hidden = statusOnly;
  $("portSummary").hidden = statusOnly;
  const historyNotice = $("portFileHistoryNotice");
  historyNotice.className = "notice";
  historyNotice.textContent = "";
  const messages = [];
  if (history) {
    const summary = ["门户文件「" + history.filename + "」", history.status && "导入状态 " + history.status,
      history.success_count != null && "导入成功 " + history.success_count + " 条",
      history.failed_count != null && "导入失败 " + history.failed_count + " 条", history.batch_id && "批次 " + history.batch_id];
    messages.push(summary.filter(Boolean).join(" · "), history.message);
  }
  if (result.query_file?.invalid_count) {
    const file = result.query_file;
    const items = file.invalid_rows.join("、") + (file.invalid_count > file.invalid_rows.length ? " 等" : "");
    messages.push("跳过了 " + file.invalid_count + " 行格式无效的子端口。请核对 " + items + "。");
  }
  if (messages.length) {
    const warning = result.query_file?.invalid_count || (history && (history.failed_count || history.state !== "completed"));
    show(messages.filter(Boolean).join("\n"), warning ? "warning" : "info", "portFileHistoryNotice");
  }

  $("portRetrySection").hidden = retryPorts.length === 0;
  $("portRetrySection").open = retryPorts.length > 0;
  $("portRetryHeading").textContent = "待补查子端口（" + retryPorts.length + " 个）";
  $("portRetryList").value = retryPorts.join("\n");
  $("portRetryStatus").textContent = "重试后仍未查完，可将这些号码填入子端口批量查询。";
  renderPortTable($("entryResult"), result.entry.columns, result.entry.rows,
    result.entry_error ? "录入查询未完成，详情见子端口汇总。" : "录入页暂无记录。", result.entry.row_hints);
  renderPortTable($("managementResult"), result.management.columns, result.management.rows,
    result.management.target_count === 0 ? "本次没有导入通过的子端口，跳过管理查询。"
      : result.management_error ? "管理页查询未完成。" : "管理页复查后仍暂无记录。", result.management.row_hints);
  $("entryResultCount").textContent = result.entry.total + " 条";
  $("managementResultCount").textContent = result.management.total + " 条";
  $("entryResult").closest("details").hidden = statusOnly || result.entry.queried === false;
  $("managementResult").closest("details").hidden = statusOnly || (Boolean(history) && result.management.target_count === 0);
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
  $("managementPortalFilename").value = $("portFileHistoryNotice").dataset.filename || "";
  show("已填入待补查号码，点击「开始查询」即可补查。", "info", "managementNotice");
  $("portManagement").scrollIntoView({block: "start"});
  $("managementChildPorts").focus({preventScroll: true});
});

function submitPortQuery(event) {
  event.preventDefault();
  if (busy) return;
  const form = event.currentTarget;
  const childMode = form.id === "portChildForm";
  const mainPort = childMode ? null : $("managementMainPort").value.trim();
  const childPorts = childMode ? readChildPorts() : [];
  const portalFilename = childMode ? $("managementPortalFilename").value.trim() : "";
  const maxRows = childMode ? null : Number($("managementMaxRows").value || defaultMainQueryLimit);
  if (childMode ? !childPorts.length && !portalFilename : !mainPort) {
    show(childMode ? "请填写子端口号或门户文件名。" : "请填写主端口号。", "error", "managementNotice");
    return;
  }
  if (maxRows !== null && (!Number.isSafeInteger(maxRows) || maxRows < 1)) {
    show("最多查询条数请输入正整数。", "error", "managementNotice");
    return;
  }
  const submit = form.querySelector("button[type=submit]");
  return runPortQuery(submit, "/port-status/search/file-history", {
    main_port: mainPort, child_ports: childPorts, max_rows: maxRows, portal_filename: portalFilename || null
  });
}

async function runPortQuery(submit, endpoint, filters, filename = "") {
  if (busy) return;
  const noticeId = filename ? "bjRecentQueryNotice" : "managementNotice";
  const yearInput = $("bjEntryYear");
  const monthInput = $("bjEntryMonth");
  if (followCurrentMonth) setEntryMonth();
  if (!/^[1-9]\d{3}$/.test(yearInput.value) || !monthInput.value) {
    show("请填写有效的年份并选择月份。", "error", noticeId);
    (monthInput.value ? yearInput : monthInput).focus();
    return;
  }
  const entryMonth = yearInput.value + "-" + monthInput.value;
  const otherNotice = $(filename ? "managementNotice" : "bjRecentQueryNotice");
  otherNotice.className = "notice";
  otherNotice.textContent = "";
  const originalLabel = submit.textContent;
  setBusy(true);
  submit.textContent = "查询中…";
  $("portQueryResults").hidden = true;
  const excelMode = filters instanceof FormData;
  const progress = excelMode ? "正在读取 Excel 子端口并核对文件导入状态。" : filename || filters.portal_filename ? "正在查询文件导入状态及子端口结果。"
    : "正在查询 " + entryMonth + " 创建的录入记录，并核对管理页。";
  show(progress + "遇到单条超时会先查其他号码，最后再补查。", "info", noticeId);
  try {
    const taskId = await activePortalTask();
    if (!taskId) {
      show("请先连接北京移动 VPN，再用门户 Chrome 登录并打开行业短信实名制系统，再开始查询。", "warning", noticeId);
      $("portalLogin").scrollIntoView({block: "nearest"});
      return;
    }
    const options = {method: "POST"};
    if (excelMode) {
      filters.set("entry_month", entryMonth);
      options.body = filters;
    } else {
      options.headers = {"Content-Type": "application/json"};
      options.body = JSON.stringify({...filters, entry_month: entryMonth});
    }
    const result = await request("/tasks/" + encodeURIComponent(taskId) + endpoint, options);
    const counts = renderPortWorkflow(result);
    $("portFileHistoryNotice").dataset.filename = result.file_history?.filename || "";
    const scope = [filename && "上传文件「" + filename + "」", result.query_file && "查询 Excel「" + result.query_file.filename + "」",
      result.entry.queried !== false && "创建月份 " + result.entry_month, result.main_port && "主端口号 " + result.main_port,
      result.child_ports.length && "指定子端口 " + result.child_ports.length + " 个"];
    const entryCount = result.entry.limited
      ? "已达到上限，查询录入记录前 " + result.entry.total + " 条（共 " + result.entry.source_total + " 条）"
      : result.entry.queried !== false && "录入 " + result.entry.total + " 条";
    const managementCount = result.management.target_count > 0 && "报备成功 " + counts.success + " 个";
    $("portResultScope").textContent = [...scope, entryCount, managementCount].filter(Boolean).join(" · ");
    const status = result.file_history?.message || (counts.retry ? "查询结束，部分子端口待补查。"
      : counts.failed || counts["report-failed"] || counts.review || result.query_file?.invalid_count ? "查询结束，请查看结果中标出的记录。"
      : counts.all ? "查询完成。" : "查询完成，未查到记录。");
    const warning = counts.failed || counts["report-failed"] || counts.retry || counts.review
      || result.file_history?.failed_count || result.query_file?.invalid_count;
    show(withLogNumber(status, result.logId), warning ? "warning" : "info", noticeId);
    if (root.classList.contains("active") && !$("bjQueryView").hidden) {
      $("portResultsHeading").focus({preventScroll: true});
      $("portResultsHeading").scrollIntoView({block: "start"});
    }
  } catch (error) {
    const message = error.status === 405
      ? "请重启本地服务，加载新版查询。"
      : error.message;
    show(message, "error", noticeId);
  } finally {
    setBusy(false);
    submit.textContent = originalLabel;
  }
}

$("portManagementForm").addEventListener("submit", submitPortQuery);
$("portChildForm").addEventListener("submit", submitPortQuery);
$("portExcelForm").addEventListener("submit", event => {
  event.preventDefault();
  if (busy) return;
  const form = event.currentTarget;
  const file = $("managementPortExcel").files[0];
  if (!file || !/\.xlsx$/i.test(file.name)) {
    show("请选择 .xlsx 端口导入文件。", "error", "managementNotice");
    return;
  }
  if (file.size > 50 * 1024 * 1024) {
    show("Excel 文件不能超过 50 MB。", "error", "managementNotice");
    return;
  }
  const filters = new FormData(form);
  if (!$("managementExcelPortalFilename").value.trim()) filters.delete("portal_filename");
  return runPortQuery(form.querySelector("button[type=submit]"), "/port-status/search/by-file-history", filters);
});

function materialStatusMessage(material) {
  const batch = material.batch_id && "批次号 " + material.batch_id;
  const count = material.active_count != null && "正常生效 " + material.active_count + "/" + material.expected_count + " 条";
  return [material.message, batch, count].filter(Boolean).join("\n");
}

function renderMaterialRecords(container, material) {
  container.replaceChildren();
  if (!material.records?.length) return;
  const details = document.createElement("details");
  details.className = "bj-result-detail bj-material-records";
  const title = document.createElement("summary");
  title.textContent = "查看本批材料状态（" + material.records.length + " 条）";
  const table = document.createElement("div");
  table.className = "table-wrap";
  const rows = material.records.map(record => ({"文件名称": record.filename, "状态": record.status || "待确认"}));
  renderPortTable(table, ["文件名称", "状态"], rows, "");
  details.append(title, table);
  container.append(details);
}

for (const form of root.querySelectorAll("[data-bj-material]")) {
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (busy) return;
    const feedback = form.querySelector(".notice").id;
    const records = form.querySelector("[data-material-records]");
    records.replaceChildren();
    const files = new FormData(form);
    if ([...files.values()].some(file => file.size > 50 * 1024 * 1024)) {
      show("单个导入文件不能超过 50 MB。", "error", feedback);
      return;
    }
    const button = form.querySelector("[type=submit]");
    const label = button.textContent;
    setBusy(true);
    button.textContent = "处理中…";
    show("正在上传并查询本次批次。材料较多时需要等待门户解析。", "info", feedback);
    try {
      const taskId = await activePortalTask();
      if (!taskId) {
        show("请先连接北京移动 VPN，再用门户 Chrome 登录并打开行业短信实名制系统。", "warning", feedback);
        return;
      }
      const result = await request("/tasks/" + encodeURIComponent(taskId) + "/material-import/" + form.dataset.bjMaterial,
        {method: "POST", body: files});
      renderMaterialRecords(records, result);
      show(withLogNumber(materialStatusMessage(result), result.logId), result.status === "submitted" ? "success" : "warning", feedback);
      if (result.status === "submitted") form.reset();
    } catch (error) {
      show(error.message, "error", feedback);
    } finally {
      button.textContent = label;
      setBusy(false);
    }
  });
}

function renderImportResults(result) {
  const workbook = $("bjImportWorkbook");
  workbook.replaceChildren();
  workbook.hidden = !result.workbook_id;
  if (result.workbook_id) {
    const filename = document.createElement("span");
    filename.textContent = "回填后的 Excel · " + result.filename;
    workbook.append(filename, portWorkbookLink(result.workbook_id, result.filename));
  }
  const labels = {submitted: "全部正常生效", processing: "等待生效", failed: "失败",
    unconfirmed: "需核对", deferred: "未开始", skipped: "查找已有材料"};
  const inputs = {"签名核验材料": ["bjSignatureExcel", "bjSignatureZip"], "承诺书": ["bjConsentExcel", "bjConsentZip"]};
  const items = result.materials.map(material => {
    if (material.status === "submitted") {
      for (const id of inputs[material.material] || []) $(id).value = "";
    }
    const item = document.createElement("li");
    const title = document.createElement("strong");
    title.textContent = material.material + " · " + labels[material.status];
    item.append(title, "  " + materialStatusMessage(material).replaceAll("\n", " · "));
    const records = document.createElement("div");
    renderMaterialRecords(records, material);
    if (records.childElementCount) item.append(records);
    return item;
  });
  $("bjMaterialResults").replaceChildren(...items);
  for (const [section, table, notes] of [
    ["bjImportIssueSection", "bjImportIssues", result.issues],
    ["bjImportWarningSection", "bjImportWarnings", result.warnings || []]
  ]) {
    const rows = notes.map(note => ({
      "Excel 行号": note.row, "真实发送端口号": note.port, "企业签名": note.signature,
      "单位名称": note.company, "原因 / 说明": note.reasons.join("\n")
    }));
    const columns = ["Excel 行号", "真实发送端口号", "企业签名", "单位名称", "原因 / 说明"];
    renderPortTable($(table), columns, rows, "");
    $(section).hidden = rows.length === 0;
  }
  $("bjImportResults").hidden = false;
}

$("bjImportForm").addEventListener("submit", async event => {
  event.preventDefault();
  if (busy) return;
  const files = new FormData(event.currentTarget);
  const feedback = "bjImportNotice";
  for (const [key, file] of [...files]) {
    if (file.size > 50 * 1024 * 1024) {
      show("单个导入文件不能超过 50 MB。", "error", feedback);
      return;
    }
    if (!file.name) files.delete(key);
  }
  for (const [kind, label] of [["signature", "签名核验材料"], ["consent", "承诺书"]]) {
    if (files.has(kind + "_excel") !== files.has(kind + "_zip")) {
      show("补传「" + label + "」时，请同时选择 Excel 和 ZIP。", "error", feedback);
      return;
    }
  }
  setBusy(true);
  $("bjImportSubmit").textContent = "处理中…";
  $("bjImportResults").hidden = true;
  show("正在处理材料并核对状态。补传材料全部生效后会回填文件名，再提交端口 Excel。", "info", feedback);
  try {
    const taskId = await activePortalTask();
    if (!taskId) {
      show("请先连接北京移动 VPN，再用门户 Chrome 登录并打开行业短信实名制系统。", "warning", feedback);
      return;
    }
    const result = await request("/tasks/" + encodeURIComponent(taskId) + "/port-import", {method: "POST", body: files});
    renderImportResults(result);
    const next = result.upload_id ? "可在「端口查询」的最近上传记录中核对这个文件。" : "";
    if (result.upload_id) refreshRecentImports();
    const warnings = result.warnings?.length || 0;
    const detail = [result.message, result.portal_warning, next, "端口记录 " + result.row_count + " 条",
      result.issues.length && "需处理 " + result.issues.length + " 条",
      warnings && "另有 " + warnings + " 条材料状态提示"].filter(Boolean).join("\n");
    show(withLogNumber(detail, result.logId), result.status === "submitted" && !result.portal_warning ? "success" : "warning", feedback);
    if (root.classList.contains("active") && !$("bjImportView").hidden) $("bjImportResultHeading").focus();
  } catch (error) {
    const message = error.status === 405 || error.status === 404
      ? "上传入口不可用，请确认已重启本地服务并打开当前登录会话。" : error.message;
    show(message, "error", feedback);
  } finally {
    setBusy(false);
    $("bjImportSubmit").textContent = "开始上传";
  }
});

$("portalLogin").addEventListener("click", async () => {
  if (busy) return;
  setBusy(true);
  show("正在打开北京移动专用 Chrome…");
  try {
    const result = await request("/login", {method: "POST"});
    portalLoginTaskId = result.task_id;
    show(withLogNumber(result.message, result.logId), "success");
  } catch (error) {
    show(error.message, "error");
  } finally {
    setBusy(false);
  }
});

function refreshTab() {
  showReportView($("bjImportView").hidden ? "query" : "import");
  if (followCurrentMonth && !busy) setEntryMonth();
  refreshRecentImports();
}

root.addEventListener("beijing-tab-shown", refreshTab);
if (root.classList.contains("active")) refreshTab();
