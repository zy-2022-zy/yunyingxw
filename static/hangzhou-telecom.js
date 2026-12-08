const byId = id => document.getElementById("hz-" + id);
const reportForm = byId("report-form");
const queryForm = byId("query-form");
const materials = byId("materials");
const portsField = byId("ports");
const keyword = byId("keyword");
const statusFilter = byId("status");
const dialog = byId("record-dialog");
const portLimit = 10;

const statuses = {
  pending: { label: "待集团审核", tone: "pending" },
  approved: { label: "审核通过", tone: "approved" },
  invalid: { label: "校验失败", tone: "failed", correctable: true },
  rejected: { label: "审核失败", tone: "failed", correctable: true },
  unknown: { label: "待核对", tone: "unknown" },
};

const example = {
  companyName: "杭州示例科技有限公司",
  pport: "10690000",
  cportsignature: "示例通知",
  businessType: "4",
  smsmb: "【示例通知】您的订单已发货，请注意查收。",
  unitIdType: "2",
  companyNum: "DEMO00000000000000",
  registName: "测试责任人",
  agencyName: "测试经办人",
  legalCertificationType: "3",
  agencyCertificationType: "3",
  legalCertificationID: "DEMO-01",
  agencyCertificationID: "DEMO-02",
  registStartTime: "2026-01-01",
  registEndTime: "2028-12-31",
  accesstime: "2026-01-01",
  smsPortusage: "订单通知",
  locationOfOPServerRoom: "杭州示例运营商机房",
  locationOfSPServerRoom: "杭州示例企业机房",
  businessCategory: "01",
  businessCategorySub: "01",
};

const records = [
  { number: 5, cport: "106900000105", status: "pending", reason: "浙江校验通过，等待集团审核。" },
  { number: 4, cport: "106900000104", status: "rejected", reason: "授权结束日期早于开始日期，请核对授权书。",
    changes: { registEndTime: "2025-12-31" } },
  { number: 3, cport: "106900000103", status: "approved", reason: "审核通过。" },
  { number: 2, cport: "106900000102", status: "invalid", reason: "短信模板中的签名与子端口签名不一致。",
    changes: { smsmb: "【其它签名】您的订单已发货。" } },
  { number: 1, cport: "106900000101", status: "unknown", reason: "模拟提交超时，需要核对平台是否收单。" },
].map(({ number, changes, ...record }) => ({
  ...record,
  batch: batchId(number),
  values: { ...example, ...changes },
  time: new Date(Date.now() - (6 - number) * 3600 * 1000),
}));
let nextBatch = 6;
let detailRecord;

const dateTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai",
  dateStyle: "short",
  timeStyle: "short",
});

function batchId(number) {
  return "HZ-DEMO-" + String(number).padStart(3, "0");
}

