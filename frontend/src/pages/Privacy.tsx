

function Privacy() {
    return (
        <div className="feature" style={{ maxWidth: '1100px', margin: '40px auto' }}>
            <h1 style={{ fontSize: '2rem', marginBottom: '8px' }}>Privacy Policy</h1>
            <p style={{ color: 'var(--text-muted)' }}><strong>Last updated:</strong> December 29, 2026</p>

            <h2 style={{ marginTop: '30px', fontSize: '1.5rem' }}>1. Introduction</h2>
            <p>Welcome to SearchTern. We respect your privacy and are committed to protecting your personal data. This privacy policy will inform you as to how we look after your personal data when you visit our website and tell you about your privacy rights.</p>

            <h2 style={{ marginTop: '30px', fontSize: '1.5rem' }}>2. The data we collect about you</h2>
            <p>When you register and use SearchTern, we may collect, use, store and transfer different kinds of personal data about you, including:</p>
            <ul style={{ paddingLeft: '20px' }}>
                <li style={{ marginBottom: '8px' }}><strong>Identity Data:</strong> includes your first name, last name, or username.</li>
                <li style={{ marginBottom: '8px' }}><strong>Contact Data:</strong> includes your email address.</li>
                <li style={{ marginBottom: '8px' }}><strong>Application Data:</strong> data related to the listings you track, notes you take, and statuses you update within the platform.</li>
                <li style={{ marginBottom: '8px' }}><strong>Usage Data:</strong> includes pages visited, referring pages, clicks, browser and device information, and approximate location collected through PostHog analytics.</li>
            </ul>

            <h2 style={{ marginTop: '30px', fontSize: '1.5rem' }}>3. How we use your personal data</h2>
            <p>We will only use your personal data when the law allows us to. Most commonly, we will use your personal data to provide you with the application tracking service, authenticate your login (including via Google), and sync your data across your devices.</p>
            <p>We use PostHog to understand how visitors find and use SearchTern, measure feature adoption, and improve the product. PostHog may store a cookie or local-storage identifier in your browser and processes usage data on our behalf.</p>
            <p>If you turn on For You match emails, we send them to your account email address through our email provider. We may also send occasional product updates to registered users. Every email includes an unsubscribe link, and unsubscribing stops those emails.</p>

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
