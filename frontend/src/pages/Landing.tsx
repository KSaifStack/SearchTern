import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { pullCount } from "../api/internships";
import { ProductShowcase } from "../components/landing/ProductShowcase";
import { prefersReducedMotion } from "../components/landing/useInView";
import { TRACKER_STAGES } from "../data/landingDemo";
import { KOFI_URL } from "../utils/support";
import { captureEvent } from "../lib/posthog";
import { useAuth } from "../components/useAuth";
import "../styles/Table.css";
import "../styles/Tracker.css";
import "../styles/landing.css";

// Wordmark slugs from the gilbarbara/logos set, served over jsDelivr. All are
// companies flagged FAANG+ in utils/companyMeta.ts, which is what the Jobs page
// FAANG+ filter uses.
const LOGO_CDN = "https://cdn.jsdelivr.net/gh/gilbarbara/logos/logos";
const FAANG_PLUS_LOGOS = [
  { name: "Google", slug: "google" },
  { name: "Microsoft", slug: "microsoft" },
  { name: "Apple", slug: "apple" },
  { name: "Meta", slug: "meta" },
  { name: "Netflix", slug: "netflix" },
  { name: "Nvidia", slug: "nvidia" },
  { name: "AWS", slug: "aws" },
  { name: "IBM", slug: "ibm" },
  { name: "Salesforce", slug: "salesforce" },
  { name: "Spotify", slug: "spotify" },
  { name: "Stripe", slug: "stripe" },
  { name: "Airbnb", slug: "airbnb" },
  { name: "OpenAI", slug: "openai" },
];

// The six states of the single product window. State 0 is the home screen the
// hero shows; each feature below advances the same window by one state.
const FEATURES = [
  {
    title: "Opportunities, all in one place.",
    body: "Every listing is pulled from a company career system and shown with the details that matter: company, role, location, type, season, and posting date.",
  },
  {
    title: "Find opportunities that fit you.",
    body: "Narrow the board with filters it actually ships: date posted, internship or new grad, role category, FAANG+, and H-1B sponsor history.",
  },
  {
    title: "Be there when opportunities appear.",
    body: "The board refreshes hourly. Sort newest first and see how recently each role was posted, instead of guessing whether a listing is still open.",
  },
  {
    title: "Every application, organized.",
    body: "Save the Spotify role you just filtered, then move it through Applied, Interview, Offer, or Rejected. One board, no spreadsheet.",
  },
  {
    title: "Your job search, with a little help.",
    body: "The agent can search listings, save roles to your tracker, and update stages. Applications are never submitted for you — you apply directly on the employer site.",
  },
];

// Gap between the pinned window and a docked feature copy on stacked layouts.
// Must match the 16px in `.lp-feature-copy { top: … }` in landing.css.
const STACKED_DOCK_GAP = 16;

// The line, in viewport pixels, where a docked feature copy rests: the pinned
// window's height plus the gap.
const stackedDockLine = (visual: HTMLElement | null) => (visual?.offsetHeight ?? 0) + STACKED_DOCK_GAP;

const paddingTop = (node: HTMLElement) => parseFloat(getComputedStyle(node).paddingTop) || 0;

// How far a feature scrolls while its copy stays docked: its content height
// minus the copy's own height.
function stackedDockSpan(feature: HTMLElement, copy: HTMLElement) {
  const style = getComputedStyle(feature);
  const content =
    feature.clientHeight - (parseFloat(style.paddingTop) || 0) - (parseFloat(style.paddingBottom) || 0);
  return Math.max(1, content - copy.offsetHeight);
}

// 0 when the tracker copy docks, 1 when the next feature starts pushing it.
function stackedStageProgress(feature: HTMLElement, copy: HTMLElement, dock: number) {
  const contentTop = feature.getBoundingClientRect().top + paddingTop(feature);
  const progress = (dock - contentTop) / stackedDockSpan(feature, copy);
  return Math.min(1, Math.max(0, progress));
}

