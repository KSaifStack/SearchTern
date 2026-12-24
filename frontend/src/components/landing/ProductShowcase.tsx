import { useEffect, useRef, useState, type ReactNode } from "react";
import { Divider, RingProgress, Text } from "@mantine/core";
import {
  ArrowClockwise,
  ArrowSquareOut,
  BookmarkSimple,
  Check,
  Clock,
  FunnelSimple,
  PaperPlaneTilt,
  Robot,
  Sparkle,
  X,
} from "@phosphor-icons/react";
import { CompanyFavicon } from "../CompanyFavicon";
import { JobCard } from "../JobCard";
import { STATUS_COLORS } from "../../utils/jobStatus";
import type { JobStatus, TrackedJob } from "../TrackerContext";
import { getSecondsUntilNextHour } from "../../services/internshipmanager";
import { prefersReducedMotion } from "./useInView";
import { DemoJobCard } from "./DemoJobCard";
import "../../styles/Home.css";
import {
  DEMO_CATEGORIES,
  DEMO_MOVE_JOB,
  EMPTY_FILTERS,
  RECENCY_OPTIONS,
  SAMPLE_ACTIVITY,
  SAMPLE_BOARD_ORDER,
  SAMPLE_LISTINGS,
  SAMPLE_TRACKED,
  STAGE_COPY,
  TRACKER_STAGES,
  countFilters,
  matchesFilters,
  postedLabel,
  type DemoFilters,
} from "../../data/landingDemo";

// The landing preview uses the same clock as the real board, so the countdown
// is never a made-up number.
function useRefreshCountdown() {
  const [seconds, setSeconds] = useState(() => getSecondsUntilNextHour());
  useEffect(() => {
    const id = window.setInterval(() => setSeconds(getSecondsUntilNextHour()), 1000);
    return () => window.clearInterval(id);
  }, []);
  const pad = (value: number) => String(value).padStart(2, "0");
  return `${pad(Math.floor(seconds / 60))}:${pad(seconds % 60)}`;
}

// Every state keeps moving while it is on screen, so the window reads as a
// live board instead of a screenshot. Visitors who ask for reduced motion get
// the settled end state instead of the loop.
function useCycle(active: boolean, length: number, ms: number) {
  const reduce = prefersReducedMotion();
  const [index, setIndex] = useState(0);

  useEffect(() => {
    if (!active || reduce || length < 2) return;
    const id = window.setInterval(() => setIndex((prev) => (prev + 1) % length), ms);
    return () => window.clearInterval(id);
  }, [active, reduce, length, ms]);

  return active ? index % length : 0;
}

function buildBoard(stage: JobStatus): Record<JobStatus, TrackedJob[]> {
  const board = Object.fromEntries(
    SAMPLE_BOARD_ORDER.map((status) => [status, [...SAMPLE_TRACKED[status]]]),
  ) as Record<JobStatus, TrackedJob[]>;
  if (stage !== "Rejected") board[stage] = [DEMO_MOVE_JOB, ...board[stage]];
  return board;
}

function Panel({
  active,
  className = "",
  label,
  children,
}: {
  active: boolean;
  className?: string;
  label: string;
  children: ReactNode;
}) {
  const ref = useRef<HTMLElement>(null);

  // Panels scroll on phones, and the browser remembers that offset. Start each
  // state at its top so a revisit does not open halfway down the content.
  useEffect(() => {
    if (!active) return;
    const node = ref.current;
    if (!node) return;
    node.scrollTop = 0;
    node.querySelector<HTMLElement>(".lp-agent")?.scrollTo(0, 0);
  }, [active]);

  return (
    <section
      ref={ref}
      className={`lp-panel ${className}${active ? " is-active" : ""}`}
      aria-label={label}
      aria-hidden={!active}
      inert={!active}
    >
      {children}
    </section>
  );
}

// ── 1. Home ────────────────────────────────────────────────────────────────
// Same markup and stylesheet as the signed-in Home page. The real page reads
// the visitor's tracker and live listings, so the window renders it with the
// sample workspace instead of mounting the authenticated component.
const RING_COLORS: Record<JobStatus, string> = {
  Saved: "#868e96",
  Applied: "#228be6",
  Interview: "#fab005",
  Offer: "#40c057",
  Rejected: "#fa5252",
};