function node(tag, text, className) {
  const element = document.createElement(tag);
  if (text) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function statusTag(status) {
  const { label, tone } = statuses[status];
  return node("span", label, "hz-tag " + tone);
}

function showFeedback(element, message, error = false) {
  element.textContent = message;
  element.hidden = !message;
  element.classList.toggle("is-error", error);
}

function readPorts() {
  return portsField.value.split(/[\s,，;；、]+/).filter(Boolean);
}

function updatePortCount() {
  const count = readPorts().length;
  const counter = byId("port-count");
  counter.textContent = count + " / " + portLimit;
  counter.classList.toggle("over-limit", count > portLimit);
}

function fillReport(values, ports) {
  reportForm.reset();
  for (const [name, value] of Object.entries(values)) {
    reportForm.elements.namedItem(name).value = value;
  }
  portsField.value = ports.join("\n");
  updatePortCount();
}

function showView(view, focus = true) {
  const headings = {
    report: ["子端口报备", "批量填写子端口，校验通过后提交。"],
    query: ["演示结果查询", "按报备单号、客户或端口查找结果，查看逐条审核进度。"],
    live: ["运营商查询", "从杭州电信平台查询子端口和审核失败记录。"],
  };
  for (const name of Object.keys(headings)) byId(name + "-view").hidden = name !== view;
  byId("demo-indicator").hidden = view === "live";
  const [heading, description] = headings[view];
  const title = byId("title");
  title.textContent = heading;
  byId("description").textContent = description;
  for (const button of document.querySelectorAll("#hangzhou-nav [data-hz-view]")) {
    const active = button.dataset.hzView === view;
    button.classList.toggle("active", active);
    if (active) button.setAttribute("aria-current", "page");
    else button.removeAttribute("aria-current");
  }
  if (focus) {
    window.scrollTo(0, 0);
    title.focus({ preventScroll: true });
  }
}

function showRecord(record) {
  detailRecord = record;
  const details = byId("record-detail");
  details.replaceChildren();
  for (const [label, value] of [
    ["报备单号", record.batch],
    ["客户单位", record.values.companyName],
    ["所属主端口", record.values.pport],
    ["子端口", record.cport],
    ["签名", record.values.cportsignature],
    ["提交时间", dateTime.format(record.time)],
    ["审核状态", statuses[record.status].label],
    ["处理说明", record.reason],
  ]) {
    details.append(node("dt", label), node("dd", value));
  }
  byId("correction").hidden = !statuses[record.status].correctable;
  dialog.showModal();
}

function renderRecent() {
  const recent = byId("recent-list");
  recent.replaceChildren();
  for (const record of records.slice(0, 3)) {
    const button = node("button", "", "hz-recent-item");
    button.type = "button";
    const line = node("span", "", "hz-recent-line");
    line.append(node("strong", record.cport), statusTag(record.status));
    button.append(line, node("small", record.values.companyName + " · " + dateTime.format(record.time)));
    button.addEventListener("click", () => showRecord(record));
    recent.append(button);
  }
}

function renderResults() {
  const search = keyword.value.trim().toLowerCase();
  const status = statusFilter.value;
  const matches = records.filter(record =>
    (!status || record.status === status) &&
    [record.batch, record.values.companyName, record.values.pport, record.cport, record.values.cportsignature]
      .some(value => value.toLowerCase().includes(search)),
  );

  byId("total").textContent = records.length;
  byId("pending").textContent = records.filter(record => record.status === "pending").length;
  byId("approved").textContent = records.filter(record => record.status === "approved").length;
  byId("failed").textContent = records.filter(record => statuses[record.status].correctable).length;
  byId("unknown").textContent = records.filter(record => record.status === "unknown").length;
  byId("result-count").textContent = "显示 " + matches.length + " 条 · 共 " + records.length + " 条";
  byId("table-wrap").hidden = matches.length === 0;
  byId("no-results").hidden = matches.length > 0;

  const body = byId("results-body");
  body.replaceChildren();
  for (const record of matches) {
    const row = body.insertRow();
    row.insertCell().append(node("strong", record.cport), node("small", record.values.pport));
    row.insertCell().append(node("strong", record.values.companyName), node("small", record.values.cportsignature));
    row.insertCell().append(statusTag(record.status));
    row.insertCell().append(node("strong", dateTime.format(record.time)), node("small", record.batch));
    const button = node("button", "详情", "btn");
    button.type = "button";
    button.setAttribute("aria-label", record.cport + " 报备详情");
    button.addEventListener("click", () => showRecord(record));
    row.insertCell().append(button);
  }
}

function reportProblem(field, message) {
  showFeedback(byId("form-feedback"), message, true);
  field.focus();
}

function readReport() {
  for (const field of reportForm.elements) {
    if (field.required && field.type === "text") field.value = field.value.trim();
  }
  const invalid = [...reportForm.elements].find(field => field.willValidate && !field.validity.valid);
  if (invalid && materials.contains(invalid)) materials.open = true;
  return reportForm.reportValidity() ? Object.fromEntries(new FormData(reportForm)) : null;
}

reportForm.addEventListener("submit", event => {
  event.preventDefault();
  showFeedback(byId("form-feedback"), "");
  const data = readReport();
  if (!data) return;

  const ports = readPorts();
  if (!ports.length || ports.length > portLimit || ports.some(port => !/^[0-9]+$/.test(port))) {
    reportProblem(portsField, "请输入 1 至 10 个子端口，端口号只可包含数字。");
    return;
  }
  if (new Set(ports).size !== ports.length) {
    reportProblem(portsField, "子端口清单中有重复项，请去重后再提交。");
    return;
  }
  const signature = data.smsmb.match(/【([^【】]+)】/);
  const brackets = data.smsmb.match(/[【】]/g) || [];
  if (!signature || brackets.length !== 2 || signature[1] !== data.cportsignature) {
    reportProblem(byId("template"), "短信模板应有一组【签名】，内容须与子端口签名一致。");
    return;
  }
  if (data.registEndTime < data.registStartTime) {
    materials.open = true;
    reportProblem(byId("auth-end"), "授权结束日期不能早于开始日期。");
    return;
  }
  const active = records.find(record =>
    record.values.pport === data.pport && ports.includes(record.cport) && !statuses[record.status].correctable,
  );
  if (active) {
    reportProblem(portsField, "子端口 " + active.cport + " 已有待审核、待核对或已通过的记录，请先查看结果。");
    return;
  }

  const { ports: _portText, ...values } = data;
  const batch = batchId(nextBatch++);
  const time = new Date();
  records.unshift(...ports.map(cport => ({
    cport, batch, time, values, status: "pending", reason: "演示回执：已通过提交校验，等待集团审核。",
  })));
  reportForm.reset();
  materials.open = false;
  keyword.value = batch;
  statusFilter.value = "";
  renderRecent();
  renderResults();
  showFeedback(byId("query-feedback"), "演示单 " + batch + " 已生成，共 " + ports.length + " 条待集团审核。");
  showView("query");
});

for (const [value, { label }] of Object.entries(statuses)) {
  statusFilter.add(new Option(label, value));
}
for (const button of document.querySelectorAll("[data-hz-view]")) {
  button.addEventListener("click", () => showView(button.dataset.hzView));
}
portsField.addEventListener("input", updatePortCount);
reportForm.addEventListener("reset", () => {
  showFeedback(byId("form-feedback"), "");
  setTimeout(updatePortCount, 0);
});
byId("fill-example").addEventListener("click", () => {
  const samplePorts = Array.from({ length: 3 }, (_, index) => example.pport + String(200 + nextBatch * 10 + index));
  fillReport(example, samplePorts);
  materials.open = false;
  byId("company").focus();
  showFeedback(byId("form-feedback"), "已填入示例资料，可以直接点击演示上报。");
});
queryForm.addEventListener("submit", event => {
  event.preventDefault();
  showFeedback(byId("query-feedback"), "");
  renderResults();
});
queryForm.addEventListener("reset", event => {
  event.preventDefault();
  keyword.value = "";
  statusFilter.value = "";
  showFeedback(byId("query-feedback"), "");
  renderResults();
});
byId("correct").addEventListener("click", () => {
  const record = detailRecord;
  if (!statuses[record?.status]?.correctable) return;
  dialog.close();
  fillReport(record.values, [record.cport]);
  materials.open = record.status === "rejected";
  showView("report");
  showFeedback(byId("form-feedback"), "已带入子端口 " + record.cport + "。" + record.reason);
});

showView("report", false);
renderRecent();
renderResults();
