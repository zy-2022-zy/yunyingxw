import { readQueryHistory, saveQueryHistory } from "./hangzhou-query-history.js?v=query-workspace";

const buttons = [...document.querySelectorAll("[data-hz-query]")];
const historyList = document.getElementById("hz-history-list");
const historyFeedback = document.getElementById("hz-history-feedback");
const labels = { batch: "子端口流转", live: "端口记录", signature: "签名审核", traffic: "引流批次" };
const chinaTime = new Intl.DateTimeFormat("zh-CN", {
  timeZone: "Asia/Shanghai", dateStyle: "short", timeStyle: "medium",
});

export const formatHistoryTime = time => chinaTime.format(time);

export function showQuery(kind) {
  for (const button of buttons) {
    const selected = button.dataset.hzQuery === kind;
    document.getElementById(button.getAttribute("aria-controls")).hidden = !selected;
    button.setAttribute("aria-pressed", String(selected));
  }
  if (document.getElementById("hz-query-view").hidden) showHangzhouView("query");
}

export function fileQuery(name, start, end) {
  if (start && end && end < start) throw new Error("结束日期不能早于开始日期。");
  return {
    file_name: name.trim() || null,
    start_at: start || end ? (start || end) + "T00:00:00" : null,
    end_at: end || start ? (end || start) + "T23:59:59" : null,
    page: 1,
    rows: 10,
  };
}

function describe(kind, filter) {
  if (kind === "live") {
    return [filter.kind === "failures" ? "审核失败" : "子端口记录", filter.pport, filter.cport].filter(Boolean).join(" / ");
  }
  if (kind === "signature") return [filter.company_name, filter.signature, filter.credit_code].filter(Boolean).join(" / ") || "申请记录";
  const dates = [filter.start_at?.slice(0, 10), filter.end_at?.slice(0, 10)];
  return [filter.file_name, ...new Set(dates)].filter(Boolean).join(" / ") || "全部文件";
}

async function renderHistory() {
  const entries = await readQueryHistory();
  historyList.replaceChildren();
  historyFeedback.textContent = entries.length ? "" : "暂无查询记录。";
  for (const entry of entries) {
    const kind = entry.type || "batch";
    if (!labels[kind]) continue;
    const item = document.createElement("li");
    const button = document.createElement("button");
    button.className = "btn";
    button.type = "button";
    const title = document.createElement("span");
    title.textContent = `${labels[kind]} · ${describe(kind, entry.filter)}`;
    const meta = document.createElement("small");
    meta.textContent = `${formatHistoryTime(entry.time)} · ${entry.result.records.length} 条`;
    button.append(title, meta);
    button.addEventListener("click", () => {
      showQuery(kind);
      const tab = buttons.find(control => control.dataset.hzQuery === kind);
      const pane = document.getElementById(tab.getAttribute("aria-controls"));
      pane.dispatchEvent(new CustomEvent("hz-restore-query", { detail: entry }));
      tab.focus({ preventScroll: true });
      pane.scrollIntoView({ block: "nearest" });
    });
    item.append(button);
    historyList.append(item);
  }
}

export async function rememberQuery(type, filter, result) {
  try {
    await saveQueryHistory({ type, filter, result, time: Date.now() });
    await renderHistory();
  } catch {
    historyFeedback.textContent = "浏览器无法保存本次查询记录。";
  }
}

for (const button of buttons) {
  button.addEventListener("click", () => showQuery(button.dataset.hzQuery));
}
renderHistory().catch(() => {
  historyFeedback.textContent = "无法读取浏览器中的查询历史。";
});
