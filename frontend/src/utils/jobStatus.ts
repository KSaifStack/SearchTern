import type { JobStatus } from '../components/TrackerContext';

export const STATUSES: JobStatus[] = ['Saved', 'Applied', 'Interview', 'Offer', 'Rejected'];

export const STATUS_COLORS: Record<JobStatus, string> = {
    'Saved': '#94a3b8',
    'Applied': '#3b82f6',
    'Interview': '#f59e0b',
    'Offer': '#22c55e',
    'Rejected': '#ef4444'
};
