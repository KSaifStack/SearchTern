import React, { useState, useEffect, useCallback } from 'react';
import { Modal, Text } from '@mantine/core';
import { notifications } from '@mantine/notifications';
import { makeJobFingerprint } from '../utils/jobFingerprint';
import { supabase } from '../lib/supabase';
import { useAuth } from './useAuth';
import { captureEvent } from '../lib/posthog';
import { TrackerContext } from './useTracker';
import { normalizeStatus, STATUSES } from '../utils/jobStatus';
import { buildStageHistory, getStageHistory } from '../utils/tracker';

export type JobStatus = 'Saved' | 'Applied' | 'OA' | 'Interview' | 'Offer' | 'Rejected' | 'Ghosted' | 'Withdrawn';

export interface StageEvent {
    status: JobStatus;
    at: string;
}

export interface TrackedJob {
    /** Stable content-based fingerprint — immune to backend ID rotation. */
    id: string;
    company: string;
    role: string;
    location: string;
    link?: string;
    status: JobStatus;
    dateAdded: string;
    dateApplied?: string;
    notes?: string;
    /** Every move, oldest first. Drives funnel/response-time charts. */
    stageHistory?: StageEvent[];
    nextStep?: string;
    /** YYYY-MM-DD */
    nextStepDate?: string;
    /** 1 = high, 2 = medium, 3 = low */
    priority?: number;
    resumeVersion?: string;
    compensation?: string;
    contact?: string;
    archived?: boolean;
}

export interface ActivityEvent {
    id: string;
    type: 'status_change' | 'added' | 'removed';
    company: string;
    role: string;
    from?: JobStatus;
    to?: JobStatus;
    timestamp: string;
}

const LS_JOBS = 'searchtern_tracker_v2';
const LS_ACTIVITY = 'searchtern_activity';
const LS_META = 'searchtern_tracker_meta_v1';

// Saved jobs belong to an identity, not to the browser. The bare keys are the
// guest (device) copy; a signed-in user gets `…::<user id>`. Sharing one key
// meant the previous account's rows survived sign-out, so the next account was
// offered them in the merge prompt and could write them into its own tracker.
const scopedKey = (base: string, userId: string | null) => (userId ? `${base}::${userId}` : base);

function loadLocal<T>(key: string, fallback: T): T {
    try {
        const raw = localStorage.getItem(key);
        return raw ? JSON.parse(raw) : fallback;
    } catch {
        return fallback;
    }
}

type ExtraMeta = Pick<TrackedJob, 'stageHistory' | 'nextStep' | 'nextStepDate' | 'priority' | 'resumeVersion' | 'compensation' | 'contact' | 'archived'>;

function sanitizeHistory(raw: unknown): StageEvent[] | undefined {
    if (!Array.isArray(raw)) return undefined;
    const events: StageEvent[] = [];
    for (const item of raw) {
        if (!item || typeof item !== 'object') continue;
        const row = item as Record<string, unknown>;
        if (typeof row.status !== 'string' || typeof row.at !== 'string') continue;
        if (!STATUSES.includes(row.status as JobStatus)) continue;
        if (Number.isNaN(new Date(row.at).getTime())) continue;
        events.push({ status: row.status as JobStatus, at: row.at });
    }
    return events.length ? events.sort((a, b) => new Date(a.at).getTime() - new Date(b.at).getTime()) : undefined;
}

function sanitizePriority(value: unknown): number | undefined {
    const num = Number(value);
    return num === 1 || num === 2 || num === 3 ? num : undefined;
}

function normalizeJob(job: TrackedJob): TrackedJob {
    return {
        ...job,
        status: normalizeStatus(job.status),
        stageHistory: sanitizeHistory(job.stageHistory),
        priority: sanitizePriority(job.priority),
        archived: job.archived === true || undefined,
    };
}

function loadJobs(key: string): TrackedJob[] {
    const rows = loadLocal<TrackedJob[]>(key, []);
    return Array.isArray(rows) ? rows.filter(Boolean).map(normalizeJob) : [];
}

function readMeta(ownerId: string | null): Record<string, ExtraMeta> {
    const raw = loadLocal<Record<string, ExtraMeta>>(scopedKey(LS_META, ownerId), {});
    return raw && typeof raw === 'object' ? raw : {};
}

