import React, { useMemo, useRef, useState } from 'react';
import { Link, useSearchParams } from 'react-router-dom';
import { RingProgress, Text, Divider } from '@mantine/core';
import { notifications } from '@mantine/notifications';
import {
    DndContext,
    DragOverlay,
    closestCorners,
    KeyboardSensor,
    PointerSensor,
    useSensor,
    useSensors,
} from '@dnd-kit/core';
import type { DragStartEvent, DragEndEvent } from '@dnd-kit/core';
import { sortableKeyboardCoordinates } from '@dnd-kit/sortable';
import { ChartBar, ListBullets, Robot, Table, UserPlus } from '@phosphor-icons/react';
import { useTracker } from '../components/useTracker';
import type { JobStatus, TrackedJob } from '../components/TrackerContext';
import { useAuth } from '../components/useAuth';
import { useForYou } from '../components/useForYou';
import { useTheme } from '../components/useTheme';
import { captureEvent } from '../lib/posthog';
import { AgentPanel } from '../components/AgentPanel';
import { fetchAgentSettings, fetchPendingAgentProposals } from '../api/agent';
import { Column } from '../components/JobCard';
import type { JobCardActions } from '../components/JobCard';
import { JobModal } from '../components/JobModal';
import TrackerListView from '../components/TrackerListView';
import TrackerFunnel from '../components/TrackerFunnel';
import { ACTIVE_STATUSES, CLOSED_STATUSES, STATUSES, STATUS_COLORS, STATUS_LABELS, normalizeStatus, statusLabel } from '../utils/jobStatus';
import { decodeFunnelShare, computeFunnel } from '../utils/tracker';
import { exportJobsCsv, parseTrackerCsv } from '../utils/trackerCsv';
import { makeJobFingerprint } from '../utils/jobFingerprint';
import "../styles/Tracker.css";

type ViewMode = 'board' | 'list' | 'chart';

function initialView(): ViewMode {
    const params = new URLSearchParams(window.location.search);
    const view = params.get('view');
    if (view === 'list' || view === 'chart' || view === 'board') return view;
    return window.matchMedia('(max-width: 640px)').matches ? 'list' : 'board';
}

