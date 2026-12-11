const byId = name => document.getElementById("hz-signature-batch-" + name);
const form = byId("form");
const dialog = byId("dialog");
const file = byId("file");
const attachments = byId("attachments");
const previewButton = byId("preview");
const submitButton = byId("submit");
const storeKey = "hangzhou-signature-last-batch";
const typeNames = ["商标类", "专利类", "软著类", "网站类", "公司简称类", "管控类"];
const states = {
  ready: ["校验通过", "approved"], invalid: ["待修正", "failed"], queued: ["待提交", "unknown"],
  sending: ["提交中", "pending"], submitted: ["平台已受理", "approved"], rejected: ["申请失败", "failed"],
  unknown: ["待核对", "pending"], not_sent: ["未提交", "unknown"],
};
let prepared;
let inRequest = false;
let timer;
let lastBatch;

function feedback(text, error = false) {
  const message = byId("message");
  message.textContent = text;
  message.classList.toggle("is-error", error);
  message.hidden = !text;
}

function lockForm(locked) {
  for (const control of [file, attachments, previewButton]) control.disabled = locked;
  submitButton.disabled = locked || !prepared?.batch_id;
}

function render(rows) {
  const counts = new Map();
  const body = byId("rows");
  body.replaceChildren();
  for (const record of rows) {
    const row = body.insertRow();
    row.insertCell().textContent = record.row_number;
    row.insertCell().textContent = record.company_name || "—";
    const signature = row.insertCell();
    signature.textContent = record.signature || "—";
    const type = typeNames[(record.signature_type || 0) - 1];
    if (type) {
      const small = document.createElement("small");
      small.textContent = type;
      signature.append(small);
    }
    const [label, tone] = states[record.status];
    const badge = document.createElement("span");
    badge.className = "hz-tag " + tone;
    badge.textContent = label;
    row.insertCell().append(badge);
    row.insertCell().textContent = record.message || "—";
    counts.set(label, (counts.get(label) || 0) + 1);
  }
  const summary = byId("summary");
  summary.textContent = [`共 ${rows.length} 条`, ...Array.from(counts, ([label, count]) => `${label} ${count} 条`)].join(" · ");
  summary.hidden = false;
  byId("results").hidden = false;
}

async function request(path, body) {
  const response = await fetch("/api/hangzhou-telecom/signatures/batch" + path, body ? { method: "POST", body } : {});
  const result = await response.json().catch(() => ({}));
  if (response.ok) return result;
  const error = new Error(withLogNumber(typeof result.detail === "string" ? result.detail : "签名批量申请请求失败。", response.headers.get("X-Request-ID")));
  error.status = response.status;
  throw error;
}

function latestBatch(id) {
  if (id) lastBatch = id;
  try {
    if (id) localStorage.setItem(storeKey, id);
    return localStorage.getItem(storeKey) || lastBatch;
  } catch {
    return lastBatch;
  }
}

function showReceipt(receipt) {
  prepared = undefined;
  render(receipt.rows);
  const running = receipt.state === "running";
  lockForm(running);
  if (running) {
    feedback("正在逐条提交，可关闭此窗口，稍后重新打开查看回执。");
    if (dialog.open) timer = setTimeout(() => readReceipt(receipt.batch_id), 1200);
    return;
  }
  const uncertain = receipt.rows.some(row => row.status === "unknown");
  feedback(uncertain ? "有申请待核对。请先查询签名申请列表，再处理待核对的行。" : "批量提交已结束，请查看逐行回执。", uncertain);
}

async function readReceipt(id, quiet = false) {
  if (inRequest) return;
  inRequest = true;
  try {
    showReceipt(await request("/" + encodeURIComponent(id)));
  } catch (error) {
    lockForm(false);
    if (!quiet || error.status !== 404) feedback(error.message, true);
  } finally {
    inRequest = false;
  }
}

byId("open").addEventListener("click", () => {
  dialog.showModal();
  const id = latestBatch();
  if (id && !prepared) readReceipt(id, true);
});
dialog.addEventListener("close", () => clearTimeout(timer));
form.addEventListener("change", () => {
  prepared = undefined;
  submitButton.disabled = true;
  byId("results").hidden = true;
  byId("summary").hidden = true;
  feedback("");
});

form.addEventListener("submit", async event => {
  event.preventDefault();
  if (inRequest || !file.files[0]) return;
  const selected = [file.files[0], ...attachments.files];
  if (selected.reduce((total, item) => total + item.size, 0) > 100 * 1024 * 1024) {
    feedback("Excel 与证明附件合计不能超过 100 MB。", true);
    return;
  }
  const data = new FormData(form);
  if (!attachments.files.length) data.delete("attachments");
  inRequest = true;
  prepared = undefined;
  lockForm(true);
  feedback("正在校验 Excel 和证明附件…");
  try {
    const result = await request("/preview", data);
    render(result.rows);
    prepared = result;
    if (result.batch_id) feedback("整批校验通过，请核对后正式提交。");
    else feedback("请按行修正问题，再上传并校验。", true);
  } catch (error) {
    feedback(error.message, true);
  } finally {
    inRequest = false;
    lockForm(false);
  }
});

submitButton.addEventListener("click", async () => {
  if (inRequest || !prepared?.batch_id) return;
  const { batch_id: id, rows } = prepared;
  if (!window.confirm(`确认向杭州电信正式提交 ${rows.length} 条签名申请？`)) return;
  const data = new FormData(form);
  if (!attachments.files.length) data.delete("attachments");
  data.set("batch_id", id);
  latestBatch(id);
  inRequest = true;
  lockForm(true);
  feedback("正在发起批量申请…");
  try {
    showReceipt(await request("", data));
  } catch (error) {
    if (!error.status) prepared = undefined;
    lockForm(false);
    feedback(error.status ? error.message : "暂未收到批次回执。请关闭并重新打开批量申请窗口核对。", true);
  } finally {
    inRequest = false;
  }
});
