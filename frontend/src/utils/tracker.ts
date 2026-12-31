import type { JobStatus, StageEvent, TrackedJob } from '../components/TrackerContext';
import { ACTIVE_STATUSES, FUNNEL_STAGES, normalizeStatus, statusLabel } from './jobStatus';

export const FOLLOW_UP_DAYS = 14;
export const GHOST_DAYS = 21;

const DAY_MS = 86_400_000;

export function parseDateOnly(value?: string | null): Date | null {
    if (!value) return null;
    const match = /^(\d{4})-(\d{2})-(\d{2})/.exec(value);
    if (match) return new Date(Number(match[1]), Number(match[2]) - 1, Number(match[3]));
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? null : date;
}

function startOfDay(date: Date): Date {
    const copy = new Date(date);
    copy.setHours(0, 0, 0, 0);
    return copy;
}

export function daysSince(value?: string | null): number | null {
    const date = parseDateOnly(value);
    if (!date) return null;
    return Math.round((startOfDay(new Date()).getTime() - startOfDay(date).getTime()) / DAY_MS);
}

export function daysUntil(value?: string | null): number | null {
    const days = daysSince(value);
    return days === null ? null : -days;
}

export function formatShortDate(value?: string | null): string {
    const date = parseDateOnly(value);
    if (!date) return '';
    return date.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}

export function startOfWeek(date = new Date()): Date {
    const copy = startOfDay(date);
    const day = copy.getDay(); // 0 Sun .. 6 Sat; week starts Monday
    const diff = day === 0 ? 6 : day - 1;
    copy.setDate(copy.getDate() - diff);
    return copy;
}

export function dateKey(value: string | Date): string {
    const date = typeof value === 'string' ? parseDateOnly(value) : value;
    if (!date) return '';
    return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
}

export function addDays(date: Date, days: number): Date {
    const copy = new Date(date);
    copy.setDate(copy.getDate() + days);
    return copy;
}

/** ISO date (YYYY-MM-DD) in local time, for date inputs and storage. */
export function isoDate(date: Date): string {
    return dateKey(date);
}

/**
 * Build a plausible history for a job that predates stageHistory or came from
 * a CSV import. Progression stages share the applied/added timestamp because
 * the old tracker did not record when each move happened.
 */
export function buildStageHistory(
    status: JobStatus,
    dateAdded: string,
    dateApplied?: string,
): StageEvent[] {
    const normalized = normalizeStatus(status);
    const added = dateAdded || new Date().toISOString();
    const appliedAt = dateApplied || added;
    const history: StageEvent[] = [{ status: 'Saved', at: added }];
    if (normalized === 'Saved') return history;
    history.push({ status: 'Applied', at: appliedAt });

    const closed: JobStatus[] = ['Rejected', 'Ghosted', 'Withdrawn'];
    if (closed.includes(normalized)) {
        history.push({ status: normalized, at: appliedAt });
        return history;
    }

    const index = FUNNEL_STAGES.indexOf(normalized);
    for (let i = 1; i <= index; i++) {
        history.push({ status: FUNNEL_STAGES[i], at: appliedAt });
    }
    return history;
}

export function getStageHistory(job: TrackedJob): StageEvent[] {
    if (job.stageHistory && job.stageHistory.length > 0) {
        return [...job.stageHistory].sort((a, b) => new Date(a.at).getTime() - new Date(b.at).getTime());
    }
    return buildStageHistory(job.status, job.dateAdded, job.dateApplied);
}

export function getAppliedDate(job: TrackedJob): string | undefined {
    if (job.dateApplied) return job.dateApplied;
    const applied = getStageHistory(job).find(stage => stage.status === 'Applied');
    return applied?.at;
}

export interface StaleInfo {
    days: number;
    followUp: boolean;
    ghosted: boolean;
    label: string;
}

/** Only active Applied rows get stale badges; archived/closed rows do not. */
export function getStaleInfo(job: TrackedJob): StaleInfo | null {
    if (job.archived || job.status !== 'Applied') return null;
    const days = daysSince(getAppliedDate(job) || job.dateAdded);
    if (days === null) return null;
    if (days >= GHOST_DAYS) return { days, followUp: true, ghosted: true, label: `Applied ${days}d ago · Mark ghosted?` };
    if (days >= FOLLOW_UP_DAYS) return { days, followUp: true, ghosted: false, label: `Applied ${days}d ago · Follow up?` };
    return null;
}

/** Shortest label for cards. */
export function getStaleBadge(job: TrackedJob): string | null {
    const stale = getStaleInfo(job);
    if (!stale) return null;
    return stale.ghosted ? 'Ghosted?' : 'Follow up?';
}

export interface FunnelFlow {
    from: JobStatus;
    to: JobStatus;
    count: number;
}

export interface ResumeBreakdown {
    label: string;
    applied: number;
    oa: number;
    interview: number;
    offer: number;
    oaRate: number;
    interviewRate: number;
}

