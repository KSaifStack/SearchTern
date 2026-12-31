export const config = { runtime: "edge" };

const SITE = "https://searchtern.net";
const API = (
    process.env.API_URL ||
    process.env.VITE_API_URL ||
    (process.env.VERCEL_ENV === "production" ? "https://api.searchtern.net" : "http://127.0.0.1:8000")
).replace(/\/+$/, "");
const DEFAULT_TITLE = "SearchTern | Open-Source Listings & New-Grad Tracker";
const DEFAULT_DESC = "SearchTern pulls listings and new-grad roles directly from company ATS systems and adds H-1B sponsorship data where available. Free, open source, and built to track every application.";
const DEFAULT_OG_DESC = "Listings straight from company ATS systems, with H-1B sponsorship data where available. Free, open source, and no account needed to browse.";
const OG_PROXY_SECRET = (process.env.OG_PROXY_SECRET || "").trim();
const SCRAPER_UA_RE = /(headlesschrome|phantomjs|playwright|puppeteer|selenium|scrapy|python-requests|python-urllib|curl\/|wget\/|go-http-client|httpx|aiohttp)/i;

function forbiddenResponse() {
    return new Response(
        "Automated access is not permitted. For reliable, licensed JSON API access, visit https://searchtern.net/api or email support@searchtern.net.\n" +
        "禁止未经授权的自动化抓取。如需稳定、合法的 JSON API 数据接入，请访问 https://searchtern.net/api 或联系 support@searchtern.net。\n",
        {
            status: 403,
            headers: {
                "content-type": "text/plain; charset=utf-8",
                "cache-control": "no-store",
                "x-data-api": `${SITE}/api`,
            },
        },
    );
}

function esc(s: string) {
    return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
}

function postedDate(daysValue: string | number): string | undefined {
    const days = parseFloat(String(daysValue));
    if (isNaN(days)) return undefined;
    return new Date(Date.now() - days * 86400e3).toISOString().slice(0, 10);
}

// ponytail: no real expiry is stored anywhere. Google wants a future
// validThrough, so use a rolling 90-day window; swap for the scraped expiry if
// one is ever added.
function validThrough(): string {
    return new Date(Date.now() + 90 * 86400e3).toISOString().slice(0, 10);
}

function isRemote(location: string): boolean {
    return /remote|anywhere|telecommute/i.test(location);
}

async function jobMeta(id: string) {
    const headers: Record<string, string> = { Referer: `${SITE}/` };
    if (OG_PROXY_SECRET) headers["X-OG-Secret"] = OG_PROXY_SECRET;
    const res = await fetch(`${API}/jobs/${encodeURIComponent(id)}`, { headers });
    // 410 = the listing existed and was pulled. 429 = upstream rate limit;
    // never disguise it as a 404 or crawlers will drop live postings.
    if (!res.ok) {
        if (res.status === 410) return { gone: true as const };
        if (res.status === 429) return { rateLimited: true as const };
        return null;
    }
    const data = await res.json();
    const j = data?.result;
    if (!j) return null;
    const desc = `${j.role} in ${j.location || "remote/US"}. Apply directly through ${j.company}.`;
    const loc = String(j.location || "");
    const remote = isRemote(loc);
    const parts = loc.split(",").map(p => p.trim());
    const region = remote ? undefined : parts[1] ?? undefined;
    return {
        title: `${j.role} | ${j.company} | SearchTern`,
        description: desc,
        jsonLd: {
            "@context": "https://schema.org",
            "@type": "JobPosting",
            title: j.role,
            description: desc,
            datePosted: postedDate(j.date),
            validThrough: validThrough(),
            employmentType: j.type === "internship" ? "INTERN" : j.type === "newgrad" ? "FULL_TIME" : undefined,
            hiringOrganization: { "@type": "Organization", name: j.company },
            jobLocation: {
                "@type": "Place",
                address: {
                    "@type": "PostalAddress",
                    addressLocality: remote ? undefined : parts[0],
                    addressRegion: region,
                    addressCountry: "US",
                },
            },
            jobLocationType: remote ? "TELECOMMUTE" : undefined,
            directApply: true,
        },
    };
}

export default async function handler(req: Request) {
    const url = new URL(req.url);
    const acceptLang = (req.headers.get("accept-language") || "").toLowerCase();
    const ua = req.headers.get("user-agent") || "";
    if (acceptLang.includes("zh-cn") || (ua && SCRAPER_UA_RE.test(ua))) {
        return forbiddenResponse();
    }
    const rawId = url.searchParams.get("id") || "";
    if (rawId && !/^\d+$/.test(rawId)) {
        return new Response("Not Found", { status: 404, headers: { "content-type": "text/plain; charset=utf-8" } });
    }
    const id = rawId;

    const spa = await fetch(`${SITE}/index.html`);
    let html = await spa.text();

    const meta = id ? await jobMeta(id) : null;
    if (meta && "rateLimited" in meta) {
        return new Response(
            "Too many requests. For reliable API or commercial bulk access, visit https://searchtern.net/api or email support@searchtern.net.\n" +
            "请求过于频繁。如需稳定的 API 或商业批量数据访问，请访问 https://searchtern.net/api 或联系 support@searchtern.net。\n",
            {
                status: 429,
                headers: {
                    "content-type": "text/plain; charset=utf-8",
                    "retry-after": "60",
                    "x-data-api": `${SITE}/api`,
                },
            },
        );
    }
    const gone = !!meta && "gone" in meta;
    const live = !!meta && !gone;

    // A job id that no longer exists is a real 404, not a 200 carrying the
    // homepage title and a canonical pointing at / — that made crawlers index
    // every dead posting as a duplicate of the homepage. 410 marks the ones we
    // deliberately pulled.
    const status = gone ? 410 : id && !meta ? 404 : 200;

    const title = live ? meta.title : DEFAULT_TITLE;
    const desc = live ? meta.description : DEFAULT_DESC;
    const pageUrl = live ? `${SITE}/jobs/${id}` : SITE;

    html = html
        .replaceAll(DEFAULT_TITLE, esc(title))
        .replaceAll(DEFAULT_DESC, esc(desc))
        .replaceAll(DEFAULT_OG_DESC, esc(desc))
        .replace(`content="${SITE}"`, `content="${esc(pageUrl)}"`);

    if (live) {
        const jsonLd = JSON.stringify(meta.jsonLd).replace(/</g, "\\u003c");
        const headTags = `<link rel="canonical" href="${esc(pageUrl)}" />\n<script type="application/ld+json">${jsonLd}</script>`;
        html = html.replace("</head>", `${headTags}\n</head>`);
    }

    const headers: Record<string, string> = {
        "content-type": "text/html; charset=utf-8",
        "x-data-api": `${SITE}/api`,
    };
    if (live) {
        headers["cache-control"] = "public, max-age=300, s-maxage=900, stale-while-revalidate=3600";
    }
    return new Response(html, { status, headers });

}
