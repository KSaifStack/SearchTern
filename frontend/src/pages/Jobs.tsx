import { useState, useEffect, useRef, useMemo } from "react"
import { Link, useLocation, useSearchParams } from "react-router-dom"
import { Pagination, Popover, Text, Select, Badge, Tooltip } from '@mantine/core'
import { useMediaQuery } from '@mantine/hooks'
import { createPortal } from 'react-dom'
import { notifications } from '@mantine/notifications'
import { checkHealth, fetchSources } from "../api/internships"
import { BookmarkSimpleIcon, FunnelSimple, CaretLeft, CaretRight, ArrowSquareOut, ListBullets, SquaresFour, MapPin, Clock, Briefcase, Tag, CurrencyDollar, SparkleIcon } from '@phosphor-icons/react';
import type { Icon } from '@phosphor-icons/react';
import "../styles/Table.css"
import { getRecent, clearCache, getSecondsUntilNextHour } from "../services/internshipmanager"
import { useTracker } from "../components/useTracker"
import { useAuth } from "../components/useAuth"
import { makeJobFingerprint } from "../utils/jobFingerprint"
import { captureEvent } from "../lib/posthog"
import { nudgeApplied } from "../utils/applyNudge"
import {
  DEFAULT_JOB_FILTERS, loadLocalJobFilters, saveLocalJobFilters, accountJobFilters, saveAccountJobFilters,
  sameJobFilters, localJobFiltersOwner,
} from "../utils/jobFilterPrefs"
import type { JobFilterPrefs } from "../utils/jobFilterPrefs"
import { parseLocation, US_STATES, trimLocations } from "../utils/locationFilter"
import { JOB_TYPE_OPTIONS, normalizeJobType, jobTypeLabel, defaultTypeFilters } from "../utils/jobTypes"
import type { ParsedLocation } from "../utils/locationFilter"
import { matchCompanyMeta, EMPLOYEE_BUCKETS, inEmployeeBucket } from "../utils/companyMeta"
import { CompanyFavicon } from "../components/CompanyFavicon"
import { estimateSalary } from "../utils/salaryEstimate"
import { rankJobs } from "../utils/forYou"
import { useForYou } from "../components/useForYou"
import ForYouDrawer from "../components/ForYouDrawer"
import type { FeedJob } from "../components/ForYouDrawer"

interface Job {
  id: number
  company: string
  role: string
  location: string
  date: string
  link: string
  type?: string
  season?: string
  category?: string
  visa_sponsor?: boolean
  has_overview?: boolean
}

/** Isolated so the per-second countdown does not re-render the listings page
 * (and its inputs, which PostHog session recording flagged as mutation spam). */
function RefreshCountdown({ onRefresh }: { onRefresh: (jobs: Job[]) => void }) {
  const [seconds, setSeconds] = useState(() => getSecondsUntilNextHour())
  useEffect(() => {
    const interval = setInterval(() => {
      const remaining = getSecondsUntilNextHour()
      if (remaining >= 3599) {
        clearCache()
        getRecent().then(res => { if (res.success) onRefresh(res.data) })
      }
      setSeconds(remaining)
    }, 1000)
    return () => clearInterval(interval)
  }, [onRefresh])
  const mm = String(Math.floor(seconds / 60)).padStart(2, '0')
  const ss = String(seconds % 60).padStart(2, '0')
  return <p className="result-count" style={{ margin: 0 }}>Refreshes in: {mm}:{ss}</p>
}

const STALE_DAYS = 21
const RECENCY_OPTIONS = [
  { days: 0, label: 'Any time' },
  { days: 7, label: 'Past 7 days' },
  { days: 14, label: 'Past 14 days' },
  { days: 30, label: 'Past 30 days' },
]

// Explorer-style layouts. Tiles trade density for detail, so each view carries
// its own page size: the compact list shows more listings per page.
type ViewMode = 'tiles' | 'list'
const VIEW_MODES: { value: ViewMode; label: string; hint: string; perPage: number; icon: Icon }[] = [
  { value: 'tiles', label: 'Tiles', hint: 'Full details, 24 per page', perPage: 24, icon: SquaresFour },
  { value: 'list', label: 'List', hint: 'Compact, 60 per page', perPage: 60, icon: ListBullets },
]
const VIEW_STORAGE_KEY = 'searchtern-jobs-view'

function readStoredView(): ViewMode {
  try {
    const v = localStorage.getItem(VIEW_STORAGE_KEY)
    if (VIEW_MODES.some(m => m.value === v)) return v as ViewMode
  } catch {
    // Blocked storage: fall through to the default layout.
  }
  return 'tiles'
}

function formatSeason(season?: string): string | null {
  if (!season || season === 'searchtern') return null
  if (season === 'offseason') return 'Off-season'
  return /^\d{4}$/.test(season) ? `Summer ${season}` : season
}


const SORT_OPTIONS = [
  { value: 'newest', label: 'Newest' },
  { value: 'oldest', label: 'Oldest' },
  { value: 'company-az', label: 'Company A-Z' },
  { value: 'company-za', label: 'Company Z-A' },
]



function daysAgo(date: string | number): number {
  const parsed = parseFloat(String(date))
  return isNaN(parsed) ? 999 : parsed
}
function isStale(j: Job): boolean {
  return daysAgo(j.date) >= STALE_DAYS
}
function jobKey(c: string, r: string, l: string): string {
  return [c, r, l].map(s => (s || '').toLowerCase().replace(/\s+/g, ' ').trim()).join('|')
}

