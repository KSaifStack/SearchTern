import { Link } from "react-router-dom"
import { KOFI_URL } from "../utils/support"
import "../styles/SiteFooter.css"

function SiteFooter() {
    return (
        <footer className="site-footer">
            <div className="site-footer-inner">
                <span className="site-footer-text">© 2026 SearchTern</span>
                <nav className="site-footer-nav">
                    <a href="https://github.com/KSaifStack/SearchTern" target="_blank" rel="noopener noreferrer">
                        GitHub
                    </a>
                    {/* Hidden until utils/support.ts holds a real, working page. */}
                    {KOFI_URL && (
                        <a href={KOFI_URL} target="_blank" rel="noopener noreferrer">Support on Ko-fi</a>
                    )}
                    <Link to="/api">Data API</Link>
                    <Link to="/privacy">Privacy Policy</Link>
                </nav>
            </div>
        </footer>
    )
}

export default SiteFooter
