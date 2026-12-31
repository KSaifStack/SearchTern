import { useDroppable } from '@dnd-kit/core';
import { SortableContext, verticalListSortingStrategy, useSortable } from '@dnd-kit/sortable';
import { CSS } from '@dnd-kit/utilities';
import { notifications } from '@mantine/notifications';
import { ShareNetwork } from '@phosphor-icons/react';
import type { JobStatus, TrackedJob } from './TrackerContext';
import { pullLookup } from '../api/internships';
import { statusColor, statusLabel } from '../utils/jobStatus';
import { CompanyFavicon } from './CompanyFavicon';
import { formatShortDate, getAppliedDate, getStaleBadge, getStaleInfo } from '../utils/tracker';

export interface JobCardActions {
    onQuickStatus?: (job: TrackedJob, status: JobStatus) => void;
    onArchive?: (job: TrackedJob) => void;
    onRestore?: (job: TrackedJob) => void;
}

export const JobCard = ({ job, onClick, actions }: { job: TrackedJob, onClick?: () => void, actions?: JobCardActions }) => {
    const addedLabel = (() => {
        if (job.dateApplied) {
            return new Date(getAppliedDate(job) || job.dateApplied).toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
        }
        if (!job.dateAdded) return 'Added today';
        const start = new Date(job.dateAdded);
        start.setHours(0, 0, 0, 0);
        const today = new Date();
        today.setHours(0, 0, 0, 0);
        const diffDays = Math.round((today.getTime() - start.getTime()) / 86400000);
        if (diffDays <= 0) return 'Added today';
        if (diffDays === 1) return 'Added yesterday';
        return `Added ${start.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })}`;
    })();
    const stale = getStaleInfo(job);
    const staleBadge = getStaleBadge(job);
    const statusSlug = job.status.toLowerCase().replace(/[^a-z0-9]+/g, '-');
    const titleContent = job.link ? (
        <a
            className="card-title-link"
            href={job.link}
            target="_blank"
            rel="noopener noreferrer"
            onClick={(e) => e.stopPropagation()}
        >
            <h4 className="card-company" style={{ margin: 0 }}>{job.company}</h4>
        </a>
    ) : (
        <h4 className="card-company" style={{ margin: 0 }}>{job.company}</h4>
    );
    const handleShare = async (e: React.MouseEvent) => {
        e.stopPropagation();
        const id = await pullLookup(job.company, job.role, job.location);
        const url = id ? `${window.location.origin}/jobs/${id}` : (job.link ?? '');
        if (!url) return;
        try {
            await navigator.clipboard.writeText(url);
            notifications.show({
                title: id ? 'SearchTern link copied' : 'Original link copied',
                message: id
                    ? 'Job page link is on your clipboard — paste it anywhere to share.'
                    : 'This job is no longer listed on SearchTern, so its original link was copied.',
                color: 'teal',
            });
        } catch {
            notifications.show({ title: 'Copy failed', message: 'Clipboard access was blocked by the browser.', color: 'red' });
        }
    };

    const stop = (e: React.MouseEvent) => e.stopPropagation();

    return (
        <div className={`tracker-card card-status-${statusSlug}${job.archived ? ' card-archived' : ''}`} onClick={onClick}>
            <div style={{ display: 'flex', alignItems: 'center', gap: '8px', marginBottom: '4px' }}>
                <CompanyFavicon company={job.company} />
                {titleContent}
                {job.priority === 1 && <span className="card-priority" title="High priority">High</span>}
                <button
                    onClick={handleShare}
                    title="Copy SearchTern job link to share"
                    style={{ background: 'none', border: 'none', cursor: 'pointer', color: 'var(--text-light)', display: 'inline-flex', padding: 3, flexShrink: 0, marginLeft: 'auto', borderRadius: 4 }}
                    aria-label={`Share ${job.company}`}
                >
                    <ShareNetwork size={15} weight="bold" />
                </button>
            </div>
            <p className="card-role">{job.role}</p>
            {(stale || job.nextStep || job.nextStepDate || job.resumeVersion || job.archived) && (
                <div className="card-meta-row">
                    {job.archived && <span className="card-tag card-tag-archived">Archived</span>}
                    {!job.archived && staleBadge && (
                        <span className={`card-tag ${stale?.ghosted ? 'card-tag-ghosted' : 'card-tag-followup'}`}>{staleBadge}</span>
                    )}
                    {job.nextStep && (
                        <span className="card-tag card-tag-step">
                            {job.nextStep}{job.nextStepDate ? ` · ${formatShortDate(job.nextStepDate)}` : ''}
                        </span>
                    )}
                    {job.resumeVersion && <span className="card-tag">Resume: {job.resumeVersion}</span>}
                </div>
            )}
            <div className="card-footer">
                <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', minWidth: 0, flex: 1 }}>{job.location || 'Location not set'}</span>
                <span style={{ color: 'var(--text-light)', fontSize: '11px', whiteSpace: 'nowrap', flexShrink: 0 }}>
                    {addedLabel}
                </span>
            </div>
            {actions && (actions.onQuickStatus || actions.onArchive || actions.onRestore) && (
                <div className="card-quick-actions" onPointerDown={stop}>
                    {!job.archived && actions.onQuickStatus && job.status === 'Saved' && (
                        <button type="button" className="card-quick-btn" onClick={(e) => { stop(e); actions.onQuickStatus?.(job, 'Applied'); }}>Mark applied</button>
                    )}
                    {!job.archived && actions.onQuickStatus && job.status === 'Applied' && stale?.followUp && (
                        <button type="button" className="card-quick-btn card-quick-ghost" onClick={(e) => { stop(e); actions.onQuickStatus?.(job, 'Ghosted'); }}>Mark ghosted</button>
                    )}
                    {!job.archived && actions.onArchive && (
                        <button type="button" className="card-quick-btn" onClick={(e) => { stop(e); actions.onArchive?.(job); }}>Archive</button>
                    )}
                    {job.archived && actions.onRestore && (
                        <button type="button" className="card-quick-btn" onClick={(e) => { stop(e); actions.onRestore?.(job); }}>Restore</button>
                    )}
                </div>
            )}
        </div>
    );
};