function Tracker() {
    const { user, loading: authLoading } = useAuth();
    const { theme } = useTheme();
    const ringTrackColor = theme === 'dark' ? '#2f343b' : '#cdd2da';

    // Local dev: no sign-in needed to preview the Agent hub. Outside of `npm
    // run dev` (import.meta.env.DEV) this stays null and the hub stays gated.
    const actorUser = user ?? (import.meta.env.DEV ? { id: "local" } : null);
    const { trackedJobs, updateJobStatus, addJob, editJob, removeJob } = useTracker();
    const { profile: forYouProfile, openOnboarding } = useForYou();
    const [searchParams, setSearchParams] = useSearchParams();
    const [viewMode, setViewMode] = useState<ViewMode>(initialView);
    const fileInputRef = useRef<HTMLInputElement | null>(null);
    const [activeId, setActiveId] = React.useState<string | null>(null);
    const [activeColumn, setActiveColumn] = useState<JobStatus>('Saved');
    const [showClosed, setShowClosed] = useState(false);
    const [showAgentTab, setShowAgentTab] = useState(false);
    const [agentTabOpen, setAgentTabOpen] = useState(false);
    const [pendingCount, setPendingCount] = useState(0);
    // Derived, not reset in an effect: signing out hides the hub and its badge
    // immediately, and a dev guest always sees it.
    const agentTabVisible = Boolean(actorUser) && (import.meta.env.DEV && !user ? true : showAgentTab);
    const pendingBadge = actorUser ? pendingCount : 0;
    const [columnSearch, setColumnSearch] = useState<Record<JobStatus, string>>(() =>
        Object.fromEntries(STATUSES.map(status => [status, ''])) as Record<JobStatus, string>
    );

    // Modal State
    const [modalOpen, setModalOpen] = useState(false);
    const [editingJob, setEditingJob] = useState<TrackedJob | null>(null);
    const [initialStatus, setInitialStatus] = useState<JobStatus>('Saved');

    const sharedSummary = useMemo(() => {
        const raw = searchParams.get('funnel');
        return raw ? decodeFunnelShare(raw) : null;
    }, [searchParams]);

    const changeView = (mode: ViewMode) => {
        setViewMode(mode);
        const next = new URLSearchParams(searchParams);
        next.set('view', mode);
        if (mode !== 'chart') next.delete('funnel');
        setSearchParams(next, { replace: true });
    };

    const clearSharedSummary = () => {
        const next = new URLSearchParams(searchParams);
        next.set('view', 'chart');
        next.delete('funnel');
        setSearchParams(next, { replace: true });
    };

    const openModal = (jobOrStatus?: TrackedJob | JobStatus) => {
        if (jobOrStatus && typeof jobOrStatus === 'object') {
            setEditingJob(jobOrStatus as TrackedJob);
        } else {
            setEditingJob(null);
            setInitialStatus((jobOrStatus as JobStatus) || 'Saved');
        }
        setModalOpen(true);
    };

    const handleSave = (jobData: Partial<TrackedJob>, isNew: boolean) => {
        if (!isNew && editingJob) {
            editJob(editingJob.id, jobData);
            captureEvent('tracker_job_edited', { status: jobData.status ?? editingJob.status });
        } else {
            addJob({
                company: jobData.company || '',
                role: jobData.role || '',
                location: jobData.location || '',
                dateApplied: jobData.dateApplied || undefined,
                nextStep: jobData.nextStep,
                nextStepDate: jobData.nextStepDate,
                priority: jobData.priority,
                resumeVersion: jobData.resumeVersion,
                compensation: jobData.compensation,
                contact: jobData.contact,
                notes: jobData.notes || '',
                link: jobData.link || ''
            }, jobData.status);
        }
        setModalOpen(false);
    };

    const handleDelete = (id: string) => {
        removeJob(id);
        setModalOpen(false);
    };

    const cardActions: JobCardActions = {
        onQuickStatus: (job, status) => updateJobStatus(job.id, status),
        onArchive: job => editJob(job.id, { archived: true }),
        onRestore: job => editJob(job.id, { archived: false }),
    };

    const columnCounts = useMemo(() => {
        const counts = Object.fromEntries(STATUSES.map(status => [status, 0])) as Record<JobStatus, number>;
        trackedJobs.filter(job => !job.archived).forEach(job => { counts[job.status] += 1; });
        return counts;
    }, [trackedJobs]);

    const columns = useMemo(() => {
        const cols = STATUSES.reduce((acc, status) => {
            acc[status] = [];
            return acc;
        }, {} as Record<JobStatus, TrackedJob[]>);
        trackedJobs.forEach(job => {
            if (job.archived) return;
            const q = columnSearch[job.status].toLowerCase();
            if (!q ||
                job.company.toLowerCase().includes(q) ||
                job.role.toLowerCase().includes(q) ||
                job.location.toLowerCase().includes(q)
            ) {
                cols[job.status].push(job);
            }
        });
        return cols;
    }, [trackedJobs, columnSearch]);

    const sensors = useSensors(
        useSensor(PointerSensor, { activationConstraint: { distance: 5 } }),
        useSensor(KeyboardSensor, { coordinateGetter: sortableKeyboardCoordinates })
    );

    // The Agent hub tab only appears when enabled in Settings → AI Agents.
    // Local dev preview (no sign-in) forces it on; production stays gated.
    React.useEffect(() => {
        if (!actorUser || (import.meta.env.DEV && !user)) return;
        const userId = actorUser.id;
        let cancelled = false;
        const check = async () => {
            const settings = await fetchAgentSettings(userId);
            if (!cancelled) setShowAgentTab(Boolean(settings?.showTrackerTab));
        };
        void check();
        const onFocus = () => void check();
        window.addEventListener('focus', onFocus);
        return () => { cancelled = true; window.removeEventListener('focus', onFocus); };
    }, [actorUser, user]);

    // Guest notice: one per session, invite signed-out visitors to create an
    // account so their applications actually persist across devices.
    React.useEffect(() => {
        if (authLoading || user) return;
        if (sessionStorage.getItem('searchtern-guest-nudged')) return;
        sessionStorage.setItem('searchtern-guest-nudged', '1');
        notifications.show({
            title: 'Save your applications',
            message: 'Sign up for a free account so your tracker data is saved and synced across devices.',
            color: 'green',
            autoClose: 8000,
            icon: <UserPlus size={18} weight="bold" />,
        });
    }, [authLoading, user]);

    // Red badge on the Agent hub button whenever actions await approval.
    React.useEffect(() => {
        if (!actorUser?.id || !agentTabVisible) return;
        const userId = actorUser.id;
        let cancelled = false;
        const tick = async () => {
            const list = await fetchPendingAgentProposals(userId);
            if (!cancelled) setPendingCount(list.length);
        };
        void tick();
        const id = window.setInterval(tick, 8000);
        const onFocus = () => void tick();
        window.addEventListener('focus', onFocus);
        return () => { cancelled = true; window.clearInterval(id); window.removeEventListener('focus', onFocus); };
    }, [agentTabVisible, actorUser]);

    const onDragStart = (event: DragStartEvent) => {
        setActiveId(event.active.id as string);
    };

    const onDragEnd = (event: DragEndEvent) => {
        setActiveId(null);
        const { active, over } = event;
        if (!over) return;

        const activeJob = trackedJobs.find(j => j.id === active.id);
        const overId = over.id;

        if (!activeJob) return;

        // If dropped directly on an empty column
        if (STATUSES.includes(overId as JobStatus)) {
            if (activeJob.status !== overId) {
                updateJobStatus(active.id as string, overId as JobStatus);
            }
            return;
        }

        // If dropped over another job
        const overJob = trackedJobs.find(j => j.id === overId);
        if (overJob && activeJob.status !== overJob.status) {
            updateJobStatus(active.id as string, overJob.status);
        }
    };

    const activeJob = useMemo(() => trackedJobs.find(j => j.id === activeId), [activeId, trackedJobs]);

    const visibleJobs = useMemo(() => trackedJobs.filter(job => !job.archived), [trackedJobs]);
    // Statistics — share computeFunnel so top summary and Chart view always agree.
    const funnelSummary = useMemo(() => computeFunnel(visibleJobs), [visibleJobs]);
    const totalTracked = visibleJobs.length;
    const totalApplied = funnelSummary.applied;
    const offers = funnelSummary.offer;
    const responseRate = funnelSummary.responseRate;

    const stats = Object.fromEntries(STATUSES.map(status => [status, 0])) as Record<JobStatus, number>;
    visibleJobs.forEach(job => { stats[job.status] += 1; });

    const ringData = totalTracked > 0 ? STATUSES
        .map(status => ({
            value: totalTracked > 0 ? (stats[status] / totalTracked) * 100 : 0,
            color: STATUS_COLORS[status],
            tooltip: `${STATUS_LABELS[status]}: ${stats[status]}`,
        }))
        .filter(segment => segment.value > 0) : [{ value: 100, color: '#f1f3f5', tooltip: 'No data yet' }];

    const exportToCSV = () => {
        if (!trackedJobs || trackedJobs.length === 0) {
            return;
        }
        captureEvent('tracker_csv_exported', { job_count: trackedJobs.length });
        const csvContent = exportJobsCsv(trackedJobs);
        const blob = new Blob([csvContent], { type: 'text/csv;charset=utf-8;' });
        const url = URL.createObjectURL(blob);
        const link = document.createElement("a");
        link.setAttribute("href", url);
        link.setAttribute("download", "searchtern_applications.csv");
        document.body.appendChild(link);
        link.click();
        document.body.removeChild(link);
        URL.revokeObjectURL(url);
    };

    const importFromCSV = async (event: React.ChangeEvent<HTMLInputElement>) => {
        const file = event.target.files?.[0];
        event.target.value = '';
        if (!file) return;
        try {
            const text = await file.text();
            const parsed = parseTrackerCsv(text);
            if (parsed.error) {
                notifications.show({ title: 'Import failed', message: parsed.error, color: 'red' });
                return;
            }
            let imported = 0;
            let duplicates = 0;
            const existingIds = new Set(trackedJobs.map(job => job.id));
            for (const row of parsed.jobs) {
                const fingerprint = makeJobFingerprint(row.company, row.role, row.location);
                if (existingIds.has(fingerprint)) {
                    duplicates += 1;
                    continue;
                }
                existingIds.add(fingerprint);
                const { status, ...rest } = row;
                addJob(rest, normalizeStatus(status));
                imported += 1;
            }
            captureEvent('tracker_csv_imported', { imported, skipped: parsed.skipped, duplicates });
            notifications.show({
                title: 'CSV import complete',
                message: `Imported ${imported} application${imported === 1 ? '' : 's'}${parsed.skipped ? `, skipped ${parsed.skipped} incomplete row${parsed.skipped === 1 ? '' : 's'}` : ''}${duplicates ? `, ${duplicates} duplicate${duplicates === 1 ? '' : 's'}` : ''}.`,
                color: 'teal',
            });
        } catch {
            notifications.show({ title: 'Import failed', message: 'Could not read that CSV file.', color: 'red' });
        }
    };

    const boardStatuses = showClosed ? STATUSES : ACTIVE_STATUSES;
    const currentColumn = boardStatuses.includes(activeColumn) ? activeColumn : boardStatuses[0];
    const archivedCount = trackedJobs.filter(job => job.archived).length;
    const closedCount = trackedJobs.filter(job => !job.archived && CLOSED_STATUSES.includes(job.status)).length;

    return (
        <div
            className={agentTabOpen ? 'tracker-hub-open' : undefined}
            style={{ width: '100%', maxWidth: '1580px', margin: '0 auto', transition: 'padding-right 0.3s ease-in-out' }}
        >
            <div className="tracker-topbar">
                <Text size="xl" fw={800} c="var(--text-dark)" style={{ fontSize: '1.75rem' }}>Application Tracker</Text>
                <div className="tracker-topbar-actions">
                    {agentTabVisible && (
                        <button
                            onClick={() => setAgentTabOpen(o => !o)}
                            className={`tracker-agent-btn${agentTabOpen ? ' active' : ''}`}
                        >
                            <Robot size={18} weight={agentTabOpen ? 'fill' : 'bold'} />
                            Agent hub
                            {pendingBadge > 0 && (
                                <span className="tracker-agent-badge" title={`${pendingBadge} action${pendingBadge > 1 ? "s" : ""} awaiting your approval`}>
                                    {pendingBadge}
                                </span>
                            )}
                        </button>
                    )}
                    <input
                        ref={fileInputRef}
                        type="file"
                        accept=".csv,text/csv"
                        onChange={(e) => void importFromCSV(e)}
                        style={{ display: 'none' }}
                        aria-label="Import applications CSV"
                    />
                    <button type="button" className="tracker-btn-secondary" onClick={() => fileInputRef.current?.click()}>
                        Import CSV
                    </button>
                    <button type="button" className="tracker-btn-primary" onClick={() => openModal()}>+ Add Application</button>
                </div>
            </div>

            {trackedJobs.length === 0 && (
                <section className="feature tracker-empty-cta">
                    <div>
                        <h3>Start with a role that fits you</h3>
                        <p>Browse live listings, or set up For You to rank roles against your school, interests, and work authorization.</p>
                    </div>
                    <div className="tracker-empty-actions">
                        <Link
                            to="/jobs"
                            className="tracker-cta-primary"
                            onClick={() => captureEvent('empty_tracker_cta_clicked', { cta: 'browse_jobs' })}
                        >
                            Browse jobs
                        </Link>
                        {user ? (
                            forYouProfile ? (
                                <Link
                                    to="/jobs?forYou=1"
                                    className="tracker-cta-secondary"
                                    onClick={() => captureEvent('empty_tracker_cta_clicked', { cta: 'view_foryou' })}
                                >
                                    {forYouProfile.digestOptIn ? 'View For You matches' : 'View matches & email settings'}
                                </Link>
                            ) : (
                                <button
                                    type="button"
                                    className="tracker-cta-secondary"
                                    onClick={() => {
                                        captureEvent('empty_tracker_cta_clicked', { cta: 'setup_foryou' });
                                        openOnboarding();
                                    }}
                                >
                                    Set up For You
                                </button>
                            )
                        ) : (
                            <Link
                                to={`/auth?tab=signup&next=${encodeURIComponent('/jobs?forYou=1')}`}
                                className="tracker-cta-secondary"
                                onClick={() => captureEvent('empty_tracker_cta_clicked', { cta: 'signup_foryou' })}
                            >
                                Create account for For You
                            </Link>
                        )}
                    </div>
                </section>
            )}

            <section className="feature tracker-stats">
                <div className="tracker-stats-numbers">
                    <div style={{ textAlign: 'center' }}>
                        <Text c="dimmed" size="xs" fw={700}>Applied</Text>
                        <Text fw={700} size="xl">{totalApplied}</Text>
                    </div>
                    <div style={{ textAlign: 'center' }}>
                        <Text c="dimmed" size="xs" fw={700}>Reply Rate</Text>
                        <Text fw={700} size="xl">{responseRate}%</Text>
                    </div>
                    <div style={{ textAlign: 'center' }}>
                        <Text c="dimmed" size="xs" fw={700}>Offers</Text>
                        <Text fw={700} size="xl" c="green">{offers}</Text>
                    </div>
                    <div style={{ textAlign: 'center' }}>
                        <Text c="dimmed" size="xs" fw={700}>Rejected</Text>
                        <Text fw={700} size="xl" c="red">{stats.Rejected}</Text>
                    </div>
                    <div style={{ textAlign: 'center' }}>
                        <Text c="dimmed" size="xs" fw={700}>Ghosted</Text>
                        <Text fw={700} size="xl">{stats.Ghosted}</Text>
                    </div>
                </div>

                <Divider orientation="vertical" className="tracker-divider" />

                <div className="tracker-ring">
                    <RingProgress
                        size={120}
                        thickness={12}
                        roundCaps
                        rootColor={ringTrackColor}
                        sections={ringData}
                        label={
                            <div style={{ textAlign: 'center', marginTop: '-4px' }}>
                                <Text fw={800} size="xl" lh={1}>{totalTracked > 0 ? totalTracked : 0}</Text>
                                <Text c="dimmed" size="xs" fw={700} mt={2}>Total</Text>
                            </div>
                        }
                    />
                    <div style={{ textAlign: 'left', display: 'flex', flexDirection: 'column', gap: '4px' }}>
                        {ringData.filter(d => d.tooltip !== 'No data yet').map((item, idx) => (
                            <div key={idx} style={{ display: 'flex', alignItems: 'center', gap: '6px' }}>
                                <div style={{ width: '8px', height: '8px', borderRadius: '50%', backgroundColor: item.color }} />
                                <Text size="xs" c="dimmed" fw={600}>{item.tooltip}</Text>
                            </div>
                        ))}
                    </div>
                </div>
            </section>

            <div className="tracker-view-bar">
                <div className="tracker-view-tabs" role="tablist" aria-label="Tracker view">
                    <button
                        type="button"
                        role="tab"
                        aria-selected={viewMode === 'board'}
                        className={`tracker-view-tab${viewMode === 'board' ? ' active' : ''}`}
                        onClick={() => changeView('board')}
                    >
                        <Table size={16} weight="bold" /> Board
                    </button>
                    <button
                        type="button"
                        role="tab"
                        aria-selected={viewMode === 'list'}
                        className={`tracker-view-tab${viewMode === 'list' ? ' active' : ''}`}
                        onClick={() => changeView('list')}
                    >
                        <ListBullets size={16} weight="bold" /> List
                    </button>
                    <button
                        type="button"
                        role="tab"
                        aria-selected={viewMode === 'chart'}
                        className={`tracker-view-tab${viewMode === 'chart' ? ' active' : ''}`}
                        onClick={() => changeView('chart')}
                    >
                        <ChartBar size={16} weight="bold" /> Chart
                    </button>
                </div>
                <div className="tracker-view-extra">
                    {viewMode === 'board' && (
                        <button
                            type="button"
                            className={`tracker-closed-toggle${showClosed ? ' active' : ''}`}
                            onClick={() => setShowClosed(open => !open)}
                        >
                            {showClosed ? 'Hide closed' : `Show closed (${closedCount})`}
                        </button>
                    )}
                    <button type="button" className="tracker-export-link" onClick={exportToCSV}>
                        Export CSV
                    </button>
                </div>
            </div>

            {viewMode === 'list' && (
                <TrackerListView
                    jobs={trackedJobs}
                    onEdit={openModal}
                    onQuickStatus={(job, status) => updateJobStatus(job.id, status)}
                    onArchive={cardActions.onArchive!}
                    onRestore={cardActions.onRestore!}
                />
            )}

            {viewMode === 'chart' && (
                <TrackerFunnel
                    jobs={trackedJobs}
                    sharedSummary={sharedSummary}
                    onClearShared={clearSharedSummary}
                />
            )}

            {viewMode === 'board' && (
                <>
                    {archivedCount > 0 && !showClosed && (
                        <div className="tracker-archived-note">
                            {archivedCount} archived application{archivedCount === 1 ? '' : 's'} hidden — see List → Archived.
                        </div>
                    )}
                    <div className="tracker-board-scroll">
                        <DndContext
                            sensors={sensors}
                            collisionDetection={closestCorners}
                            onDragStart={onDragStart}
                            onDragEnd={onDragEnd}
                        >
                        <div className="tracker-tab-strip">
                            {boardStatuses.map(status => (
                                <button
                                    key={status}
                                    className={`tracker-tab ${currentColumn === status ? 'active' : ''}`}
                                    onClick={() => setActiveColumn(status)}
                                >
                                    {statusLabel(status)}
                                    <span className="tab-count">{columns[status].length}</span>
                                </button>
                            ))}
                        </div>
                        <div className="tracker-board">
                            {boardStatuses.map(status => (
                                <div key={status} className={`tracker-column-wrapper ${currentColumn === status ? 'active' : ''}`}>
                                    <Column
                                        status={status}
                                        jobs={columns[status]}
                                        onEdit={openModal}
                                        onAdd={openModal}
                                        searchValue={columnSearch[status]}
                                        onSearchChange={val => setColumnSearch(prev => ({ ...prev, [status]: val }))}
                                        totalCount={columnCounts[status]}
                                        actions={cardActions}
                                    />
                                </div>
                            ))}
                        </div>

                            <DragOverlay>
                                {activeJob ? <div className="tracker-drag-preview">{activeJob.company} · {activeJob.role}</div> : null}
                            </DragOverlay>
                        </DndContext>
                    </div>
                </>
            )}

            {actorUser && <AgentPanel open={agentTabOpen} onClose={() => setAgentTabOpen(false)} />}

            <JobModal
                opened={modalOpen}
                onClose={() => setModalOpen(false)}
                editingJob={editingJob}
                initialStatus={initialStatus}
                onSave={handleSave}
                onDelete={handleDelete}
            />
        </div>
    );
}

export default Tracker;
