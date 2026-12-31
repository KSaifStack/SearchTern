import { useMemo, useState } from 'react';
import type { JobStatus, TrackedJob } from './TrackerContext';
import { ACTIVE_STATUSES, CLOSED_STATUSES, STATUSES, STATUS_LABELS, statusColorText } from '../utils/listHelpers';
import { formatShortDate, getAppliedDate, getStaleInfo } from '../utils/tracker';

type SortKey = 'company' | 'role' | 'status' | 'applied' | 'nextStep' | 'priority';
type SortDir = 'asc' | 'desc';

interface Props {
    jobs: TrackedJob[];
    onEdit: (job: TrackedJob) => void;
    onQuickStatus: (job: TrackedJob, status: JobStatus) => void;
    onArchive: (job: TrackedJob) => void;
    onRestore: (job: TrackedJob) => void;
}

const PRIORITY_LABEL: Record<number, string> = { 1: 'High', 2: 'Medium', 3: 'Low' };

function statusSortValue(status: JobStatus): number {
    return STATUSES.indexOf(status);
}

function sortValue(job: TrackedJob, key: SortKey): string | number {
    switch (key) {
        case 'company': return job.company.toLowerCase();
        case 'role': return job.role.toLowerCase();
        case 'status': return statusSortValue(job.status);
        case 'applied': return getAppliedDate(job) ? new Date(getAppliedDate(job) as string).getTime() : 0;
        case 'nextStep': return job.nextStepDate ? new Date(job.nextStepDate).getTime() : Number.MAX_SAFE_INTEGER;
        case 'priority': return job.priority ?? 9;
    }
}