export const SortableJobCard = ({ job, onEdit, actions }: { job: TrackedJob, onEdit: (job: TrackedJob) => void, actions?: JobCardActions }) => {
    const { attributes, listeners, setNodeRef, transform, transition, isDragging } = useSortable({
        id: job.id,
        data: {
            type: 'Job',
            job
        }
    });

    const style = {
        transform: CSS.Transform.toString(transform),
        transition,
        opacity: isDragging ? 0.4 : 1,
    };

    return (
        <div ref={setNodeRef} style={style} {...attributes} {...listeners}>
            <JobCard job={job} onClick={() => {
                if (!isDragging) onEdit(job);
            }} actions={actions} />
        </div>
    );
};

export const Column = ({ status, jobs, onEdit, searchValue, onSearchChange, totalCount, actions }: {
    status: JobStatus,
    jobs: TrackedJob[],
    onEdit: (job: TrackedJob) => void,
    onAdd: (status: JobStatus) => void,
    searchValue?: string,
    onSearchChange?: (val: string) => void,
    totalCount?: number,
    actions?: JobCardActions,
}) => {
    const { setNodeRef } = useDroppable({
        id: status,
        data: {
            type: 'Column',
            status
        }
    });

    return (
        <div className="tracker-column">
            <div className="column-header">
                <span style={{ color: statusColor(status) }}>{statusLabel(status)}</span>
                <span className="column-count" style={{ backgroundColor: `${statusColor(status)}22`, color: statusColor(status) }}>{jobs.length}</span>
            </div>

            {(totalCount ?? jobs.length) > 5 && (
                <input
                    className="tracker-column-search"
                    placeholder="Search..."
                    value={searchValue || ''}
                    onChange={e => onSearchChange?.(e.target.value)}
                />
            )}

            <SortableContext items={jobs.map(j => j.id)} strategy={verticalListSortingStrategy}>
                <div ref={setNodeRef} className="tracker-column-cards">
                    {jobs.map(job => (
                        <SortableJobCard key={job.id} job={job} onEdit={onEdit} actions={actions} />
                    ))}
                    {jobs.length === 0 && (
                        <div style={{ textAlign: 'center', padding: '30px 20px', color: 'var(--text-light)', fontSize: '13px', border: '1px dashed var(--border-medium)', borderRadius: '6px', margin: '10px 0' }}>
                            {status === 'Saved' ? 'Drop jobs here to track later' : 'No applications here'}
                        </div>
                    )}
                </div>
            </SortableContext>
        </div>
    );
};
