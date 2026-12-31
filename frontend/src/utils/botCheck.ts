const HEADLESS_UA_RE = /(headlesschrome|phantomjs|playwright|puppeteer|selenium)/i;

function safeTimeZone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch {
    return "";
  }
}

function primaryLanguage(): string {
  if (typeof navigator === "undefined") return "";
  return (navigator.languages?.[0] || navigator.language || "").toLowerCase();
}

function isNonTouchDesktop(): boolean {
  if (typeof window === "undefined" || typeof navigator === "undefined") return false;
  return (window.screen?.width || 0) >= 1100 && (navigator.maxTouchPoints || 0) === 0;
}

function hasAntiDetectScreenGeometry(): boolean {
  if (!isNonTouchDesktop()) return false;
  const w = window.screen?.width || 0;
  const h = window.screen?.height || 0;
  if (w < 1100 || h <= 0) return false;
  // Real desktop displays are standard even-pixel landscape ratios (>= 1.25).
  // Anti-detect browsers generate random near-square odd resolutions (e.g. 1287x1115).
  return w / h < 1.24 && (w % 2 === 1 || h % 2 === 1);
}

export function isHeadlessBrowser(): boolean {
  if (typeof window === "undefined" || typeof navigator === "undefined") return false;
  if (navigator.webdriver === true) return true;
  if (HEADLESS_UA_RE.test(navigator.userAgent || "")) return true;
  if (isNonTouchDesktop() && safeTimeZone() === "Etc/Unknown") return true;
  if (hasAntiDetectScreenGeometry()) return true;
  return false;
}

export function isLikelyJobScraper(pathname?: string): boolean {
  if (typeof window === "undefined") return false;
  if (isHeadlessBrowser()) return true;
  const path = pathname ?? window.location.pathname;
  if (!path.startsWith("/jobs/")) return false;
  const lang = primaryLanguage();
  if (lang === "zh-cn" || lang.startsWith("zh-cn")) {
    const ref = (typeof document !== "undefined" ? document.referrer : "") || "";
    if (!ref || ref.includes("__cf_chl_tk=") || ref.includes("/jobs/")) {
      return true;
    }
  }
  return false;
}
