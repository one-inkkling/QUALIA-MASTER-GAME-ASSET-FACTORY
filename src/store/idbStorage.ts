// Minimal IndexedDB key/value storage for zustand persist (handles large data-URLs
// that would overflow localStorage). Falls back to memory if IndexedDB is blocked.
import type { PersistStorage, StateStorage, StorageValue } from 'zustand/middleware';

const DB = 'qualia-asset-factory';
/** zustand persist key of the whole studio project */
export const PROJECT_KEY = 'qualia-project-v1';
const STORE = 'kv';
const memory = new Map<string, string>();

function open(): Promise<IDBDatabase> {
  return new Promise((res, rej) => {
    const req = indexedDB.open(DB, 1);
    req.onupgradeneeded = () => req.result.createObjectStore(STORE);
    req.onsuccess = () => res(req.result);
    req.onerror = () => rej(req.error);
  });
}

let dbp: Promise<IDBDatabase> | null = null;
const db = () => (dbp ??= open());

async function tx<T>(mode: IDBTransactionMode, fn: (s: IDBObjectStore) => IDBRequest<T>): Promise<T> {
  const d = await db();
  return new Promise((res, rej) => {
    const t = d.transaction(STORE, mode);
    const r = fn(t.objectStore(STORE));
    r.onsuccess = () => res(r.result);
    r.onerror = () => rej(r.error);
  });
}

export const idbStorage: StateStorage = {
  async getItem(name) {
    try {
      return ((await tx('readonly', (s) => s.get(name))) as string | undefined) ?? null;
    } catch {
      return memory.get(name) ?? null;
    }
  },
  async setItem(name, value) {
    try {
      await tx('readwrite', (s) => s.put(value, name));
    } catch {
      memory.set(name, value);
    }
  },
  async removeItem(name) {
    try {
      await tx('readwrite', (s) => s.delete(name));
    } catch {
      memory.delete(name);
    }
  },
};

/**
 * Debounced PersistStorage: the project state holds megabytes of texture
 * data-URLs, so serialising on every set() would stall the batch engine.
 * Writes are coalesced and flushed at most once per `ms`.
 */
export function debouncedIdbStorage<S>(ms = 1200): PersistStorage<S> {
  let pending: { name: string; value: StorageValue<S> } | null = null;
  let timer: ReturnType<typeof setTimeout> | null = null;
  const flush = async () => {
    timer = null;
    if (!pending) return;
    const { name, value } = pending;
    pending = null;
    await idbStorage.setItem(name, JSON.stringify(value));
  };
  if (typeof window !== 'undefined') {
    window.addEventListener('visibilitychange', () => {
      if (document.visibilityState === 'hidden') void flush();
    });
    window.addEventListener('beforeunload', () => void flush());
  }
  return {
    async getItem(name) {
      const raw = await idbStorage.getItem(name);
      return raw ? (JSON.parse(raw) as StorageValue<S>) : null;
    },
    setItem(name, value) {
      pending = { name, value };
      if (!timer) timer = setTimeout(() => void flush(), ms);
    },
    async removeItem(name) {
      pending = null;
      await idbStorage.removeItem(name);
    },
  };
}
