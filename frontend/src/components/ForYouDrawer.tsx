import { useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { Badge, Button, Drawer, NumberInput, Switch } from '@mantine/core'
import { notifications } from '@mantine/notifications'
import {
  BookmarkSimpleIcon, CheckIcon, EnvelopeSimpleIcon, PencilSimpleIcon, SparkleIcon, WarningCircleIcon,
} from '@phosphor-icons/react'
import { useAuth } from './useAuth'
import { useForYou } from './useForYou'
import { useTracker } from './useTracker'
import { CompanyFavicon } from './CompanyFavicon'
import { trimLocations } from '../utils/locationFilter'
import { nudgeApplied } from '../utils/applyNudge'
import { captureEvent } from '../lib/posthog'
import {
  clampDailyCount, DAILY_COUNT_MAX, DAILY_COUNT_MIN, JOB_TYPE_OPTIONS, ROLE_OPTIONS, WORK_AUTH_OPTIONS,
} from '../utils/forYou'
import type { Match, MatchableJob } from '../utils/forYou'
import '../styles/ForYou.css'

/** A listings row: the tracker's Job plus the id/link the match list links to. */
export interface FeedJob extends MatchableJob {
  id: number
  location: string
  link: string
}

const PAGE = 20

function gradLabel(ym: string) {
  if (!ym) return ''
  const [y, m] = ym.split('-').map(Number)
  return new Date(y, m - 1, 1).toLocaleDateString(undefined, { month: 'short', year: 'numeric' })
}

/** Mirrors backend/foryou.py's render_email: the user's top `count` matches. */
function EmailPreview({ matches, count, to, cadence }: { matches: Match<FeedJob>[]; count: number; to: string; cadence: '3days' | 'weekly' }) {
  const picked = matches.slice(0, count)
  if (!picked.length) return <p className="fy-muted">No match to send yet. Your next email goes out when one appears.</p>
  const subject = picked.length === 1
    ? `New SearchTern match: ${picked[0].job.company}`
    : `${picked.length} new SearchTern matches for you`
  return (
    <div className="fy-email">
      <div className="fy-email-meta">
        <span><b>To:</b> {to}</span>
        <span><b>Subject:</b> {subject}</span>
      </div>
      <div className="fy-email-body">
        <div className="fy-email-brand"><img src="/favicon.png" alt="" width={20} height={20} /> <span className="fy-email-wordmark">Search<span className="fy-email-tail">Tern</span></span></div>
        <p>{picked.length === 1 ? "Here's the match we found for you this week:" : `Here are your top ${picked.length} matches from the last few days:`}</p>
        {picked.map(({ job, reasons }) => (
          <div className="fy-email-job" key={`${job.id}-${job.link}`}>
            <div className="fy-email-company">{job.company}</div>
            <div>{job.role}</div>
            <div className="fy-muted">{trimLocations(job.location)}</div>
            <div className="fy-email-why">Why: {reasons.join(' · ')}</div>
            <span className="fy-email-btn">View &amp; apply</span>
          </div>
        ))}
        <p className="fy-email-foot">You're getting this because you turned on match emails ({cadence === 'weekly' ? 'once a week' : 'about every 3 days'}). Unsubscribe</p>
      </div>
    </div>
  )
}

interface Props {
  opened: boolean
  onClose: () => void
  /** Listings already ranked against the profile, best first. */
  matches: Match<FeedJob>[]
  loading: boolean
}

/** The For You feed, in a drawer over the listings board. */
export default function ForYouDrawer({ opened, onClose, matches, loading }: Props) {
  const { user } = useAuth()
  const { actorId, profile, saveProfile, openOnboarding } = useForYou()
  const { addJob, isJobTracked } = useTracker()
  const [shown, setShown] = useState(PAGE)
  const [digestBusy, setDigestBusy] = useState(false)
  const [previewOpen, setPreviewOpen] = useState(false)
  const [summaryExpanded, setSummaryExpanded] = useState(false)
  const dailyDraft = useRef<number | string>(profile?.dailyCount ?? DAILY_COUNT_MIN)

  const toggleDigest = async (on: boolean) => {
    if (!profile) return
    setDigestBusy(true)
    const res = await saveProfile({ ...profile, digestOptIn: on })
    setDigestBusy(false)
    if (!res.ok) {
      notifications.show({ title: 'Could not update email setting', message: res.error, color: 'red', icon: <WarningCircleIcon size={18} /> })
    } else {
      captureEvent('foryou_digest_toggled', { enabled: on })
      if (on && !res.emailConfigured) {
        notifications.show({
          title: 'Match emails are on, but delivery is not set up yet',
          message: 'Your profile is saved. Ask the site admin to configure the email sender before emails can go out.',
          color: 'orange',
          icon: <WarningCircleIcon size={18} />,
        })
      }
    }
  }

  const setDailyCount = async (v: number | string) => {
    if (!profile) return
    const n = clampDailyCount(v)
    if (n === profile.dailyCount) return
    setDigestBusy(true)
    const res = await saveProfile({ ...profile, dailyCount: n })
    setDigestBusy(false)
    if (!res.ok) {
      notifications.show({ title: 'Could not save matches per email', message: res.error, color: 'red', icon: <WarningCircleIcon size={18} /> })
    } else {
      captureEvent('foryou_digest_count_changed', { count: n })
    }
  }

  const roleLabels = profile?.roles.map(r => ROLE_OPTIONS.find(o => o.value === r)?.label).filter(Boolean) ?? []
  const typeLabels = profile?.jobTypes.map(t => JOB_TYPE_OPTIONS.find(o => o.value === t)?.label).filter(Boolean) ?? []
  const profileLine = profile ? [
    profile.college && `${profile.college}${profile.gradMonth ? ` · ${gradLabel(profile.gradMonth)}` : ''}`,
    roleLabels.join(', '),
    typeLabels.join(', '),
    [...profile.metros, ...(profile.remoteOk ? ['Remote'] : [])].join(', '),
    WORK_AUTH_OPTIONS.find(o => o.value === profile.workAuth)?.label,
  ].filter(Boolean).join(' · ') : ''
  const digestTo = user?.email ?? profile?.email ?? ''

  return (
    <Drawer
      opened={opened}
      onClose={onClose}
      position="right"
      size="min(460px, 100%)"
      title={<span className="fy-drawer-title"><SparkleIcon size={18} weight="fill" /> For You</span>}
      classNames={{ content: 'fy-drawer', header: 'fy-drawer-header', body: 'fy-drawer-body' }}
    >
      {!actorId ? (
        <div className="fy-none">
          <p>Create a free account and we'll match listings and new-grad roles to your interests and preferences.</p>
          <Button component={Link} to={`/auth?tab=signup&next=${encodeURIComponent('/jobs?forYou=1')}`} size="xs">Create an account</Button>
        </div>
      ) : !profile ? (
        <div className="fy-none">
          <p>Answer a few questions and every listing here gets ranked against them.</p>
          <Button size="xs" onClick={openOnboarding}>Set up your feed</Button>
        </div>
      ) : (
        <>
          <div className="fy-profile-card">
            <div className="fy-profile-head">
              <span className="fy-profile-label">Your job preferences</span>
              <Button
                type="button"
                variant="default"
                size="compact-xs"
                leftSection={<PencilSimpleIcon size={13} />}
                onClick={openOnboarding}
              >
                Edit preferences
              </Button>
            </div>
            <p className={`fy-summary${summaryExpanded ? ' fy-summary-expanded' : ''}`} title={profileLine}>
              {profileLine}
            </p>
            {profileLine.length > 90 && (
              <button type="button" className="fy-link-btn fy-summary-toggle" aria-expanded={summaryExpanded} onClick={() => setSummaryExpanded(v => !v)}>
                {summaryExpanded ? 'Show less' : 'Show more'}
              </button>
            )}
          </div>

          <div className="fy-tools">
            <div className="fy-tools-row">
              <span className="fy-tools-label">
                <EnvelopeSimpleIcon size={16} weight="bold" className="fy-tools-icon" aria-hidden="true" />
                Match emails
              </span>
              <Switch
                size="xs"
                checked={profile.digestOptIn}
                disabled={digestBusy}
                onChange={e => toggleDigest(e.currentTarget.checked)}
                aria-label="Match emails"
                label={profile.digestOptIn ? 'Enabled' : 'Off'}
                labelPosition="left"
              />
            </div>
            <div className="fy-tools-row">
              <label className="fy-tools-label" htmlFor="fy-daily-count">Job matches per email</label>
              <NumberInput
                id="fy-daily-count"
                size="xs"
                w={64}
                min={DAILY_COUNT_MIN}
                max={DAILY_COUNT_MAX}
                allowDecimal={false}
                clampBehavior="strict"
                key={profile.dailyCount}
                defaultValue={profile.dailyCount}
                onChange={v => { dailyDraft.current = v }}
                onBlur={() => { void setDailyCount(dailyDraft.current) }}
                disabled={digestBusy || !profile.digestOptIn}
                aria-label="Job matches per email"
              />
            </div>
            <div className="fy-tools-row fy-preview-row">
              <button type="button" className="fy-link-btn" aria-expanded={previewOpen} onClick={() => setPreviewOpen(o => !o)}>
                {previewOpen ? 'Hide preview' : 'Preview next email'}
              </button>
            </div>
          </div>

          {previewOpen && <EmailPreview matches={matches} count={profile.dailyCount} to={digestTo} cadence={profile.digestCadence} />}

          <p className="fy-muted fy-drawer-count">
            {loading ? 'Finding matches…' : `${matches.length.toLocaleString()}${matches.length === 200 ? '+' : ''} of the latest listings match your profile, best first.`}
          </p>

          {loading ? (
            <p className="fy-muted fy-loading">Loading listings…</p>
          ) : matches.length === 0 ? (
            <div className="fy-none">
              <p>No current listings match every preference.</p>
              <p className="fy-muted">Try adding a location, allowing remote, or picking more role types.</p>
              <Button variant="light" size="xs" onClick={openOnboarding}>Adjust preferences</Button>
            </div>
          ) : (
            <>
              {matches.slice(0, shown).map(({ job, reasons }) => {
                const tracked = isJobTracked(job.company, job.role, job.location)
                return (
                  <article key={`${job.id}-${job.link}`} className="fy-row">
                    <CompanyFavicon company={job.company} size={28} />
                    <div className="fy-row-main">
                      <Link to={`/jobs/${job.id}`} className="fy-row-company" onClick={onClose}>{job.company}</Link>
                      <div className="fy-row-role" title={job.role}>{job.role}</div>
                      <div className="fy-row-loc" title={trimLocations(job.location)}>{trimLocations(job.location)}</div>
                      <div className="fy-row-reasons">
                        {reasons.map(r => (
                          <Badge key={r} size="xs" variant="light" color={r === 'Sponsors H-1B' ? 'teal' : 'brand'}>{r}</Badge>
                        ))}
                      </div>
                    </div>
                    <div className="fy-row-actions">
                      <Button
                        size="compact-xs"
                        variant={tracked ? 'light' : 'default'}
                        leftSection={tracked ? <CheckIcon size={12} /> : <BookmarkSimpleIcon size={12} />}
                        disabled={tracked}
                        onClick={() => addJob({ company: job.company, role: job.role, location: job.location, link: job.link }, 'Saved')}
                      >
                        {tracked ? 'Saved' : 'Save'}
                      </Button>
                      <Button
                        size="compact-xs"
                        component="a"
                        href={job.link}
                        target="_blank"
                        rel="noreferrer"
                        onClick={() => {
                          captureEvent('job_apply_clicked', { surface: 'foryou' })
                          nudgeApplied(job, tracked, addJob, 'foryou')
                        }}
                      >Apply</Button>
                    </div>
                  </article>
                )
              })}
              {shown < matches.length && (
                <Button variant="subtle" fullWidth mt="sm" size="xs" onClick={() => setShown(s => s + PAGE)}>
                  Show more matches
                </Button>
              )}
            </>
          )}
        </>
      )}
    </Drawer>
  )
}
