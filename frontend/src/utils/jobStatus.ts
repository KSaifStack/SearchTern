import type { JobStatus } from '../components/TrackerContext';

export const STATUSES: JobStatus[] = [
    'Saved', 'Applied', 'OA', 'Interview', 'Offer',
    'Rejected', 'Ghosted', 'Withdrawn',
];

/** Active stages shown on the board by default. Closed stages stay collapsed. */
export const ACTIVE_STATUSES: JobStatus[] = ['Saved', 'Applied', 'OA', 'Interview', 'Offer'];
export const CLOSED_STATUSES: JobStatus[] = ['Rejected', 'Ghosted', 'Withdrawn'];
/** Progression stages used by the funnel chart. */
export const FUNNEL_STAGES: JobStatus[] = ['Applied', 'OA', 'Interview', 'Offer'];

export const STATUS_LABELS: Record<JobStatus, string> = {
    'Saved': 'Saved',
    'Applied': 'Applied',
    'OA': 'OA / Screen',
    'Interview': 'Interview',
    'Offer': 'Offer',
    'Rejected': 'Rejected',
    'Ghosted': 'Ghosted',
    'Withdrawn': 'Withdrawn',
};

export const STATUS_COLORS: Record<JobStatus, string> = {
    'Saved': '#94a3b8',
    'Applied': '#3b82f6',
    'OA': '#06b6d4',
    'Interview': '#f59e0b',
    'Offer': '#22c55e',
    'Rejected': '#ef4444',
    'Ghosted': '#64748b',
    'Withdrawn': '#a855f7',
};

const STATUS_ALIASES: Record<string, JobStatus> = {
    saved: 'Saved',
    applied: 'Applied',
    oa: 'OA',
    'oa/screen': 'OA',
    'oa / screen': 'OA',
    'online assessment': 'OA',
    screen: 'OA',
    screening: 'OA',
    interview: 'Interview',
    interviewing: 'Interview',
    offer: 'Offer',
    rejected: 'Rejected',
    ghosted: 'Ghosted',
    withdrawn: 'Withdrawn',
    archived: 'Withdrawn',
};

/** Accepts old tracker rows, CSV values, and agent values. Unknown values become Saved. */
export function normalizeStatus(value: unknown): JobStatus {
    if (typeof value !== 'string') return 'Saved';
    const key = value.trim().toLowerCase();
    return STATUS_ALIASES[key] ?? 'Saved';
}

export function statusLabel(status: JobStatus): string {
    return STATUS_LABELS[status] ?? status;
}

export function statusColor(status: JobStatus): string {
    return STATUS_COLORS[status] ?? '#94a3b8';
}

export function isClosedStatus(status: JobStatus): boolean {
    return CLOSED_STATUSES.includes(status);
}