function writeMeta(ownerId: string | null, jobs: TrackedJob[]) {
    try {
        const meta: Record<string, ExtraMeta> = {};
        for (const job of jobs) {
            const entry: ExtraMeta = {};
            if (job.stageHistory?.length) entry.stageHistory = job.stageHistory;
            if (job.nextStep) entry.nextStep = job.nextStep;
            if (job.nextStepDate) entry.nextStepDate = job.nextStepDate;
            if (job.priority) entry.priority = job.priority;
            if (job.resumeVersion) entry.resumeVersion = job.resumeVersion;
            if (job.compensation) entry.compensation = job.compensation;
            if (job.contact) entry.contact = job.contact;
            if (job.archived) entry.archived = true;
            if (Object.keys(entry).length > 0) meta[job.id] = entry;
        }
        localStorage.setItem(scopedKey(LS_META, ownerId), JSON.stringify(meta));
    } catch {
        // Private mode / quota: tracker still works for this session.
    }
}

/** The cloud table stores the original columns only; extra fields stay in local metadata. */
function applyMeta(jobs: TrackedJob[], meta: Record<string, ExtraMeta>): TrackedJob[] {
    return jobs.map(job => {
        const extra = meta[job.id];
        if (!extra) return job;
        return normalizeJob({
            ...job,
            ...extra,
            stageHistory: extra.stageHistory ?? job.stageHistory,
            archived: extra.archived ?? job.archived,
        });
    });
}

interface DbRow {
    fingerprint: string;
    company: string;
    role: string;
    location: string;
    link: string | null;
    status: string;
    date_added: string;
    date_applied: string | null;
    notes: string | null;
}

function dbRowToJob(row: DbRow): TrackedJob {
    return normalizeJob({
        id: row.fingerprint,
        company: row.company,
        role: row.role,
        location: row.location,
        link: row.link ?? undefined,
        status: row.status as JobStatus,
        dateAdded: row.date_added,
        dateApplied: row.date_applied ?? undefined,
        notes: row.notes ?? undefined,
    });
}

function jobToDbRow(job: TrackedJob, userId: string) {
    return {
        user_id: userId,
        fingerprint: job.id,
        company: job.company,
        role: job.role,
        location: job.location,
        link: job.link ?? null,
        status: job.status,
        date_added: job.dateAdded,
        date_applied: job.dateApplied ?? null,
        notes: job.notes ?? null,
    };
}

