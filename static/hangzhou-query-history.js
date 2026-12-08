const limit = 10;
const tableName = "queries";
let connection;

function database() {
  if (!connection) {
    connection = new Promise((resolve, reject) => {
      const request = indexedDB.open("hangzhou-telecom-import-history", 1);
      request.onupgradeneeded = () => request.result.createObjectStore(tableName, { autoIncrement: true });
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
      request.onblocked = () => reject(new Error("查询历史数据库被其他页面占用。"));
    });
  }
  return connection;
}

export async function readQueryHistory() {
  const db = await database();
  return new Promise((resolve, reject) => {
    const store = db.transaction(tableName).objectStore(tableName);
    const request = store.getAll();
    request.onsuccess = () => resolve(request.result.reverse());
    request.onerror = () => reject(request.error);
  });
}

export async function saveQueryHistory(entry) {
  const db = await database();
  return new Promise((resolve, reject) => {
    const transaction = db.transaction(tableName, "readwrite");
    transaction.oncomplete = resolve;
    transaction.onabort = () => reject(transaction.error);
    const store = transaction.objectStore(tableName);
    store.add(entry);
    const list = store.getAllKeys();
    list.onsuccess = () => {
      const keys = list.result;
      for (const key of keys.slice(0, Math.max(0, keys.length - limit))) store.delete(key);
    };
  });
}
