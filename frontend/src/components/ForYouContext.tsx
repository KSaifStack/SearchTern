import { lazy, Suspense, useCallback, useEffect, useState } from 'react'
import type { ReactNode } from 'react'
import { useAuth } from './useAuth'
import {
  accountProfile, claimLocalProfile, loadLocalProfile, localProfileOwner, saveAccountProfile, saveLocalProfile,
} from '../utils/forYou'
import type { ForYouProfile } from '../utils/forYou'
import { syncDigest } from '../api/forYou'
import { captureEvent } from '../lib/posthog'
import { ForYouContext } from './useForYou'
// Lazy: the modal pulls in resume storage (and pdf.js) via its PDF upload step.
const ForYouOnboarding = lazy(() => import('./ForYouOnboarding'))

export function ForYouProvider({ children }: { children: ReactNode }) {
  const { user } = useAuth()
  // Same dev-only guest fallback as the Agent hub: local dev can walk the
  // whole flow without Supabase; production requires a real session.
  const actorId = user?.id ?? (import.meta.env.DEV ? 'local' : null)
  // Just-saved profile wins until the account metadata catches up.
  const [saved, setSaved] = useState<ForYouProfile | null>(null)
  const [local] = useState<ForYouProfile | null>(() => loadLocalProfile())
  // Read per render: sign-out/sign-in happens without a reload, so a state
  // snapshot would keep answering for the previous session.
  const localOwner = localProfileOwner()
  // The device copy stands in for a guest (or for the account that wrote it).
  // It must never be shown to a different account: the profile holds personal
  // contact details, and matching against someone else's answers is worse than
  // asking this user to fill the form in.
  const localUsable = !user || localOwner === null || localOwner === 'guest' || localOwner === user.id
  const profile = saved ?? (user ? accountProfile(user) : null) ?? (localUsable ? local : null)

  // A guest/legacy copy that this account is allowed to see becomes this
  // account's copy, before a different account could be offered it.
  useEffect(() => {
    if (user && local && localUsable) claimLocalProfile(user.id)
  }, [user, local, localUsable])

  // For You is a drawer on the Listings page, so the questions are only
  // asked when someone opens it — an unrequested modal on the listings page
  // was worse than a "Set up your feed" button.
  const [open, setOpen] = useState(false)

  const saveProfile = useCallback(async (p: ForYouProfile) => {
    setSaved(p)
    saveLocalProfile(p, user?.id ?? null)
    if (!user) return { ok: true } as const
    await saveAccountProfile(p)
    return syncDigest(user.id, user.email ?? p.email, p)
  }, [user])

  return (
    <ForYouContext.Provider value={{
      actorId,
      profile,
      saveProfile,
      openOnboarding: () => {
        captureEvent('foryou_onboarding_opened', { editing: Boolean(profile) });
        setOpen(true);
      },
    }}>
      {children}
      {open && actorId && (
        <Suspense fallback={null}>
        <ForYouOnboarding
          initial={profile}
          defaultEmail={user?.email ?? ''}
          onClose={() => {
            captureEvent('foryou_onboarding_dismissed');
            setOpen(false);
          }}
          onSave={async p => {
            setOpen(false)
            return saveProfile(p)
          }}
        />
        </Suspense>
      )}
    </ForYouContext.Provider>
  )
}
