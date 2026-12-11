import { formatHistoryTime, rememberQuery, showQuery } from "./hangzhou-telecom-workspace.js?v=query-workspace";

const byId = id => document.getElementById("hz-signature-" + id);
const queryForm = byId("query");
const dialog = byId("dialog");
const application = byId("application");
const signatureType = byId("type");
const attachment1 = byId("attach1");
const attachment2 = byId("attach2");
const prev = byId("prev");
const next = byId("next");
const pageSize = 10;
const uploadLimit = 50 * 1024 * 1024;
const signatureTypes = [
  { name: "商标类", fields: ["商标名称", "商标编号", "注册人名称", "注册日期", "商标截止时间", "国际分类"], dates: [4, 5], proof: "商标证明（PDF）" },
  { name: "专利类", fields: ["发明名称", "专利权人", "专利证书号", "专利号", "专利生效日期", "专利截止日期"], dates: [5, 6], proof: "专利证明（PDF）" },
  { name: "软著类", fields: ["软件名称", "著作权人", "证书号", "软著生效日期", "软著截止日期"], dates: [4, 5], proof: "软著证明（PDF）" },
  { name: "网站类", fields: ["网站域名 / 服务名称", "主办单位名称", "ICP 备案 / 许可证号", "审核通过日期"], dates: [4], proof: "工信部备案查询截图（JPG / PNG）", image: true },
  { name: "公司简称类", fields: ["法定代表人", "公司成立日期", "公司存续时间"], dates: [2, 3], proof: "市场监管总局简称查询截图（JPG / PNG）", image: true },
  { name: "管控类" },
];
const statuses = [
  ["待提交申请", "unknown"],
  ["待市公司开通审核", "pending"],
  ["待省公司审核", "pending"],
  ["审核通过", "approved"],
  ["待审核人修改实名信息", "pending"],
];
let activeQuery;
let lastQuery;
let submitting = false;

for (const [index, type] of signatureTypes.entries()) {
  const value = String(index + 1);
  signatureType.add(new Option(type.name, value));
  byId("filter-type").add(new Option(type.name, value));
}
for (const [index, [label]] of statuses.entries()) {
  byId("filter-status").add(new Option(label, String(index + 1)));
}

function feedback(id, text, error = false) {
  const message = byId(id);
  message.textContent = text;
  message.classList.toggle("is-error", error);
  message.hidden = !text;
}

async function request(path, options, fallback) {
  let response;
  try {
    response = await fetch("/api/hangzhou-telecom/signatures" + path, { method: "POST", ...options });
  } catch (error) {
    if (error.name === "AbortError") throw error;
    throw new Error(path ? "无法连接本机服务，请检查服务状态。" : "与本机服务的连接中断。请先查询申请记录，再决定是否再次提交。");
  }
  const payload = await response.json().catch(() => null);
  if (response.ok && payload) return payload;
  const detail = response.status === 404 || response.status === 405
    ? "本机服务尚未加载签名申请接口，请打开更新后的服务。"
    : typeof payload?.detail === "string" ? payload.detail : fallback;
  throw new Error(withLogNumber(detail, response.headers.get("X-Request-ID")));
}

function appendCell(row, primary, secondary) {
  const cell = row.insertCell();
  cell.textContent = primary || "—";
  if (secondary) {
    const small = document.createElement("small");
    small.textContent = secondary;
    cell.append(small);
  }
}

