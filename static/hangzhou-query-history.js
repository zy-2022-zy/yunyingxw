const limit = 10;
const connections = new Map();
const queries = "queries";
const uploads = "uploads";
const databases = { [queries]: "hangzhou-telecom-import-history", [uploads]: "hangzhou-telecom-upload-history" };

function database(tableName) {
  if (!connections.has(tableName)) {
    const connection = new Promise((resolve, reject) => {
      const request = indexedDB.open(databases[tableName], 1);
      request.onupgradeneeded = () => request.result.createObjectStore(tableName, { autoIncrement: true });
      request.onsuccess = () => resolve(request.result);
      request.onerror = () => reject(request.error);
      request.onblocked = () => reject(new Error("历史数据库被其他页面占用。"));
    }).catch(error => {
      connections.delete(tableName);
      throw error;
    });
    connections.set(tableName, connection);
  }
  return connections.get(tableName);
}

async function read(tableName) {
  const db = await database(tableName);
  return new Promise((resolve, reject) => {
    const store = db.transaction(tableName).objectStore(tableName);
    const request = store.openCursor(null, "prev");
    const entries = [];
    request.onsuccess = () => {
      const cursor = request.result;
      if (!cursor) {
        resolve(entries);
        return;
      }
      entries.push({ key: cursor.primaryKey, ...cursor.value });
      cursor.continue();
    };
    request.onerror = () => reject(request.error);
  });
}

async function add(tableName, entry) {
  const db = await database(tableName);
  return new Promise((resolve, reject) => {
    const transaction = db.transaction(tableName, "readwrite");
    transaction.onabort = () => reject(transaction.error);
    const store = transaction.objectStore(tableName);
    const request = store.add(entry);
    transaction.oncomplete = () => resolve(request.result);
    const list = store.getAllKeys();
    list.onsuccess = () => {
      const keys = list.result;
      for (const key of keys.slice(0, Math.max(0, keys.length - limit))) store.delete(key);
    };
  });
}

export const readQueryHistory = () => read(queries);
export const saveQueryHistory = entry => add(queries, entry);
export const readUploadHistory = () => read(uploads);
export const saveUploadHistory = entry => add(uploads, entry);

export async function updateUploadHistory(key, update) {
  const db = await database(uploads);
  return new Promise((resolve, reject) => {
    const transaction = db.transaction(uploads, "readwrite");
    transaction.oncomplete = resolve;
    transaction.onabort = () => reject(transaction.error);
    const store = transaction.objectStore(uploads);
    const request = store.get(key);
    request.onsuccess = () => {
      if (request.result) store.put({ ...request.result, ...update }, key);
    };
  });
}
