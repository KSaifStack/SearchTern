import { useMemo, useRef } from 'react';
import { notifications } from '@mantine/notifications';
import { DownloadSimple, LinkSimple } from '@phosphor-icons/react';
import type { JobStatus, TrackedJob } from './TrackerContext';
import { computeFunnel, encodeFunnelShare } from '../utils/tracker';
import type { FunnelSummary } from '../utils/tracker';
import { FUNNEL_STAGES, STATUS_COLORS, statusLabel } from '../utils/jobStatus';

interface Props {
    jobs: TrackedJob[];
    sharedSummary: FunnelSummary | null;
    onClearShared: () => void;
}

const EXITS: JobStatus[] = ['Rejected', 'Ghosted', 'Withdrawn'];
const ALL_STAGES: JobStatus[] = [...FUNNEL_STAGES, ...EXITS];
const SVG_W = 980;
const SVG_H = 310;
const NODE_W = 18;
const TOP_PAD = 50;
const BOT_PAD = 28;
const USABLE_H = SVG_H - TOP_PAD - BOT_PAD;
const COL_X = [74, 270, 466, 662, 840];

interface NodeLayout {
    status: JobStatus;
    x: number;
    y: number;
    h: number;
    count: number;
    color: string;
}

interface RibbonLayout {
    key: string;
    d: string;
    fromColor: string;
    toColor: string;
    count: number;
    title: string;
}

function buildSankey(summary: FunnelSummary) {
    const counts: Record<JobStatus, number> = {
        Saved: 0,
        Applied: summary.applied,
        OA: summary.oa,
        Interview: summary.interview,
        Offer: summary.offer,
        Rejected: summary.rejected,
        Ghosted: summary.ghosted,
        Withdrawn: summary.withdrawn,
    };

    const maxCount = Math.max(1, summary.applied);
    const scale = (USABLE_H - 36) / maxCount;
    const nodes = new Map<JobStatus, NodeLayout>();

    FUNNEL_STAGES.forEach((status, i) => {
        const count = counts[status];
        if (count <= 0) return;
        const h = Math.max(18, count * scale);
        const y = TOP_PAD + (USABLE_H - h) / 2;
        nodes.set(status, { status, x: COL_X[i], y, h, count, color: STATUS_COLORS[status] });
    });

    const activeExits = EXITS.filter(status => counts[status] > 0);
    if (activeExits.length > 0) {
        const exitGap = 18;
        const rawHeights = activeExits.map(status => Math.max(18, counts[status] * scale));
        const totalExitH = rawHeights.reduce((a, b) => a + b, 0) + exitGap * (activeExits.length - 1);
        const exitScale = totalExitH > USABLE_H ? (USABLE_H - exitGap * (activeExits.length - 1)) / rawHeights.reduce((a, b) => a + b, 0) : 1;
        const scaledH = rawHeights.map(h => h * exitScale);
        const blockH = scaledH.reduce((a, b) => a + b, 0) + exitGap * (activeExits.length - 1);
        let cursorY = TOP_PAD + (USABLE_H - blockH) / 2;
        activeExits.forEach((status, idx) => {
            const h = scaledH[idx];
            nodes.set(status, { status, x: COL_X[4], y: cursorY, h, count: counts[status], color: STATUS_COLORS[status] });
            cursorY += h + exitGap;
        });
    }

    const validFlows = summary.flows.filter(f => f.count > 0 && nodes.has(f.from) && nodes.has(f.to));
    const stageOrder = (status: JobStatus) => ALL_STAGES.indexOf(status);

    const outTotals = new Map<JobStatus, number>();
    const inTotals = new Map<JobStatus, number>();
    for (const f of validFlows) {
        outTotals.set(f.from, (outTotals.get(f.from) ?? 0) + f.count);
        inTotals.set(f.to, (inTotals.get(f.to) ?? 0) + f.count);
    }

    const outCursor = new Map<JobStatus, number>();
    const inCursor = new Map<JobStatus, number>();
    nodes.forEach((node, status) => {
        outCursor.set(status, node.y);
        inCursor.set(status, node.y);
    });

    const sortedFlows = [...validFlows].sort((a, b) => {
        const df = stageOrder(a.from) - stageOrder(b.from);
        return df !== 0 ? df : stageOrder(a.to) - stageOrder(b.to);
    });

    const ribbons: RibbonLayout[] = sortedFlows.map(flow => {
        const fromNode = nodes.get(flow.from)!;
        const toNode = nodes.get(flow.to)!;
        const fromDenom = Math.max(fromNode.count, outTotals.get(flow.from) ?? 1);
        const toDenom = Math.max(toNode.count, inTotals.get(flow.to) ?? 1);
        const h1 = Math.max(2, (flow.count / fromDenom) * fromNode.h);
        const h2 = Math.max(2, (flow.count / toDenom) * toNode.h);
        const y1 = outCursor.get(flow.from)!;
        const y2 = inCursor.get(flow.to)!;
        outCursor.set(flow.from, y1 + h1);
        inCursor.set(flow.to, y2 + h2);

        const x1 = fromNode.x + NODE_W;
        const x2 = toNode.x;
        const mx = (x1 + x2) / 2;
        const d = [
            `M ${x1} ${y1}`,
            `C ${mx} ${y1}, ${mx} ${y2}, ${x2} ${y2}`,
            `L ${x2} ${y2 + h2}`,
            `C ${mx} ${y2 + h2}, ${mx} ${y1 + h1}, ${x1} ${y1 + h1}`,
            'Z',
        ].join(' ');
        const safeKey = `${flow.from}-${flow.to}`.replace(/[^a-zA-Z0-9-]/g, '');
        return {
            key: safeKey,
            d,
            fromColor: fromNode.color,
            toColor: toNode.color,
            count: flow.count,
            title: `${statusLabel(flow.from)} → ${statusLabel(flow.to)}: ${flow.count}`,
        };
    });

    return {
        stageNodes: FUNNEL_STAGES.map(s => nodes.get(s)).filter((n): n is NodeLayout => Boolean(n)),
        exitNodes: activeExits.map(s => nodes.get(s)!),
        ribbons,
    };
}