function renderResults(result, time) {
  const body = byId("rows");
  body.replaceChildren();
  for (const record of result.records) {
    const row = body.insertRow();
    appendCell(row, record.signature, record.signature_type_name || signatureTypes[record.signature_type - 1]?.name);
    appendCell(row, record.company_name, record.credit_code);
    const [label, style] = statuses[record.signature_status - 1] || ["待核对", "unknown"];
    const badge = document.createElement("span");
    badge.className = "hz-tag " + style;
    badge.textContent = record.signature_status_name || label;
    row.insertCell().append(badge);
    appendCell(row, record.created_at, record.created_by);
    appendCell(row, record.reviewed_at);
    appendCell(row, record.review_city_name || record.review_city_code);
  }
  byId("table-wrap").hidden = result.records.length === 0;
  const source = time ? `历史结果 · ${formatHistoryTime(time)} · ` : "";
  byId("count").textContent = `${source}第 ${result.page} 页 · ${result.records.length} 条`;
  prev.disabled = Boolean(time) || result.page <= 1;
  next.disabled = Boolean(time) || !result.possibly_has_more;
  byId("results").hidden = false;
  feedback("query-message", result.records.length ? "" : "本页没有符合条件的申请记录。");
}

async function search(params, remember = false) {
  activeQuery?.abort();
  const controller = new AbortController();
  activeQuery = controller;
  byId("results").hidden = true;
  feedback("query-message", "正在查询签名申请…");
  try {
    const result = await request("/query", {
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(params),
      signal: controller.signal,
    }, "签名申请查询失败，请检查查询条件。");
    if (activeQuery !== controller) return;
    lastQuery = params;
    renderResults(result);
    if (remember) rememberQuery("signature", params, result);
  } catch (error) {
    if (activeQuery === controller) feedback("query-message", error.message, true);
  } finally {
    if (activeQuery === controller) activeQuery = undefined;
  }
}

function searchParams() {
  const data = new FormData(queryForm);
  const params = { page: 1, rows: pageSize };
  for (const name of ["company_name", "signature", "credit_code", "created_by", "review_city_code"]) {
    const value = data.get(name).trim();
    if (value) params[name] = value;
  }
  for (const name of ["signature_type", "signature_status"]) {
    const value = data.get(name);
    if (value) params[name] = Number(value);
  }
  for (const [key, label] of [["created", "创建"], ["reviewed", "审核"]]) {
    const start = data.get(key + "_start");
    const end = data.get(key + "_end");
    if (start && end && end < start) throw new Error(label + "结束日期不能早于开始日期。");
    if (start || end) params[key + "_range"] = (start || end) + "#" + (end || start);
  }
  return params;
}

function updateMaterials() {
  const type = signatureTypes[signatureType.value - 1];
  const custom = byId("custom");
  custom.replaceChildren();
  byId("materials").hidden = !type;
  attachment2.value = "";
  attachment1.accept = type?.fields ? ".pdf" : "";
  attachment2.accept = type?.fields ? (type.image ? ".jpg,.jpeg,.png" : ".pdf") : "";
  byId("attach-label1").textContent = type?.fields ? "单位证件（PDF）" : "附件 1（选填）";
  byId("attach-label2").textContent = type?.proof || "附件 2（选填）";
  byId("material-hint").textContent = type?.fields
    ? "正式提交需补齐以下字段及两份附件。每份附件最大 50 MB。"
    : "每份附件最大 50 MB。";
  for (const [index, name] of (type?.fields || []).entries()) {
    const number = index + 1;
    const field = document.createElement("div");
    field.className = "field";
    const input = document.createElement("input");
    input.id = `hz-signature-custom-${number}`;
    input.name = `custom_field${number}`;
    input.type = type.dates.includes(number) ? "date" : "text";
    const label = document.createElement("label");
    label.htmlFor = input.id;
    label.textContent = name;
    field.append(label, input);
    custom.append(field);
  }
}

function validateApplication(data, status) {
  for (const [name, label] of [["company_name", "企业名称"], ["credit_code", "统一社会信用代码"], ["signature", "申请签名"]]) {
    if (!data.get(name)) throw new Error(`请填写${label}。`);
  }
  const type = signatureTypes[signatureType.value - 1];
  const missing = (type.fields || []).filter((_, index) => !data.get(`custom_field${index + 1}`));
  for (const [input, label] of [[attachment1, "单位证件"], [attachment2, "签名证明材料"]]) {
    const file = input.files[0];
    if (!file) {
      data.delete(input.name);
      if (type.fields) missing.push(label);
      continue;
    }
    if (!file.size || file.size > uploadLimit) throw new Error(`${file.name}需为非空文件，大小不能超过 50 MB。`);
    if (input.accept && !input.accept.split(",").some(suffix => file.name.toLowerCase().endsWith(suffix))) {
      throw new Error(`${label}的文件格式有误，请选择 ${input.accept.replaceAll(",", "、")} 文件。`);
    }
  }
  if (status === "2" && missing.length) throw new Error("请补齐 " + missing.join("、") + "。");
}

