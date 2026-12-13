/**
 * Persistent copy of the listings dataset.
 *
 * The listings cache used to live only in module memory, so every reload of
 * /jobs downloaded ~4.4 MB of gzipped JSON and re-parsed 79k rows. This keeps
 * the compact payload (and its ETag) in IndexedDB, so a returning visitor
 * revalidates with one 304 and renders from disk.
 *
 * Everything here is best effort: private mode, a blocked origin, or a full
 * quota must never break browsing, so failures fall through to the network.
 */

const DB_NAME = 'searchtern-dataset'
const DB_VERSION = 1
const STORE = 'snapshots'
const KEY = 'active'

/** Same format the backend sends from /dataset. */
export interface CompactDataset {
  fields: string[]
  count: number
  rows: (string | number)[][]
}

export interface StoredSnapshot {
  etag: string
  version: string
  savedAt: number
  payload: CompactDataset
}

function openDb(): Promise<IDBDatabase | null> {
  return new Promise(resolve => {
    if (typeof indexedDB === 'undefined') return resolve(null)
    let req: IDBOpenDBRequest
    try {
      req = indexedDB.open(DB_NAME, DB_VERSION)
    } catch {
      return resolve(null)
    }
    req.onupgradeneeded = () => {
      const db = req.result
      if (!db.objectStoreNames.contains(STORE)) db.createObjectStore(STORE)
    }
    req.onsuccess = () => resolve(req.result)
    req.onerror = () => resolve(null)
    req.onblocked = () => resolve(null)
  })
}

function run<T>(
  mode: IDBTransactionMode,
  op: (store: IDBObjectStore) => IDBRequest,
): Promise<T | null> {
  return new Promise(resolve => {
    openDb().then(db => {
      if (!db) return resolve(null)
      let tx: IDBTransaction
      try {
        tx = db.transaction(STORE, mode)
      } catch {
        db.close()
        return resolve(null)
      }
      // A quota-exceeded or blocked write throws synchronously out of put().
      // Resolve as a miss: browsing must not depend on storage succeeding.
      let req: IDBRequest
      try {
        req = op(tx.objectStore(STORE))
      } catch {
        try { tx.abort() } catch { /* already gone */ }
        db.close()
        return resolve(null)
      }
      req.onsuccess = () => resolve(req.result as T)
      req.onerror = () => resolve(null)
      tx.oncomplete = () => db.close()
      tx.onabort = () => db.close()
    })
  })
}

/**
 * A stored record is only usable if it is internally consistent.
 *
 * A truncated or corrupted snapshot is worse than no snapshot: it renders as an
 * empty or half-empty list, and because it still carries a version the server
 * keeps answering 304, so the bad copy survives every revalidation. Anything
 * that fails these checks is dropped and re-downloaded instead.
 */
function isUsable(snap: StoredSnapshot | null | undefined): snap is StoredSnapshot {
  if (!snap || typeof snap !== 'object') return false
  if (typeof snap.version !== 'string' || !snap.version) return false
  const p = snap.payload
  if (!p || !Array.isArray(p.fields) || p.fields.length === 0) return false
  if (!Array.isArray(p.rows)) return false
  // The declared count must match what is stored; an empty feed is allowed
  // only when the server said it was empty.
  if (typeof p.count !== 'number' || p.count !== p.rows.length) return false
  if (p.rows.length === 0) return true
  const width = p.fields.length
  const first = p.rows[0]
  const last = p.rows[p.rows.length - 1]
  const shaped = (row: unknown) => Array.isArray(row) && row.length >= width
  return shaped(first) && shaped(last)
}

export async function readSnapshot(): Promise<StoredSnapshot | null> {
  const snap = await run<StoredSnapshot>('readonly', store => store.get(KEY))
  return isUsable(snap) ? snap : null
}

export async function writeSnapshot(
  etag: string,
  version: string,
  payload: CompactDataset,
): Promise<void> {
  await run('readwrite', store =>
    store.put({ etag, version, savedAt: Date.now(), payload } satisfies StoredSnapshot, KEY),
  )
}

export async function clearSnapshot(): Promise<void> {
  await run('readwrite', store => store.delete(KEY))
}