function HomePanel({ active, listingCount }: { active: boolean; listingCount: number | null }) {
  const live = useCycle(active, SAMPLE_ACTIVITY.length, 2600);
  const counts = SAMPLE_BOARD_ORDER.map((status) => ({
    status,
    count: SAMPLE_TRACKED[status].length,
  }));
  const totalTracked = counts.reduce((total, entry) => total + entry.count, 0);
  const ringData = counts
    .filter((entry) => entry.count > 0)
    .map((entry) => ({
      value: Math.round((entry.count / totalTracked) * 100),
      color: RING_COLORS[entry.status],
      tooltip: `${entry.status}: ${entry.count}`,
    }));
  const addedToday = SAMPLE_LISTINGS.filter((listing) => listing.daysAgo === 0).length;
  const recent = SAMPLE_LISTINGS.slice(0, 6);

  return (
    <Panel active={active} className="lp-panel-home" label="SearchTern home screen">
      <div className="home-layout">
        <section className="feature stat-bar">
          <div className="stat-item">
            <Text className="stat-item-title" c="dimmed" size="xs" fw={600} mb={6}>Total Listings</Text>
            <Text className="stat-item-value" fw={800} c="var(--text-dark)">
              {listingCount !== null ? listingCount.toLocaleString() : "—"}
            </Text>
          </div>
          <Divider orientation="vertical" className="stat-divider" />
          <div className="stat-item">
            <Text className="stat-item-title" c="dimmed" size="xs" fw={600} mb={6}>Added Today</Text>
            <Text className="stat-item-value" fw={800} c="var(--text-dark)">{addedToday}</Text>
          </div>
          <Divider orientation="vertical" className="stat-divider" />
          <div className="stat-item">
            <Text className="stat-item-title" c="dimmed" size="xs" fw={600} mb={6}>Tracked Apps</Text>
            <Text className="stat-item-value" fw={800} c="var(--text-dark)">{totalTracked}</Text>
          </div>
          <div className="stat-ring-container">
            <RingProgress
              size={92}
              thickness={9}
              roundCaps
              sections={ringData}
              label={
                <div className="stat-ring-label">
                  <Text fw={800} size="md" lh={1}>{totalTracked}</Text>
                  <Text c="dimmed" size="xs" fw={700} mt={2}>Total</Text>
                </div>
              }
            />
            <div className="stat-ring-legend">
              {counts.map((entry) => (
                <div className="stat-ring-legend-item" key={entry.status}>
                  <div
                    className="stat-ring-legend-dot"
                    style={{ backgroundColor: RING_COLORS[entry.status] }}
                  />
                  <Text size="xs" c="dimmed" fw={600}>{entry.status}: {entry.count}</Text>
                </div>
              ))}
            </div>
          </div>
        </section>

        <div className="home-columns">
          <section className="feature home-card" aria-label="Recent jobs">
            <div className="home-card-header">
              <Text className="home-card-title" fw={700}>Recent Jobs</Text>
              <span className="home-card-link">View all →</span>
            </div>
            {recent.map((listing) => (
              <div className="recent-job-row" key={`${listing.company}-${listing.role}`}>
                <div className="recent-job-company-container">
                  <img
                    src={`https://www.google.com/s2/favicons?domain=${listing.company.replace(/[^a-zA-Z0-9]/g, "").toLowerCase()}.com&sz=32`}
                    className="recent-job-company-icon"
                    alt=""
                    onError={(event) => { event.currentTarget.style.display = "none"; }}
                  />
                  <span className="recent-job-company">{listing.company}</span>
                </div>
                <span className="recent-job-role">{listing.role}</span>
                <span className="recent-job-location">{listing.location}</span>
              </div>
            ))}
          </section>

          <section className="feature home-card" aria-label="Recent activity">
            <div className="home-card-header">
              <Text className="home-card-title" fw={700}>Recent Activity</Text>
              <span className="home-card-link">Open tracker →</span>
            </div>
            <div className="activity-list-container">
              {SAMPLE_ACTIVITY.map((event, index) => (
                <div
                  className={`activity-row${index === live ? " is-live" : ""}`}
                  key={event.text}
                >
                  <div className="activity-row-content">
                    <p className="activity-text">{event.text}</p>
                    <p className="activity-time">{event.when}</p>
                  </div>
                </div>
              ))}
            </div>
          </section>
        </div>
      </div>
    </Panel>
  );
}

