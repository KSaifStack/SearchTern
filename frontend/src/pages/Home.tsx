import { useEffect, useMemo, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import { Text } from '@mantine/core';
import { notifications } from '@mantine/notifications';
import { ArrowUpRight, BookmarkSimple, Sparkle } from '@phosphor-icons/react';
import { getRecent } from '../services/internshipmanager';
import { useTracker } from '../components/useTracker';
import type { ActivityEvent } from '../components/TrackerContext';
import { CompanyFavicon } from '../components/CompanyFavicon';
import { useAuth } from '../components/useAuth';
import { useForYou } from '../components/useForYou';
import { trimLocations } from '../utils/locationFilter';
import { KOFI_URL } from '../utils/support';
import { captureEvent } from '../lib/posthog';
import { rankJobs } from '../utils/forYou';
import type { ForYouProfile } from '../utils/forYou';
import { ACTIVE_STATUSES, statusColor, statusLabel } from '../utils/jobStatus';
import {
    addDays, dateKey, formatShortDate, getAppliedDate, getAttentionItems, getStageHistory,
    getStaleInfo, isoDate, parseDateOnly, startOfWeek,
} from '../utils/tracker';
import { makeJobFingerprint } from '../utils/jobFingerprint';
import '../styles/Home.css';

interface Job {
    id: number;
    company: string;
    role: string;
    location: string;
    date: string;
    link: string;
    type?: string;
    season?: string;
    category?: string;
    visa_sponsor?: boolean;
}

const GOAL_KEY = 'searchtern_weekly_goal';

function readGoal(): number {
    try {
        const raw = Number(localStorage.getItem(GOAL_KEY));
        return Number.isFinite(raw) && raw >= 1 ? Math.min(50, Math.round(raw)) : 5;
    } catch {
        return 5;
    }
}

function formatTimeAgo(isoString: string): string {
    const diff = Date.now() - new Date(isoString).getTime();
    const mins = Math.floor(diff / 60000);
    if (mins < 1) return 'just now';
    if (mins < 60) return `${mins}m ago`;
    const hrs = Math.floor(mins / 60);
    if (hrs < 24) return `${hrs}h ago`;
    return `${Math.floor(hrs / 24)}d ago`;
}

function activityDescription(event: ActivityEvent): string {
    if (event.type === 'added') return `Saved ${event.company} to tracker`;
    if (event.type === 'removed') return `Removed ${event.company} from tracker`;
    if (event.type === 'status_change') return `Moved ${event.company} → ${event.to ? statusLabel(event.to) : ''}`;
    return '';
}

function Home() {
    const navigate = useNavigate();
    const { user } = useAuth();
    const { trackedJobs, activityLog, addJob, removeJob, updateJobStatus, editJob, isJobTracked } = useTracker();
    const { actorId, profile, saveProfile, openOnboarding } = useForYou();
    const [jobs, setJobs] = useState<Job[]>([]);
    const [loading, setLoading] = useState(true);
    const [weeklyGoal, setWeeklyGoal] = useState(readGoal);
    const [digestBusy, setDigestBusy] = useState(false);

    useEffect(() => {
        getRecent().then(res => {
            if (res.success) setJobs(res.data);
            setLoading(false);
        });
    }, []);

    useEffect(() => {
        try { localStorage.setItem(GOAL_KEY, String(weeklyGoal)); } catch { /* ignore */ }
    }, [weeklyGoal]);

    const today = useMemo(() => new Date(), []);
    const weekStart = useMemo(() => startOfWeek(today), [today]);

    const appliedThisWeek = useMemo(() => {
        const start = weekStart.getTime();
        const end = new Date(today.getFullYear(), today.getMonth(), today.getDate(), 23, 59, 59).getTime();
        return trackedJobs.filter(job => {
            if (job.archived || job.status === 'Saved') return false;
            const applied = parseDateOnly(getAppliedDate(job));
            return Boolean(applied && applied.getTime() >= start && applied.getTime() <= end);
        }).length;
    }, [trackedJobs, weekStart, today]);

    const streak = useMemo(() => {
        const days = new Set<string>();
        activityLog.forEach(event => days.add(dateKey(event.timestamp)));
        trackedJobs.forEach(job => {
            if (job.dateAdded) days.add(dateKey(job.dateAdded));
            getStageHistory(job).forEach(event => days.add(dateKey(event.at)));
        });
        let cursor = new Date();
        if (!days.has(dateKey(cursor))) {
            cursor = addDays(cursor, -1);
            if (!days.has(dateKey(cursor))) return 0;
        }
        let count = 0;
        while (days.has(dateKey(cursor))) {
            count += 1;
            cursor = addDays(cursor, -1);
        }
        return count;
    }, [activityLog, trackedJobs]);

    const attention = useMemo(() => getAttentionItems(trackedJobs), [trackedJobs]);
    const attentionJobIds = useMemo(() => new Set(attention.map(item => item.job.id)), [attention]);
    const overdueCount = attention.filter(item => item.kind !== 'upcoming').length;
    const upcomingCount = attention.filter(item => item.kind === 'upcoming').length;
    const attentionCount = attentionJobIds.size;

    const forYouPicks = useMemo(() => {
        if (profile) return rankJobs(jobs, profile, 6);
        return [...jobs]
            .sort((a, b) => parseFloat(String(a.date)) - parseFloat(String(b.date)))
            .slice(0, 6)
            .map(job => ({ job, score: 0, reasons: [] as string[] }));
    }, [jobs, profile]);

    const pipeline = useMemo(() => {
        const items = new Map(attention.map(item => [item.job.id, item]));
        const active = trackedJobs.filter(job =>
            !job.archived && ACTIVE_STATUSES.includes(job.status) && job.status !== 'Saved'
        );
        const kindOrder = { upcoming: 0, overdue: 1, ghosted: 2 } as const;
        return [...active]
            .sort((a, b) => {
                const ai = items.get(a.id);
                const bi = items.get(b.id);
                const ak = ai ? kindOrder[ai.kind] : 9;
                const bk = bi ? kindOrder[bi.kind] : 9;
                if (ak !== bk) return ak - bk;
                if (ai?.dueDate && bi?.dueDate) return (parseDateOnly(ai.dueDate)?.getTime() ?? 0) - (parseDateOnly(bi.dueDate)?.getTime() ?? 0);
                if (ai?.days !== undefined && bi?.days !== undefined) return bi.days - ai.days;
                const aDate = parseDateOnly(getAppliedDate(a) || a.dateAdded)?.getTime() ?? 0;
                const bDate = parseDateOnly(getAppliedDate(b) || b.dateAdded)?.getTime() ?? 0;
                return bDate - aDate;
            })
            .slice(0, 8)
            .map(job => ({ job, item: items.get(job.id) }));
    }, [trackedJobs, attention]);

    const digestSelection: 'off' | 'weekly' = profile
        ? (profile.digestOptIn ? 'weekly' : 'off')
        : 'off';

    const setDigest = async (next: 'off' | 'weekly') => {
        if (!profile) {
            if (actorId) openOnboarding();
            else navigate(`/auth?tab=signup&next=${encodeURIComponent('/')}`);
            return;
        }
        setDigestBusy(true);
        const nextProfile: ForYouProfile = {
            ...profile,
            digestOptIn: next !== 'off',
            digestCadence: 'weekly',
        };
        const res = await saveProfile(nextProfile);
        setDigestBusy(false);
        if (!res.ok) {
            notifications.show({ title: 'Could not update match emails', message: res.error, color: 'red' });
            return;
        }
        captureEvent('home_digest_cadence_changed', { cadence: next });
        if (next !== 'off' && !res.emailConfigured) {
            notifications.show({
                title: 'Match emails are saved, but delivery is not set up yet',
                message: 'Ask the site admin to configure the email sender before emails can go out.',
                color: 'orange',
            });
        }
    };

    const toggleSave = (job: Job) => {
        const tracked = isJobTracked(job.company, job.role, job.location);
        if (tracked) {
            removeJob(makeJobFingerprint(job.company, job.role, job.location));
        } else {
            addJob({ company: job.company, role: job.role, location: job.location, link: job.link }, 'Saved');
            captureEvent('job_saved', { surface: 'home_foryou_picks' });
        }
    };

    const recentActivity = activityLog.slice(0, 4);
    const goalValue = Math.max(1, weeklyGoal);
    const goalPercent = Math.min(100, Math.round((appliedThisWeek / goalValue) * 100));
    const goalLeft = Math.max(0, goalValue - appliedThisWeek);

    return (
        <main className="standard-layout home-layout">
            {/* ── Today cockpit strip ── */}
            <section className="feature home-cockpit-strip" aria-label="Today summary">
                <div className="cockpit-tile goal-tile">
                    <div className="cockpit-tile-label">Weekly goal</div>
                    <div className="goal-line">
                        <span className="goal-count">{appliedThisWeek}</span>
                        <span className="goal-of">/</span>
                        <input
                            className="goal-input"
                            type="number"
                            min={1}
                            max={50}
                            value={weeklyGoal}
                            aria-label="Weekly application goal"
                            onChange={e => {
                                const next = Number(e.target.value);
                                setWeeklyGoal(Number.isFinite(next) ? Math.min(50, Math.max(1, Math.round(next))) : 1);
                            }}
                        />
                        <span className="goal-unit">applied this week</span>
                    </div>
                    <div className="goal-progress" aria-hidden="true">
                        <span className="goal-progress-fill" style={{ width: `${goalPercent}%` }} />
                    </div>
                    <div className="goal-sub">
                        {goalLeft > 0 ? `${goalLeft} more to hit your goal` : 'Goal hit — nice work'}
                        <span className="goal-dot">·</span>
                        {streak} day streak
                    </div>
                </div>

                <div className="cockpit-tile attention-tile">
                    <div className="cockpit-tile-label">Needs attention</div>
                    <div className="goal-line">
                        <span className="goal-count">{attentionCount}</span>
                        <span className="goal-unit">item{attentionCount === 1 ? '' : 's'} today</span>
                    </div>
                    <div className="attention-breakdown">
                        <span className={overdueCount > 0 ? 'attention-hot' : undefined}>{overdueCount} overdue follow-up{overdueCount === 1 ? '' : 's'}</span>
                        <span>{upcomingCount} next step{upcomingCount === 1 ? '' : 's'} this week</span>
                    </div>
                </div>

                <div className="cockpit-tile digest-tile">
                    <div className="cockpit-tile-label">Match emails</div>
                    <div className="digest-segment" role="group" aria-label="Match email cadence">
                        {([
                            { key: 'off', label: 'Off' },
                            { key: 'weekly', label: 'Weekly' },
                        ] as const).map(option => (
                            <button
                                key={option.key}
                                type="button"
                                disabled={digestBusy || !profile}
                                className={`digest-option${digestSelection === option.key ? ' active' : ''}`}
                                onClick={() => void setDigest(option.key)}
                            >
                                {option.label}
                            </button>
                        ))}
                    </div>
                    <div className="digest-sub">
                        {!profile ? (
                            <>
                                {user || actorId ? 'Set up For You to choose when matches arrive. ' : 'Create an account to get match emails. '}
                                <button
                                    type="button"
                                    className="digest-setup-link"
                                    onClick={() => {
                                        if (actorId) openOnboarding();
                                        else navigate(`/auth?tab=signup&next=${encodeURIComponent('/')}`);
                                    }}
                                >
                                    {actorId ? 'Set up For You →' : 'Sign up →'}
                                </button>
                            </>
                        ) : digestSelection === 'off'
                            ? 'Match emails are off.'
                            : 'One email a week with your top matches.'}
                    </div>
                </div>
            </section>

            {/* ── Two-column grid ── */}
            <div className="home-columns">
                {/* For You Picks */}
                <section className="feature home-card home-picks-card">
                    <div className="home-card-header">
                        <Text className="home-card-title" fw={700}>
                            {profile ? 'For You Picks' : 'Newest Listings'}
                        </Text>
                        {profile ? (
                            <Link to="/jobs?forYou=1" className="home-card-link">View all matches →</Link>
                        ) : (
                            <button
                                type="button"
                                className="home-personalize-btn"
                                onClick={() => {
                                    if (actorId) openOnboarding();
                                    else navigate(`/auth?tab=signup&next=${encodeURIComponent('/')}`);
                                }}
                            >
                                <Sparkle size={13} weight="fill" /> Personalize matches
                            </button>
                        )}
                    </div>

                    {loading ? (
                        <p className="home-empty">Loading...</p>
                    ) : forYouPicks.length === 0 ? (
                        <div className="home-empty-enhanced">
                            <p>{profile ? 'No listings match your profile right now.' : 'No recent listings right now.'}</p>
                            <p><Link to="/jobs" className="home-card-link">Browse all listings</Link></p>
                        </div>
                    ) : (
                        <div className="picks-list">
                            {forYouPicks.map(({ job, reasons }) => {
                                const tracked = isJobTracked(job.company, job.role, job.location);
                                return (
                                    <div className="pick-row" key={job.id}>
                                        <Link to={`/jobs/${job.id}`} className="pick-main">
                                            <img
                                                src={`https://www.google.com/s2/favicons?domain=${job.company.replace(/[^a-zA-Z0-9]/g, '').toLowerCase()}.com&sz=32`}
                                                className="recent-job-company-icon"
                                                onError={e => { e.currentTarget.style.display = 'none'; }}
                                                alt=""
                                            />
                                            <span className="pick-text">
                                                <span className="pick-company">{job.company}</span>
                                                <span className="pick-role">{job.role}</span>
                                                <span className="pick-meta">
                                                    {trimLocations(job.location)}
                                                    {reasons.slice(0, 2).map(reason => (
                                                        <span className="pick-reason" key={reason}>{reason}</span>
                                                    ))}
                                                </span>
                                            </span>
                                        </Link>
                                        <div className="pick-actions">
                                            <button
                                                type="button"
                                                className={`pick-save${tracked ? ' saved' : ''}`}
                                                onClick={() => toggleSave(job)}
                                                title={tracked ? 'Remove from tracker' : 'Save to tracker'}
                                            >
                                                <BookmarkSimple size={14} weight={tracked ? 'fill' : 'regular'} />
                                                {tracked ? 'Saved' : 'Save'}
                                            </button>
                                            <a
                                                href={job.link}
                                                target="_blank"
                                                rel="noopener noreferrer"
                                                className="pick-apply"
                                                onClick={() => captureEvent('job_apply_clicked', { surface: 'home_foryou' })}
                                            >
                                                Apply <ArrowUpRight size={13} weight="bold" />
                                            </a>
                                        </div>
                                    </div>
                                );
                            })}
                        </div>
                    )}
                </section>

                {/* Active Pipeline */}
                <section className="feature home-card home-pipeline-card">
                    <div className="home-card-header">
                        <Text className="home-card-title" fw={700}>Active pipeline</Text>
                        <Link to="/tracker?view=list" className="home-card-link">Open tracker →</Link>
                    </div>

                    {pipeline.length === 0 ? (
                        <p className="home-empty">
                            No active applications yet.<br />
                            Save a role or mark one Applied to track progress here.
                        </p>
                    ) : (
                        <div className="pipeline-list">
                            {pipeline.map(({ job, item }) => {
                                const stale = getStaleInfo(job);
                                const upcoming = item?.kind === 'upcoming';
                                const appliedDate = formatShortDate(getAppliedDate(job));
                                const followUpDays = stale?.days ?? 0;
                                return (
                                    <div className="pipeline-row" key={job.id}>
                                        <div className="pipeline-main">
                                            <div className="pipeline-title-line">
                                                <CompanyFavicon company={job.company} />
                                                <span className="pipeline-company">{job.company}</span>
                                                <span
                                                    className="pipeline-status"
                                                    style={{ color: statusColor(job.status), background: `${statusColor(job.status)}1f` }}
                                                >
                                                    {statusLabel(job.status)}
                                                </span>
                                            </div>
                                            <div className="pipeline-role">{job.role}</div>
                                            {(upcoming || stale || job.nextStep || job.nextStepDate || appliedDate) && (
                                                <div className="pipeline-meta">
                                                    {upcoming ? (
                                                        <span className="pipeline-due">
                                                            {job.nextStep || 'Next step'} · {formatShortDate(item?.dueDate)}
                                                        </span>
                                                    ) : stale ? (
                                                        <span className={stale.ghosted ? 'pipeline-overdue hot' : 'pipeline-overdue'}>
                                                            Applied {followUpDays}d ago
                                                        </span>
                                                    ) : job.nextStep || job.nextStepDate ? (
                                                        <span>{job.nextStep}{job.nextStepDate ? ` · ${formatShortDate(job.nextStepDate)}` : ''}</span>
                                                    ) : (
                                                        <span>Applied {appliedDate}</span>
                                                    )}
                                                </div>
                                            )}
                                        </div>
                                        <div className="pipeline-actions">
                                            {upcoming ? (
                                                <button
                                                    type="button"
                                                    className="pipeline-btn"
                                                    onClick={() => editJob(job.id, { nextStepDate: '' })}
                                                >
                                                    Done
                                                </button>
                                            ) : job.status === 'Offer' ? (
                                                <Link to="/tracker?view=list" className="pipeline-btn pipeline-btn-primary">
                                                    Review offer
                                                </Link>
                                            ) : (
                                                <>
                                                    <button
                                                        type="button"
                                                        className="pipeline-btn pipeline-btn-primary"
                                                        onClick={() => {
                                                            const due = isoDate(addDays(new Date(), 7));
                                                            editJob(job.id, { nextStep: 'Follow up', nextStepDate: due });
                                                            captureEvent('home_follow_up_scheduled');
                                                        }}
                                                    >
                                                        Follow up
                                                    </button>
                                                    {job.status === 'Applied' && stale?.followUp && (
                                                        <button
                                                            type="button"
                                                            className="pipeline-btn pipeline-btn-ghost"
                                                            onClick={() => {
                                                                updateJobStatus(job.id, 'Ghosted');
                                                                captureEvent('home_mark_ghosted');
                                                            }}
                                                        >
                                                            Mark ghosted
                                                        </button>
                                                    )}
                                                </>
                                            )}
                                        </div>
                                    </div>
                                );
                            })}
                        </div>
                    )}
                </section>
            </div>

            {recentActivity.length > 0 && (
                <section className="feature home-card home-activity-compact">
                    <div className="home-card-header">
                        <Text className="home-card-title" fw={700}>Recent Activity</Text>
                        <Link to="/tracker" className="home-card-link">Open tracker →</Link>
                    </div>
                    <div className="activity-compact-list">
                        {recentActivity.map(event => (
                            <div key={event.id} className="activity-compact-row">
                                <span className="activity-text">{activityDescription(event)}</span>
                                <span className="activity-time">{formatTimeAgo(event.timestamp)}</span>
                            </div>
                        ))}
                    </div>
                </section>
            )}

            {/* ── Footer ── */}
            <footer className="home-footer">
                <p className="home-footer-text">© 2026 SearchTern</p>
                <div className="home-footer-links">
                    <a href="https://github.com/KSaifStack/SearchTern" target="_blank" rel="noopener noreferrer" className="home-footer-link">
                        GitHub
                    </a>
                    {KOFI_URL && (
                        <a href={KOFI_URL} target="_blank" rel="noopener noreferrer" className="home-footer-link">
                            Support on Ko-fi
                        </a>
                    )}
                    <Link to="/privacy" className="home-footer-link">
                        Privacy Policy
                    </Link>
                </div>
            </footer>
        </main>
    );
}

export default Home;
