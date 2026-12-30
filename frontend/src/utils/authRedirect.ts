const AUTH_NEXT_KEY = 'searchtern-auth-next'
const MAX_AGE_MS = 24 * 60 * 60 * 1000
const DEFAULT_DESTINATION = '/'

function safePath(path: string | null): string | null {
  if (!path || !path.startsWith('/') || path.startsWith('//') || path.startsWith('/auth')) return null
  return path
}

export function authDestination(search: string): string {
  return safePath(new URLSearchParams(search).get('next')) ?? DEFAULT_DESTINATION
}

export function rememberAuthDestination(path: string) {
  try {
    localStorage.setItem(AUTH_NEXT_KEY, JSON.stringify({ path, at: Date.now() }))
  } catch {
    // Storage unavailable: OAuth/email confirmation falls back to the home page.
  }
}

export function forgetAuthDestination() {
  try {
    localStorage.removeItem(AUTH_NEXT_KEY)
  } catch {
    // Nothing to clear.
  }
}

export function consumeAuthDestination(): string | null {
  try {
    const raw = localStorage.getItem(AUTH_NEXT_KEY)
    if (!raw) return null
    localStorage.removeItem(AUTH_NEXT_KEY)
    const saved = JSON.parse(raw) as { path?: unknown; at?: unknown }
    if (typeof saved?.at !== 'number' || Date.now() - saved.at > MAX_AGE_MS) return null
    return safePath(typeof saved.path === 'string' ? saved.path : null)
  } catch {
    forgetAuthDestination()
    return null
  }
}