function Jobs() {
  const [allJobs, setAllJobs] = useState<Job[]>([])
  const [searchParams, setSearchParams] = useSearchParams()
  const location = useLocation()
  const initialQuery = searchParams.get('q') ?? ''
  const [search, setSearch] = useState(initialQuery)
  const { addJob, removeJob, isJobTracked } = useTracker()
  const [page, setPage] = useState(1)
  const [loading, setLoading] = useState(true)
  const [healthStatus, setHealthStatus] = useState<{ status?: string; next_scrape?: string } | null>(null)
  const [sources, setSources] = useState<{ name: string; type: string; season: string; count?: number; url?: string }[]>([])
  const [popoverOpened, setPopoverOpened] = useState(false)
  const [sourcePage, setSourcePage] = useState(1)
  const debounceRef = useRef<number | undefined>(undefined)
  const [searchText, setSearchText] = useState(initialQuery)
  const [sortOpen, setSortOpen] = useState(false)
  const [roleOpen, setRoleOpen] = useState(false)
  const [filtersOpen, setFiltersOpen] = useState(false)
  const filtersBtnRef = useRef<HTMLButtonElement>(null)
  const isMobile = useMediaQuery('(max-width: 768px)')
  // The filter Selects portal their dropdowns out of the Popover, so the
  // Popover's own outside-click check would close on an option click. Close on
  // outside presses here instead, treating those dropdowns as inside.
  useEffect(() => {
    if (!filtersOpen) return
    const onOutsidePress = (event: MouseEvent | TouchEvent) => {
      const target = event.target
      if (!(target instanceof Element)) return
      if (target.closest('.filters-popover, .mantine-Select-dropdown')) return
      if (filtersBtnRef.current?.contains(target)) return
      setFiltersOpen(false)
    }
    document.addEventListener('mousedown', onOutsidePress)
    document.addEventListener('touchstart', onOutsidePress)
    return () => {
      document.removeEventListener('mousedown', onOutsidePress)
      document.removeEventListener('touchstart', onOutsidePress)
    }
  }, [filtersOpen])
  // /for-you (linked from match emails) redirects here with ?forYou=1. The
  // drawer waits for the session to resolve, otherwise a signed-in visitor sees
  // the sign-up prompt flash first. The URL is the single source of truth so a
  // deep link that arrives while this page is mounted still opens the drawer.
  const forYouOpen = searchParams.get('forYou') === '1'
  function openForYou() {
    setSearchParams(prev => {
      const next = new URLSearchParams(prev)
      next.set('forYou', '1')
      return next
    }, { replace: true })
  }

  // For You also lives here as a drawer: the same ranking the match
  // email uses, surfaced over the listings the user is already looking at.
  const { profile: forYouProfile, openOnboarding } = useForYou()
  const forYouMatches = useMemo(
    () => (forYouProfile ? rankJobs(allJobs as FeedJob[], forYouProfile, 200) : []),
    [allJobs, forYouProfile]
  )

  // Filter/sort settings are remembered: this browser's copy seeds the first
  // render, and a signed-in user's account copy replaces it (see below).
  const { user, loading: authLoading } = useAuth()

  // ?forYou=1 can arrive while Jobs is already mounted (e.g. after onboarding
  // saves). Keep the drawer in sync, and open onboarding straight away for a
  // signed-in visitor with no profile instead of making them click twice.
  const autoOpenedForYou = useRef(false)
  useEffect(() => {
    if (!forYouOpen) {
      autoOpenedForYou.current = false
      return
    }
    if (authLoading || !user || forYouProfile || autoOpenedForYou.current) return
    autoOpenedForYou.current = true
    openOnboarding()
  }, [forYouOpen, authLoading, user, forYouProfile, openOnboarding])
  const [initialFilters] = useState(loadLocalJobFilters)
  const [sortOrder, setSortOrder] = useState(initialFilters.sortOrder)
  const [categoryFilters, setCategoryFilters] = useState<string[]>(initialFilters.categoryFilters)
  const [typeFilters, setTypeFilters] = useState(initialFilters.typeFilters)
  const [countryFilter, setCountryFilter] = useState(initialFilters.countryFilter)
  const [stateFilter, setStateFilter] = useState(initialFilters.stateFilter)
  const [faangOnly, setFaangOnly] = useState(initialFilters.faangOnly)
  const [visaSponsorOnly, setVisaSponsorOnly] = useState(initialFilters.visaSponsorOnly)
  const [employeeBucket, setEmployeeBucket] = useState<string>(initialFilters.employeeBucket)
  const [recencyDays, setRecencyDays] = useState(initialFilters.recencyDays)
  const [hideStale, setHideStale] = useState(initialFilters.hideStale)

  // Key order matches JobFilterPrefs so sameJobFilters' JSON compare is stable.
  const filterPrefs = useMemo<JobFilterPrefs>(() => ({
    sortOrder, categoryFilters, typeFilters, countryFilter, stateFilter,
    faangOnly, visaSponsorOnly, employeeBucket, recencyDays, hideStale,
  }), [sortOrder, categoryFilters, typeFilters, countryFilter, stateFilter, faangOnly, visaSponsorOnly, employeeBucket, recencyDays, hideStale])

  // On sign-in, the account's saved settings win over this browser's. Done
  // during render (not in an effect) so the first committed render already
  // shows them and the save effect below never sees the stale local copy.
  const [hydratedUserId, setHydratedUserId] = useState<string | null>(null)
  const currentUserId = user?.id ?? null
  if (currentUserId !== hydratedUserId) {
    setHydratedUserId(currentUserId)
    const saved = user ? accountJobFilters(user) : null
    // This browser's copy came from a different account, and this account has
    // none saved: start from defaults instead of adopting (and then re-saving)
    // someone else's settings into this account.
    const owner = localJobFiltersOwner()
    const foreign = Boolean(currentUserId) && owner !== null && owner !== 'guest' && owner !== currentUserId
    if (!saved && foreign) {
      setSortOrder(DEFAULT_JOB_FILTERS.sortOrder)
      setCategoryFilters(DEFAULT_JOB_FILTERS.categoryFilters)
      setTypeFilters(DEFAULT_JOB_FILTERS.typeFilters)
      setCountryFilter(DEFAULT_JOB_FILTERS.countryFilter)
      setStateFilter(DEFAULT_JOB_FILTERS.stateFilter)
      setFaangOnly(DEFAULT_JOB_FILTERS.faangOnly)
      setVisaSponsorOnly(DEFAULT_JOB_FILTERS.visaSponsorOnly)
      setEmployeeBucket(DEFAULT_JOB_FILTERS.employeeBucket)
      setRecencyDays(DEFAULT_JOB_FILTERS.recencyDays)
      setHideStale(DEFAULT_JOB_FILTERS.hideStale)
      setPage(1)
    }
    if (saved) {
      setSortOrder(saved.sortOrder)
      setCategoryFilters(saved.categoryFilters)
      setTypeFilters(saved.typeFilters)
      setCountryFilter(saved.countryFilter)
      setStateFilter(saved.stateFilter)
      setFaangOnly(saved.faangOnly)
      setVisaSponsorOnly(saved.visaSponsorOnly)
      setEmployeeBucket(saved.employeeBucket)
      setRecencyDays(saved.recencyDays)
      setHideStale(saved.hideStale)
      setPage(1)
    }
  }

  useEffect(() => { saveLocalJobFilters(filterPrefs, currentUserId) }, [filterPrefs, currentUserId])

  // Account copy: debounced so clicking through several checkboxes is one
  // request. If they navigate away mid-debounce, flush it on unmount.
  const pendingAccountSave = useRef<JobFilterPrefs | null>(null)
  useEffect(() => {
    pendingAccountSave.current = null
    if (!user || sameJobFilters(accountJobFilters(user), filterPrefs)) return
    pendingAccountSave.current = filterPrefs
    const t = window.setTimeout(() => {
      pendingAccountSave.current = null
      void saveAccountJobFilters(filterPrefs)
    }, 800)
    return () => clearTimeout(t)
  }, [user, filterPrefs])
  useEffect(() => () => {
    if (pendingAccountSave.current) void saveAccountJobFilters(pendingAccountSave.current)
  }, [])

  const [viewMode, setViewMode] = useState<ViewMode>(readStoredView)
  const activeView = VIEW_MODES.find(m => m.value === viewMode) ?? VIEW_MODES[0]
  const perPage = activeView.perPage

  // Keep the first listing on screen visible across a layout change instead of
  // jumping back to page 1 (or past the end, since page sizes differ).
  function changeView(next: ViewMode) {
    const nextPer = VIEW_MODES.find(m => m.value === next)!.perPage
    const firstIndex = (page - 1) * perPage
    setViewMode(next)
    setPage(Math.floor(firstIndex / nextPer) + 1)
    try {
      localStorage.setItem(VIEW_STORAGE_KEY, next)
    } catch {
      // Preference just won't survive the session.
    }
  }

  useEffect(() => {
    getRecent().then(res => {
      if (res.success) setAllJobs(res.data)
      setLoading(false)
    })
  }, [])

  const parsedLocations = useMemo(() => {
    const map = new Map<number, ParsedLocation>()
    const byLocation = new Map<string, ParsedLocation>()
    for (const j of allJobs) {
      let parsed = byLocation.get(j.location)
      if (!parsed) {
        parsed = parseLocation(j.location)
        byLocation.set(j.location, parsed)
      }
      map.set(j.id, parsed)
    }
    return map
  }, [allJobs])

  const freshness = useMemo(() => {
    const counts = new Map<string, number>()
    for (const j of allJobs) {
      const k = jobKey(j.company, j.role, j.location)
      counts.set(k, (counts.get(k) || 0) + 1)
    }
    return counts
  }, [allJobs])

  const countryOptions = useMemo(() => {
    const counts: Record<string, number> = {}
    for (const parsed of parsedLocations.values()) {
      for (const c of parsed.countries) counts[c] = (counts[c] || 0) + 1
    }
    return Object.entries(counts)
      .sort((a, b) => b[1] - a[1])
      .map(([name, count]) => ({ name, count }))
  }, [parsedLocations])

  const stateOptions = useMemo(() => {
    if (countryFilter !== 'United States') return []
    const counts: Record<string, number> = {}
    for (const parsed of parsedLocations.values()) {
      for (const s of parsed.states) counts[s] = (counts[s] || 0) + 1
    }
    return Object.entries(counts)
      .sort((a, b) => b[1] - a[1])
      .map(([abbr]) => abbr)
  }, [parsedLocations, countryFilter])

  // Older API builds don't ship visa_sponsor at all, and filtering on the
  // missing field silently returns zero rows for every query. The active flag
  // is derived rather than reset in an effect, so the checkbox and the results
  // agree within the same render and nothing cascades.
  const visaSponsorDataMissing = !loading && allJobs.length > 0 &&
    !allJobs.some(job => typeof job.visa_sponsor === 'boolean')
  const visaSponsorActive = visaSponsorOnly && !visaSponsorDataMissing

  const categoryOptions = useMemo(() => {
    const counts: Record<string, number> = {}
    for (const j of allJobs) {
      const c = (j.category || '').trim()
      if (c) counts[c] = (counts[c] || 0) + 1
    }
    return Object.entries(counts)
      .sort((a, b) => b[1] - a[1])
      .map(([name]) => name)
  }, [allJobs])

  // A saved role category can disappear from the feed. It would then have no
  // checkbox to untick yet still filter everything out, so once listings have
  // loaded, only categories that still exist count.
  const activeCategoryFilters = useMemo(
    () => categoryOptions.length ? categoryFilters.filter(c => categoryOptions.includes(c)) : categoryFilters,
    [categoryFilters, categoryOptions]
  )

  const filtered = useMemo(() => {
    let jobs = allJobs.filter(j => j && j.company)
    jobs = jobs.filter(j => {
      const link = (j.link ?? '').trim()
      return link.length > 0 && !/^n\/?a$/i.test(link)
    })
    if (searchText) {
      const q = searchText.toLowerCase()
      jobs = jobs.filter(j =>
        j.company.toLowerCase().includes(q) ||
        j.role.toLowerCase().includes(q) ||
        j.location.toLowerCase().includes(q)
      )
    }
    if (countryFilter) jobs = jobs.filter(j => parsedLocations.get(j.id)?.countries.includes(countryFilter))
    if (stateFilter) jobs = jobs.filter(j => parsedLocations.get(j.id)?.states.includes(stateFilter))
    if (activeCategoryFilters.length) jobs = jobs.filter(j => j.category && activeCategoryFilters.includes(j.category))
    const selectedTypes = JOB_TYPE_OPTIONS.filter(option => typeFilters[option.key]).map(option => option.key)
    if (selectedTypes.length !== JOB_TYPE_OPTIONS.length) {
      jobs = jobs.filter(j => selectedTypes.includes(normalizeJobType(j.type)))
    }
    // === true, not truthy: a stringified "false" must never match.
    if (visaSponsorActive) jobs = jobs.filter(j => j.visa_sponsor === true)
    if (faangOnly || employeeBucket) {
      jobs = jobs.filter(j => {
        const meta = matchCompanyMeta(j.company)
        if (!meta) return false
        if (faangOnly && !meta.faang) return false
        if (employeeBucket) {
          const bucket = EMPLOYEE_BUCKETS.find(b => b.label === employeeBucket)
          if (bucket && !inEmployeeBucket(meta.employees, bucket)) return false
        }
        return true
      })
    }
    if (hideStale) jobs = jobs.filter(j => !isStale(j))
    if (recencyDays > 0) jobs = jobs.filter(j => daysAgo(j.date) <= recencyDays)
    return [...jobs].sort((a, b) => {
      if (sortOrder === 'company-az') return a.company.localeCompare(b.company)
      if (sortOrder === 'company-za') return b.company.localeCompare(a.company)
      const aParsed = parseFloat(String(a.date))
      const bParsed = parseFloat(String(b.date))
      const aNum = isNaN(aParsed) ? 999 : aParsed
      const bNum = isNaN(bParsed) ? 999 : bParsed
      return sortOrder === 'newest' ? aNum - bNum : bNum - aNum
    })
  }, [allJobs, searchText, sortOrder, activeCategoryFilters, typeFilters, countryFilter, stateFilter, parsedLocations, faangOnly, visaSponsorActive, employeeBucket, hideStale, recencyDays])

  const totalPages = useMemo(() => Math.max(1, Math.ceil(filtered.length / perPage)), [filtered, perPage])
  // Derived, not stored: clamping in an effect caused an extra render pass when
  // filters shrank the result set below the current page.
  const currentPage = Math.min(page, totalPages)
  const paginated = useMemo(() => filtered.slice((currentPage - 1) * perPage, currentPage * perPage), [filtered, currentPage, perPage])

  const activeFilterCount =
    (recencyDays > 0 ? 1 : 0) +
    (hideStale ? 1 : 0) +
    (JOB_TYPE_OPTIONS.every(option => typeFilters[option.key]) ? 0 : 1) +
    (countryFilter ? 1 : 0) +
    (stateFilter ? 1 : 0) +
    (faangOnly ? 1 : 0) +
    (visaSponsorActive ? 1 : 0) +
    (employeeBucket ? 1 : 0)

  function clearFilters() {
    captureEvent("job_filters_cleared", { active_filter_count: activeFilterCount })
    setRecencyDays(0)
    setHideStale(false)
    setTypeFilters(defaultTypeFilters())
    setCountryFilter('')
    setStateFilter('')
    setFaangOnly(false)
    setVisaSponsorOnly(false)
    setEmployeeBucket('')
    setPage(1)
  }

  function closeForYou() {
    // Drop the deep-link param so a refresh doesn't reopen the drawer.
    if (!searchParams.has('forYou')) return
    setSearchParams(prev => {
      const next = new URLSearchParams(prev)
      next.delete('forYou')
      return next
    }, { replace: true })
  }

  const onSearchChange = (val: string) => {
    setSearch(val)
    // Keep the query in the URL so browser back (and the detail page's back
    // link) restores the same narrowed search instead of the full feed.
    setSearchParams(prev => {
      const next = new URLSearchParams(prev)
      if (val) next.set('q', val)
      else next.delete('q')
      return next
    }, { replace: true })
    clearTimeout(debounceRef.current)
    debounceRef.current = setTimeout(() => {
      if (val.trim()) captureEvent("job_search_performed", { query_length: val.trim().length })
      setSearchText(val)
      setPage(1)
    }, 200)
  }

  // A pending debounce that fires after unmount writes state to a dead component.
  useEffect(() => () => clearTimeout(debounceRef.current), [])

  const formatRelativeDate = (val: string | number) => {
    if (typeof val === 'number') return "N/A";
    const parsed = parseFloat(val);
    const days = !isNaN(parsed) ? parsed : 999;
    if (days === 999) return "N/A";
    if (days === 0) return "Today";
    if (days === 1) return "Yesterday";
    if (days >= 30) {
      const months = Math.floor(days / 30);
      return `${months} month${months > 1 ? 's' : ''} ago`;
    }
    return `${days} days ago`;
  }

  function toggleSave(job: Job) {
    const fingerprint = makeJobFingerprint(job.company, job.role, job.location);
    if (isJobTracked(job.company, job.role, job.location)) {
      removeJob(fingerprint);
    } else {
      addJob({ company: job.company, role: job.role, location: job.location, link: job.link }, 'Saved');
      notifications.show({
        title: 'Saved',
        message: `${job.company} added to tracker`,
        color: 'teal',
        icon: <BookmarkSimpleIcon size={18} weight="fill" />,
        autoClose: 3000,
      });
    }
  }

  function renderSaveButton(job: Job, size: number) {
    const tracked = isJobTracked(job.company, job.role, job.location)
    return (
      <button
        type="button"
        className="job-card-save"
        onClick={(e) => { e.stopPropagation(); toggleSave(job) }}
        aria-pressed={tracked}
        aria-label={tracked ? `Remove ${job.company} from tracker` : `Save ${job.company} to tracker`}
        title={tracked ? 'Saved to tracker' : 'Save to tracker'}
      >
        <BookmarkSimpleIcon
          size={size}
          weight={tracked ? 'fill' : 'regular'}
          color={tracked ? 'var(--accent-color)' : 'currentColor'}
        />
      </button>
    )
  }

  function renderCardViews() {
    if (loading) return <p className="empty-state job-view-empty">Loading...</p>
    if (paginated.length === 0) return <p className="empty-state job-view-empty">No listings found!</p>

    if (viewMode === 'list') {
      return (
        <ul className="job-list">
          {paginated.map(job => (
            <li key={job.id} className="job-list-item" style={{ opacity: isStale(job) ? 0.55 : 1 }}>
              {renderSaveButton(job, 18)}
              <CompanyFavicon company={job.company} />
              <span className="job-list-main">
                <span className="job-list-company">{job.company}</span>
                <a
                  href={job.link}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="apply-link job-list-role"
                  onClick={() => {
                    captureEvent("job_apply_clicked", { surface: "jobs_list" })
                    nudgeApplied(job, isJobTracked(job.company, job.role, job.location), addJob, 'jobs_list')
                  }}
                  title={`${job.role} — apply at ${job.company}`}
                >
                  {job.role}
                </a>
              </span>
              <span className="job-list-date">{formatRelativeDate(job.date)}</span>
            </li>
          ))}
        </ul>
      )
    }

    return (
      <div className="job-grid">
        {paginated.map(job => {
          const stale = isStale(job)
          const repost = (freshness.get(jobKey(job.company, job.role, job.location)) || 0) > 1
          const meta = matchCompanyMeta(job.company)
          const season = formatSeason(job.season)
          const typeLabel = jobTypeLabel(job.type)
          const salary = estimateSalary({
            category: job.category,
            type: job.type,
            topTier: meta?.faang === true,
            inUS: parsedLocations.get(job.id)?.countries.includes('United States') === true,
          })
          return (
            <article key={job.id} className="job-card" style={{ opacity: stale ? 0.6 : 1 }}>
              {/* A <div>, not a <header>: index.css styles every <header> as the
                  site nav bar (fill, shadow, 0 20px padding), which painted a
                  floating rectangle around the company, role row and bookmark. */}
              <div className="job-card-header">
                <CompanyFavicon company={job.company} />
                <span className="job-card-company" title={job.company}>{job.company}</span>
                {renderSaveButton(job, 20)}
              </div>

              <a
                href={job.link}
                target="_blank"
                rel="noopener noreferrer"
                className="apply-link job-card-role"
                onClick={() => {
                  captureEvent("job_apply_clicked", { surface: "jobs_tiles" })
                  nudgeApplied(job, isJobTracked(job.company, job.role, job.location), addJob, 'jobs_tiles')
                }}
                title={`Apply at ${job.company} — opens the employer's site`}
              >
                {job.role}
              </a>

              {/* Only render the pay pill when there is a figure to show. */}
              {salary && (
                <span className="job-card-salary" title={salary.explanation}>
                  <CurrencyDollar size={14} weight="bold" aria-hidden="true" />
                  {salary.label}
                  <span className="visually-hidden-text"> ({salary.explanation})</span>
                </span>
              )}

              <ul className="job-card-facts">
                <li title={job.location}>
                  <MapPin size={14} weight="bold" aria-hidden="true" />
                  <span className="job-card-fact-text">{trimLocations(job.location) || 'Location not listed'}</span>
                </li>
                <li>
                  <Clock size={14} weight="bold" aria-hidden="true" />
                  <span className="job-card-fact-text">
                    {formatRelativeDate(job.date) === 'N/A' ? 'Post date unknown' : `Posted ${formatRelativeDate(job.date).toLowerCase()}`}
                  </span>
                </li>
                <li>
                  <Briefcase size={14} weight="bold" aria-hidden="true" />
                  <span className="job-card-fact-text">{typeLabel}{season ? ` · ${season}` : ''}</span>
                </li>
                {job.category && (
                  <li>
                    <Tag size={14} weight="bold" aria-hidden="true" />
                    <span className="job-card-fact-text">{job.category}</span>
                  </li>
                )}
              </ul>

              {(stale || repost || job.visa_sponsor === true || meta?.faang) && (
                <div className="job-card-badges">
                  {job.visa_sponsor === true && <Badge size="xs" variant="light" color="teal">H-1B sponsor</Badge>}
                  {meta?.faang && <Badge size="xs" variant="light" color="blue">FAANG+</Badge>}
                  {repost && <Badge size="xs" variant="light" color="yellow">Reposted</Badge>}
                  {stale && <Badge size="xs" variant="light" color="gray">Likely filled</Badge>}
                </div>
              )}

              <footer className="job-card-footer">
                <a
                  href={job.link}
                  target="_blank"
                  rel="noreferrer"
                  className="inline-job-detail-apply"
                  onClick={() => {
                    captureEvent("job_apply_clicked", { surface: "jobs_tiles" })
                    nudgeApplied(job, isJobTracked(job.company, job.role, job.location), addJob, 'jobs_tiles')
                  }}
                >
                  Apply <ArrowSquareOut size={14} weight="bold" />
                </a>
                <Link
                  to={`/jobs/${job.id}`}
                  state={{ from: `${location.pathname}${location.search}` }}
                  className="inline-job-detail-link"
                >
                  {job.has_overview ? 'View overview →' : 'View listing →'}
                </Link>
              </footer>
            </article>
          )
        })}
      </div>
    )
  }

  // The button lives outside the Popover so phones can open a plain fixed
  // sheet instead of a Floating UI popover. On phones the popover's resize
  // observers looped with the mobile viewport (ResizeObserver errors and
  // session-recording mutation spam), so mobile gets no popover at all.
  const filtersButton = (
    <button ref={filtersBtnRef} className="sort_btn" onClick={() => setFiltersOpen(o => !o)} aria-expanded={filtersOpen}>
      <FunnelSimple size={16} weight="bold" />
      Filters
      {activeFilterCount > 0 && (
        <Badge size="xs" variant="filled" color="teal" className="filters-count">
          {activeFilterCount}
        </Badge>
      )}
    </button>
  )

  const filterPanel = (
    <>
      <div className="filters-sheet-head">
        <span className="filters-sheet-title">Filters</span>
        <button type="button" className="filters-sheet-done" onClick={() => setFiltersOpen(false)}>Done</button>
      </div>
      <div className="filters-panel">
        <div className="filters-section">
          <span className="filters-section-label">Date posted</span>
          <div className="filter-option-list filter-option-grid">
            {RECENCY_OPTIONS.map(opt => (
              <label key={opt.days} className="filter-option">
                <input
                  type="radio"
                  name="recency"
                  checked={recencyDays === opt.days}
                  onChange={() => { setRecencyDays(opt.days); setPage(1) }}
                />
                {opt.label}
              </label>
            ))}
          </div>
          <label className="filter-option">
            <input
              type="checkbox"
              checked={hideStale}
              onChange={() => {
                setHideStale(!hideStale)
                setPage(1)
              }}
            />
            Hide likely-filled ({STALE_DAYS}+ days)
          </label>
        </div>

        <div className="filters-section">
          <span className="filters-section-label">Type</span>
          <div className="filter-option-list filter-option-grid">
            {JOB_TYPE_OPTIONS.map(t => (
              <label key={t.key} className="filter-option">
                <input
                  type="checkbox"
                  checked={typeFilters[t.key]}
                  onChange={() => {
                    setTypeFilters(prev => ({ ...prev, [t.key]: !prev[t.key] }))
                    setPage(1)
                  }}
                />
                {t.label}
              </label>
            ))}
          </div>
        </div>

        <div className="filters-section">
          <span className="filters-section-label">Location</span>
          {isMobile ? (
            <select
              className="filter-select"
              aria-label="Country"
              value={countryFilter}
              onChange={e => { setCountryFilter(e.target.value); setStateFilter(''); setPage(1) }}
            >
              <option value="">All countries</option>
              {countryOptions.map(o => (
                <option key={o.name} value={o.name}>{o.name} ({o.count})</option>
              ))}
            </select>
          ) : (
            <Select
              placeholder="All countries"
              size="xs"
              searchable
              clearable
              data={countryOptions.map(o => ({ value: o.name, label: `${o.name} (${o.count})` }))}
              value={countryFilter || null}
              onChange={val => { setCountryFilter(val || ''); setStateFilter(''); setPage(1) }}
              maxDropdownHeight={180}
            />
          )}
          {countryFilter === 'United States' && (isMobile ? (
            <select
              className="filter-select"
              aria-label="State"
              value={stateFilter}
              onChange={e => { setStateFilter(e.target.value); setPage(1) }}
            >
              <option value="">All states</option>
              {stateOptions.map(s => (
                <option key={s} value={s}>{US_STATES[s] || s} ({s})</option>
              ))}
            </select>
          ) : (
            <Select
              placeholder="All states"
              size="xs"
              searchable
              clearable
              data={stateOptions.map(s => ({ value: s, label: `${US_STATES[s] || s} (${s})` }))}
              value={stateFilter || null}
              onChange={val => { setStateFilter(val || ''); setPage(1) }}
              maxDropdownHeight={180}
            />
          ))}
        </div>

        <div className="filters-section">
          <span className="filters-section-label">Company</span>
          <div className="filter-option-list filter-option-grid">
            <label className="filter-option">
              <input
                type="checkbox"
                checked={faangOnly}
                onChange={() => { setFaangOnly(!faangOnly); setPage(1) }}
              />
              FAANG+ only
            </label>
            <label className="filter-option">
              <input
                type="checkbox"
                checked={visaSponsorActive}
                disabled={visaSponsorDataMissing}
                onChange={() => { setVisaSponsorOnly(!visaSponsorOnly); setPage(1) }}
              />
              H-1B sponsor history
            </label>
          </div>
          {visaSponsorDataMissing && (
            <span role="status" className="filter-note">
              Sponsorship data isn't in this listings feed, so this filter is unavailable right now.
            </span>
          )}
          {isMobile ? (
            <select
              className="filter-select"
              aria-label="Company size"
              value={employeeBucket}
              onChange={e => { setEmployeeBucket(e.target.value); setPage(1) }}
            >
              <option value="">Any size</option>
              {EMPLOYEE_BUCKETS.map(b => (
                <option key={b.label} value={b.label}>{b.label}</option>
              ))}
            </select>
          ) : (
            <Select
              placeholder="Any size"
              size="xs"
              clearable
              data={EMPLOYEE_BUCKETS.map(b => ({ value: b.label, label: b.label }))}
              value={employeeBucket || null}
              onChange={val => { setEmployeeBucket(val || ''); setPage(1) }}
              maxDropdownHeight={180}
            />
          )}
        </div>

        {activeFilterCount > 0 && (
          <button className="btn-clear" onClick={clearFilters}>
            Clear all filters
          </button>
        )}
      </div>
    </>
  )

  return (
    <>
      <section className="feature">
        {(!user || !forYouProfile || !forYouProfile.digestOptIn) && (
          <div className="fy-callout">
            <div className="fy-callout-copy">
              <SparkleIcon size={20} weight="fill" />
              <div>
                <strong>{!user || !forYouProfile ? "Get matched roles" : "Get your matches by email"}</strong>
                <span>
                  {!user
                    ? "Create a free account and pick your roles and locations to rank listings for you, with optional match emails."
                    : !forYouProfile
                      ? "Pick your roles, job types, and locations to rank every listing for you — about 15 seconds."
                      : "Turn on match emails to get your best matches every few days."}
                </span>
              </div>
            </div>
            {!user ? (
              <Link
                className="fy-callout-btn"
                to={`/auth?tab=signup&next=${encodeURIComponent('/jobs?forYou=1')}`}
                onClick={() => captureEvent("foryou_callout_clicked", { action: "signup" })}
              >
                Get matched jobs
              </Link>
            ) : !forYouProfile ? (
              <button
                type="button"
                className="fy-callout-btn"
                onClick={() => {
                  captureEvent("foryou_callout_clicked", { action: "setup" })
                  openOnboarding()
                }}
              >
                Set up For You
              </button>
            ) : (
              <button
                type="button"
                className="fy-callout-btn"
                onClick={() => {
                  captureEvent("foryou_callout_clicked", { action: "email_settings" })
                  openForYou()
                }}
              >
                Turn on match emails
              </button>
            )}
          </div>
        )}
        <div className="jobs-status-row">
          <div className="jobs-status-summary">
            <RefreshCountdown onRefresh={setAllJobs} />
            <p className="result-count jobs-mobile-result-count">
              {loading ? 'Loading...' : `${filtered.length.toLocaleString()} listings found`}
            </p>
          </div>
          <Popover width={280} position="bottom-start" withArrow shadow="md" opened={popoverOpened} onChange={setPopoverOpened} classNames={{ dropdown: 'health-popover' }}>
            <Popover.Target>
              <button
                type="button"
                className="health_btn"
                aria-label="Check listing and data source health"
                title="Listing and data source health"
                aria-haspopup="dialog"
                aria-expanded={popoverOpened}
                onClick={() => {
                if (!popoverOpened) {
                  checkHealth().then(setHealthStatus)
                  fetchSources().then(s => { setSources(s); setSourcePage(1) })
                }
                setPopoverOpened((o) => !o)
              }}>...</button>
            </Popover.Target>
            <Popover.Dropdown>
              {healthStatus ? (
                <>
                  <Text size="xs">Status: <span style={{ color: healthStatus.status === 'Active' ? 'green' : 'red' }}>{healthStatus.status}</span></Text>
                  <Text size="xs">Next Update: {healthStatus.next_scrape && healthStatus.next_scrape !== 'unknown' ? new Date(healthStatus.next_scrape.replace(' ', 'T')).toLocaleDateString('en-US', { weekday: 'long', hour: 'numeric', minute: '2-digit', hour12: true }) : 'Unknown'}</Text>
                  <Text size="xs" mt={5} c="dimmed">Data Sources ({sources.length || '—'}):</Text>
                  {sources.length > 0 ? (
                    <div style={{ marginTop: 4 }}>
                      {sources.slice((sourcePage - 1) * 5, sourcePage * 5).map((s) => (
                        <Text key={s.name} size="xs" c="dimmed" style={{ paddingLeft: 8, paddingTop: 2 }}>
                          • {s.name}
                          {s.count ? <span style={{ color: 'var(--text-muted)' }}> ({s.count.toLocaleString()})</span> : null}
                          <span style={{ color: 'var(--text-muted)' }}> ({s.type}{s.season && s.season !== 'searchtern' ? ` · ${s.season}` : ''})</span>
                        </Text>
                      ))}
                      {sources.length > 5 && (
                        <div style={{ display: 'flex', alignItems: 'center', gap: 4, marginTop: 6, marginLeft: 6 }}>
                          {sourcePage > 1 && (
                            <button
                              onClick={() => setSourcePage(p => p - 1)}
                              style={{ display: 'flex', alignItems: 'center', padding: '2px 8px', background: 'transparent', border: 'none', color: 'var(--accent-color)', cursor: 'pointer', fontSize: 12, fontWeight: 600 }}
                            >
                              <CaretLeft size={13} weight="bold" />
                            </button>
                          )}
                          <span style={{ color: 'var(--text-muted)', fontSize: 12 }}>
                            {sourcePage} / {Math.ceil(sources.length / 5)}
                          </span>
                          {sourcePage * 5 < sources.length && (
                            <button
                              onClick={() => setSourcePage(p => p + 1)}
                              style={{ display: 'flex', alignItems: 'center', padding: '2px 8px', background: 'transparent', border: 'none', color: 'var(--accent-color)', cursor: 'pointer', fontSize: 12, fontWeight: 600 }}
                            >
                              <CaretRight size={13} weight="bold" />
                            </button>
                          )}
                        </div>
                      )}
                    </div>
                  ) : (
                    <Text size="xs" c="dimmed" style={{ paddingLeft: 8 }}>Unavailable</Text>
                  )}
                </>
              ) : (
                <Text size="xs">Loading...</Text>
              )}
            </Popover.Dropdown>
          </Popover>
        </div>

        <input
          className="search-input"
          placeholder="Search by company, role, or location..."
          value={search}
          onChange={e => onSearchChange(e.target.value)}
        />

        <div className="results-header">
          <p className="result-count desktop-result-count">{loading ? 'Loading...' : `${filtered.length.toLocaleString()} listings found`}</p>
          <div className="results-controls">
            <button
              className={`sort_btn foryou-btn${forYouProfile ? ' foryou-btn-on' : ''}`}
              onClick={() => {
                captureEvent("foryou_opened", { signed_in: Boolean(user) })
                openForYou()
              }}
              title="Listings ranked against your For You preferences"
            >
              <SparkleIcon size={16} weight="fill" />
              For You
              {forYouMatches.length > 0 && (
                <Badge size="xs" variant="filled" color="teal" className="filters-count">
                  {forYouMatches.length >= 200 ? '200+' : forYouMatches.length}
                </Badge>
              )}
            </button>

            <Popover opened={sortOpen} onChange={setSortOpen} width={180} position="bottom-end" withArrow shadow="md" classNames={{ dropdown: 'jobs-popover' }}>
              <Popover.Target>
                <button className="sort_btn" onClick={() => setSortOpen(o => !o)}>
                  <span aria-hidden="true">⇅</span>
                  {SORT_OPTIONS.find(o => o.value === sortOrder)?.label ?? 'Newest'}
                </button>
              </Popover.Target>
              <Popover.Dropdown>
                <div className="filter-option-list">
                  {SORT_OPTIONS.map(opt => (
                    <label key={opt.value} className="filter-option">
                      <input
                        type="radio"
                        name="sort"
                        checked={sortOrder === opt.value}
                        onChange={() => { setSortOrder(opt.value); setSortOpen(false) }}
                      />
                      {opt.label}
                    </label>
                  ))}
                </div>
              </Popover.Dropdown>
            </Popover>

            <Popover opened={roleOpen} onChange={setRoleOpen} width={200} position="bottom-end" withArrow shadow="md" classNames={{ dropdown: 'jobs-popover' }}>
              <Popover.Target>
                <button className="sort_btn" onClick={() => setRoleOpen(o => !o)} title="Filter by role category">
                  Roles
                  {activeCategoryFilters.length > 0 && (
                    <Badge size="xs" variant="filled" color="teal" className="filters-count">
                      {activeCategoryFilters.length}
                    </Badge>
                  )}
                  <span aria-hidden="true">▾</span>
                </button>
              </Popover.Target>
              <Popover.Dropdown>
                <div className="filter-option-list">
                  {categoryOptions.map(name => {
                    const checked = activeCategoryFilters.includes(name)
                    return (
                      <label key={name} className="filter-option">
                        <input
                          type="checkbox"
                          name="role"
                          checked={checked}
                          onChange={() => { setCategoryFilters(checked ? activeCategoryFilters.filter(x => x !== name) : [...activeCategoryFilters, name]); setPage(1) }}
                        />
                        {name}
                      </label>
                    )
                  })}
                </div>
              </Popover.Dropdown>
            </Popover>

            {isMobile ? filtersButton : (
              <Popover opened={filtersOpen} onChange={setFiltersOpen} closeOnClickOutside={false} width={320} position="bottom-end" withArrow shadow="md" classNames={{ dropdown: 'filters-popover' }}>
                <Popover.Target>
                  {filtersButton}
                </Popover.Target>
                <Popover.Dropdown>
                  {filterPanel}
                </Popover.Dropdown>
              </Popover>
            )}
            {isMobile && filtersOpen && createPortal(
              <>
                <div className="filters-sheet-backdrop" onClick={() => setFiltersOpen(false)} />
                <div className="filters-popover" role="dialog" aria-label="Filters" aria-modal="true">
                  {filterPanel}
                </div>
              </>,
              document.body
            )}

            <div className="view-toggle" role="radiogroup" aria-label="Listing layout">
              {VIEW_MODES.map(mode => {
                const isActive = viewMode === mode.value
                return (
                  <Tooltip
                    key={mode.value}
                    label={`${mode.label} — ${mode.hint}`}
                    position="bottom"
                    withArrow
                    openDelay={120}
                  >
                    <button
                      type="button"
                      role="radio"
                      aria-checked={isActive}
                      aria-label={`${mode.label} — ${mode.hint}`}
                      className={`sort_btn view_toggle_btn${isActive ? ' view_toggle_btn-active' : ''}`}
                      onClick={() => changeView(mode.value)}
                    >
                      <mode.icon size={18} weight={isActive ? 'fill' : 'regular'} />
                    </button>
                  </Tooltip>
                )
              })}
            </div>
          </div>
        </div>
        {renderCardViews()}

        <Pagination
          total={totalPages}
          value={Math.min(page, totalPages)}
          onChange={setPage}
          mt="md"
        />
      </section>

      <ForYouDrawer
        opened={forYouOpen && !authLoading}
        onClose={closeForYou}
        matches={forYouMatches}
        loading={loading}
      />
    </>
  )
}

export default Jobs
