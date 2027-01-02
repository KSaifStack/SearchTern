import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { pullCount } from "../api/internships";
import {
  AgentPanel,
  DiscoveryPanel,
  FiltersPanel,
  ForYouPanel,
  HomePanel,
  ProductShowcase,
  TrackerPanel,
} from "../components/landing/ProductShowcase";
import { prefersReducedMotion, useRefreshCountdown } from "../components/landing/useInView";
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

// The six states of the single product window. State 0 is the Today cockpit
// home screen the hero shows; each feature below advances the window by one.
const FEATURES = [
  {
    title: "Opportunities, refreshed hourly.",
    body: (
      <>
        Every listing is pulled directly from <strong className="lp-kw">company ATS systems</strong> with the details that matter: company, role, location, type, season, and posting date. <strong className="lp-kw">Updated every hour.</strong>
      </>
    ),
  },
  {
    title: "Find opportunities that fit you.",
    body: (
      <>
        Narrow the board with filters it actually ships: <strong className="lp-kw">date posted</strong>, <strong className="lp-kw">internship or new grad</strong>, <strong className="lp-kw">role category</strong>, <strong className="lp-kw">FAANG+</strong>, and <strong className="lp-kw">H-1B sponsor history</strong>.
      </>
    ),
  },
  {
    title: "Top matches in your inbox.",
    body: (
      <>
        Set your <strong className="lp-kw">For You</strong> preferences once and get <strong className="lp-kw">curated matches delivered weekly</strong>. Only sent when there&apos;s something new. <strong className="lp-kw">Unsubscribe any time.</strong>
      </>
    ),
  },
  {
    title: "Every application, organized.",
    body: (
      <>
        Switch between <strong className="lp-kw">Board</strong>, <strong className="lp-kw">List</strong>, and a <strong className="lp-kw">shareable Funnel chart</strong>. Track Saved, Applied, OA / Screen, Interview, Offer, Rejected, Ghosted, and Withdrawn with <strong className="lp-kw">next steps</strong> and <strong className="lp-kw">CSV import/export</strong>.
      </>
    ),
  },
  {
    title: "Your job search, with a little help.",
    body: (
      <>
        The agent can <strong className="lp-kw">search listings</strong>, <strong className="lp-kw">save roles</strong> to your tracker, and <strong className="lp-kw">update stages</strong>. Applications are <strong className="lp-kw">never submitted for you</strong>. You apply directly on the employer site.
      </>
    ),
  },
];

function MobileLandingStory({
  user,
  listingCount,
  stageIndex,
  onStageTick,
}: {
  user: unknown;
  listingCount: number | null;
  stageIndex: number;
  onStageTick: (index: number) => void;
}) {
  const countdown = useRefreshCountdown();

  const panels = [
    <DiscoveryPanel key="disc" active listingCount={listingCount} countdown={countdown} />,
    <FiltersPanel key="filt" active />,
    <ForYouPanel key="fy" active countdown={countdown} />,
    <TrackerPanel key="trk" active stage={TRACKER_STAGES[stageIndex]} onStage={onStageTick} onStageTick={onStageTick} />,
    <AgentPanel key="agt" active />,
  ];

  return (
    <div className="lp-mobile-only">
      <section className="lp-m-hero" aria-labelledby="landing-title-mobile">
        <h1 className="landing-title lp-m-title" id="landing-title-mobile">
          Find listings. <span className="landing-accent">Track every application.</span>
        </h1>
        <p className="landing-subtitle lp-m-sub">
          Search internships and new-grad roles from <strong className="lp-kw">45+</strong> company ATS systems, refreshed hourly. Free and open source.
        </p>
        <div className="landing-cta-group lp-m-ctas">
          <Link
            to="/jobs"
            className="landing-cta landing-cta-primary"
            onClick={() => captureEvent("landing_cta_clicked", { cta: "browse_jobs", placement: "hero_mobile" })}
          >
            Browse Jobs
          </Link>
          <Link
            to={user ? "/jobs?forYou=1" : `/auth?tab=signup&next=${encodeURIComponent("/jobs?forYou=1")}`}
            className="landing-cta landing-cta-secondary"
            onClick={() => captureEvent("landing_cta_clicked", { cta: user ? "open_for_you" : "get_matched", placement: "hero_mobile" })}
          >
            {user ? "Open For You" : "Get matched"}
          </Link>
        </div>
        <div className="lp-m-card lp-m-hero-card">
          <HomePanel active listingCount={listingCount} />
        </div>
      </section>

      <section className="lp-m-stats" aria-label="SearchTern highlights">
        <div className="lp-m-stat-row">
          <span className="lp-m-stat-num">45+</span>
          <span className="lp-m-stat-desc">Company ATS systems polled directly every hour</span>
        </div>
        <div className="lp-m-stat-row">
          <span className="lp-m-stat-num">Hourly</span>
          <span className="lp-m-stat-desc">Fresh listings without stale reposts or dead links</span>
        </div>
        <div className="lp-m-stat-row">
          <span className="lp-m-stat-num">$0</span>
          <span className="lp-m-stat-desc">Free and open source — no paywall to browse or track</span>
        </div>
      </section>

      <section className="lp-m-features" aria-label="How SearchTern works">
        {FEATURES.map((feature, index) => (
          <article className="lp-m-feature" key={feature.title}>
            <h2 className="lp-m-feature-title">{feature.title}</h2>
            <p className="lp-m-feature-desc">{feature.body}</p>
            <div className="lp-m-card">
              {panels[index]}
            </div>
          </article>
        ))}
      </section>
    </div>
  );
}

