import { lazy, Suspense, useCallback, useEffect, useState } from 'react'
import type { ReactNode } from 'react'
import { useNavigate } from 'react-router-dom'
import { useAuth } from './useAuth'
import {
  accountProfile, claimLocalProfile, loadLocalProfile, localProfileOwner, localProfileUsable, persistForYouProfile,
  saveAccountProfile, saveLocalProfile,
} from '../utils/forYou'
import type { ForYouProfile } from '../utils/forYou'
import { syncDigest } from '../api/forYou'
import { captureEvent } from '../lib/posthog'
import { ForYouContext } from './useForYou'
// Lazy: the modal loads only when someone opens it.
const ForYouOnboarding = lazy(() => import('./ForYouOnboarding'))

export function ForYouProvider({ children }: { children: ReactNode }) {
  const { user } = useAuth()
  const navigate = useNavigate()
  // Same dev-only guest fallback as the Agent hub: local dev can walk the
  // whole flow without Supabase; production requires a real session.
  const actorId = user?.id ?? (import.meta.env.DEV ? 'local' : null)
  // Just-saved profile wins until the account metadata catches up, but only for
  // the account (or guest session) that saved it — never the previous user.
  const currentUserId = user?.id ?? null
  const [saved, setSaved] = useState<{ owner: string | null; profile: ForYouProfile } | null>(null)
  const [local, setLocal] = useState<ForYouProfile | null>(() => loadLocalProfile())
  // Read per render: sign-out/sign-in happens without a reload, so a state
  // snapshot would keep answering for the previous session.
  const localOwner = localProfileOwner()
  // The device copy stands in for a guest (or for the account that wrote it).
  // It must never be shown to a different account or to a guest after an
  // account saved it: the profile holds personal contact details.
  const localUsable = localProfileUsable(currentUserId, localOwner)
  const savedProfile = saved && saved.owner === currentUserId ? saved.profile : null
  const profile = savedProfile ?? (user ? accountProfile(user) : null) ?? (localUsable ? local : null)

  // A guest/legacy copy that this account is allowed to see becomes this
  // account's copy, before a different account could be offered it.
  useEffect(() => {
    if (user && local && localUsable) claimLocalProfile(user.id)
  }, [user, local, localUsable])

  // For You is a drawer on the Listings page, so the questions are only
  // asked when someone opens it — an unrequested modal on the listings page
  // was worse than a "Set up your feed" button.
  const [open, setOpen] = useState(false)

  const saveProfile = useCallback(async (p: ForYouProfile): Promise<{ ok: true; emailConfigured: boolean } | { ok: false; error: string }> => {
    if (!user) {
      setSaved({ owner: null, profile: p })
      saveLocalProfile(p, null)
      setLocal(p)
      return { ok: true, emailConfigured: false }
    }
    const res = await persistForYouProfile(p, profile, user.id, user.email ?? p.email, {
      saveAccount: saveAccountProfile,
      syncDigest: (id, email, next) => syncDigest(id, email, next),
    })
    if (!res.ok) return { ok: false, error: res.error }
    // Backend confirmation succeeded; only now commit the visible/local state.
    setSaved({ owner: user.id, profile: p })
    saveLocalProfile(p, user.id)
    setLocal(p)
    return { ok: true, emailConfigured: res.emailConfigured }
  }, [user, profile])

  const openOnboarding = useCallback(() => {
    captureEvent('foryou_onboarding_opened', { editing: Boolean(profile) });
    setOpen(true);
  }, [profile])

  return (
    <ForYouContext.Provider value={{
      actorId,
      profile,
      saveProfile,
      openOnboarding,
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
            const res = await saveProfile(p)
            if (res.ok) {
              setOpen(false)
              // The button says "Show my matches": open the drawer over the
              // listings instead of closing onto a board with no visible change.
              navigate('/jobs?forYou=1')
            }
            // On failure, keep the form open so the user can retry.
            return res
          }}
        />
        </Suspense>
      )}
    </ForYouContext.Provider>
  )
}