// ── 2. Job discovery ───────────────────────────────────────────────────────
function DiscoveryPanel({
  active,
  listingCount,
  countdown,
}: {
  active: boolean;
  listingCount: number | null;
  countdown: string;
}) {
  const reduce = prefersReducedMotion();
  const [query, setQuery] = useState(reduce ? "data" : "");
  const [userTyped, setUserTyped] = useState(false);

  // Leaving the state clears the field so the tour replays next time.
  useEffect(() => {
    if (active) return;
    const id = window.setTimeout(() => {
      setQuery(reduce ? "data" : "");
      setUserTyped(false);
    }, 0);
    return () => window.clearTimeout(id);
  }, [active, reduce]);

  // Keep typing sample queries for as long as this state is on screen, so the
  // board filters itself and the count reacts. Typing anything stops the loop.
  useEffect(() => {
    if (!active || reduce || userTyped) return;

    const words = ["data", "software", "intern"];
    let word = 0;
    let length = 0;
    let deleting = false;
    let hold = 6;

    const id = window.setInterval(() => {
      if (hold > 0) {
        hold -= 1;
        return;
      }
      const target = words[word];
      if (!deleting) {
        length += 1;
        setQuery(target.slice(0, length));
        if (length >= target.length) {
          deleting = true;
          hold = 16;
        }
      } else {
        length -= 1;
        setQuery(target.slice(0, Math.max(0, length)));
        if (length <= 0) {
          deleting = false;
          word = (word + 1) % words.length;
          hold = 4;
        }
      }
    }, 120);

    return () => window.clearInterval(id);
  }, [active, reduce, userTyped]);

  const q = query.trim().toLowerCase();
  const matched = q
    ? SAMPLE_LISTINGS.filter((listing) =>
        [listing.company, listing.role, listing.location, listing.category]
          .join(" ")
          .toLowerCase()
          .includes(q),
      )
    : SAMPLE_LISTINGS;
  const results = matched.slice(0, 4);

  return (
    <Panel active={active} className="lp-panel-jobs" label="Job discovery">
      <input
        className="search-input"
        placeholder="Search by company, role, or location..."
        value={query}
        aria-label="Search this sample job board"
        onChange={(event) => {
          setUserTyped(true);
          setQuery(event.target.value);
        }}
      />

      <div className="lp-status-row">
        <span className="lp-refresh">
          <Clock size={11} weight="bold" /> Refreshes in: {countdown}
        </span>
      </div>

      <div className="results-header">
        <p className="lp-result-count">
          {listingCount !== null ? listingCount.toLocaleString() : "24,539"} listings found
        </p>
        <div className="results-controls">
          <span className="sort_btn is-static">
            <Sparkle size={13} weight="bold" /> For You
          </span>
          <span className="sort_btn is-static">⇅ Newest</span>
          <span className="sort_btn is-static">
            <FunnelSimple size={14} weight="bold" /> Filters
          </span>
        </div>
      </div>

      <div className="lp-job-grid lp-job-grid-two">
        {results.map((listing, index) => (
          <DemoJobCard key={`${listing.company}-${listing.role}`} listing={listing} index={index} />
        ))}
      </div>

      {results.length === 0 && (
        <p className="lp-empty">No listings match “{query}” in this sample.</p>
      )}
    </Panel>
  );
}

// ── 3. Search and filtering ────────────────────────────────────────────────
// The filter walkthrough loops through these presets, then clears itself.
const FILTER_SCRIPT: DemoFilters[] = [
  { ...EMPTY_FILTERS, recencyDays: 14 },
  { ...EMPTY_FILTERS, recencyDays: 14, faangOnly: true },
  { ...EMPTY_FILTERS, recencyDays: 14, faangOnly: true, categories: ["Software Engineering"] },
  EMPTY_FILTERS,
];