function Landing() {
  const { user } = useAuth();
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

  // One scroll pass drives the active feature on desktop. On phones the page
  // is normal flow and the tab bar drives the preview window, so scrolling
  // never hijacks the panel the visitor selected.
  useEffect(() => {
    const reduce = prefersReducedMotion();
    const stacked = window.matchMedia("(max-width: 980px)");
    let frame = 0;

    const update = () => {
      frame = 0;
      if (stacked.matches) return;
      const anchor = window.innerHeight * 0.35;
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
        // The tracker stage keeps its own anchor so scrolling through the
        // tracker card still maps the same way to Applied → Offer.
        const stageAnchor = window.innerHeight * 0.62;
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
    stacked.addEventListener("change", onScroll);
    return () => {
      window.removeEventListener("scroll", onScroll);
      window.removeEventListener("resize", onScroll);
      stacked.removeEventListener("change", onScroll);
      if (frame) window.cancelAnimationFrame(frame);
    };
  }, []);

  // Clicking a stage scrolls the page to the matching point in the tracker
  // feature on desktop, so the copy and the board stay in step. On phones the
  // stage buttons just switch the demo.
  const goToStage = (index: number) => {
    const tracker = featureRefs.current[3];
    if (!tracker || prefersReducedMotion() || window.matchMedia("(max-width: 980px)").matches) {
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
      <MobileLandingStory
        user={user}
        listingCount={listingCount}
        stageIndex={stageIndex}
        onStageTick={setStageIndex}
      />

      <section className="lp-walkthrough lp-desktop-only" aria-labelledby="landing-title">
        <div className="lp-walkthrough-grid">
          <div className="lp-hero-copy">
            <div className="landing-hero-content">
              <h1 className="landing-title" id="landing-title">
                Find listings. <span className="landing-accent">Track every application.</span>
              </h1>
              <p className="landing-subtitle">
                Search internships and new-grad roles from <strong className="lp-kw">45+</strong> company ATS systems, refreshed hourly. Get weekly match emails, track every stage, and keep it all free and open source.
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
                  state === index + 1 ? " is-active" : state > index + 1 ? " is-past" : ""
                }`}
                aria-labelledby={`lp-feature-${index}`}
              >
                <div className="lp-feature-copy">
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
            Join <strong>thousands of students</strong> using SearchTern to manage their search and land roles at <strong>top companies.</strong>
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
              <p>Roles sourced straight from Greenhouse, Lever, Ashby, Workday, and more, refreshed hourly.</p>
            </article>
            <article className="landing-differentiator">
              <h3>Free, without the paywall</h3>
              <p>Browse listings, get weekly match emails, and track your full funnel without paying.</p>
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
            <article className="landing-differentiator">
              <h3>JSON Data API</h3>
              <p>
                Building a career tool or research project? Explore our hourly structured feed on the{" "}
                <Link to="/api">Data API</Link> page.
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
          <span>© 2027 SearchTern</span>
          <nav className="landing-footer-nav">
            <a href="https://github.com/KSaifStack/SearchTern" target="_blank" rel="noopener noreferrer">GitHub</a>
            {KOFI_URL && <a href={KOFI_URL} target="_blank" rel="noopener noreferrer">Support on Ko-fi</a>}
            <Link to="/api">Data API</Link>
            <Link to="/privacy">Privacy Policy</Link>
          </nav>
        </div>
      </footer>
    </main>
  );
}

export default Landing;
