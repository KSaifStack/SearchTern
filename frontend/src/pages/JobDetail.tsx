import { useEffect, useMemo, useRef, useState } from "react"
import { useParams, Link, useLocation } from "react-router-dom"
import { Text, Badge, Divider } from "@mantine/core"
import { notifications } from "@mantine/notifications"
import { ArrowUpRight, Buildings, MapPin, Copy, BookmarkSimple, ShareNetwork } from "@phosphor-icons/react"
import { pullJob, pullCount, pullCompany, type Job } from "../api/internships"
import { usePageMeta } from "../utils/seo"
import { useAuth } from "../components/useAuth"
import { captureEvent } from "../lib/posthog"
import { nudgeApplied } from "../utils/applyNudge"
import { useTracker } from "../components/useTracker"
import { matchCompanyMeta, type CompanyMatch } from "../utils/companyMeta"
import { activeResumeText, getLocalResumes } from "../services/resumeStorage"
import { parseLocation } from "../utils/locationFilter"
import { countryCodeForName } from "../utils/countries"
import { jobTypeLabel, jsonLdEmploymentType } from "../utils/jobTypes"
import { formatJobDescription } from "../utils/jobDescription"
import { isLikelyJobScraper } from "../utils/botCheck"
import "../styles/Home.css"

const STALE_DAYS = 21


function formatPosted(dateValue: string | number): string {
    const parsed = parseFloat(String(dateValue))
    if (isNaN(parsed)) return ""
    if (parsed === 0) return "Today"
    if (parsed === 1) return "Yesterday"
    return `${Math.floor(parsed)} days ago`
}

function postedDate(dateValue: string | number): string | undefined {
    const parsed = parseFloat(String(dateValue))
    if (!isNaN(parsed)) {
        return new Date(Date.now() - parsed * 86400e3).toISOString().slice(0, 10)
    }
    const iso = new Date(String(dateValue).replace("Z", "+00:00"))
    return isNaN(iso.getTime()) ? undefined : iso.toISOString().slice(0, 10)
}

// ponytail: no real expiry is stored; rolling 90-day window so validThrough is
// always in the future, matching og.ts.
function validThrough(): string {
    return new Date(Date.now() + 90 * 86400e3).toISOString().slice(0, 10)
}

function metaDescription(job: Job): string {
    return (job.description ?? "").replace(/\s+/g, " ").trim().slice(0, 155) || `${job.role} in ${job.location || 'location not listed'}. Apply directly through ${job.company}.`
}