export interface FunnelSummary {
    applied: number;
    oa: number;
    interview: number;
    offer: number;
    rejected: number;
    ghosted: number;
    withdrawn: number;
    avgReplyDays: number | null;
    ghostRate: number;
    responseRate: number;
    flows: FunnelFlow[];
    resumes: ResumeBreakdown[];
    generatedAt?: string;
}

const CLOSED: JobStatus[] = ['Rejected', 'Ghosted', 'Withdrawn'];

function reachedRanks(job: TrackedJob): Set<number> {
    const ranks = new Set<number>();
    for (const event of getStageHistory(job)) {
        const status = normalizeStatus(event.status);
        if (status === 'Saved') continue;
        const idx = FUNNEL_STAGES.indexOf(status);
        if (idx >= 0) ranks.add(idx);
    }
    if (job.status !== 'Saved' && !CLOSED.includes(job.status)) {
        const idx = FUNNEL_STAGES.indexOf(job.status);
        if (idx >= 0) ranks.add(idx);
    }
    if (ranks.size === 0 && job.status !== 'Saved') ranks.add(0);
    return ranks;
}

function inferLastActive(ranks: Set<number>): JobStatus {
    const sorted = [...ranks].sort((a, b) => a - b);
    return FUNNEL_STAGES[sorted[sorted.length - 1] ?? 0];
}

export function computeFunnel(jobs: TrackedJob[]): FunnelSummary {
    const flows = new Map<string, FunnelFlow>();
    const resumeMap = new Map<string, ResumeBreakdown>();
    const replyDurations: number[] = [];
    let applied = 0, oa = 0, interview = 0, offer = 0;
    let rejected = 0, ghosted = 0, withdrawn = 0, replied = 0;

    const addFlow = (from: JobStatus, to: JobStatus) => {
        const key = `${from}->${to}`;
        const existing = flows.get(key);
        if (existing) existing.count += 1;
        else flows.set(key, { from, to, count: 1 });
    };

    for (const job of jobs) {
        if (job.archived || job.status === 'Saved') continue;
        const ranks = reachedRanks(job);
        if (ranks.size === 0) continue;
        applied += 1;
        if (ranks.has(1)) oa += 1;
        if (ranks.has(2)) interview += 1;
        if (ranks.has(3)) offer += 1;

        const current = normalizeStatus(job.status);
        if (current === 'Rejected') rejected += 1;
        if (current === 'Ghosted') ghosted += 1;
        if (current === 'Withdrawn') withdrawn += 1;
        if (ranks.has(1) || ranks.has(2) || ranks.has(3) || current === 'Rejected') {
            replied += 1;
        }

        const sortedRanks = [...ranks].sort((a, b) => a - b);
        for (let i = 0; i < sortedRanks.length - 1; i++) {
            addFlow(FUNNEL_STAGES[sortedRanks[i]], FUNNEL_STAGES[sortedRanks[i + 1]]);
        }
        if (CLOSED.includes(current)) {
            addFlow(inferLastActive(new Set(sortedRanks.filter(r => r >= 0))), current);
        }

        // Average time from the first Applied event to the first real reply.
        const history = getStageHistory(job);
        const appliedEvent = history.find(event => normalizeStatus(event.status) === 'Applied');
        const replyEvent = history.find(event => ['OA', 'Interview', 'Offer', 'Rejected'].includes(normalizeStatus(event.status)));
        if (appliedEvent && replyEvent) {
            const start = new Date(appliedEvent.at).getTime();
            const end = new Date(replyEvent.at).getTime();
            if (Number.isFinite(start) && Number.isFinite(end) && end > start) {
                replyDurations.push((end - start) / DAY_MS);
            }
        }

        const resumeLabel = (job.resumeVersion || '').trim() || 'No resume tagged';
        const entry = resumeMap.get(resumeLabel) ?? {
            label: resumeLabel, applied: 0, oa: 0, interview: 0, offer: 0, oaRate: 0, interviewRate: 0,
        };
        entry.applied += 1;
        if (ranks.has(1)) entry.oa += 1;
        if (ranks.has(2)) entry.interview += 1;
        if (ranks.has(3)) entry.offer += 1;
        resumeMap.set(resumeLabel, entry);
    }

    const resumes = [...resumeMap.values()]
        .map(entry => ({
            ...entry,
            oaRate: entry.applied ? Math.round((entry.oa / entry.applied) * 100) : 0,
            interviewRate: entry.applied ? Math.round((entry.interview / entry.applied) * 100) : 0,
        }))
        .sort((a, b) => b.applied - a.applied || b.oaRate - a.oaRate);

    return {
        applied, oa, interview, offer, rejected, ghosted, withdrawn,
        avgReplyDays: replyDurations.length ? Math.round((replyDurations.reduce((sum, n) => sum + n, 0) / replyDurations.length) * 10) / 10 : null,
        ghostRate: applied ? Math.round((ghosted / applied) * 100) : 0,
        responseRate: applied ? Math.round((replied / applied) * 100) : 0,
        flows: [...flows.values()].sort((a, b) => b.count - a.count),
        resumes,
    };
}

