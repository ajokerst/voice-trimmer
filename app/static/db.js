// db.js - IndexedDB persistence for resumable uploads.
// This is what makes an upload survive a page reload, Android backgrounding, or PWA suspension.

const VT_DB_NAME = "voice-trimmer";
const VT_DB_VERSION = 1;
const STORE = "uploads";

function vtOpenDb() {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(VT_DB_NAME, VT_DB_VERSION);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(STORE)) {
        db.createObjectStore(STORE, { keyPath: "localId" });
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

async function vtSaveUploadState(state) {
  const db = await vtOpenDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(STORE, "readwrite");
    tx.objectStore(STORE).put(state);
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
  });
}

async function vtGetUploadState(localId) {
  const db = await vtOpenDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(STORE, "readonly");
    const req = tx.objectStore(STORE).get(localId);
    req.onsuccess = () => resolve(req.result || null);
    req.onerror = () => reject(req.error);
  });
}

async function vtGetAllUploadStates() {
  const db = await vtOpenDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(STORE, "readonly");
    const req = tx.objectStore(STORE).getAll();
    req.onsuccess = () => resolve(req.result || []);
    req.onerror = () => reject(req.error);
  });
}

async function vtDeleteUploadState(localId) {
  const db = await vtOpenDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(STORE, "readwrite");
    tx.objectStore(STORE).delete(localId);
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
  });
}