function FiltersPanel({ active }: { active: boolean }) {
  const reduce = prefersReducedMotion();
  const [filters, setFilters] = useState<DemoFilters>(() =>
    reduce ? FILTER_SCRIPT[2] : EMPTY_FILTERS,
  );
  const touched = useRef(false);

  // Keep applying and lifting filters while this state is on screen. Touching
  // any control hands the filters back to the visitor for the rest of the turn.
  useEffect(() => {
    if (!active) {
      touched.current = false;
      return;
    }

    // Start from a clean slate each time the state comes back on screen.
    const reset = window.setTimeout(
      () => setFilters(reduce ? FILTER_SCRIPT[2] : EMPTY_FILTERS),
      0,
    );
    if (reduce) return () => window.clearTimeout(reset);

    let step = 0;
    const id = window.setInterval(() => {
      if (touched.current) return;
      step = (step + 1) % FILTER_SCRIPT.length;
      setFilters(FILTER_SCRIPT[step]);
    }, 1700);

    return () => {
      window.clearTimeout(reset);
      window.clearInterval(id);
    };
  }, [active, reduce]);

  const edit = (next: (prev: DemoFilters) => DemoFilters) => {
    touched.current = true;
    setFilters(next);
  };

  const results = SAMPLE_LISTINGS.filter((listing) => matchesFilters(listing, filters));
  const activeCount = countFilters(filters);

  const toggleCategory = (category: string) =>
    edit((prev) => ({
      ...prev,
      categories: prev.categories.includes(category)
        ? prev.categories.filter((value) => value !== category)
        : [...prev.categories, category],
    }));

  return (
    <Panel active={active} className="lp-panel-filters" label="Search and filtering">
      <div className="lp-filters-head">
        <span className="lp-filters-title">
          <FunnelSimple size={15} weight="bold" /> Filters
          {activeCount > 0 && <span className="lp-filters-badge">{activeCount}</span>}
        </span>
        {activeCount > 0 && (
          <button type="button" className="lp-clear" onClick={() => edit(() => EMPTY_FILTERS)}>
            Clear all filters
          </button>
        )}
      </div>

      <div className="lp-filters">
        <div className="lp-filter-group">
          <span className="lp-filter-label">Date posted</span>
          {RECENCY_OPTIONS.map((option) => (
            <label className="lp-filter-option" key={option.days}>
              <input
                type="radio"
                name="showcase-recency"
                checked={filters.recencyDays === option.days}
                onChange={() => edit((prev) => ({ ...prev, recencyDays: option.days }))}
              />
              {option.label}
            </label>
          ))}
        </div>

        <div className="lp-filter-group">
          <span className="lp-filter-label">Type</span>
          <label className="lp-filter-option">
            <input
              type="checkbox"
              checked={filters.internship}
              onChange={() => edit((prev) => ({ ...prev, internship: !prev.internship }))}
            />
            Internship
          </label>
          <label className="lp-filter-option">
            <input
              type="checkbox"
              checked={filters.newgrad}
              onChange={() => edit((prev) => ({ ...prev, newgrad: !prev.newgrad }))}
            />
            New Grad
          </label>
        </div>

        <div className="lp-filter-group">
          <span className="lp-filter-label">Role</span>
          {DEMO_CATEGORIES.map((category) => (
            <label className="lp-filter-option" key={category}>
              <input
                type="checkbox"
                checked={filters.categories.includes(category)}
                onChange={() => toggleCategory(category)}
              />
              {category}
            </label>
          ))}
        </div>

        <div className="lp-filter-group">
          <span className="lp-filter-label">Company</span>
          <label className="lp-filter-option">
            <input
              type="checkbox"
              checked={filters.faangOnly}
              onChange={() => edit((prev) => ({ ...prev, faangOnly: !prev.faangOnly }))}
            />
            FAANG+ only
          </label>
          <label className="lp-filter-option">
            <input
              type="checkbox"
              checked={filters.visaOnly}
              onChange={() => edit((prev) => ({ ...prev, visaOnly: !prev.visaOnly }))}
            />
            H-1B sponsor history
          </label>
        </div>
      </div>

      <div className="lp-results-row">
        <span className="lp-result-count">
          {results.length} of {SAMPLE_LISTINGS.length} sample listings
        </span>
        <span className="sort_btn is-static">⇅ Newest</span>
      </div>

      <ul className="lp-filter-results">
        {results.slice(0, 4).map((listing) => (
          <li className="lp-filter-result" key={`${listing.company}-${listing.role}`}>
            <CompanyFavicon company={listing.company} />
            <div className="lp-filter-result-body">
              <span className="lp-filter-result-role">{listing.role}</span>
              <span className="lp-filter-result-meta">
                {listing.company} · {listing.location} · Posted {postedLabel(listing.daysAgo)}
              </span>
            </div>
            <span className="lp-filter-result-apply">
              Apply <ArrowSquareOut size={11} weight="bold" />
            </span>
          </li>
        ))}
      </ul>

      {results.length === 0 && (
        <p className="lp-empty">No listings found with these filters. Clear one to widen the search.</p>
      )}
    </Panel>
  );
}

