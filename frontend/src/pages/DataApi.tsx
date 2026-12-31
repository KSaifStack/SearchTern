import { useEffect, useState } from "react";
import { CheckIcon, CopyIcon, EnvelopeSimpleIcon } from "@phosphor-icons/react";
import "../styles/DataApi.css";

const CONTACT_EMAIL = "support@searchtern.net";
const STARTER_CHECKOUT_URL = "https://buy.stripe.com/8x24gBaah4iAdFO8JJds401";
const GROWTH_CHECKOUT_URL = "https://buy.stripe.com/28E28t1DL16o9py8JJds402";

function tierMailto(tier: string) {
    const subject = `SearchTern Data API — ${tier}`;
    const body = `Hi SearchTern team,\n\nI'd like to get started with the ${tier} plan.\n\nUse case:\nExpected requests/month:\nPreferred payment (Card / Alipay / WeChat Pay / Invoice):\n`;
    return `mailto:${CONTACT_EMAIL}?subject=${encodeURIComponent(subject)}&body=${encodeURIComponent(body)}`;
}

const MAILTO = tierMailto("Early Access");

const ZH_HEADING = "中文说明";
const ZH_P1 =
    "SearchTern 提供直接来自公司 ATS 系统（Greenhouse、Lever、Ashby、Workday 等）的实习与应届生岗位数据，每小时更新为结构化 JSON（包含稳定岗位 ID、公司、职位、地点、季度、分类及 H-1B 赞助标识）。";
const ZH_P2_BEFORE =
    "相比抓取网页，正式 API 更稳定、不易因前端改版中断，并包含合法商业使用授权。目前开放早期接入（Starter $99/月 · Growth $499/月 · 定制方案），支持信用卡、支付宝、微信支付或对公发票。请发邮件至";
const ZH_P2_AFTER = "说明您的使用场景与预期调用量。";

const ZH_SUBSET = Array.from(
    new Set([...(ZH_HEADING + ZH_P1 + ZH_P2_BEFORE + ZH_P2_AFTER)].filter((ch) => ch.charCodeAt(0) > 127)),
)
    .sort()
    .join("");
const ZH_FONT_HREF = `https://fonts.googleapis.com/css2?family=Noto+Sans+SC:wght@400;700&display=swap&text=${encodeURIComponent(ZH_SUBSET)}`;

function DataApi() {
    const [copied, setCopied] = useState(false);
    const params = new URLSearchParams(window.location.search);
    const checkoutSuccess = params.get("checkout") === "success";
    const checkoutPlan = params.get("plan");

    useEffect(() => {
        const id = "data-api-cjk-font";
        if (document.getElementById(id)) return;
        const link = document.createElement("link");
        link.id = id;
        link.rel = "stylesheet";
        link.href = ZH_FONT_HREF;
        document.head.appendChild(link);
    }, []);

    const copyEmail = async () => {
        try {
            await navigator.clipboard.writeText(CONTACT_EMAIL);
            setCopied(true);
            window.setTimeout(() => setCopied(false), 2000);
        } catch {
            // Clipboard may be unavailable; mailto remains the primary action.
        }
    };

    return (
        <div className="data-api-page">
            {checkoutSuccess && (
                <div className="data-api-success" role="status">
                    <strong>Payment received{checkoutPlan ? ` (${checkoutPlan})` : ""}.</strong>{" "}
                    Thank you! We&apos;ll email your API key to your Stripe checkout email shortly. Questions? Reach{" "}
                    <a href={MAILTO}>{CONTACT_EMAIL}</a>.
                </div>
            )}
            <div className="data-api-hero">
                <span className="data-api-badge">Early access</span>
                <h1>SearchTern Data API</h1>
                <p className="data-api-lead">
                    Structured internship and new-grad job listings pulled directly from company ATS systems — refreshed hourly as clean JSON, without fragile HTML scraping.
                </p>
                <div className="data-api-actions">
                    <a className="data-api-btn-primary" href={MAILTO}>
                        <EnvelopeSimpleIcon size={18} weight="bold" />
                        Request API access
                    </a>
                    <button type="button" className="data-api-btn-secondary" onClick={copyEmail}>
                        {copied ? <CheckIcon size={16} weight="bold" /> : <CopyIcon size={16} />}
                        {copied ? "Copied email" : CONTACT_EMAIL}
                    </button>
                </div>
            </div>

            <section className="data-api-section">
                <h2>What you get</h2>
                <ul className="data-api-list">
                    <li>Hourly JSON feed sourced directly from Greenhouse, Lever, Ashby, Workday, and more</li>
                    <li>Stable listing IDs with company, role, location, season, category, and H-1B sponsorship flags</li>
                    <li>Dedicated API key with higher rate limits and commercial usage rights</li>
                </ul>
            </section>

            <section className="data-api-section">
                <h2>Planned pricing</h2>
                <div className="data-api-tiers">
                    <div className="data-api-tier">
                        <div className="data-api-tier-name">Starter</div>
                        <div className="data-api-tier-price">$99<span>/mo</span></div>
                        <div className="data-api-tier-desc">Up to 10,000 requests/mo · paginated jobs &amp; detail endpoints</div>
                        <a className="data-api-tier-cta" href={STARTER_CHECKOUT_URL} target="_blank" rel="noopener noreferrer">Subscribe — $99/mo &rarr;</a>
                    </div>
                    <div className="data-api-tier data-api-tier-featured">
                        <div className="data-api-tier-name">Growth</div>
                        <div className="data-api-tier-price">$499<span>/mo</span></div>
                        <div className="data-api-tier-desc">Up to 100,000 requests/mo · priority support &amp; change feeds</div>
                        <a className="data-api-tier-cta data-api-tier-cta-primary" href={GROWTH_CHECKOUT_URL} target="_blank" rel="noopener noreferrer">Subscribe — $499/mo &rarr;</a>
                    </div>
                    <div className="data-api-tier">
                        <div className="data-api-tier-name">Custom</div>
                        <div className="data-api-tier-price">Let&apos;s talk</div>
                        <div className="data-api-tier-desc">Unlimited requests or full hourly dataset snapshots</div>
                        <a className="data-api-tier-cta" href={tierMailto("Custom plan")}>Contact us &rarr;</a>
                    </div>
                </div>
                <p className="data-api-pay-note">
                    Secure checkout via Stripe. After payment, we&apos;ll email your API key to your checkout email. Need Alipay, WeChat Pay, or an invoice?{" "}
                    <a href={MAILTO}>Email us</a>.
                </p>
            </section>

            <section className="data-api-section data-api-zh" lang="zh-CN">
                <h2>{ZH_HEADING}</h2>
                <p>{ZH_P1}</p>
                <p>
                    {ZH_P2_BEFORE}{" "}
                    <a href={MAILTO}>{CONTACT_EMAIL}</a> {ZH_P2_AFTER}
                </p>
            </section>
        </div>
    );
}

export default DataApi;
