const api_key = import.meta.env.VITE_API_KEY;// 127.0.0.1 not localhost: dev backend binds IPv4-only and the browser may
// resolve "localhost" to ::1 first, which gets connection-refused.
const BASE_URL = import.meta.env.VITE_API_URL || (
  import.meta.env.DEV ? "http://127.0.0.1:8000" : "https://api.searchtern.net"
);

let cachedDataToken: { token: string; expiresAt: number } | null = null;
let inflightDataToken: Promise<string | null> | null = null;

async function getDataToken(): Promise<string | null> {
  const now = Date.now();
  if (cachedDataToken && cachedDataToken.expiresAt > now) {
    return cachedDataToken.token;
  }
  if (!inflightDataToken) {
    inflightDataToken = fetch(`${BASE_URL}/data-token`)
      .then(async (res) => {
        if (!res.ok) return null;
        const body = await res.json();
        const token = typeof body?.token === "string" ? body.token : null;
        const ttl = Number(body?.expires_in) || 600;
        if (token) {
          cachedDataToken = { token, expiresAt: Date.now() + Math.max(60, ttl - 120) * 1000 };
        }
        return token;
      })
      .catch(() => null)
      .finally(() => {
        inflightDataToken = null;
      });
  }
  return inflightDataToken;
}

async function dataHeaders(extra?: Record<string, string>): Promise<Record<string, string>> {
  const token = await getDataToken();
  return {
    ...(extra || {}),
    ...(token ? { "X-Data-Token": token } : {}),
  };
}

// subset of a job row the backend returns for same-company lookups
export interface Job {
    id: number
    company: string
    role: string
    location?: string
    link: string
    date: number | string
    type?: string
    season?: string
    ats?: string | null
    description?: string | null
    visa_sponsor?: boolean
}

// pulls update Backend data via fastapi (ThinkPad)
export async function pullUpdateBackend() {
  const res = await fetch(`${BASE_URL}/update`, {
    method: "POST",
    headers: {
      "X-API-Key": api_key,   // Same key as in .env
    }
  })
  console.log(res.status)
  const data = await res.json()
  return data.result
}

// One listing as it arrives from /dataset: the same row /recent returns, minus
// `ats` and `last_seen_at`, which the listings UI never reads.
export interface DatasetJob {
  id: number
  company: string
  role: string
  location: string
  date: string
  link: string
  type: string
  season: string
  category: string
  visa_sponsor: boolean
  has_overview: boolean
}

// /dataset ships rows of arrays plus the field order, which is smaller and
// parses faster than 79k objects with 11 keys each. Position → name happens
// here, once.
const DATASET_FIELD_INDEX: Record<string, number> = {
  id: 0, company: 1, role: 2, location: 3, date: 4, link: 5,
  type: 6, season: 7, category: 8, visa_sponsor: 9, has_overview: 10,
}

export function decodeDataset(rows: (string | number)[][], fields: string[]): DatasetJob[] {
  const idx: Record<string, number> = {}
  for (const [i, name] of fields.entries()) idx[name] = i
  const at = (name: string) => idx[name] ?? DATASET_FIELD_INDEX[name]
  const iId = at('id'), iCompany = at('company'), iRole = at('role'), iLocation = at('location')
  const iDate = at('date'), iLink = at('link'), iType = at('type'), iSeason = at('season')
  const iCategory = at('category'), iVisa = at('visa_sponsor'), iOverview = at('has_overview')

  const out: DatasetJob[] = new Array(rows.length)
  for (let n = 0; n < rows.length; n++) {
    const r = rows[n]
    out[n] = {
      id: Number(r[iId]),
      company: String(r[iCompany] ?? ''),
      role: String(r[iRole] ?? ''),
      location: String(r[iLocation] ?? ''),
      date: String(r[iDate] ?? ''),
      link: String(r[iLink] ?? ''),
      type: String(r[iType] ?? ''),
      season: String(r[iSeason] ?? ''),
      category: String(r[iCategory] ?? ''),
      visa_sponsor: r[iVisa] === 1,
      has_overview: r[iOverview] === 1,
    }
  }
  return out
}

// Compact dataset with a conditional request. A backend that predates /dataset
// answers 404, which the caller treats as "use /recent instead".
export type DatasetResponse =
  | { kind: 'ok'; etag: string; version: string; fields: string[]; rows: (string | number)[][]; gzip: number }
  | { kind: 'not-modified'; etag: string }
  | { kind: 'unsupported' }
  | { kind: 'error' }