export function activeStatusCount(jobs: TrackedJob[]): number {
    return jobs.filter(job => ACTIVE_STATUSES.includes(job.status) && !job.archived).length;
}

export function labelForStatus(status: JobStatus): string {
    return statusLabel(status);
}

function base64UrlEncode(text: string): string {
    const bytes = new TextEncoder().encode(text);
    let binary = '';
    bytes.forEach(byte => { binary += String.fromCharCode(byte); });
    return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function base64UrlDecode(value: string): string {
    const padded = value.replace(/-/g, '+').replace(/_/g, '/').padEnd(Math.ceil(value.length / 4) * 4, '=');
    const binary = atob(padded);
    const bytes = Uint8Array.from(binary, char => char.charCodeAt(0));
    return new TextDecoder().decode(bytes);
}

/** Aggregated counts only — no company or role names leave the device. */
export function encodeFunnelShare(summary: FunnelSummary): string {
    const compact: FunnelSummary = {
        ...summary,
        generatedAt: new Date().toISOString(),
    };
    return base64UrlEncode(JSON.stringify(compact));
}

export function decodeFunnelShare(value: string): FunnelSummary | null {
    try {
        const raw = JSON.parse(base64UrlDecode(value)) as Partial<FunnelSummary>;
        if (!raw || typeof raw !== 'object' || typeof raw.applied !== 'number') return null;
        const num = (v: unknown) => (typeof v === 'number' && Number.isFinite(v) ? v : 0);
        const flows = Array.isArray(raw.flows)
            ? raw.flows
                .filter((flow): flow is FunnelFlow => Boolean(flow && typeof flow === 'object' && typeof flow.from === 'string' && typeof flow.to === 'string'))
                .map(flow => ({ from: normalizeStatus(flow.from), to: normalizeStatus(flow.to), count: num(flow.count) }))
            : [];
        const resumes = Array.isArray(raw.resumes)
            ? raw.resumes
                .filter((row): row is ResumeBreakdown => Boolean(row && typeof row === 'object' && typeof row.label === 'string'))
                .map(row => ({
                    label: row.label.slice(0, 80),
                    applied: num(row.applied), oa: num(row.oa), interview: num(row.interview), offer: num(row.offer),
                    oaRate: num(row.oaRate), interviewRate: num(row.interviewRate),
                }))
            : [];
        return {
            applied: num(raw.applied), oa: num(raw.oa), interview: num(raw.interview), offer: num(raw.offer),
            rejected: num(raw.rejected), ghosted: num(raw.ghosted), withdrawn: num(raw.withdrawn),
            avgReplyDays: typeof raw.avgReplyDays === 'number' ? raw.avgReplyDays : null,
            ghostRate: num(raw.ghostRate), responseRate: num(raw.responseRate),
            flows, resumes,
            generatedAt: typeof raw.generatedAt === 'string' ? raw.generatedAt : undefined,
        };
    } catch {
        return null;
    }
}

export interface AttentionItem {
    job: TrackedJob;
    kind: 'overdue' | 'ghosted' | 'upcoming';
    days?: number;
    dueDate?: string;
}

export function getAttentionItems(jobs: TrackedJob[], today = new Date()): AttentionItem[] {
    const todayKey = dateKey(today);
    const items: AttentionItem[] = [];
    for (const job of jobs) {
        if (job.archived) continue;
        if (job.nextStepDate && !CLOSED.includes(job.status)) {
            const diff = daysUntil(job.nextStepDate);
            if (diff !== null && diff >= 0 && diff <= 7) {
                items.push({ job, kind: 'upcoming', dueDate: job.nextStepDate });
            }
        }
        const futureStep = job.nextStepDate ? daysUntil(job.nextStepDate) : null;
        const plannedLater = futureStep !== null && futureStep > 0;
        const stale = getStaleInfo(job);
        if (stale?.followUp && job.nextStepDate !== todayKey && !plannedLater) {
            items.push({ job, kind: stale.ghosted ? 'ghosted' : 'overdue', days: stale.days });
        }
    }
    const order = { upcoming: 0, overdue: 1, ghosted: 2 };
    return items.sort((a, b) => {
        if (order[a.kind] !== order[b.kind]) return order[a.kind] - order[b.kind];
        const aDate = a.dueDate ? parseDateOnly(a.dueDate)?.getTime() ?? 0 : 0;
        const bDate = b.dueDate ? parseDateOnly(b.dueDate)?.getTime() ?? 0 : 0;
        if (a.kind === 'upcoming' && b.kind === 'upcoming') return aDate - bDate;
        return (b.days ?? 0) - (a.days ?? 0);
    });
}