byId("query-view").addEventListener("hz-restore-query", ({ detail: entry }) => {
  queryForm.reset();
  const filter = entry.filter;
  for (const name of ["company_name", "signature", "credit_code", "created_by", "review_city_code", "signature_type", "signature_status"]) {
    queryForm.elements[name].value = filter[name] ?? "";
  }
  for (const key of ["created", "reviewed"]) {
    const [start = "", end = ""] = filter[key + "_range"]?.split("#") || [];
    queryForm.elements[key + "_start"].value = start;
    queryForm.elements[key + "_end"].value = end;
  }
  queryForm.querySelector("details").open = ["credit_code", "created_by", "review_city_code", "created_range", "reviewed_range"]
    .some(name => Boolean(filter[name]));
  renderResults(entry.result, entry.time);
});
queryForm.addEventListener("submit", event => {
  event.preventDefault();
  try {
    search(searchParams(), true);
  } catch (error) {
    activeQuery?.abort();
    activeQuery = undefined;
    feedback("query-message", error.message, true);
  }
});
queryForm.addEventListener("reset", () => {
  activeQuery?.abort();
  activeQuery = undefined;
  byId("results").hidden = true;
  feedback("query-message", "");
  feedback("receipt", "");
});
for (const [button, delta] of [[prev, -1], [next, 1]]) {
  button.addEventListener("click", () => search({ ...lastQuery, page: lastQuery.page + delta }));
}

byId("new").addEventListener("click", () => dialog.showModal());
byId("open-query").addEventListener("click", () => showQuery("signature"));
byId("close").addEventListener("click", () => dialog.close());
dialog.addEventListener("cancel", event => {
  if (submitting) event.preventDefault();
});
signatureType.addEventListener("change", updateMaterials);

application.addEventListener("submit", async event => {
  event.preventDefault();
  if (submitting) return;
  const status = event.submitter?.value || "1";
  const data = new FormData(application);
  for (const [name, value] of [...data]) {
    if (typeof value !== "string") continue;
    const cleaned = value.trim();
    if (cleaned) data.set(name, cleaned);
    else data.delete(name);
  }
  data.set("signature_status", status);
  try {
    validateApplication(data, status);
  } catch (error) {
    feedback("write-message", error.message, true);
    return;
  }
  const draft = status === "1";
  const action = draft ? "暂存" : "正式提交";
  if (!window.confirm(`确认将「${data.get("signature")}」${action}到杭州电信正式平台？`)) return;
  submitting = true;
  const buttons = [...application.querySelectorAll("button"), byId("close")];
  for (const button of buttons) button.disabled = true;
  application.setAttribute("aria-busy", "true");
  feedback("write-message", `正在${action}申请…`);
  try {
    const result = await request("", { body: data }, "申请处理失败。请检查申请材料，或先查询申请记录确认是否已受理。");
    application.reset();
    updateMaterials();
    feedback("write-message", "");
    dialog.close();
    queryForm.reset();
    byId("filter-name").value = result.company_name;
    byId("filter-text").value = result.signature;
    feedback("receipt", result.status === "draft_saved" ? "申请已暂存到运营商平台。" : "运营商已接收申请。请在列表查询审核进度。");
    showQuery("signature");
    search(searchParams(), true);
  } catch (error) {
    feedback("write-message", error.message, true);
  } finally {
    application.removeAttribute("aria-busy");
    for (const button of buttons) button.disabled = false;
    submitting = false;
  }
});