function Landing() {
  const { user } = useAuth();
  const [listingCount, setListingCount] = useState<number | null>(null);
  const [state, setState] = useState(0);
  const [stageIndex, setStageIndex] = useState(0);
  const featureRefs = useRef<Array<HTMLElement | null>>([]);
  const copyRefs = useRef<Array<HTMLDivElement | null>>([]);
  const walkthroughRef = useRef<HTMLElement | null>(null);
  const visualRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    let cancelled = false;
    pullCount().then((count) => {
      if (!cancelled) setListingCount(count);
    });
    return () => {
      cancelled = true;
    };
  }, []);

  // One scroll pass drives both the active state and the tracker stage. The
  // window itself never moves; only its contents change.
  useEffect(() => {
    const reduce = prefersReducedMotion();
    const stacked = window.matchMedia("(max-width: 980px)");
    let frame = 0;

    const update = () => {
      frame = 0;
      if (stacked.matches) {
        updateStacked();
        return;
      }
      // Side by side, each feature centers its copy in a 62vh block.
      const anchor = window.innerHeight * 0.35;
      // The tracker stage keeps its own anchor so scrolling through the tracker
      // card still maps the same way to Applied → Offer.
      const stageAnchor = window.innerHeight * 0.62;
      let nextState = 0;
      featureRefs.current.forEach((node, index) => {
        // A 2px tolerance absorbs the sub-pixel gap between a feature's rounded
        // scroll target and the anchor, which otherwise leaves the last state
        // one scroll step behind.
        if (node && node.getBoundingClientRect().top <= anchor + 2) nextState = index + 1;
      });
      setState((prev) => (prev === nextState ? prev : nextState));

      const tracker = featureRefs.current[3];
      if (tracker && !reduce) {
        const rect = tracker.getBoundingClientRect();
        const progress = Math.min(1, Math.max(0, (stageAnchor - rect.top) / rect.height));
        const nextStage = Math.min(TRACKER_STAGES.length - 1, Math.floor(progress * TRACKER_STAGES.length));
        setStageIndex((prev) => (prev === nextStage ? prev : nextStage));
      }
    };

    // Stacked layouts pin the window across the top of the screen and each
    // feature's copy docks just below it (see landing.css). A feature is active
    // from the moment its copy docks until the next feature starts pushing it
    // under the window, so the active copy is always fully in view.
    const updateStacked = () => {
      const dock = stackedDockLine(visualRef.current);
      const copies = copyRefs.current;
      let nextState = 0;
      copies.forEach((copy, index) => {
        if (copy && copy.getBoundingClientRect().top <= dock + 2) nextState = index + 1;
      });
      const current = copies[nextState - 1];
      if (current && nextState < copies.length && current.getBoundingClientRect().top < dock - 2) {
        nextState += 1;
      }
      setState((prev) => (prev === nextState ? prev : nextState));

      const tracker = featureRefs.current[3];
      const trackerCopy = copies[3];
      if (tracker && trackerCopy && !reduce) {
        const progress = stackedStageProgress(tracker, trackerCopy, dock);
        const nextStage = Math.min(TRACKER_STAGES.length - 1, Math.floor(progress * TRACKER_STAGES.length));
        setStageIndex((prev) => (prev === nextStage ? prev : nextStage));
      }
    };

    // Publish the pinned window's height to CSS so the copy docks exactly
    // below it, and the last copy's height so the window leaves the screen
    // before that copy would slide under it.
    const measure = () => {
      const section = walkthroughRef.current;
      if (!section) return;
      if (!stacked.matches) {
        section.style.removeProperty("--lp-sticky-h");
        section.style.removeProperty("--lp-tail");
        return;
      }
      const visual = visualRef.current;
      const last = copyRefs.current[copyRefs.current.length - 1];
      if (visual) section.style.setProperty("--lp-sticky-h", `${Math.ceil(visual.offsetHeight)}px`);
      if (last) section.style.setProperty("--lp-tail", `${Math.ceil(last.offsetHeight)}px`);
    };

    const onScroll = () => {
      if (!frame) frame = window.requestAnimationFrame(update);
    };
    const onLayout = () => {
      measure();
      onScroll();
    };

    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(onLayout);
    if (observer) {
      if (visualRef.current) observer.observe(visualRef.current);
      copyRefs.current.forEach((copy) => copy && observer.observe(copy));
    }

    measure();
    update();
    window.addEventListener("scroll", onScroll, { passive: true });
    window.addEventListener("resize", onLayout);
    stacked.addEventListener("change", onLayout);
    return () => {
      observer?.disconnect();
      window.removeEventListener("scroll", onScroll);
      window.removeEventListener("resize", onLayout);
      stacked.removeEventListener("change", onLayout);
      if (frame) window.cancelAnimationFrame(frame);
    };
  }, []);


  // Clicking a stage scrolls the page to the matching point in the tracker
  // feature, so the copy and the board stay in step.
  const goToStage = (index: number) => {
    const tracker = featureRefs.current[3];
    if (!tracker || prefersReducedMotion()) {
      setStageIndex(index);
      return;
    }
    const trackerCopy = copyRefs.current[3];
    if (trackerCopy && window.matchMedia("(max-width: 980px)").matches) {
      // Inverse of stackedStageProgress: scroll until the tracker has moved
      // the matching share of its docked span past the dock line.
      const dock = stackedDockLine(visualRef.current);
      const span = stackedDockSpan(tracker, trackerCopy);
      const progress = (index + 0.5) / TRACKER_STAGES.length;
      const targetTop = dock - paddingTop(tracker) - progress * span;
      window.scrollTo({
        top: Math.max(0, window.scrollY + tracker.getBoundingClientRect().top - targetTop),
        behavior: "smooth",
      });
      return;
    }
    const rect = tracker.getBoundingClientRect();
    const anchor = window.innerHeight * 0.62;
    const progress = (index + 0.4) / TRACKER_STAGES.length;
    window.scrollTo({
      top: Math.max(0, window.scrollY + rect.top - anchor + rect.height * progress),
      behavior: "smooth",
    });
  };

  return (
    <main className="landing">
      <section className="lp-walkthrough" ref={walkthroughRef} aria-labelledby="landing-title">
        <div className="lp-walkthrough-grid">
          <div className="lp-hero-copy">
            <div className="landing-hero-content">
              <h1 className="landing-title" id="landing-title">
                Find listings. <span className="landing-accent">Track every application.</span>
              </h1>
              <p className="landing-subtitle">
                Search and filter listings and new-grad roles from <span className="landing-accent">45+</span> company ATS systems. Save roles and track applications in one free, open-source workspace, refreshed hourly.
              </p>
              <div className="landing-cta-group">
                <Link
                  to="/jobs"
                  className="landing-cta landing-cta-primary"
                  onClick={() => captureEvent("landing_cta_clicked", { cta: "browse_jobs", placement: "hero" })}
                >
                  Browse Jobs
                </Link>
                <Link
                  to={user ? "/jobs?forYou=1" : `/auth?tab=signup&next=${encodeURIComponent("/jobs?forYou=1")}`}
                  className="landing-cta landing-cta-secondary"
                  onClick={() => captureEvent("landing_cta_clicked", { cta: user ? "open_for_you" : "get_matched", placement: "hero" })}
                >
                  {user ? "Open For You" : "Get matched jobs"}
                </Link>
              </div>
            </div>
          </div>

          <div className="lp-visual" ref={visualRef}>
            <div className="lp-visual-sticky">
              <ProductShowcase
                state={state}
                stage={TRACKER_STAGES[stageIndex]}
                listingCount={listingCount}
                onStage={goToStage}
                onStageTick={setStageIndex}
              />
            </div>
          </div>

          <div className="lp-features">
            {FEATURES.map((feature, index) => (
              <article
                key={feature.title}
                ref={(node) => {
                  featureRefs.current[index] = node;
                }}
                className={`lp-feature${index === 3 ? " lp-feature-tracker" : ""}${
                  state === index + 1 ? " is-active" : state > index + 1 ? " is-past" : ""
                }`}
                aria-labelledby={`lp-feature-${index}`}
              >
                <div
                  className="lp-feature-copy"
                  ref={(node) => {
                    copyRefs.current[index] = node;
                  }}
                >
                  <h2 className="lp-feature-title" id={`lp-feature-${index}`}>
                    {feature.title}
                  </h2>
                  <p className="lp-feature-desc">{feature.body}</p>
                </div>
              </article>
            ))}
          </div>
        </div>
      </section>

      <section className="landing-trust-band" aria-label="SearchTern facts">
        <div className="landing-container">
          <h2 className="landing-trust-title">
            Join <strong>thousands of students</strong> using SearchTern to manage their search and land roles at <strong>top companies</strong>
          </h2>
          <div className="landing-company-sources">
            <div className="landing-company-marquee" aria-label="FAANG+ companies">
              <div className="landing-company-track">
                {[0, 1].map((copy) => (
                  <ul className="landing-company-group" key={copy} aria-hidden={copy === 1}>
                    {FAANG_PLUS_LOGOS.map(({ name, slug }) => (
                      <li key={slug}>
                        <img
                          src={`${LOGO_CDN}/${slug}.svg`}
                          alt={copy === 0 ? name : ""}
                          loading="lazy"
                        />
                      </li>
                    ))}
                  </ul>
                ))}
              </div>
            </div>
          </div>
        </div>
      </section>

      <section className="landing-differentiators">
        <div className="landing-container">
          <div className="landing-differentiators-header">
            <h2 className="landing-differentiators-title">More opportunities. Less chaos.</h2>
          </div>
          <div className="landing-differentiators-grid">
            <article className="landing-differentiator">
              <h3>Direct from company ATSs</h3>
              <p>Find roles sourced from employer career systems.</p>
            </article>
            <article className="landing-differentiator">
              <h3>Free, without the paywall</h3>
              <p>Browse opportunities and organize your search.</p>
            </article>
            <article className="landing-differentiator">
              <h3>Open source</h3>
              <p>
                Explore the code and contribute on{" "}
                <a href="https://github.com/KSaifStack/SearchTern" target="_blank" rel="noopener noreferrer">
                  GitHub
                </a>
                .
              </p>
            </article>
          </div>
        </div>
      </section>

      <section className="landing-cta-banner">
        <div className="landing-container landing-cta-banner-inner">
          <div>
            <h2>Start tracking your next opportunity</h2>
            <p>Get organized today with SearchTern's job tracker.</p>
          </div>
          <div className="landing-cta-group">
            <Link
              to="/jobs"
              className="landing-cta landing-cta-primary"
              onClick={() => captureEvent("landing_cta_clicked", { cta: "browse_jobs", placement: "footer_banner" })}
            >
              Browse Jobs
            </Link>
            <Link
              to={user ? "/jobs?forYou=1" : `/auth?tab=signup&next=${encodeURIComponent("/jobs?forYou=1")}`}
              className="landing-cta landing-cta-secondary"
              onClick={() => captureEvent("landing_cta_clicked", { cta: user ? "open_for_you" : "get_started", placement: "footer_banner" })}
            >
              {user ? "Open For You" : "Get Started"}
            </Link>
          </div>
        </div>
      </section>

      <footer className="landing-footer">
        <div className="landing-container landing-footer-inner">
          <span>© 2026 SearchTern</span>
          <nav className="landing-footer-nav">
            <a href="https://github.com/KSaifStack/SearchTern" target="_blank" rel="noopener noreferrer">GitHub</a>
            {KOFI_URL && <a href={KOFI_URL} target="_blank" rel="noopener noreferrer">Support on Ko-fi</a>}
            <Link to="/privacy">Privacy Policy</Link>
          </nav>
        </div>
      </footer>
    </main>
  );
}

export default Landing;