// ── 4. Fresh listings ──────────────────────────────────────────────────────
function FreshPanel({ active, countdown }: { active: boolean; countdown: string }) {
  const [order, setOrder] = useState<"newest" | "oldest">("newest");
  const arrive = useCycle(active, SAMPLE_LISTINGS.length, 2800);

  // A different listing lands at the top of the feed each cycle, so the board
  // looks like it is still pulling in postings rather than sitting still.
  const incoming = SAMPLE_LISTINGS[arrive];
  const sorted = [...SAMPLE_LISTINGS].sort((a, b) =>
    order === "newest" ? a.daysAgo - b.daysAgo : b.daysAgo - a.daysAgo,
  );
  const newestFirst = order === "newest";
  const rows = newestFirst
    ? [incoming, ...sorted.filter((listing) => listing !== incoming)].slice(0, 6)
    : sorted.slice(0, 6);

  return (
    <Panel active={active} className="lp-panel-fresh" label="Fresh listings">
      <div className="lp-fresh">
        <div className="lp-fresh-head">
          <div className="lp-fresh-status">
            <span className="lp-fresh-pulse" aria-hidden="true" />
            <span>Refreshes in: {countdown}</span>
          </div>
          <button
            type="button"
            className="sort_btn"
            onClick={() => setOrder((prev) => (prev === "newest" ? "oldest" : "newest"))}
            aria-label={`Sorted ${order} first — switch order`}
          >
            ⇅ {order === "newest" ? "Newest" : "Oldest"}
          </button>
        </div>

        <ul className="lp-fresh-list">
          {rows.map((listing, index) => {
            const fresh = newestFirst && index === 0;
            return (
              <li
                className={`lp-fresh-row${fresh ? " is-new" : ""}`}
                key={`${listing.company}-${listing.role}${fresh ? `-${arrive}` : ""}`}
              >
                <CompanyFavicon company={listing.company} />
                <div className="lp-fresh-body">
                  <span className="lp-fresh-role">{listing.role}</span>
                  <span className="lp-fresh-meta">
                    {listing.company} · {listing.location} · {listing.type}
                  </span>
                </div>
                <span className={`lp-fresh-date${listing.daysAgo === 0 ? " is-today" : ""}`}>
                  {fresh && <span className="lp-fresh-new">New</span>}
                  {listing.daysAgo === 0 ? "Posted today" : postedLabel(listing.daysAgo)}
                </span>
                <ArrowSquareOut size={14} weight="bold" className="lp-fresh-open" />
              </li>
            );
          })}
        </ul>

        <p className="lp-fresh-note">
          Listings are pulled from company career systems and refreshed hourly. Always confirm the
          details on the employer's site.
        </p>
      </div>
    </Panel>
  );
}

