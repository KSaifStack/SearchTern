import { describe, expect, it, vi } from 'vitest'
import {
  clampDailyCount,
  DAILY_COUNT_DEFAULT,
  DAILY_COUNT_MAX,
  EMPTY_PROFILE,
  localProfileUsable,
  normalizeProfileForSave,
  onboardingErrors,
  persistForYouProfile,
  shouldSyncDigest,
} from './forYou'
import type { ForYouProfile, ForYouSaveServices } from './forYou'

function profile(over: Partial<ForYouProfile> = {}): ForYouProfile {
  return {
    ...EMPTY_PROFILE,
    roles: ['swe'],
    jobTypes: ['summer'],
    metros: ['Seattle, WA'],
    completedAt: '2026-01-01T00:00:00Z',
    ...over,
  }
}

function services(over: Partial<ForYouSaveServices> = {}): ForYouSaveServices {
  return {
    saveAccount: vi.fn(async () => ({ ok: true as const })),
    syncDigest: vi.fn(async () => ({ ok: true as const, emailConfigured: true })),
    ...over,
  }
}

describe('For You consent and onboarding logic', () => {
  it('validates required onboarding answers and normalizes the save payload', () => {
    expect(onboardingErrors(EMPTY_PROFILE)).toEqual(['roles', 'jobTypes'])
    expect(onboardingErrors({ ...EMPTY_PROFILE, remoteOk: false })).toEqual(['roles', 'jobTypes', 'metros'])
    expect(onboardingErrors(profile())).toEqual([])
    const out = normalizeProfileForSave(
      profile({ email: '  ', college: '  MIT ', linkedin: ' li ' }),
      'acct@example.com',
    )
    expect(out.email).toBe('acct@example.com')
    expect(out.college).toBe('MIT')
    expect(out.linkedin).toBe('li')
  })

  it('skips digest synchronization for normal preference saves with email off', async () => {
    const svc = services()
    const res = await persistForYouProfile(
      profile({ digestOptIn: false }), null, 'u1', 'a@example.com', svc,
    )
    expect(res).toEqual({ ok: true, emailConfigured: false, commit: true })
    expect(svc.syncDigest).not.toHaveBeenCalled()
    expect(svc.saveAccount).toHaveBeenCalledOnce()
  })

  it('works for a signed-in user without an email when match email is off', async () => {
    const svc = services()
    const res = await persistForYouProfile(
      profile({ digestOptIn: false, email: '' }), null, 'u1', '', svc,
    )
    expect(res).toEqual({ ok: true, emailConfigured: false, commit: true })
    expect(svc.syncDigest).not.toHaveBeenCalled()
    expect(svc.saveAccount).toHaveBeenCalledOnce()
  })

  it('waits for digest sync before the account write when email is turned on', async () => {
    const order: string[] = []
    const svc = services({
      saveAccount: vi.fn(async () => {
        order.push('account')
        return { ok: true as const }
      }),
      syncDigest: vi.fn(async () => {
        order.push('sync')
        return { ok: true as const, emailConfigured: true }
      }),
    })
    const next = profile({ digestOptIn: true })
    const res = await persistForYouProfile(next, null, 'u1', 'a@example.com', svc)
    expect(res).toEqual({ ok: true, emailConfigured: true, commit: true })
    expect(order).toEqual(['sync', 'account'])
    expect(svc.syncDigest).toHaveBeenCalledWith('u1', 'a@example.com', next)
  })

  it('does not commit or save account metadata when digest sync fails', async () => {
    const svc = services({
      syncDigest: vi.fn(async () => ({ ok: false as const, error: 'offline' })),
    })
    const res = await persistForYouProfile(
      profile({ digestOptIn: true }), null, 'u1', 'a@example.com', svc,
    )
    expect(res).toEqual({ ok: false, error: 'offline', commit: false })
    expect(svc.saveAccount).not.toHaveBeenCalled()
  })

  it('requires backend confirmation for opt-out and never reports a false off state', async () => {
    const svc = services({
      syncDigest: vi.fn(async () => ({ ok: false as const, error: 'server down' })),
    })
    const previous = profile({ digestOptIn: true })
    const next = profile({ digestOptIn: false })
    const res = await persistForYouProfile(next, previous, 'u1', 'a@example.com', svc)
    expect(res).toEqual({ ok: false, error: 'server down', commit: false })
    expect(svc.syncDigest).toHaveBeenCalledWith('u1', 'a@example.com', next)
    expect(svc.saveAccount).not.toHaveBeenCalled()
  })

  it('restores the previous digest state if account metadata fails after sync', async () => {
    const calls: ForYouProfile[] = []
    const svc = services({
      syncDigest: vi.fn(async (_id, _email, p) => {
        calls.push(p)
        return { ok: true as const, emailConfigured: false }
      }),
      saveAccount: vi.fn(async () => ({ ok: false as const, error: 'metadata failed' })),
    })
    const previous = profile({ digestOptIn: true })
    const next = profile({ digestOptIn: false })
    const res = await persistForYouProfile(next, previous, 'u1', 'a@example.com', svc)
    expect(res).toEqual({ ok: false, error: 'metadata failed', commit: false })
    expect(calls.map(p => p.digestOptIn)).toEqual([false, true])
  })

  it('commits guest profiles locally without backend calls', async () => {
    const svc = services()
    const res = await persistForYouProfile(profile(), null, null, '', svc)
    expect(res).toEqual({ ok: true, emailConfigured: false, commit: true })
    expect(svc.syncDigest).not.toHaveBeenCalled()
    expect(svc.saveAccount).not.toHaveBeenCalled()
  })

  it('hides a stored account profile from guests and other accounts', () => {
    expect(localProfileUsable(null, 'user-a')).toBe(false)
    expect(localProfileUsable('user-b', 'user-a')).toBe(false)
    expect(localProfileUsable('user-a', 'user-a')).toBe(true)
    expect(localProfileUsable(null, 'guest')).toBe(true)
    expect(localProfileUsable('user-b', null)).toBe(true)
  })

  it('syncs digest only for a new opt-in or a previous opt-in', () => {
    expect(shouldSyncDigest(null, profile({ digestOptIn: false }))).toBe(false)
    expect(shouldSyncDigest(null, profile({ digestOptIn: true }))).toBe(true)
    expect(shouldSyncDigest(profile({ digestOptIn: true }), profile({ digestOptIn: false }))).toBe(true)
    expect(shouldSyncDigest(profile({ digestOptIn: true }), profile({ digestOptIn: true }))).toBe(true)
  })

  it('clamps matches per email between 1 and 14 with default 5', () => {
    expect(DAILY_COUNT_MAX).toBe(14)
    expect(clampDailyCount(14)).toBe(14)
    expect(clampDailyCount(99)).toBe(14)
    expect(clampDailyCount(0)).toBe(1)
    expect(clampDailyCount('junk')).toBe(DAILY_COUNT_DEFAULT)
  })
})
