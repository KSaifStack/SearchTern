import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { pullCount } from "../api/internships";
import { ProductShowcase } from "../components/landing/ProductShowcase";
import { prefersReducedMotion } from "../components/landing/useInView";
import { TRACKER_STAGES } from "../data/landingDemo";
import { KOFI_URL } from "../utils/support";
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
    body: "The agent can save roles, update stages, and prepare applications. Applications stay on Ask, so nothing is submitted without your approval.",
  },
];

function Landing() {
  const [listingCount, setListingCount] = useState<number | null>(null);
  const [state, setState] = useState(0);
  const [stageIndex, setStageIndex] = useState(0);
  const featureRefs = useRef<Array<HTMLElement | null>>([]);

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
      // Stacked layouts pin the window across the top of the screen, so a
      // feature only becomes readable once its top clears the window: wait for
      // 62% of the viewport. Side by side, each feature centers its copy in a
      // 62vh block, so that same wait fired after the text had been read.
      const anchor = window.innerHeight * (stacked.matches ? 0.62 : 0.35);
      // The tracker stage keeps its own anchor so scrolling through the tracker
      // card still maps the same way to Applied → Offer.
      const stageAnchor = window.innerHeight * 0.62;
      let nextState = 0;
      featureRefs.current.forEach((node, index) => {
        // A 2px tolerance absorbs the sub-pixel gap between a feature's rounded
        // scroll target and the anchor on small screens, which otherwise leaves
        // the last state one scroll step behind.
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

    const onScroll = () => {
      if (!frame) frame = window.requestAnimationFrame(update);
    };

    update();
    window.addEventListener("scroll", onScroll, { passive: true });
    window.addEventListener("resize", onScroll);
    return () => {
      window.removeEventListener("scroll", onScroll);
      window.removeEventListener("resize", onScroll);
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
      <section className="lp-walkthrough" aria-labelledby="landing-title">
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
                <Link to="/jobs" className="landing-cta landing-cta-primary">
                  Browse Jobs
                </Link>
              </div>
            </div>
          </div>

          <div className="lp-visual">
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
                  state === index + 1 ? " is-active" : ""
                }`}
                aria-labelledby={`lp-feature-${index}`}
              >
                <h2 className="lp-feature-title" id={`lp-feature-${index}`}>
                  {feature.title}
                </h2>
                <p className="lp-feature-desc">{feature.body}</p>
              </article>
            ))}
          </div>
        </div>
      </section>

      <section className="landing-trust-band" aria-label="SearchTern facts">
        <div className="landing-container">
          <h2 className="landing-trust-title">
            Join <strong>20,000+</strong> students who've used SearchTern to manage their job search and land jobs at <strong>1000s</strong> of companies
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
            <Link to="/jobs" className="landing-cta landing-cta-primary">
              Browse Jobs
            </Link>
            <Link to="/auth?tab=signup" className="landing-cta landing-cta-secondary">
              Get Started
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