export const TrackerProvider: React.FC<{ children: React.ReactNode }> = ({ children }) => {
    const { user } = useAuth();

    const [trackedJobs, setTrackedJobs] = useState<TrackedJob[]>(() => loadJobs(LS_JOBS));
    const [activityLog, setActivityLog] = useState<ActivityEvent[]>(() => loadLocal<ActivityEvent[]>(LS_ACTIVITY, []));
    const [syncing, setSyncing] = useState(false);
    const [pendingMerge, setPendingMerge] = useState<{ local: TrackedJob[], cloud: TrackedJob[], userId: string } | null>(null);

    // Which identity the loaded state belongs to. Swapped during render (like
    // Jobs' filter hydration) so no effect ever writes one account's rows into
    // another account's storage.
    const [ownerId, setOwnerId] = useState<string | null>(null);
    const currentOwner = user?.id ?? null;
    if (currentOwner !== ownerId) {
        setOwnerId(currentOwner);
        const loaded = loadJobs(scopedKey(LS_JOBS, currentOwner));
        setTrackedJobs(applyMeta(loaded, readMeta(currentOwner)));
        setActivityLog(loadLocal<ActivityEvent[]>(scopedKey(LS_ACTIVITY, currentOwner), []));
        setPendingMerge(null);
    }

    // ── Persist to this identity's localStorage copy (guest or per-account) ───
    useEffect(() => {
        try {
            localStorage.setItem(scopedKey(LS_JOBS, ownerId), JSON.stringify(trackedJobs));
        } catch {
            // Private mode / quota: the session still works, it just won't persist.
        }
        writeMeta(ownerId, trackedJobs);
    }, [trackedJobs, ownerId]);

    useEffect(() => {
        try {
            localStorage.setItem(scopedKey(LS_ACTIVITY, ownerId), JSON.stringify(activityLog));
        } catch {
            // Ignore, same as above.
        }
    }, [activityLog, ownerId]);

    // ── Fetch all jobs from Supabase when user logs in ─────────────────────────
    const fetchFromSupabase = useCallback(async (userId: string) => {
        if (!supabase) return;
        setSyncing(true);
        const { data, error } = await supabase
            .from('tracked_jobs')
            .select('*')
            .eq('user_id', userId);
        setSyncing(false);
        if (error) {
            console.error('Error fetching tracked jobs from Supabase:', error);
            return;
        }
        if (data) {
            const cloudJobs = applyMeta((data as DbRow[]).map(dbRowToJob), readMeta(userId));

            // Merge logic: only jobs saved on this device while signed OUT may
            // be offered to the account — they are the guest cache, which is
            // the only place an anonymous session can write. In-memory rows
            // belong to the signed-in account, so they are never candidates.
            const cloudIds = new Set(cloudJobs.map(j => j.id));
            const localOnly = loadJobs(LS_JOBS).filter(j => !cloudIds.has(j.id));
            if (localOnly.length > 0) {
                // Instead of automatic upload, ask the user
                setPendingMerge({ local: localOnly, cloud: cloudJobs, userId });
            } else {
                // If no local data, just load cloud data
                setTrackedJobs(cloudJobs);
            }
        }
    }, []);

    useEffect(() => {
        if (user?.id) {
            // Off the effect's synchronous path: fetchFromSupabase flips the
            // syncing flag, and doing that during the commit cascades renders.
            queueMicrotask(() => void fetchFromSupabase(user.id));
        }
        // Signing out is handled by the identity swap above, which clears the
        // prompt during render; the modal is also gated on `user` below.
    }, [user?.id, fetchFromSupabase]);

    // Poll for external changes (agent auto-apply, other devices) so the board
    // stays in sync without a hard reload. Skip while a merge prompt is open.
    useEffect(() => {
        if (!user?.id || pendingMerge) return;
        // ponytail: was 15s unconditionally. Slow + hidden-gated, plus an
        // immediate refresh on wake so cross-device/agent edits show up.
        const id = window.setInterval(() => {
            if (!document.hidden) fetchFromSupabase(user.id);
        }, 60000);
        const onWake = () => { if (!document.hidden) fetchFromSupabase(user.id); };
        window.addEventListener("focus", onWake);
        document.addEventListener("visibilitychange", onWake);
        return () => {
            window.clearInterval(id);
            window.removeEventListener("focus", onWake);
            document.removeEventListener("visibilitychange", onWake);
        };
    }, [user?.id, pendingMerge, fetchFromSupabase]);

    /** Drop the guest rows that were just merged/discarded so no later account
     *  on this browser is offered them again. */
    const forgetGuestRows = (ids: Set<string> | null) => {
        try {
            if (ids === null) {
                localStorage.removeItem(LS_JOBS);
                return;
            }
            const left = loadJobs(LS_JOBS).filter(j => !ids.has(j.id));
            if (left.length) localStorage.setItem(LS_JOBS, JSON.stringify(left));
            else localStorage.removeItem(LS_JOBS);
        } catch {
            // Storage unavailable: nothing was offered from it either.
        }
    };

    const handleMerge = () => {
        if (!pendingMerge || !supabase) return;
        const { local, cloud, userId } = pendingMerge;
        captureEvent('tracker_merge_choice', { choice: 'merge', local_count: local.length, cloud_count: cloud.length });

        // Upload local data to Supabase
        supabase
            .from('tracked_jobs')
            .upsert(local.map(j => jobToDbRow(j, userId)), { onConflict: 'user_id,fingerprint' })
            .then(({ error }) => {
                if (error) console.error('Error uploading merged jobs to Supabase:', error);
            });

        forgetGuestRows(new Set(local.map(j => j.id)));
        setTrackedJobs([...cloud, ...local]);
        setPendingMerge(null);
    };

    const handleDiscard = () => {
        if (!pendingMerge) return;
        captureEvent('tracker_merge_choice', { choice: 'discard', local_count: pendingMerge.local.length, cloud_count: pendingMerge.cloud.length });
        // Just overwrite with cloud data
        forgetGuestRows(null);
        setTrackedJobs(pendingMerge.cloud);
        setPendingMerge(null);
    };

    const logActivity = (event: Omit<ActivityEvent, 'id' | 'timestamp'>) => {
        setActivityLog(prev => {
            const recent = prev[0];
            if (
                recent &&
                recent.type === event.type &&
                recent.company === event.company &&
                recent.to === event.to &&
                Date.now() - new Date(recent.timestamp).getTime() < 2000
            ) {
                return prev;
            }
            const entry: ActivityEvent = {
                ...event,
                id: Date.now().toString(),
                timestamp: new Date().toISOString(),
            };
            return [entry, ...prev].slice(0, 20);
        });
    };

    const persistUpdate = (updated: TrackedJob, userId: string) => {
        if (!supabase || !user?.id) return;
        supabase
            .from('tracked_jobs')
            .update(jobToDbRow(updated, userId))
            .eq('user_id', user.id)
            .eq('fingerprint', updated.id)
            .then(({ error }) => { if (error) console.error('Supabase editJob error:', error); });
    };

    const addJob = (job: Omit<TrackedJob, 'id' | 'status' | 'dateAdded'> & { dateAdded?: string }, status: JobStatus = 'Saved') => {
        const fingerprint = makeJobFingerprint(job.company, job.role, job.location);
        const normalizedStatus = normalizeStatus(status);
        const dateAdded = job.dateAdded || new Date().toISOString();
        const dateApplied = job.dateApplied || (normalizedStatus !== 'Saved' ? dateAdded : undefined);
        const newJob: TrackedJob = normalizeJob({
            ...job,
            id: fingerprint,
            status: normalizedStatus,
            dateAdded,
            dateApplied,
            stageHistory: job.stageHistory?.length
                ? sanitizeHistory(job.stageHistory)
                : buildStageHistory(normalizedStatus, dateAdded, dateApplied),
        });
        captureEvent('job_tracked', { status: normalizedStatus, signed_in: Boolean(user) });

        setTrackedJobs(prev => {
            if (prev.some(j => j.id === fingerprint)) return prev;
            return [...prev, newJob];
        });
        logActivity({ type: 'added', company: job.company, role: job.role, to: normalizedStatus });

        if (supabase && user?.id) {
            supabase
                .from('tracked_jobs')
                .upsert(jobToDbRow(newJob, user.id), { onConflict: 'user_id,fingerprint' })
                .then(({ error }) => { if (error) console.error('Supabase addJob error:', error); });
        }
    };

    const updateJobStatus = (id: string, newStatus: JobStatus) => {
        const targetStatus = normalizeStatus(newStatus);
        const target = trackedJobs.find(j => j.id === id);
        if (!target) return;
        const now = new Date().toISOString();
        if (target && target.status !== targetStatus) {
            captureEvent('job_status_changed', { from: target.status, to: targetStatus });
        }
        setTrackedJobs(prev => prev.map(job => {
            if (job.id !== id) return job;
            if (job.status === targetStatus) return job;
            logActivity({ type: 'status_change', company: job.company, role: job.role, from: job.status, to: targetStatus });
            const history = getStageHistory(job);
            const updated = normalizeJob({
                ...job,
                status: targetStatus,
                dateApplied: job.dateApplied || (targetStatus !== 'Saved' ? now : undefined),
                stageHistory: [...history, { status: targetStatus, at: now }],
            });
            persistUpdate(updated, user?.id ?? '');
            return updated;
        }));
    };

    const editJob = (id: string, updatedFields: Partial<TrackedJob>) => {
        const target = trackedJobs.find(j => j.id === id);
        if (!target) return;
        const nextStatus = updatedFields.status ? normalizeStatus(updatedFields.status) : undefined;
        if (nextStatus && nextStatus !== target.status) {
            captureEvent('job_status_changed', { from: target.status, to: nextStatus });
        }
        const now = new Date().toISOString();
        setTrackedJobs(prev => prev.map(job => {
            if (job.id !== id) return job;
            const nextStatusValue = updatedFields.status ? normalizeStatus(updatedFields.status) : job.status;
            if (nextStatusValue !== job.status) {
                logActivity({ type: 'status_change', company: job.company, role: job.role, from: job.status, to: nextStatusValue });
            }
            const history = getStageHistory(job);
            const statusChanged = nextStatusValue !== job.status;
            const stageHistory = updatedFields.stageHistory
                ? sanitizeHistory(updatedFields.stageHistory)
                : statusChanged
                    ? [...history, { status: nextStatusValue, at: now }]
                    : job.stageHistory;
            const nextDateApplied = updatedFields.dateApplied !== undefined
                ? (updatedFields.dateApplied || undefined)
                : (job.dateApplied || (nextStatusValue !== 'Saved' ? now : undefined));
            const updated = normalizeJob({
                ...job,
                ...updatedFields,
                status: nextStatusValue,
                dateApplied: nextDateApplied,
                stageHistory,
            });
            persistUpdate(updated, user?.id ?? '');
            return updated;
        }));
    };

    const removeJob = (id: string) => {
        const job = trackedJobs.find(j => j.id === id);
        if (!job) return;

        captureEvent('job_untracked', { signed_in: Boolean(user) });
        logActivity({ type: 'removed', company: job.company, role: job.role });
        setTrackedJobs(prev => prev.filter(j => j.id !== id));

        if (supabase && user?.id) {
            supabase
                .from('tracked_jobs')
                .delete()
                .eq('user_id', user.id)
                .eq('fingerprint', id)
                .then(({ error }) => { if (error) console.error('Supabase removeJob error:', error); });
        }

        const notificationId = `remove-${job.id}-${Date.now()}`;
        notifications.show({
            id: notificationId,
            title: 'Removed',
            color: 'gray',
            autoClose: 5000,
            message: (
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginTop: 4 }}>
                    <span style={{ fontSize: '14px' }}>{job.company} removed from tracker.</span>
                    <button
                        style={{ padding: '6px 14px', fontSize: '13px', minHeight: 'unset', margin: 0 }}
                        onClick={() => {
                            setTrackedJobs(prev => {
                                if (prev.some(j => j.id === job.id)) return prev;
                                return [...prev, job];
                            });
                            logActivity({ type: 'added', company: job.company, role: job.role, to: job.status });
                            if (supabase && user?.id) {
                                supabase
                                    .from('tracked_jobs')
                                    .upsert(jobToDbRow(job, user.id), { onConflict: 'user_id,fingerprint' })
                                    .then(({ error }) => { if (error) console.error('Supabase restoreJob error:', error); });
                            }
                            notifications.hide(notificationId);
                            notifications.show({
                                title: 'Restored',
                                message: `${job.company} has been restored.`,
                                color: 'teal',
                                autoClose: 3000
                            });
                        }}
                    >
                        Undo
                    </button>
                </div>
            )
        });
    };

    const isJobTracked = (company: string, role: string, location: string) => {
        const fingerprint = makeJobFingerprint(company, role, location);
        return trackedJobs.some(job => job.id === fingerprint);
    };

    return (
        <TrackerContext.Provider value={{ trackedJobs, activityLog, syncing, addJob, updateJobStatus, editJob, removeJob, isJobTracked }}>
            {children}
            <Modal
                opened={Boolean(user) && pendingMerge !== null}
                onClose={() => { }}
                title={<Text fw={700} size="lg">Merge Saved Jobs?</Text>}
                withCloseButton={false}
                closeOnClickOutside={false}
                closeOnEscape={false}
                centered
            >
                <Text size="sm" mb="lg">
                    You have <b>{pendingMerge?.local.length}</b> job(s) saved on this device. Would you like to merge them into your account, or discard them and load your account's saved jobs?
                </Text>
                <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '10px', marginTop: '16px' }}>
                    <button style={{ backgroundColor: '#fa5252', color: 'white' }} onClick={handleDiscard}>
                        Discard Local Data
                    </button>
                    <button style={{ backgroundColor: '#20c997', color: 'white' }} onClick={handleMerge}>
                        Keep & Merge
                    </button>
                </div>
            </Modal>
        </TrackerContext.Provider>
    );
};