// `version` is the stored dataset version and travels as ?v= rather than
// If-None-Match: a custom header makes the request non-simple, so the browser
// would send a CORS preflight before every revalidation.
export async function pullDataset(version?: string | null): Promise<DatasetResponse> {
  try {
    const url = version ? `${BASE_URL}/dataset?v=${encodeURIComponent(version)}` : `${BASE_URL}/dataset`
    const res = await fetch(url, { headers: await dataHeaders() })
    if (res.status === 304) return { kind: 'not-modified', etag: res.headers.get('etag') || version || '' }
    if (res.status === 404 || res.status === 405) return { kind: 'unsupported' }
    if (!res.ok) return { kind: 'error' }
    const body = await res.json()
    if (!body || !Array.isArray(body.rows) || !Array.isArray(body.fields)) return { kind: 'error' }
    return {
      kind: 'ok',
      etag: res.headers.get('etag') || '',
      version: res.headers.get('x-dataset-version') || '',
      fields: body.fields,
      rows: body.rows,
      gzip: Number(res.headers.get('content-length') || 0),
    }
  } catch (e) {
    console.error('Error fetching the listings dataset:', e)
    return { kind: 'error' }
  }
}

// pulls all recent listings via FastAPI backend. Sends the last known ETag so
// the backend can answer 304 when nothing changed since the previous fetch.
export async function pullRecent(ifNoneMatch?: string | null){
  try {
    const res = await fetch(`${BASE_URL}/recent`, {
      headers: await dataHeaders(ifNoneMatch ? { 'If-None-Match': ifNoneMatch } : undefined),
    });
    if (res.status === 304) return { status: 304, data: [], etag: null };
    const data = await res.json();
    return { status: res.status, data: data.result || [], etag: res.headers.get('etag') };
  } catch (e) {
    console.error("Error fetching recent listings from backend:", e);
    return { status: 0, data: [], etag: null };
  }
}

// pulls a single listing by id for /jobs/:id detail pages
export async function pullJob(id: number | string){
  try {
    const res = await fetch(`${BASE_URL}/jobs/${id}`, { headers: await dataHeaders() });
    if (!res.ok) return null;
    const data = await res.json();
    return data.result || null;
  } catch (e) {
    console.error("Error fetching job by id:", e);
    return null;
  }
}

// live listing count for the counter badge
export async function pullCount(){
  try {
    const res = await fetch(`${BASE_URL}/count`);
    if (!res.ok) return null;
    const data = await res.json();
    return typeof data?.result === 'number' ? data.result : null;
  } catch (e) {
    console.error("Error fetching listing count:", e);
    return null;
  }
}

// resolves a tracked job's current numeric id (fingerprint → live id) for deep links
export async function pullLookup(company: string, role: string, location: string){
  try {
    const url = `${BASE_URL}/jobs/lookup?company=${encodeURIComponent(company)}&role=${encodeURIComponent(role)}&location=${encodeURIComponent(location)}`;
    const res = await fetch(url, { headers: await dataHeaders() });
    if (!res.ok) return null;
    const data = await res.json();
    return (data?.result?.id) ?? null;
  } catch (e) {
    console.error("Error looking up job id:", e);
    return null;
  }
}

// pulls internships based off location via FastAPI backend
export async function pullLocation(searchterm: string){
  try {
    const res = await fetch(`${BASE_URL}/location?searchterm=${encodeURIComponent(searchterm.toString())}`, { headers: await dataHeaders() });
    const data = await res.json();
    return data.result || [];
  } catch (e) {
    console.error("Error fetching location search from backend:", e);
    return [];
  }
}

// pulls internships based off keyword via FastAPI backend
export async function pullKeyword(searchterm: string){
  try {
    const res = await fetch(`${BASE_URL}/keywords?searchterm=${encodeURIComponent(searchterm.toString())}`, { headers: await dataHeaders() });
    const data = await res.json();
    return data.result || [];
  } catch (e) {
    console.error("Error fetching keyword search from backend:", e);
    return [];
  }
}

// pulls all open roles at a company (job detail "more from this company" panel)
// pulls all open roles at a company (job detail "more from this company" panel)
export async function pullCompany(name: string): Promise<Job[]> {
  try {
    const res = await fetch(`${BASE_URL}/company?name=${encodeURIComponent(name)}`, { headers: await dataHeaders() });
    const data = await res.json();
    return data.result || [];
  } catch (e) {
    console.error("Error fetching company listings from backend:", e);
    return [];
  }
}

// checks health of the scraper
export async function checkHealth() {
  try {
    const res = await fetch(`${BASE_URL}/health`);
    const data = await res.json();
    return data;
  } catch {
    return { status: "error", next_scrape: "unknown" };
  }
}

// pulls the list of data sources the backend scrapes from
export async function fetchSources() {
  try {
    const res = await fetch(`${BASE_URL}/sources`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    return Array.isArray(data?.sources) ? data.sources : [];
  } catch (err) {
    console.error("Error fetching data sources from backend:", err);
    return [];
  }
}