// ── 5. Application tracker ─────────────────────────────────────────────────
// The sample application loops through the happy path. Rejected is left out:
// the demo card has no home there, so it would blink out of the board.
const LOOP_STAGES: JobStatus[] = TRACKER_STAGES.filter((status) => status !== "Rejected");
function TrackerPanel({
  active,
  stage,
  onStage,
  onStageTick,
}: {
  active: boolean;
  stage: JobStatus;
  onStage: (index: number) => void;
  onStageTick: (index: number) => void;
}) {
  const board = buildBoard(stage);
  const viewportRef = useRef<HTMLDivElement>(null);
  const reduce = prefersReducedMotion();
  const stageRef = useRef(stage);
  const touched = useRef(false);

  useEffect(() => {
    stageRef.current = stage;
  }, [stage]);

  // While the tracker is on screen the sample application keeps moving through
  // the workflow. Picking a stage by hand pauses the loop.
  useEffect(() => {
    if (!active) {
      touched.current = false;
      return;
    }
    if (reduce) return;
    const id = window.setInterval(() => {
      if (touched.current) return;
      const current = LOOP_STAGES.indexOf(stageRef.current);
      const next = LOOP_STAGES[(current + 1) % LOOP_STAGES.length];
      onStageTick(TRACKER_STAGES.indexOf(next));
    }, 2400);
    return () => window.clearInterval(id);
  }, [active, reduce, onStageTick]);

  // The columns are wider than the window, so keep the active one in view as
  // the application moves across the workflow. On phones only about two
  // columns fit, so centre the active one instead of pinning it to the edge.
  useEffect(() => {
    const viewport = viewportRef.current;
    const column = viewport?.querySelector<HTMLElement>(".tracker-column-wrapper.is-active");
    if (!viewport || !column) return;
    const narrow = window.matchMedia("(max-width: 980px)").matches;
    const left = narrow
      ? column.offsetLeft - (viewport.clientWidth - column.offsetWidth) / 2
      : column.offsetLeft - 6;
    viewport.scrollTo({
      left: Math.max(0, left),
      behavior: reduce ? "auto" : "smooth",
    });
  }, [stage, reduce]);

  return (
    <Panel active={active} className="lp-panel-tracker" label="Application tracker">
      <div className="lp-steps" role="group" aria-label="Application stages">
        {TRACKER_STAGES.map((status, index) => (
          <button
            key={status}
            type="button"
            className={`lp-step${status === stage ? " is-active" : ""}`}
            aria-pressed={status === stage}
            onClick={() => {
              touched.current = true;
              onStage(index);
            }}
          >
            <span className="lp-step-dot" style={{ backgroundColor: STATUS_COLORS[status] }} aria-hidden="true" />
            <span className="lp-step-label">{status}</span>
            <span className="lp-step-count">{board[status].length}</span>
          </button>
        ))}
      </div>

      <p className="lp-stage-caption">
        <strong>{stage}</strong> — {STAGE_COPY[stage]}
      </p>

      <div className="lp-board-viewport" ref={viewportRef}>
        {/* Read-only preview: inert keeps the real cards from firing actions. */}
        <div className="tracker-board" inert>
          {SAMPLE_BOARD_ORDER.map((status) => (
            <div
              key={status}
              className={`tracker-column-wrapper${status === stage ? " is-active" : ""}`}
            >
              <div className="tracker-column">
                <div className="column-header">
                  <span style={{ color: STATUS_COLORS[status] }}>{status}</span>
                  <span
                    className="column-count"
                    style={{ backgroundColor: `${STATUS_COLORS[status]}22`, color: STATUS_COLORS[status] }}
                  >
                    {board[status].length}
                  </span>
                </div>

                {board[status].map((job) =>
                  job.id === DEMO_MOVE_JOB.id ? (
                    <div className="lp-moved-card" key={`${job.id}-${stage}`}>
                      <JobCard job={job} />
                    </div>
                  ) : (
                    <JobCard key={job.id} job={job} />
                  ),
                )}

                {board[status].length === 0 && (
                  <div className="lp-board-empty">
                    {status === "Saved" ? "Drop jobs here to track later" : "No applications here"}
                  </div>
                )}
              </div>
            </div>
          ))}
        </div>
      </div>
    </Panel>
  );
}

// ── 6. SearchTern Agent ────────────────────────────────────────────────────
type Decision = "pending" | "approved" | "rejected";

const AGENT_RULES = [
  { icon: <BookmarkSimple size={15} weight="bold" />, label: "Save to tracker" },
  { icon: <ArrowClockwise size={15} weight="bold" />, label: "Update status" },
  { icon: <PaperPlaneTilt size={15} weight="bold" />, label: "Apply for internship" },
];

const AGENT_ACTIVITY = [
  "Scanning new listings…",
  "Matching your saved filters…",
  "Checking approval rules…",
  "Drafting the application…",
];

