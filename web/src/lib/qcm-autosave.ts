/**
 * Unsaved QCM edits, kept in IndexedDB so that leaving or reloading the editor loses
 * nothing. A QCM holds up to 30 embedded images, which localStorage cannot store.
 *
 * Every function is best effort: without IndexedDB the editor still works, and its
 * `beforeunload` warning stays active because `writeQcmAutosave` returns false.
 */

import type { QCMFile, QCMMeta } from "./qcm-types";

export interface QcmAutosave {
  /** `<user id>|<editor slot>`: an account never sees the edits of another one. */
  key: string;
  savedAt: number;
  qcm: QCMFile;
  meta: QCMMeta;
  /** `version_lock` of the version these edits started from. */
  baseVersion?: number;
}

const DB_NAME = "lectern-qcm-autosave";
const STORE = "edits";
const MAX_AGE_MS = 30 * 24 * 60 * 60 * 1000;

let database: Promise<IDBDatabase> | null = null;

function openDatabase(): Promise<IDBDatabase> {
  database ??= new Promise<IDBDatabase>((resolve, reject) => {
    const request = indexedDB.open(DB_NAME, 1);
    request.onupgradeneeded = () => {
      request.result.createObjectStore(STORE, { keyPath: "key" }).createIndex("savedAt", "savedAt");
    };
    request.onsuccess = () => {
      request.result.onclose = () => {
        database = null;
      };
      resolve(request.result);
    };
    request.onerror = () => reject(request.error);
  }).catch((err: unknown) => {
    database = null;
    throw err;
  });
  return database;
}

/** Run one transaction and resolve once it is committed. */
async function withStore<T>(run: (store: IDBObjectStore) => IDBRequest<T>): Promise<T> {
  const db = await openDatabase();
  return new Promise<T>((resolve, reject) => {
    const transaction = db.transaction(STORE, "readwrite");
    const request = run(transaction.objectStore(STORE));
    transaction.oncomplete = () => resolve(request.result);
    transaction.onabort = () => reject(transaction.error);
  });
}

/** Return the edits kept under `key`, and drop every copy older than 30 days. */
export async function readQcmAutosave(key: string): Promise<QcmAutosave | null> {
  try {
    const found = await withStore<QcmAutosave | undefined>((store) => {
      const expired = IDBKeyRange.upperBound(Date.now() - MAX_AGE_MS);
      const cursor = store.index("savedAt").openKeyCursor(expired);
      cursor.onsuccess = () => {
        if (!cursor.result) return;
        store.delete(cursor.result.primaryKey);
        cursor.result.continue();
      };
      return store.get(key);
    });
    return found && found.savedAt > Date.now() - MAX_AGE_MS ? found : null;
  } catch {
    return null;
  }
}

/** Return whether the edits are really stored. */
export async function writeQcmAutosave(edits: QcmAutosave): Promise<boolean> {
  try {
    await withStore((store) => store.put(edits));
    return true;
  } catch {
    return false;
  }
}

export async function deleteQcmAutosave(key: string): Promise<void> {
  try {
    await withStore((store) => store.delete(key));
  } catch {
    // Nothing was stored.
  }
}