function JobDetail() {
    const { id } = useParams()
    const location = useLocation()
    const backTo = (location.state as { from?: string } | null)?.from || '/jobs'
    const [job, setJob] = useState<Job | null>(null)
    const [loading, setLoading] = useState(true)
    const [notFound, setNotFound] = useState(false)
    const fetchToken = useRef(0)
    const { user } = useAuth()
    const { addJob, isJobTracked } = useTracker()
    const descriptionBlocks = useMemo(() => formatJobDescription(job?.description), [job?.description])
    const [hasResume, setHasResume] = useState(false)
    const [listingCount, setListingCount] = useState<number | null>(null)
    const [siblings, setSiblings] = useState<Job[]>([])
    const [meta, setMeta] = useState<CompanyMatch | null>(null)
    const blockedScraper = useMemo(() => !user && isLikelyJobScraper(`/jobs/${id ?? ""}`), [user, id])

    useEffect(() => {
        if (blockedScraper) return
        let mounted = true
        getLocalResumes().then(r => { if (mounted) setHasResume(r.length > 0) })
        pullCount().then(c => { if (mounted) setListingCount(c) })
        return () => { mounted = false }
    }, [blockedScraper])

    const copyResume = async () => {
        try {
            const text = await activeResumeText()
            if (text === null) {
                notifications.show({
                    title: 'No resume yet',
                    message: 'Add one in Settings → Resumes, then use this to paste it into applications.',
                    color: 'orange',
                    icon: <Copy size={18} />,
                })
                return
            }
            if (text.trim().length === 0) {
                notifications.show({
                    title: 'Nothing to copy',
                    message: 'No text could be extracted from your resume.',
                    color: 'orange',
                    icon: <Copy size={18} />,
                })
                return
            }
            await navigator.clipboard.writeText(text)
            captureEvent('resume_copy_clicked')
            notifications.show({
                title: 'Resume copied',
                message: 'Paste it into the application fields.',
                color: 'teal',
                icon: <Copy size={18} />,
            })
        } catch {
            notifications.show({
                title: 'Copy failed',
                message: 'Clipboard access was blocked by the browser.',
                color: 'red',
                icon: <Copy size={18} />,
            })
        }
    }

    useEffect(() => {
        if (blockedScraper) {
            return
        }
        const token = ++fetchToken.current
        // Deferred: clearing synchronously in the effect body cascades a render.
        const clear = window.setTimeout(() => {
            if (token === fetchToken.current) setJob(null)
        }, 0)
        pullJob(id!).then(res => {
            if (token !== fetchToken.current) return
            if (res) {
                setJob(res)
                setMeta(matchCompanyMeta(res.company))
                pullCompany(res.company).then(rows => {
                    if (token !== fetchToken.current) return
                    setSiblings(rows.filter(s => s.id !== res.id).slice(0, 5))
                })
            } else {
                setNotFound(true)
            }
            setLoading(false)
        })
        return () => window.clearTimeout(clear)
    }, [id, blockedScraper])

    const saveToTracker = (job: Job) => {
        const loc = job.location ?? ''
        const fp = { company: job.company, role: job.role, location: job.location ?? '', link: job.link }
        const already = isJobTracked(job.company, job.role, loc)
        if (!already) {
            addJob(fp, 'Saved')
            notifications.show({
                title: 'Saved',
                message: `${job.company} added to your tracker`,
                color: 'teal',
                icon: <BookmarkSimple size={18} weight="fill" />,
                autoClose: 3000,
            })
        } else {
            notifications.show({
                title: 'Already tracked',
                message: `${job.company} is already in your tracker`,
                color: 'blue',
                autoClose: 2500,
            })
        }
    }

    usePageMeta(job ? {
        title: `${job.role} | ${job.company} | SearchTern`,
        description: metaDescription(job),
        path: `/jobs/${job.id}`,
        jsonLd: {
            "@context": "https://schema.org",
            "@type": "JobPosting",
            title: job.role,
            description: job.description ?? `${job.role} in ${job.location || 'location not listed'}. Apply directly through ${job.company}.`,
            hiringOrganization: { "@type": "Organization", name: job.company },
            jobLocation: {
                "@type": "Place",
                address: {
                    "@type": "PostalAddress",
                    addressLocality: /remote|anywhere|telecommute/i.test(job.location ?? '') ? undefined : (job.location ?? '').split(',')[0],
                    addressRegion: /remote|anywhere|telecommute/i.test(job.location ?? '') ? undefined : (job.location ?? '').split(',')[1]?.trim(),
                    addressCountry: countryCodeForName(parseLocation(job.location ?? '').countries.find(c => c !== 'Remote')),
                },
            },
            jobLocationType: /remote|anywhere|telecommute/i.test(job.location ?? '') ? "TELECOMMUTE" : undefined,
            directApply: true,
            employmentType: jsonLdEmploymentType(job.type),
            datePosted: postedDate(job.date),
            validThrough: validThrough(),
        } as Record<string, unknown>,
    } : {
        title: loading ? "Job Listing | SearchTern" : "Job Not Found | SearchTern",
        description: "Browse active software engineering listings and new-grad roles tracked by SearchTern.",
        path: `/jobs/${id}`,
    })

    if (blockedScraper) {
        return (
            <section className="feature" style={{ textAlign: 'center', padding: '60px 30px' }}>
                <Text fw={800} size="xl" mb={8}>Automated Access Detected</Text>
                <Text c="dimmed" size="sm" mb={16}>
                    Need reliable, structured JSON access to SearchTern job listings?
                </Text>
                <Text c="dimmed" size="sm" mb={24}>
                    如需稳定、合法的 JSON API 批量数据访问，请查看我们的 Data API 方案。
                </Text>
                <Link to="/api" className="home-card-link">View Data API plans →</Link>
            </section>
        )
    }

    if (loading) {
        return <section className="feature"><p className="home-empty">Loading...</p></section>
    }

    if (notFound || !job) {
        return (
            <section className="feature" style={{ textAlign: 'center', padding: '60px 30px' }}>
                <Text fw={800} size="xl" mb={8}>Job Not Found</Text>
                <Text c="dimmed" size="sm" mb={24}>This listing may have expired or the link is wrong.</Text>
                <Link to={backTo} className="home-card-link">Browse all listings →</Link>
            </section>
        )
    }

    return (
        <section className="feature job-detail-page">
            <div className="job-detail-header">
                <Link to={backTo} className="home-card-link job-detail-back">← Back to all listings</Link>
                <div className="job-detail-badges">
                    {listingCount !== null && (
                        <Badge color="green" variant="transparent" size="lg" tt="none">{listingCount.toLocaleString()}+ listings</Badge>
                    )}
                    {(() => {
                        const parsed = parseFloat(String(job.date))
                        return !isNaN(parsed) && parsed >= STALE_DAYS
                    })() && <Badge color="gray" variant="light" size="lg">Likely filled</Badge>}
                </div>
            </div>

            <div className="job-detail-company-row">
                <img
                    src={`https://www.google.com/s2/favicons?domain=${job.company.replace(/[^a-zA-Z0-9]/g, '').toLowerCase()}.com&sz=64`}
                    style={{ width: '28px', height: '28px', borderRadius: '4px' }}
                    onError={(e) => e.currentTarget.style.display = 'none'}
                    alt=""
                />
                <Text fw={800} size="lg" c="var(--text-dark)">{job.company}</Text>
                {meta?.faang && <Badge color="green" variant="light" size="sm" className="job-detail-meta-badge">FAANG+</Badge>}
                {job.visa_sponsor && <Badge color="teal" variant="light" size="sm" className="job-detail-meta-badge">H-1B sponsor</Badge>}
            </div>
            <Text fw={700} size="2.2rem" c="var(--text-dark)" lh={1.2} style={{ marginBottom: 8 }}>{job.role}</Text>

            <div style={{ display: 'flex', gap: 20, flexWrap: 'wrap', margin: '8px 0 4px' }}>
                <span style={{ display: 'flex', alignItems: 'center', gap: 6, color: 'var(--text-muted)', fontSize: 14 }}>
                    <MapPin size={16} weight="bold" /> {job.location}
                </span>
                {formatPosted(job.date) && (
                    <span style={{ display: 'flex', alignItems: 'center', gap: 6, color: 'var(--text-muted)', fontSize: 14 }}>
                        <Buildings size={16} weight="bold" /> {jobTypeLabel(job.type)} · Posted {formatPosted(job.date)}
                    </span>
                )}
            </div>

            <Divider my={24} />

            {descriptionBlocks.length > 0 && (
                <div className="job-detail-description" style={{ marginBottom: 24 }}>
                    <Text fw={700} size="lg" c="var(--text-dark)" mb={8}>About this role</Text>
                    {descriptionBlocks.map((block, index) => {
                        if (block.type === 'heading') return <h3 key={index} className="job-detail-description-heading">{block.text}</h3>
                        if (block.type === 'list') return (
                            <ul key={index} className="job-detail-description-list">
                                {block.items.map((item, itemIndex) => <li key={itemIndex}>{item}</li>)}
                            </ul>
                        )
                        return <p key={index} className="job-detail-description-paragraph">{block.text}</p>
                    })}
                </div>
            )}

            <Text c="var(--text-muted)" size="sm" mb={16} className="job-detail-attribution">
                This role is aggregated from public postings by <Link to="/" className="home-card-link" style={{ color: 'var(--primary-green)', fontWeight: 600 }}>SearchTern</Link>. Apply directly on the employer's site.
            </Text>

            <div style={{ display: 'flex', gap: 10, flexWrap: 'wrap' }}>
                <a href={job.link} target="_blank" rel="noreferrer" className="home-card-link"
                    onClick={() => {
                        captureEvent('job_apply_clicked', { surface: 'job_detail' })
                        nudgeApplied(job, isJobTracked(job.company, job.role, job.location ?? ''), addJob, 'job_detail')
                    }}
                    style={{ display: 'inline-flex', alignItems: 'center', gap: 6, padding: '12px 24px', background: 'var(--button-color)', color: '#fff', borderRadius: 6, fontWeight: 700 }}>
                    Apply on employer site <ArrowUpRight size={18} weight="bold" />
                </a>
                    <button
                        onClick={() => void (async () => {
                            try {
                                await navigator.clipboard.writeText(window.location.href)
                                captureEvent('job_share_clicked')
                                notifications.show({ title: 'Share link copied', message: 'Paste it in a group chat, Slack, or your notes. Anyone can open it — no account needed.', color: 'teal', icon: <ShareNetwork size={18} weight="bold" />, autoClose: 2500 })
                            } catch {
                                notifications.show({ title: 'Copy failed', message: 'Clipboard was blocked by the browser. Copy the URL from the address bar instead.', color: 'red', icon: <ShareNetwork size={18} weight="bold" />, autoClose: 2500 })
                            }
                        })()}
                        className="home-card-link"
                        style={{ display: 'inline-flex', alignItems: 'center', gap: 6, padding: '12px 24px', background: 'transparent', color: 'var(--button-color)', borderRadius: 6, fontWeight: 700, border: '1px solid var(--button-color)', cursor: 'pointer' }}>
                        <ShareNetwork size={18} weight="bold" /> Share
                    </button>

                {user && (
                    <button
                        onClick={() => saveToTracker(job)}
                        className="home-card-link"
                        style={{ display: 'inline-flex', alignItems: 'center', gap: 6, padding: '12px 24px', background: 'transparent', color: 'var(--button-color)', borderRadius: 6, fontWeight: 700, border: '1px solid var(--button-color)', cursor: 'pointer' }}>
                        <BookmarkSimple size={18} weight={isJobTracked(job.company, job.role, job.location ?? '') ? 'fill' : 'regular'} /> {isJobTracked(job.company, job.role, job.location ?? '') ? 'In tracker' : 'Save to tracker'}
                    </button>
                )}
                {(user || hasResume) && (
                    <button
                        onClick={() => void copyResume()}
                        className="home-card-link"
                        style={{ display: 'inline-flex', alignItems: 'center', gap: 6, padding: '12px 24px', background: 'transparent', color: 'var(--button-color)', borderRadius: 6, fontWeight: 700, border: '1px solid var(--button-color)', cursor: 'pointer' }}>
                        <Copy size={18} weight="bold" /> Copy resume text
                    </button>
                )}
            </div>

            {!user && (
                <div style={{ marginTop: 28, padding: 18, border: '1px solid var(--primary-green)', borderRadius: 8, background: 'color-mix(in srgb, var(--primary-green) 6%, transparent)', display: 'flex', flexWrap: 'wrap', gap: 16, alignItems: 'center', justifyContent: 'space-between' }}>
                    <div>
                        <Text fw={700} size="md" c="var(--text-dark)" mb={4} style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                            <BookmarkSimple size={18} weight="fill" color="var(--primary-green)" /> Apply once, track everywhere
                        </Text>
                        <Text c="var(--text-muted)" size="sm" m={0}>
                            Save this job free, then move it Applied → Interview → Offer as you go. Never lose a link in the hunt.
                        </Text>
                    </div>
                    <Link to={`/auth?tab=signup&next=${encodeURIComponent(location.pathname + location.search)}`} className="home-card-link"
                        style={{ display: 'inline-flex', alignItems: 'center', gap: 6, padding: '10px 20px', background: 'var(--primary-green)', color: '#fff', borderRadius: 6, fontWeight: 700, textDecoration: 'none' }}>
                        Create free account · 10 seconds
                    </Link>
                </div>
            )}

            <div className="job-detail-panels">
                {siblings.length > 0 && (
                    <div className="job-detail-panel job-detail-panel-wide">
                        <div className="job-detail-panel-title"><Buildings size={18} weight="bold" /> More roles at {job.company}</div>
                        <ul style={{ listStyle: 'none', padding: 0, margin: '8px 0 0' }}>
                            {siblings.map(s => (
                                <li key={s.id}>
                                    <Link to={`/jobs/${s.id}`} className="home-card-link job-detail-sibling-link">{s.role} · {s.location}</Link>
                                </li>
                            ))}
                        </ul>
                    </div>
                )}
            </div>
        </section>
    )
}

export default JobDetail