export default function TrackerListView({ jobs, onEdit, onQuickStatus, onArchive, onRestore }: Props) {
    const [search, setSearch] = useState('');
    const [statusFilter, setStatusFilter] = useState<'active' | 'all' | 'archived' | JobStatus>('active');
    const [priorityFilter, setPriorityFilter] = useState<'all' | '1' | '2' | '3' | 'none'>('all');
    const [sortKey, setSortKey] = useState<SortKey>('applied');
    const [sortDir, setSortDir] = useState<SortDir>('desc');

    const toggleSort = (key: SortKey) => {
        if (sortKey === key) setSortDir(dir => (dir === 'asc' ? 'desc' : 'asc'));
        else {
            setSortKey(key);
            setSortDir(key === 'company' || key === 'role' || key === 'status' ? 'asc' : 'desc');
        }
    };

    const visible = useMemo(() => {
        const query = search.trim().toLowerCase();
        const filtered = jobs.filter(job => {
            if (statusFilter === 'archived') {
                if (!job.archived) return false;
            } else if (statusFilter === 'active') {
                if (job.archived || !ACTIVE_STATUSES.includes(job.status)) return false;
            } else if (statusFilter === 'all') {
                if (job.archived) return false;
            } else if (job.archived || job.status !== statusFilter) {
                return false;
            }
            if (priorityFilter === 'none') {
                if (job.priority) return false;
            } else if (priorityFilter !== 'all' && job.priority !== Number(priorityFilter)) {
                return false;
            }
            if (query) {
                const haystack = [job.company, job.role, job.location, job.notes, job.nextStep, job.resumeVersion, job.contact]
                    .filter(Boolean).join(' ').toLowerCase();
                if (!haystack.includes(query)) return false;
            }
            return true;
        });
        const sorted = [...filtered].sort((a, b) => {
            const av = sortValue(a, sortKey);
            const bv = sortValue(b, sortKey);
            const result = typeof av === 'number' && typeof bv === 'number'
                ? av - bv
                : String(av).localeCompare(String(bv));
            return sortDir === 'asc' ? result : -result;
        });
        return sorted;
    }, [jobs, search, statusFilter, priorityFilter, sortKey, sortDir]);

    const sortIndicator = (key: SortKey) => (sortKey === key ? (sortDir === 'asc' ? ' ↑' : ' ↓') : '');

    return (
        <section className="tracker-list-view">
            <div className="tracker-list-toolbar">
                <input
                    className="tracker-list-search"
                    type="search"
                    placeholder="Search company, role, notes…"
                    aria-label="Search applications"
                    value={search}
                    onChange={e => setSearch(e.target.value)}
                />
                <label className="tracker-list-filter">
                    <span>Status</span>
                    <select value={statusFilter} onChange={e => setStatusFilter(e.target.value as typeof statusFilter)}>
                        <option value="active">Active</option>
                        <option value="all">All active + closed</option>
                        <option value="archived">Archived</option>
                        {STATUSES.map(status => (
                            <option key={status} value={status}>{STATUS_LABELS[status]}</option>
                        ))}
                    </select>
                </label>
                <label className="tracker-list-filter">
                    <span>Priority</span>
                    <select value={priorityFilter} onChange={e => setPriorityFilter(e.target.value as typeof priorityFilter)}>
                        <option value="all">Any</option>
                        <option value="1">High</option>
                        <option value="2">Medium</option>
                        <option value="3">Low</option>
                        <option value="none">No priority</option>
                    </select>
                </label>
                <span className="tracker-list-count">{visible.length} shown</span>
            </div>

            {visible.length === 0 ? (
                <div className="tracker-list-empty">
                    {jobs.length === 0 ? 'No applications yet. Add one or import a CSV to get started.' : 'No applications match these filters.'}
                </div>
            ) : (
                <div className="tracker-list-scroll">
                    <table className="tracker-table">
                        <thead>
                            <tr>
                                <th><button type="button" onClick={() => toggleSort('company')}>Company{sortIndicator('company')}</button></th>
                                <th><button type="button" onClick={() => toggleSort('role')}>Role{sortIndicator('role')}</button></th>
                                <th><button type="button" onClick={() => toggleSort('status')}>Status{sortIndicator('status')}</button></th>
                                <th><button type="button" onClick={() => toggleSort('applied')}>Applied{sortIndicator('applied')}</button></th>
                                <th><button type="button" onClick={() => toggleSort('nextStep')}>Next step{sortIndicator('nextStep')}</button></th>
                                <th><button type="button" onClick={() => toggleSort('priority')}>Priority{sortIndicator('priority')}</button></th>
                                <th>Actions</th>
                            </tr>
                        </thead>
                        <tbody>
                            {visible.map(job => {
                                const stale = getStaleInfo(job);
                                const closed = CLOSED_STATUSES.includes(job.status);
                                return (
                                    <tr key={job.id} className={job.archived ? 'row-archived' : undefined}>
                                        <td data-label="Company">
                                            <button type="button" className="tracker-row-company" onClick={() => onEdit(job)}>
                                                {job.company}
                                            </button>
                                            {job.location && <div className="tracker-row-sub">{job.location}</div>}
                                        </td>
                                        <td data-label="Role">
                                            <span className="tracker-row-role">{job.role}</span>
                                            {job.resumeVersion && <div className="tracker-row-sub">Resume: {job.resumeVersion}</div>}
                                        </td>
                                        <td data-label="Status">
                                            <select
                                                className="tracker-status-select"
                                                aria-label={`Status for ${job.company}`}
                                                value={job.status}
                                                style={{ color: statusColorText(job.status) }}
                                                onChange={e => onQuickStatus(job, e.target.value as JobStatus)}
                                            >
                                                {STATUSES.map(status => (
                                                    <option key={status} value={status}>{STATUS_LABELS[status]}</option>
                                                ))}
                                            </select>
                                            {stale && (
                                                <div className={`tracker-row-badge ${stale.ghosted ? 'badge-ghosted' : 'badge-followup'}`}>
                                                    {stale.label}
                                                </div>
                                            )}
                                        </td>
                                        <td data-label="Applied">{formatShortDate(getAppliedDate(job)) || '—'}</td>
                                        <td data-label="Next step">
                                            {job.nextStep || job.nextStepDate ? (
                                                <div className="tracker-next-step">
                                                    <span>{job.nextStep || 'Next step'}</span>
                                                    {job.nextStepDate && <span className="tracker-row-sub">{formatShortDate(job.nextStepDate)}</span>}
                                                </div>
                                            ) : '—'}
                                        </td>
                                        <td data-label="Priority">
                                            {job.priority ? (
                                                <span className={`tracker-priority p-${job.priority}`}>{PRIORITY_LABEL[job.priority]}</span>
                                            ) : '—'}
                                        </td>
                                        <td data-label="Actions">
                                            <div className="tracker-row-actions">
                                                {job.archived ? (
                                                    <button type="button" className="row-action-btn" onClick={() => onRestore(job)}>Restore</button>
                                                ) : (
                                                    <>
                                                        {!closed && job.status === 'Saved' && (
                                                            <button type="button" className="row-action-btn" onClick={() => onQuickStatus(job, 'Applied')}>Applied</button>
                                                        )}
                                                        {!closed && job.status === 'Applied' && stale?.followUp && (
                                                            <button type="button" className="row-action-btn row-action-ghost" onClick={() => onQuickStatus(job, 'Ghosted')}>Mark ghosted</button>
                                                        )}
                                                        <button type="button" className="row-action-btn" onClick={() => onArchive(job)}>Archive</button>
                                                    </>
                                                )}
                                                <button type="button" className="row-action-btn" onClick={() => onEdit(job)}>Edit</button>
                                            </div>
                                        </td>
                                    </tr>
                                );
                            })}
                        </tbody>
                    </table>
                </div>
            )}
        </section>
    );
}
