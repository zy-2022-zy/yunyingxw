const api = "/api/local-storage";
const modal = document.getElementById("local-storage-dialog");
const feedback = document.getElementById("storage-feedback");
const toast = document.getElementById("storage-download-status");
const buttons = [...modal.querySelectorAll("button[data-storage-action]")];
const labels = {downloads: "下载文件", logs: "操作日志"};
let toastTimer;

async function request(path = "", options) {
  const response = await fetch(api + path, {cache: "no-store", ...options});
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const message = typeof data.detail === "string" ? data.detail : "本机文件操作失败。";
    throw new Error(withLogNumber(message, response.headers.get("X-Request-ID")));
  }
  return data;
}

export async function saveWorkbenchDownload(blob, filename, operator) {
  const data = await request("/downloads/" + operator, {
    method: "POST",
    headers: {"Content-Type": "application/octet-stream", "X-Download-Name": encodeURIComponent(filename)},
    body: blob,
  });
  downloadNotice("已保存 " + data.filename + "。可在「本机文件」中打开下载目录。");
  return data.filename;
}

export function downloadNotice(message) {
  toast.hidden = false;
  toast.textContent = message;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { toast.hidden = true; }, 8000);
}

function sizeText(bytes) {
  if (bytes < 1024) return bytes + " B";
  if (bytes < 1024 ** 2) return (bytes / 1024).toFixed(1) + " KB";
  if (bytes < 1024 ** 3) return (bytes / 1024 ** 2).toFixed(1) + " MB";
  return (bytes / 1024 ** 3).toFixed(2) + " GB";
}

async function refresh() {
  const data = await request();
  for (const kind of Object.keys(labels)) {
    document.getElementById("storage-" + kind + "-size").textContent =
      data[kind].count + " 个文件，占用 " + sizeText(data[kind].bytes);
  }
  return data;
}

async function operate(action) {
  for (const button of buttons) button.disabled = true;
  feedback.textContent = "";
  try {
    await action();
  } catch (error) {
    feedback.textContent = error.message;
  } finally {
    for (const button of buttons) button.disabled = false;
  }
}

document.getElementById("local-storage-open").addEventListener("click", () => {
  modal.showModal();
  operate(refresh);
});

for (const button of buttons) {
  const kind = button.dataset.storageKind;
  const action = button.dataset.storageAction;
  button.addEventListener("click", () => operate(async () => {
    if (action === "open") {
      await request("/open/" + kind, {method: "POST"});
      return;
    }
    const data = await refresh();
    if (!data[kind].count) {
      feedback.textContent = "暂无可清理的" + labels[kind] + "。";
      return;
    }
    if (!window.confirm("确定删除报备助手管理的 " + data[kind].count + " 个" + labels[kind] + "？")) return;
    const result = await request("/cleanup", {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({kind}),
    });
    await refresh();
    feedback.textContent = "已清理 " + result.removed + " 个文件，释放 " + sizeText(result.bytes) + "。"
      + (result.failed ? "另有 " + result.failed + " 个文件暂时无法清理。" : "");
  }));
}
