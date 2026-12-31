import { lazy, Suspense, useEffect } from "react"
import { BrowserRouter, Routes, Route, Navigate, useLocation, useNavigate } from "react-router-dom"
import { Analytics } from "@vercel/analytics/react"
import { SpeedInsights } from "@vercel/speed-insights/react"
import Navbar from "./components/Navbar"
import SiteFooter from "./components/SiteFooter"
import ThemeNudge from "./components/ThemeNudge"
import { TrackerProvider } from "./components/TrackerContext"
import { ForYouProvider } from "./components/ForYouContext"
import { AgentOverlay } from "./components/AgentOverlay"
import ErrorBoundary from "./components/ErrorBoundary"
import { usePageMeta } from "./utils/seo"
import type { PageMeta } from "./utils/seo"
import { consumeAuthDestination } from "./utils/authRedirect"
import { useAuth } from "./components/useAuth"

// Route-level code splitting. Every page used to be pulled into the one entry
// bundle, so opening /jobs paid to parse JobDetail, Tracker, Settings and the
// PDF code before the list could paint.
const Home = lazy(() => import("./pages/Home"))
const Landing = lazy(() => import("./pages/Landing"))
const Jobs = lazy(() => import("./pages/Jobs"))
const JobDetail = lazy(() => import("./pages/JobDetail"))
const Tracker = lazy(() => import("./pages/Tracker"))
const Auth = lazy(() => import("./pages/Auth"))
const Privacy = lazy(() => import("./pages/Privacy"))
const DataApi = lazy(() => import("./pages/DataApi"))
const Settings = lazy(() => import("./pages/Settings"))

const SITE_ORG = {
    "@context": "https://schema.org",
    "@type": "Organization",
    name: "SearchTern",
    url: "https://searchtern.net",
    logo: "https://searchtern.net/favicon.png",
}

function RouteMeta({ meta }: { meta: PageMeta }) {
    usePageMeta(meta)
    return null
}

// OAuth and email-confirmation links return to /tracker or the site root. Pick up
// the page the user started from so they do not land on an empty tracker.
function PostAuthRedirect() {
    const { user, loading } = useAuth()
    const navigate = useNavigate()
    const { pathname } = useLocation()
    useEffect(() => {
        // OAuth and email confirmation return to /tracker. Only consume the
        // saved destination there, so a stale entry cannot race a normal login.
        if (loading || !user || pathname !== '/tracker') return
        const next = consumeAuthDestination()
        if (next) navigate(next, { replace: true })
    }, [user, loading, navigate, pathname])
    return null
}

function HomeRoute() {
    const { user, loading } = useAuth()
    if (loading) return <div className="page-loading">Loading...</div>
    if (user) {
        return (
            <>
                <RouteMeta meta={{
                    title: "Dashboard | SearchTern",
                    description: "Your SearchTern dashboard and recommended opportunities.",
                    path: "/",
                }} />
                <Home />
            </>
        )
    }
    return (
        <>
            <RouteMeta meta={{
                title: "SearchTern | Open-Source Listings & New-Grad Tracker",
                description: "SearchTern pulls listings and new-grad roles directly from company ATS systems and adds H-1B sponsorship data where available. Free, open source, and built to track every application.",
                path: "/",
                jsonLd: [SITE_ORG, {
                    "@context": "https://schema.org",
                    "@type": "WebSite",
                    name: "SearchTern",
                    url: "https://searchtern.net",
                }],
            }} />
            <Landing />
        </>
    )
}

function RouteFooter() {
    // Home and Landing already end with their own footer.
    const { pathname } = useLocation()
    if (pathname === "/") return null
    return <SiteFooter />
}

function App() {
    return (
        <BrowserRouter>
            <PostAuthRedirect />
            <TrackerProvider>
            <ForYouProvider>
                    <div>
                        <Navbar />
                        <ThemeNudge />
                        <div className="app-content">
                            <ErrorBoundary>
                            <Suspense fallback={null}>
                            <Routes>
                                <Route path="/" element={<HomeRoute />} />
                                <Route
                                    path="/jobs"
                                    element={
                                        <>
                                            <RouteMeta meta={{
                                                title: "SearchTern · Listings",
                                                description: "Browse thousands of active software engineering listings and new-grad positions. Filter by company, role, location, FAANG status, and company size.",
                                                path: "/jobs",
                                            }} />
                                            <main className="full-width-layout"><Jobs /></main>
                                        </>
                                    }
                                />
                                <Route
                                    path="/jobs/:id"
                                    element={
                                        <main className="standard-layout"><JobDetail /></main>
                                    }
                                />
                                <Route
                                    path="/tracker"
                                    element={
                                        <>
                                            <RouteMeta meta={{
                                                title: "SearchTern · Tracker",
                                                description: "Track every listing and new-grad application you've saved — Saved, Applied, Interview, Offer, and Rejected in one dashboard.",
                                                path: "/tracker",
                                            }} />
                                            <main className="full-width-layout"><Tracker /></main>
                                        </>
                                    }
                                />
                                <Route path="/resume" element={<Navigate to="/settings" replace />} />
                                {/* For You became a drawer on the listings page; match emails still link here. */}
                                <Route path="/for-you" element={<Navigate to="/jobs?forYou=1" replace />} />
                                <Route
                                    path="/auth"
                                    element={
                                        <main className="auth-wrapper"><Auth /></main>
                                    }
                                />
                                <Route
                                    path="/api"
                                    element={
                                        <>
                                            <RouteMeta meta={{
                                                title: "SearchTern · Data API",
                                                description: "Structured, hourly-refreshed internship and new-grad job listings via API. Request commercial early access.",
                                                path: "/api",
                                            }} />
                                            <main className="standard-layout"><DataApi /></main>
                                        </>
                                    }
                                />
                                <Route
                                    path="/privacy"
                                    element={
                                        <>
                                            <RouteMeta meta={{
                                                title: "SearchTern · Privacy",
                                                description: "How SearchTern collects, uses, and protects your data.",
                                                path: "/privacy",
                                            }} />
                                            <main className="standard-layout"><Privacy /></main>
                                        </>
                                    }
                                />
                                <Route
                                    path="/settings"
                                    element={
                                        <>
                                            <RouteMeta meta={{
                                                title: "SearchTern · Settings",
                                                description: "Manage your SearchTern account settings, integrations, and AI agent preferences.",
                                                path: "/settings",
                                            }} />
                                            <main className="standard-layout"><Settings /></main>
                                        </>
                                    }
                                />
                            </Routes>
                            </Suspense>
                            </ErrorBoundary>
                        </div>
                        <RouteFooter />
                        <AgentOverlay />
                        <Analytics />
                        <SpeedInsights />
                    </div>
            </ForYouProvider>
                </TrackerProvider>
        </BrowserRouter>
    )
}

export default App