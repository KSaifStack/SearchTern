import { useEffect, useState } from "react";
import { getAnalyticsOptOut, optInAnalytics, optOutAnalytics } from "../lib/posthog";

function Privacy() {
    const [optedOut, setOptedOut] = useState<boolean | null>(null);

    useEffect(() => {
        let cancelled = false;
        const check = () => {
            const value = getAnalyticsOptOut();
            if (!cancelled && value !== null) {
                setOptedOut(value);
                return true;
            }
            return false;
        };
        if (check()) return;
        const timer = window.setInterval(() => {
            if (check()) window.clearInterval(timer);
        }, 200);
        return () => {
            cancelled = true;
            window.clearInterval(timer);
        };
    }, []);

    const toggleAnalytics = () => {
        if (optedOut) optInAnalytics();
        else optOutAnalytics();
        setOptedOut(!optedOut);
    };

    return (
        <div className="feature" style={{ maxWidth: '1100px', margin: '40px auto' }}>
            <h1 style={{ fontSize: '2rem', marginBottom: '8px' }}>Privacy Policy</h1>
            <p style={{ color: 'var(--text-muted)' }}><strong>Last updated:</strong> December 30, 2026</p>

            <h2 style={{ marginTop: '30px', fontSize: '1.5rem' }}>1. Introduction</h2>
            <p>Welcome to SearchTern. We respect your privacy and are committed to protecting your personal data. This privacy policy will inform you as to how we look after your personal data when you visit our website and tell you about your privacy rights.</p>

            <h2 style={{ marginTop: '30px', fontSize: '1.5rem' }}>2. The data we collect about you</h2>
            <p>When you register and use SearchTern, we may collect, use, store and transfer different kinds of personal data about you, including:</p>
            <ul style={{ paddingLeft: '20px' }}>
                <li style={{ marginBottom: '8px' }}><strong>Identity Data:</strong> includes your first name, last name, or username.</li>
                <li style={{ marginBottom: '8px' }}><strong>Contact Data:</strong> includes your email address.</li>
                <li style={{ marginBottom: '8px' }}><strong>Application Data:</strong> data related to the listings you track, notes you take, and statuses you update within the platform.</li>
                <li style={{ marginBottom: '8px' }}><strong>For You Data:</strong> the roles, job types, locations, work-authorization choice, and optional profile details you enter for For You, stored in your account metadata. Match-email preferences and your account email are stored in our database only while match emails are enabled. Turning match emails off deletes that email digest profile.
                </li>
                <li style={{ marginBottom: '8px' }}><strong>Email Data:</strong> when you unsubscribe, bounce, complain, or interact with an email campaign, our email provider sends event data (address, message ID, event type, and reason) and we keep a suppression entry so we do not email you again. Broadcast event and delivery logs are deleted after 90 days, and opted-out marketing-consent records after 30 days. Suppression entries are kept to honor your opt-out.
                </li>
                <li style={{ marginBottom: '8px' }}><strong>Usage Data:</strong> includes pages visited, referring pages, clicks, browser and device information, approximate location, and masked session recordings collected through PostHog analytics. When you sign in, we link your analytics activity to your account ID so we can measure retention and feature usage; we do not send your email address to PostHog.</li>
            </ul>

            <h2 style={{ marginTop: '30px', fontSize: '1.5rem' }}>3. How we use your personal data</h2>
            <p>We will only use your personal data when the law allows us to. Most commonly, we will use your personal data to provide you with the application tracking service, authenticate your login (including via Google), and sync your data across your devices.</p>
            <p>We use PostHog to understand how visitors find and use SearchTern, measure feature adoption, and improve the product. PostHog may store a cookie or local-storage identifier in your browser and processes usage data on our behalf. Session recordings mask all form inputs and block sensitive areas such as one-time agent API keys; network response bodies are not recorded. We respect the browser Do Not Track signal.</p>
            <p>
                You can opt out of analytics at any time.
                {optedOut !== null && (
                    <> <button type="button" onClick={toggleAnalytics} style={{ background: 'none', border: 'none', padding: 0, color: 'var(--accent-color)', font: 'inherit', fontWeight: 600, textDecoration: 'underline', cursor: 'pointer' }}>{optedOut ? 'Opt back in to analytics' : 'Opt out of analytics'}</button>.</>
                )}
            </p>
            <p>To show company logos and resolve company domains, your browser requests favicons from DuckDuckGo and Google and may query Clearbit's public autocomplete service. Those requests include the company name or domain shown on the page, but not your account or email address.</p>
            <p>If you turn on For You match emails, we send them to your account email address through our email provider. Product-update broadcasts are not currently active. If we enable them, we will send them only to users who explicitly opt in to marketing email. Every email includes an unsubscribe link. Unsubscribing from a For You match email also suppresses that address from other SearchTern email, and unsubscribing from a product update stops those updates. You can change your For You email setting in the For You panel, and you can contact us to request deletion of your account and stored data.</p>

            <h2 style={{ marginTop: '30px', fontSize: '1.5rem' }}>4. Data Security</h2>
            <p>We have put in place appropriate security measures to prevent your personal data from being accidentally lost, used, or accessed in an unauthorized way, altered, or disclosed. Your authentication and tracked jobs are securely stored using industry-standard database providers.</p>

            <h2 style={{ marginTop: '30px', fontSize: '1.5rem' }}>5. Third-party links</h2>
            <p>This website may include links to third-party websites (such as job postings). Clicking on those links may allow third parties to collect or share data about you. We do not control these third-party websites and are not responsible for their privacy statements.</p>

            <h2 style={{ marginTop: '30px', fontSize: '1.5rem' }}>6. Contact Us</h2>
            <p>If you have any questions about this privacy policy or our privacy practices, please contact us at <a href="mailto:support@searchtern.net">support@searchtern.net</a>.</p>
        </div>
    );
}

export default Privacy;
