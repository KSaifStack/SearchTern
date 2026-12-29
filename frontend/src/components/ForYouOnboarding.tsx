import { useState } from 'react'
import { Button, Chip, Group, Modal, NumberInput, Select, Switch, TagsInput } from '@mantine/core'
import { notifications } from '@mantine/notifications'
import { CheckCircleIcon, WarningCircleIcon } from '@phosphor-icons/react'
import { useAuth } from './useAuth'
import {
  clampDailyCount, DAILY_COUNT_MAX, DAILY_COUNT_MIN, EMPTY_PROFILE, JOB_TYPE_OPTIONS, METRO_OPTIONS,
  ROLE_OPTIONS, WORK_AUTH_OPTIONS,
} from '../utils/forYou'
import type { ForYouProfile, WorkAuth } from '../utils/forYou'
import { captureEvent } from '../lib/posthog'
import '../styles/ForYou.css'

export type ForYouSaveResult = { ok: true; emailConfigured: boolean } | { ok: false; error: string }

interface Props {
  initial: ForYouProfile | null
  defaultEmail: string
  onClose: () => void
  onSave: (p: ForYouProfile) => Promise<ForYouSaveResult>
}

/**
 * One screen instead of five: only the answers that actually rank listings are
 * required. School, contact details and resume live outside the critical path
 * (resumes still upload from Settings → Resumes), and the saved fields are kept
 * untouched when someone edits an existing profile.
 */
export default function ForYouOnboarding({ initial, defaultEmail, onClose, onSave }: Props) {
  const { user } = useAuth()
  const [p, setP] = useState<ForYouProfile>(() => initial ?? { ...EMPTY_PROFILE, email: defaultEmail })
  const [touched, setTouched] = useState(false)
  const [saving, setSaving] = useState(false)

  const set = <K extends keyof ForYouProfile>(key: K, value: ForYouProfile[K]) =>
    setP(prev => ({ ...prev, [key]: value }))

  const errors: string[] = [
    ...(p.roles.length ? [] : ['roles']),
    ...(p.jobTypes.length ? [] : ['jobTypes']),
    ...(p.metros.length || p.remoteOk ? [] : ['metros']),
  ]
  const err = (field: string, msg: string) => (touched && errors.includes(field) ? msg : undefined)
  const digestTo = user?.email || defaultEmail || p.email || 'your account email'

  const finish = async () => {
    if (errors.length) {
      setTouched(true)
      captureEvent('foryou_onboarding_validation_failed', { missing: errors })
      return
    }
    setSaving(true)
    const res = await onSave({
      ...p,
      email: p.email.trim() || defaultEmail,
      college: p.college.trim(),
      phone: p.phone.trim(),
      linkedin: p.linkedin.trim(),
      completedAt: p.completedAt || new Date().toISOString(),
    })
    setSaving(false)
    if (res.ok) {
      captureEvent('foryou_onboarding_completed', { digest_opt_in: p.digestOptIn, email_configured: res.emailConfigured })
      if (!p.digestOptIn) {
        notifications.show({
          title: 'Your For You feed is ready',
          message: 'Your listings are ranked and open on the For You panel now.',
          color: 'teal',
          icon: <CheckCircleIcon size={18} weight="fill" />,
        })
      } else if (res.emailConfigured) {
        notifications.show({
          title: 'Your For You feed is ready',
          message: `We'll email your top ${p.dailyCount} match${p.dailyCount === 1 ? '' : 'es'} about every 3 days.`,
          color: 'teal',
          icon: <CheckCircleIcon size={18} weight="fill" />,
        })
      } else {
        notifications.show({
          title: 'Your matches are ready',
          message: 'Email delivery is not switched on yet, so match emails will wait. Your matches are on the For You panel now.',
          color: 'orange',
          icon: <WarningCircleIcon size={18} />,
        })
      }
    } else {
      captureEvent('foryou_onboarding_failed', { digest_opt_in: p.digestOptIn })
      notifications.show({
        title: 'Could not save your profile',
        message: `${res.error} Your matches still show on this device; try again from the For You panel.`,
        color: 'orange',
        icon: <WarningCircleIcon size={18} />,
      })
    }
  }

  return (
    <Modal
      opened
      onClose={onClose}
      size="xl"
      centered
      title={<span className="fy-modal-title">{initial ? 'Edit your For You profile' : 'Set up your feed'}</span>}
      closeOnClickOutside={false}
      classNames={{ content: 'fy-modal' }}
    >
      <p className="fy-modal-sub">
        Pick what you want to see. It takes about 15 seconds — every listing on the jobs board gets ranked against these answers.
      </p>

      <div className="fy-step">
        <div>
          <div className="fy-label">What kind of roles?</div>
          <Chip.Group multiple value={p.roles} onChange={v => set('roles', v)}>
            <div className="fy-chips">
              {ROLE_OPTIONS.map(o => <Chip key={o.value} value={o.value} size="sm">{o.label}</Chip>)}
            </div>
          </Chip.Group>
          {err('roles', 'x') && <div className="fy-error">Pick at least one</div>}
        </div>

        <div>
          <div className="fy-label">What type of position?</div>
          <Chip.Group multiple value={p.jobTypes} onChange={v => set('jobTypes', v)}>
            <div className="fy-chips">
              {JOB_TYPE_OPTIONS.map(o => <Chip key={o.value} value={o.value} size="sm">{o.label}</Chip>)}
            </div>
          </Chip.Group>
          {err('jobTypes', 'x') && <div className="fy-error">Pick at least one</div>}
        </div>

        <TagsInput
          label="Desired locations"
          description="Start typing a major city or metro area"
          placeholder={p.metros.length ? '' : 'e.g. Seattle, New York City'}
          data={METRO_OPTIONS}
          value={p.metros}
          onChange={v => set('metros', v.filter(m => METRO_OPTIONS.includes(m)))}
          maxTags={5}
          limit={8}
          comboboxProps={{ withinPortal: true }}
          error={err('metros', 'Pick a city or allow remote')}
        />

        <Switch
          label="Include remote roles"
          checked={p.remoteOk}
          onChange={e => set('remoteOk', e.currentTarget.checked)}
        />

        <Select
          label="Work authorization (optional)"
          placeholder="Select one"
          clearable
          data={WORK_AUTH_OPTIONS.map(o => ({ value: o.value, label: o.label }))}
          value={p.workAuth || null}
          onChange={v => set('workAuth', (v ?? '') as WorkAuth)}
          description="If you'll need sponsorship, H-1B sponsors are ranked higher."
        />

        <div className="fy-digest-card">
          <Switch
            size="md"
            checked={p.digestOptIn}
            onChange={e => set('digestOptIn', e.currentTarget.checked)}
            label="Email me my matches every few days"
            description={`Sent to ${digestTo}. One email every 3 days at most, only when there's a new match. Unsubscribe any time from the email.`}
          />
          {p.digestOptIn && (
            <NumberInput
              mt="md"
              w={150}
              label="Matches per email"
              description="1 to 5, best first."
              min={DAILY_COUNT_MIN}
              max={DAILY_COUNT_MAX}
              allowDecimal={false}
              clampBehavior="strict"
              value={p.dailyCount}
              onChange={v => set('dailyCount', clampDailyCount(v))}
            />
          )}
        </div>
      </div>

      <Group justify="space-between" className="fy-modal-footer">
        <Button variant="subtle" color="gray" onClick={onClose}>
          {initial ? 'Cancel' : 'Maybe later'}
        </Button>
        <Button onClick={finish} loading={saving}>Show my matches</Button>
      </Group>
    </Modal>
  )
}
