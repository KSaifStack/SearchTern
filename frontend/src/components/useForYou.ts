import { createContext, useContext } from 'react'
import type { ForYouProfile } from '../utils/forYou'

export interface ForYouContextType {
  /** Signed-in user, or a dev-only guest under `npm run dev`. */
  actorId: string | null
  profile: ForYouProfile | null
  saveProfile: (p: ForYouProfile) => Promise<{ ok: true; emailConfigured: boolean } | { ok: false; error: string }>
  openOnboarding: () => void
}

/** See useTracker.ts: a module exporting a component and a hook breaks Fast Refresh. */
export const ForYouContext = createContext<ForYouContextType | undefined>(undefined)

export function useForYou() {
  const ctx = useContext(ForYouContext)
  if (!ctx) throw new Error('useForYou must be used within ForYouProvider')
  return ctx
}