function AgentPanel({ active }: { active: boolean }) {
  const [decision, setDecision] = useState<Decision>("pending");
  const tick = useCycle(active && decision === "pending", AGENT_ACTIVITY.length, 1800);

  // Leaving the state resets the walkthrough so it replays next time.
  useEffect(() => {
    if (active) return;
    const id = window.setTimeout(() => setDecision("pending"), 0);
    return () => window.clearTimeout(id);
  }, [active]);

  const chip =
    decision === "pending" ? "Action needed" : decision === "approved" ? "Approved" : "Rejected";

  return (
    <Panel active={active} className="lp-panel-agent" label="SearchTern Agent">
      <div className="lp-agent">
        <div className="lp-agent-head">
          <span className="lp-agent-title">
            <Robot size={18} weight="bold" /> Agent hub
          </span>
          <span className={`lp-agent-chip is-${decision}`}>
            <span className="lp-agent-chip-dot" aria-hidden="true" />
            {chip}
          </span>
        </div>

        <div className="lp-agent-status">
          {decision === "pending" && <>1 action awaiting your approval.</>}
          {decision === "approved" && (
            <>Approved. In the app the agent submits the application, then records it as <strong>Applied</strong>.</>
          )}
          {decision === "rejected" && <>Rejected. The agent will not apply, and your tracker stays unchanged.</>}
        </div>

        {decision === "pending" && (
          <div className="lp-agent-live" aria-hidden="true">
            <span className="lp-agent-live-dot" />
            {AGENT_ACTIVITY[tick]}
          </div>
        )}

        {decision === "pending" ? (
          <div className="lp-agent-item">
            <span className="lp-agent-item-icon" aria-hidden="true">
              <PaperPlaneTilt size={16} weight="bold" />
            </span>
            <div className="lp-agent-item-body">
              <span className="lp-agent-item-title">Apply for internship</span>
              <span className="lp-agent-item-desc">
                Apply for Software Engineer Intern at Microsoft (Redmond, WA) — submits the
                application, then records it as Applied in your tracker.
              </span>
              <span className="lp-agent-item-link">Microsoft listing ↗</span>
            </div>
            <div className="lp-agent-actions">
              <button type="button" className="lp-agent-approve" onClick={() => setDecision("approved")}>
                <Check size={16} weight="bold" /> Approve
              </button>
              <button type="button" className="lp-agent-reject" onClick={() => setDecision("rejected")}>
                <X size={16} weight="bold" /> Reject
              </button>
            </div>
          </div>
        ) : (
          <div className="lp-agent-result">
            <span className={`lp-agent-result-icon is-${decision}`} aria-hidden="true">
              {decision === "approved" ? <Check size={18} weight="bold" /> : <X size={18} weight="bold" />}
            </span>
            <div>
              <span className="lp-agent-result-title">
                Software Engineer Intern at Microsoft — {decision}
              </span>
              <span className="lp-agent-result-body">
                {decision === "approved"
                  ? "Your approval is recorded. This preview does not send anything to the company."
                  : "The proposal was dismissed. It stays in your agent activity."}
              </span>
            </div>
            <button type="button" className="lp-agent-reset" onClick={() => setDecision("pending")}>
              Reset demo
            </button>
          </div>
        )}

        <div className="lp-agent-rules">
          <span className="lp-agent-section-title">Rules</span>
          {AGENT_RULES.map((rule) => (
            <div className="lp-agent-rule" key={rule.label}>
              <span className="lp-agent-rule-name">{rule.icon} {rule.label}</span>
              <div className="lp-agent-seg" aria-label={`${rule.label} approval rule`}>
                {(["Ask", "Auto", "Block"] as const).map((option) => (
                  <span
                    key={option}
                    className={`lp-agent-seg-option${option === "Ask" ? " is-selected" : ""}`}
                  >
                    {option}
                  </span>
                ))}
              </div>
            </div>
          ))}
          <p className="lp-agent-foot">
            Applications stay on Ask: the agent proposes the action and waits for your approval
            before it submits anything.
          </p>
        </div>
      </div>
    </Panel>
  );
}

// ── The persistent window ──────────────────────────────────────────────────
export function ProductShowcase({
  state,
  stage,
  listingCount,
  onStage,
  onStageTick,
}: {
  state: number;
  stage: JobStatus;
  listingCount: number | null;
  onStage: (index: number) => void;
  onStageTick: (index: number) => void;
}) {
  const countdown = useRefreshCountdown();

  return (
    <div className="lp-product" role="group" aria-label="SearchTern product preview">
      <div className="lp-product-body">
        <HomePanel active={state === 0} listingCount={listingCount} />
        <DiscoveryPanel active={state === 1} listingCount={listingCount} countdown={countdown} />
        <FiltersPanel active={state === 2} />
        <FreshPanel active={state === 3} countdown={countdown} />
        <TrackerPanel active={state === 4} stage={stage} onStage={onStage} onStageTick={onStageTick} />
        <AgentPanel active={state === 5} />
      </div>
    </div>
  );
}
