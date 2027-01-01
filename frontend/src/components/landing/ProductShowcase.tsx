import { useEffect, useRef, useState, type ReactNode } from "react";
import { Text } from "@mantine/core";
import {
  ArrowClockwise,
  ArrowSquareOut,
  BookmarkSimple,
  ChartBar,
  Check,
  Clock,
  EnvelopeSimple,
  FunnelSimple,
  ListBullets,
  PaperPlaneTilt,
  Robot,
  Sparkle,
  Table,
  X,
} from "@phosphor-icons/react";
import { CompanyFavicon } from "../CompanyFavicon";
import { JobCard } from "../JobCard";
import { STATUS_COLORS, statusLabel } from "../../utils/jobStatus";
import type { JobStatus, TrackedJob } from "../TrackerContext";
import { getSecondsUntilNextHour } from "../../services/internshipmanager";
import { prefersReducedMotion } from "./useInView";
import { DemoJobCard } from "./DemoJobCard";
import "../../styles/Home.css";
import {
  CLOSED_STAGE_SUMMARY,
  DEMO_CATEGORIES,
  DEMO_MOVE_JOB,
  EMPTY_FILTERS,
  RECENCY_OPTIONS,
  SAMPLE_ACTIVITY,
  SAMPLE_BOARD_ORDER,
  SAMPLE_FOR_YOU_MATCHES,
  SAMPLE_FUNNEL,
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

// ── 1. Home cockpit ────────────────────────────────────────────────────────
// Mirrors the reworked signed-in Home cockpit (weekly goal, streak, attention
// queue, weekly match email toggle, For You Picks, and recent activity).
function HomePanel({ active, listingCount }: { active: boolean; listingCount: number | null }) {
  const live = useCycle(active, SAMPLE_ACTIVITY.length, 2600);
  const [digestOn, setDigestOn] = useState(true);
  const picks = SAMPLE_FOR_YOU_MATCHES.slice(0, 5);

  return (
    <Panel active={active} className="lp-panel-home" label="SearchTern home dashboard">
      <div className="home-layout">
        <section className="feature home-cockpit-strip" aria-label="Today summary preview">
          <div className="cockpit-tile goal-tile">
            <div className="cockpit-tile-label">Weekly goal</div>
            <div className="goal-line">
              <span className="goal-count">3</span>
              <span className="goal-of">/ 5</span>
              <span className="goal-unit">applied</span>
            </div>
            <div className="goal-progress" aria-hidden="true">
              <span className="goal-progress-fill" style={{ width: "60%" }} />
            </div>
            <div className="goal-sub">
              2 more to hit goal<span className="goal-dot">·</span>4 day streak
            </div>
          </div>

          <div className="cockpit-tile attention-tile">
            <div className="cockpit-tile-label">Needs attention</div>
            <div className="goal-line">
              <span className="goal-count">2</span>
              <span className="goal-unit">items today</span>
            </div>
            <div className="attention-breakdown">
              <span className="attention-hot">1 overdue follow-up</span>
              <span>1 next step this week</span>
            </div>
          </div>

          <div className="cockpit-tile digest-tile">
            <div className="cockpit-tile-label">Match emails</div>
            <div className="digest-segment" role="group" aria-label="Match email cadence preview">
              <button
                type="button"
                className={`digest-option${!digestOn ? " active" : ""}`}
                onClick={() => setDigestOn(false)}
              >
                Off
              </button>
              <button
                type="button"
                className={`digest-option${digestOn ? " active" : ""}`}
                onClick={() => setDigestOn(true)}
              >
                Weekly
              </button>
            </div>
            <div className="digest-sub">
              {digestOn
                ? "Top matches delivered weekly."
                : "Match emails are off."}
            </div>
          </div>
        </section>

        <div className="home-columns">
          <section className="feature home-card" aria-label="For You Picks">
            <div className="home-card-header">
              <Text className="home-card-title" fw={700}>For You Picks</Text>
              <span className="home-card-link">
                {listingCount !== null ? `${listingCount.toLocaleString()} live →` : "View matches →"}
              </span>
            </div>
            {picks.map((pick) => (
              <div className="lp-pick-row" key={`${pick.company}-${pick.role}`}>
                <CompanyFavicon company={pick.company} />
                <div className="lp-pick-body">
                  <span className="lp-pick-company">{pick.company}</span>
                  <span className="lp-pick-role">{pick.role}</span>
                </div>
                <span className="lp-pick-match">{pick.match}</span>
                <BookmarkSimple size={14} weight="regular" className="lp-pick-save" />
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

// ── 4. For You & weekly match emails ───────────────────────────────────────
function ForYouPanel({ active, countdown }: { active: boolean; countdown: string }) {
  const [count, setCount] = useState(5);
  const shown = SAMPLE_FOR_YOU_MATCHES.slice(0, Math.min(SAMPLE_FOR_YOU_MATCHES.length, count));
  const extraCount = Math.max(0, count - shown.length);

  return (
    <Panel active={active} className="lp-panel-foryou" label="For You weekly match emails">
      <div className="lp-fy-wrap">
        <div className="lp-fy-controls">
          <div className="lp-fy-title">
            <Sparkle size={15} weight="fill" /> For You digest
          </div>
          <div className="lp-fy-count-ctrl">
            <label htmlFor="lp-fy-range" className="lp-fy-count-label">
              {count} match{count === 1 ? "" : "es"} / week
            </label>
            <input
              id="lp-fy-range"
              type="range"
              min={1}
              max={14}
              value={count}
              onChange={(event) => setCount(Number(event.target.value))}
            />
          </div>
        </div>

        <div className="lp-fy-email">
          <div className="lp-fy-email-top">
            <div className="lp-fy-email-meta">
              <span className="lp-fy-email-from">
                <EnvelopeSimple size={14} weight="bold" /> matches@searchtern.net
              </span>
              <span className="lp-fy-email-badge">Weekly</span>
            </div>
            <div className="lp-fy-email-subject">
              Your {count} top internship {count === 1 ? "match" : "matches"} this week
            </div>
            <div className="lp-fy-email-sub">
              SWE &amp; Data · Summer 2027 · Remote &amp; US · Next refresh in {countdown}
            </div>
          </div>

          <ul className="lp-fy-list">
            {shown.map((item) => (
              <li className="lp-fy-row" key={`${item.company}-${item.role}`}>
                <CompanyFavicon company={item.company} />
                <div className="lp-fy-row-body">
                  <span className="lp-fy-row-role">{item.role}</span>
                  <span className="lp-fy-row-meta">
                    {item.company} · {item.location} · {item.posted}
                    {item.visa ? " · H-1B sponsor" : ""}
                  </span>
                </div>
                <span className="lp-fy-score">{item.match}</span>
              </li>
            ))}
            {extraCount > 0 && (
              <li className="lp-fy-more">
                + {extraCount} more ranked match{extraCount === 1 ? "" : "es"} in your weekly email
              </li>
            )}
          </ul>

          <div className="lp-fy-email-foot">
            Sent once a week, only when there&apos;s a new match. Unsubscribe any time.
          </div>
        </div>
      </div>
    </Panel>
  );
}

// ── 5. Application tracker ─────────────────────────────────────────────────
const LOOP_STAGES: JobStatus[] = TRACKER_STAGES;
type TrackerView = "board" | "list" | "chart";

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
  const [view, setView] = useState<TrackerView>("board");

  useEffect(() => {
    stageRef.current = stage;
  }, [stage]);

  // While the tracker is on screen the sample application keeps moving through
  // the workflow. Picking a stage by hand pauses the loop.
  useEffect(() => {
    if (!active || view !== "board") {
      if (!active) touched.current = false;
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
  }, [active, view, reduce, onStageTick]);

  // Keep the active column in view as the application moves across the board.
  useEffect(() => {
    if (view !== "board") return;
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
  }, [stage, view, reduce]);

  const listRows = SAMPLE_BOARD_ORDER.flatMap((status) => board[status]).slice(0, 6);

  return (
    <Panel active={active} className="lp-panel-tracker" label="Application tracker">
      <div className="lp-tracker-topbar">
        <div className="lp-tracker-views" role="group" aria-label="Tracker view mode">
          <button
            type="button"
            className={`lp-tracker-view-btn${view === "board" ? " is-active" : ""}`}
            onClick={() => setView("board")}
          >
            <Table size={13} weight="bold" /> Board
          </button>
          <button
            type="button"
            className={`lp-tracker-view-btn${view === "list" ? " is-active" : ""}`}
            onClick={() => setView("list")}
          >
            <ListBullets size={13} weight="bold" /> List
          </button>
          <button
            type="button"
            className={`lp-tracker-view-btn${view === "chart" ? " is-active" : ""}`}
            onClick={() => setView("chart")}
          >
            <ChartBar size={13} weight="bold" /> Funnel
          </button>
        </div>
        <span className="lp-tracker-csv-chip">CSV import/export</span>
      </div>

      {view === "board" && (
        <>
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
                <span className="lp-step-label">{statusLabel(status)}</span>
                <span className="lp-step-count">{board[status].length}</span>
              </button>
            ))}
          </div>

          <p className="lp-stage-caption">
            <strong>{statusLabel(stage)}</strong>: {STAGE_COPY[stage]}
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
                      <span style={{ color: STATUS_COLORS[status] }}>{statusLabel(status)}</span>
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

          <div className="lp-tracker-closed">
            <span className="lp-tracker-closed-label">Closed stages:</span>
            {CLOSED_STAGE_SUMMARY.map(({ status, count }) => (
              <span className="lp-tracker-closed-pill" key={status}>
                <span className="lp-step-dot" style={{ backgroundColor: STATUS_COLORS[status] }} aria-hidden="true" />
                {statusLabel(status)} ({count})
              </span>
            ))}
          </div>
        </>
      )}

      {view === "list" && (
        <div className="lp-tracker-list">
          <div className="lp-tracker-list-head">
            <span>Company</span>
            <span>Role</span>
            <span>Stage</span>
          </div>
          {listRows.map((job) => (
            <div className="lp-tracker-list-row" key={job.id}>
              <span className="lp-tracker-list-company">
                <CompanyFavicon company={job.company} />
                {job.company}
              </span>
              <span className="lp-tracker-list-role">{job.role}</span>
              <span
                className="lp-tracker-stage-pill"
                style={{
                  backgroundColor: `${STATUS_COLORS[job.status]}22`,
                  color: STATUS_COLORS[job.status],
                }}
              >
                {statusLabel(job.status)}
              </span>
            </div>
          ))}
        </div>
      )}

      {view === "chart" && (
        <div className="lp-tracker-funnel">
          <div className="lp-tracker-funnel-head">
            <span>Application funnel</span>
            <span className="lp-tracker-share-chip">Shareable link</span>
          </div>
          <div className="lp-tracker-funnel-bars">
            {SAMPLE_FUNNEL.map((row) => (
              <div className="lp-funnel-row" key={row.status}>
                <span className="lp-funnel-label">{statusLabel(row.status)}</span>
                <div className="lp-funnel-track">
                  <div
                    className="lp-funnel-fill"
                    style={{
                      width: `${row.pct}%`,
                      backgroundColor: STATUS_COLORS[row.status],
                    }}
                  />
                </div>
                <span className="lp-funnel-val">{row.count}</span>
              </div>
            ))}
          </div>
          <p className="lp-funnel-note">
            Switch between Board, List, and a shareable Funnel chart anytime, complete with OA / Screen, Ghosted, and Withdrawn tracking.
          </p>
        </div>
      )}
    </Panel>
  );
}

// ── 6. SearchTern Agent ────────────────────────────────────────────────────
type Decision = "pending" | "approved" | "rejected";

const AGENT_RULES = [
  { icon: <BookmarkSimple size={15} weight="bold" />, label: "Save to tracker" },
  { icon: <ArrowClockwise size={15} weight="bold" />, label: "Update status" },
];

const AGENT_ACTIVITY = [
  "Scanning new listings…",
  "Matching your saved filters…",
  "Checking approval rules…",
  "Preparing tracker update…",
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
            <>Approved. In the app the listing is saved to your tracker as <strong>Saved</strong>. Apply directly on the employer site.</>
          )}
          {decision === "rejected" && <>Rejected. Nothing changed in your tracker.</>}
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
              <span className="lp-agent-item-title">Save to tracker</span>
              <span className="lp-agent-item-desc">
                Save Software Engineer Intern at Microsoft (Redmond, WA) to your tracker as
                Saved. You apply directly on the employer site.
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
                Software Engineer Intern at Microsoft: {decision}
              </span>
              <span className="lp-agent-result-body">
                {decision === "approved"
                  ? "Your approval is recorded. The listing is added as Saved; nothing is sent to the company."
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
            Actions stay on Ask: the agent proposes a change and waits for your approval
            before it updates your tracker.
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
        <ForYouPanel active={state === 3} countdown={countdown} />
        <TrackerPanel active={state === 4} stage={stage} onStage={onStage} onStageTick={onStageTick} />
        <AgentPanel active={state === 5} />
      </div>
    </div>
  );
}