export default function TrackerFunnel({ jobs, sharedSummary, onClearShared }: Props) {
    const svgRef = useRef<SVGSVGElement | null>(null);
    const liveSummary = useMemo(() => computeFunnel(jobs), [jobs]);
    const summary = sharedSummary ?? liveSummary;
    const sankey = useMemo(() => buildSankey(summary), [summary]);

    const downloadPng = () => {
        const svgEl = svgRef.current;
        if (!svgEl) return;
        const styles = getComputedStyle(document.documentElement);
        const bg = styles.getPropertyValue('--white').trim() || '#ffffff';
        const fg = styles.getPropertyValue('--text-dark').trim() || '#172b4d';
        const muted = styles.getPropertyValue('--text-light').trim() || '#5e6c84';
        const rule = styles.getPropertyValue('--border-slate').trim() || 'rgba(15,23,42,0.08)';
        const clone = svgEl.cloneNode(true) as SVGSVGElement;
        clone.setAttribute('xmlns', 'http://www.w3.org/2000/svg');
        // Resolve CSS variables so standalone SVG rasterization matches the active theme.
        clone.querySelectorAll('[fill="var(--text-dark)"]').forEach(el => el.setAttribute('fill', fg));
        clone.querySelectorAll('[fill="var(--text-light)"]').forEach(el => el.setAttribute('fill', muted));
        clone.querySelectorAll('[stroke="var(--border-slate)"]').forEach(el => el.setAttribute('stroke', rule));
        const svgStr = new XMLSerializer().serializeToString(clone);
        const blob = new Blob([svgStr], { type: 'image/svg+xml;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const img = new Image();
        img.onload = () => {
            const scale = 2;
            const out = document.createElement('canvas');
            out.width = SVG_W * scale;
            out.height = (SVG_H + 40) * scale;
            const ctx = out.getContext('2d');
            if (!ctx) {
                URL.revokeObjectURL(url);
                return;
            }
            ctx.scale(scale, scale);
            ctx.fillStyle = bg;
            ctx.fillRect(0, 0, SVG_W, SVG_H + 40);
            ctx.fillStyle = fg;
            ctx.font = '700 15px Inter, system-ui, sans-serif';
            ctx.fillText('Application flow · SearchTern', 24, 26);
            ctx.drawImage(img, 0, 32, SVG_W, SVG_H);
            URL.revokeObjectURL(url);
            const link = document.createElement('a');
            link.href = out.toDataURL('image/png');
            link.download = 'searchtern-application-funnel.png';
            document.body.appendChild(link);
            link.click();
            document.body.removeChild(link);
        };
        img.onerror = () => URL.revokeObjectURL(url);
        img.src = url;
    };

    const copyShareLink = async () => {
        const encoded = encodeFunnelShare(summary);
        const url = `${window.location.origin}/tracker?view=chart&funnel=${encoded}`;
        try {
            await navigator.clipboard.writeText(url);
            notifications.show({
                title: 'Share link copied',
                message: 'The link carries counts only — no company or role names.',
                color: 'teal',
                icon: <LinkSimple size={18} />,
            });
        } catch {
            notifications.show({ title: 'Copy failed', message: 'Clipboard access was blocked. Copy the URL from the address bar.', color: 'red' });
        }
    };

    return (
        <section className="tracker-funnel">
            {sharedSummary && (
                <div className="funnel-shared-banner">
                    <span>You are viewing a shared snapshot (counts only).</span>
                    <button type="button" className="row-action-btn" onClick={onClearShared}>View my funnel</button>
                </div>
            )}

            <div className={`funnel-metrics${sharedSummary ? ' funnel-metrics-shared' : ' funnel-metrics-compact'}`}>
                {sharedSummary && (
                    <>
                        <div className="funnel-metric">
                            <span>Applied</span>
                            <strong>{summary.applied}</strong>
                        </div>
                        <div className="funnel-metric">
                            <span>Reply rate</span>
                            <strong>{summary.responseRate}%</strong>
                        </div>
                        <div className="funnel-metric">
                            <span>Offers</span>
                            <strong>{summary.offer}</strong>
                        </div>
                    </>
                )}
                <div className="funnel-metric">
                    <span>Avg days to reply</span>
                    <strong>{summary.avgReplyDays === null ? '—' : `${summary.avgReplyDays}d`}</strong>
                </div>
                <div className="funnel-metric">
                    <span>Ghost rate</span>
                    <strong>{summary.ghostRate}%</strong>
                </div>
                {!sharedSummary && (
                    <div className="funnel-metric">
                        <span>Reached OA / interview</span>
                        <strong>{summary.oa} / {summary.interview}</strong>
                    </div>
                )}
            </div>

            <div className="funnel-chart-card">
                <div className="funnel-chart-head">
                    <div>
                        <h3>Application flow</h3>
                        <p>Applied → OA / Screen → Interview → Offer, with closed outcomes.</p>
                    </div>
                    <div className="funnel-actions">
                        <button type="button" className="funnel-action-btn" onClick={downloadPng}>
                            <DownloadSimple size={15} weight="bold" /> Export PNG
                        </button>
                        <button type="button" className="funnel-action-btn" onClick={() => void copyShareLink()}>
                            <LinkSimple size={15} weight="bold" /> Share link
                        </button>
                    </div>
                </div>

                {summary.applied === 0 ? (
                    <div className="funnel-sankey-empty funnel-empty-note">
                        Add applications and move them through stages to see your flow chart.
                    </div>
                ) : (
                    <div className="funnel-sankey-scroll">
                        <svg
                            ref={svgRef}
                            className="funnel-sankey-svg"
                            viewBox={`0 0 ${SVG_W} ${SVG_H}`}
                            role="img"
                            aria-label={`Application flow from ${summary.applied} applied applications`}
                        >
                            <defs>
                                {sankey.ribbons.map(ribbon => (
                                    <linearGradient key={ribbon.key} id={`grad-${ribbon.key}`} x1="0%" y1="0%" x2="100%" y2="0%">
                                        <stop offset="0%" stopColor={ribbon.fromColor} stopOpacity="0.46" />
                                        <stop offset="100%" stopColor={ribbon.toColor} stopOpacity="0.38" />
                                    </linearGradient>
                                ))}
                            </defs>

                            {[TOP_PAD + USABLE_H * 0.25, TOP_PAD + USABLE_H * 0.5, TOP_PAD + USABLE_H * 0.75].map(y => (
                                <line key={y} x1="40" y1={y} x2={SVG_W - 24} y2={y} stroke="var(--border-slate)" strokeWidth="1" />
                            ))}

                            {[...FUNNEL_STAGES.map(statusLabel), 'Closed'].map((label, i) => (
                                <text
                                    key={label}
                                    x={COL_X[i] + NODE_W / 2}
                                    y="22"
                                    textAnchor="middle"
                                    fill="var(--text-light)"
                                    fontSize="12"
                                    fontWeight="700"
                                    fontFamily="Inter, system-ui, sans-serif"
                                >
                                    {label}
                                </text>
                            ))}

                            {sankey.ribbons.map(ribbon => (
                                <path key={ribbon.key} d={ribbon.d} fill={`url(#grad-${ribbon.key})`}>
                                    <title>{ribbon.title}</title>
                                </path>
                            ))}

                            {sankey.stageNodes.map(node => (
                                <g key={node.status}>
                                    <rect x={node.x} y={node.y} width={NODE_W} height={node.h} rx="6" fill={node.color} />
                                    <text
                                        x={node.x + NODE_W / 2}
                                        y={node.y - 8}
                                        textAnchor="middle"
                                        fill="var(--text-dark)"
                                        fontSize="12"
                                        fontWeight="800"
                                        fontFamily="Inter, system-ui, sans-serif"
                                    >
                                        {node.count}
                                    </text>
                                </g>
                            ))}

                            {sankey.exitNodes.map(node => (
                                <g key={node.status}>
                                    <rect x={node.x} y={node.y} width={NODE_W} height={node.h} rx="6" fill={node.color} />
                                    <text
                                        x={node.x + NODE_W + 10}
                                        y={node.y + node.h / 2 + 4}
                                        textAnchor="start"
                                        fill="var(--text-dark)"
                                        fontSize="12"
                                        fontWeight="700"
                                        fontFamily="Inter, system-ui, sans-serif"
                                    >
                                        {statusLabel(node.status)} · {node.count}
                                    </text>
                                </g>
                            ))}
                        </svg>
                    </div>
                )}
            </div>

            <div className="funnel-resume-card">
                <div className="funnel-chart-head">
                    <div>
                        <h3>Resume version breakdown</h3>
                        <p>Tag the resume you used on each application to compare response rates.</p>
                    </div>
                </div>
                {summary.resumes.length === 0 ? (
                    <p className="funnel-empty-note">Tag a resume version on an application in List view or the edit modal to compare versions here.</p>
                ) : (
                    <div className="resume-table-scroll">
                        <table className="resume-table">
                            <thead>
                                <tr>
                                    <th>Resume</th>
                                    <th>Applied</th>
                                    <th>OA rate</th>
                                    <th>Interview rate</th>
                                    <th>Offers</th>
                                </tr>
                            </thead>
                            <tbody>
                                {summary.resumes.map(row => (
                                    <tr key={row.label}>
                                        <td>{row.label}</td>
                                        <td>{row.applied}</td>
                                        <td>
                                            <div className="rate-cell">
                                                <span>{row.oaRate}%</span>
                                                <span className="rate-track"><span className="rate-fill" style={{ width: `${Math.min(100, row.oaRate)}%` }} /></span>
                                            </div>
                                        </td>
                                        <td>
                                            <div className="rate-cell">
                                                <span>{row.interviewRate}%</span>
                                                <span className="rate-track"><span className="rate-fill rate-fill-interview" style={{ width: `${Math.min(100, row.interviewRate)}%` }} /></span>
                                            </div>
                                        </td>
                                        <td>{row.offer}</td>
                                    </tr>
                                ))}
                            </tbody>
                        </table>
                    </div>
                )}
            </div>
        </section>
    );
}
