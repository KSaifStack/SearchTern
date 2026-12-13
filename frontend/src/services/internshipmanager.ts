// This will handles job data from api
import {
    pullUpdateBackend, pullRecent, pullLocation, pullKeyword, pullDataset, decodeDataset,
} from "../api/internships.ts";
import type { DatasetJob } from "../api/internships.ts";
import { readSnapshot, writeSnapshot } from "./datasetStore";

type Job = DatasetJob

interface RecentResult {
    success: boolean
    data: Job[]
}

let cached: Job[] | null = null
let cachedAt = 0
let etag: string | null = null
// Shared in-flight load: Home and Jobs can mount together (and the app can
// remount on auth changes), which used to mean two full downloads at once.
let inflight: Promise<RecentResult> | null = null
// Set by clearCache() so the next load revalidates instead of reading the
// local copy blind. It still uses If-None-Match, so an unchanged feed is a 304.
let forceRevalidate = false

// Set VITE_DATASET_SNAPSHOT=0 to go back to fetching /recent.
const SNAPSHOT_ENABLED = import.meta.env.VITE_DATASET_SNAPSHOT !== "0"
// How long a stored copy is served without even a revalidation request. The
// browser's own HTTP cache would answer this window anyway (max-age=300), so
// skipping the round trip costs nothing in freshness. VITE_DATASET_FRESH_MS=0
// forces a conditional request on every load (used to test the 304 path).
const SNAPSHOT_FRESH_MS = Number.isFinite(Number(import.meta.env.VITE_DATASET_FRESH_MS))
    ? Number(import.meta.env.VITE_DATASET_FRESH_MS)
    : 5 * 60 * 1000

function isCurrentHour(ts: number): boolean {
    const hourStart = new Date()
    hourStart.setMinutes(0, 0, 0)
    return ts >= hourStart.getTime()
}

function setCache(jobs: Job[]) {
    cached = jobs
    cachedAt = Date.now()
}

function fromCache(): RecentResult {
    return { success: true, data: cached || [] }
}

// /recent fallback: an older backend without /dataset, or a snapshot toggle off.
async function loadLegacy(): Promise<RecentResult> {
    const result = await pullRecent(etag)
    if (result.status === 304 && cached) {
        // Unchanged since last fetch — keep what we have, just refresh the clock.
        cachedAt = Date.now()
        return fromCache()
    }
    if (result.data && result.data.length > 0) {
        setCache(result.data as Job[])
        etag = result.etag
    }
    return { success: result.status === 304 || Boolean(result.data), data: (result.data as Job[]) || cached || [] }
}

async function load(): Promise<RecentResult> {
    if (!SNAPSHOT_ENABLED) return loadLegacy()

    const snap = await readSnapshot()
    const revalidate = forceRevalidate
    forceRevalidate = false

    if (snap && !revalidate && Date.now() - snap.savedAt < SNAPSHOT_FRESH_MS) {
        // A reload or a page switch inside the window renders from disk: no
        // request at all.
        setCache(decodeDataset(snap.payload.rows, snap.payload.fields))
        return fromCache()
    }

    const res = await pullDataset(snap?.version || null)

    if (res.kind === "unsupported") return loadLegacy()

    if (res.kind === "not-modified") {
        if (snap) {
            setCache(decodeDataset(snap.payload.rows, snap.payload.fields))
            return fromCache()
        }
        if (cached) {
            cachedAt = Date.now()
            return fromCache()
        }
        // 304 with nothing stored (storage was cleared between requests): ask
        // again without the validator so we actually get the body.
        const full = await pullDataset(null)
        return full.kind === "ok" ? storeAndDecode(full) : { success: false, data: [] }
    }

    if (res.kind === "ok") return storeAndDecode(res)

    // Network or server error: a stored copy still lets the user browse.
    if (snap) {
        setCache(decodeDataset(snap.payload.rows, snap.payload.fields))
        return fromCache()
    }
    if (cached) return fromCache()
    // Nothing stored and /dataset failed: a broken snapshot endpoint must not
    // take the listings page down when /recent still works.
    return loadLegacy()
}

function storeAndDecode(res: {
    fields: string[]
    rows: (string | number)[][]
    etag: string
    version: string
}): RecentResult {
    const jobs = decodeDataset(res.rows, res.fields)
    setCache(jobs)
    // Failure to persist is fine — the data is already in memory.
    void writeSnapshot(res.etag, res.version, {
        fields: res.fields,
        count: jobs.length,
        rows: res.rows,
    })
    return fromCache()
}

export function getRecent(): Promise<RecentResult> {
    if (cached && isCurrentHour(cachedAt)) return Promise.resolve(fromCache())
    if (inflight) return inflight
    inflight = load().finally(() => { inflight = null })
    return inflight
}

export async function searchByLocation(searchterm: string){
    const result = await pullLocation(searchterm)
    if(!result) return { success: false, data: [] } as const
    return { success: true, data: result } as const
}

export async function searchByKeyword(searchterm: string){
    const result = await pullKeyword(searchterm)
    if(!result) return { success: false, data: [] } as const
    return { success: true, data: result } as const
}

export async function getDatabase() {
    const result = await pullUpdateBackend()
    if (!result) return { success: false, data: [] } as const
    cached = result
    cachedAt = Date.now()
    return { success: true, data: result } as const
}

// Drops the in-memory copy only. The stored snapshot stays so the next load
// revalidates with If-None-Match instead of downloading everything again.
export function clearCache() {
    cached = null
    cachedAt = 0
    etag = null
    forceRevalidate = true
}

export function getSecondsUntilNextHour(): number {
    const now = new Date()
    return 3600 - (now.getMinutes() * 60 + now.getSeconds())
}
