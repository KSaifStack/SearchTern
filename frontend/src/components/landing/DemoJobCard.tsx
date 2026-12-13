import type { CSSProperties, ReactNode } from "react";
import {
  ArrowSquareOut,
  BookmarkSimpleIcon,
  Briefcase,
  Clock,
  CurrencyDollar,
  MapPin,
  Tag,
} from "@phosphor-icons/react";
import { CompanyFavicon } from "../CompanyFavicon";
import { postedLabel, type SampleListing } from "../../data/landingDemo";

// One job card, drawn with the same markup and classes as the live job grid so
// the landing demo reads as the real product.
export function DemoJobCard({
  listing,
  index = 0,
}: {
  listing: SampleListing;
  index?: number;
}) {
  return (
    <article
      className="lp-job-card"
      style={{ "--i": index } as CSSProperties}
    >
      <div className="lp-job-head">
        <CompanyFavicon company={listing.company} />
        <span className="lp-job-company">{listing.company}</span>
        <BookmarkSimpleIcon
          className="lp-job-save"
          size={15}
          weight={listing.saved ? "fill" : "regular"}
          color={listing.saved ? "var(--accent-color)" : "currentColor"}
        />
      </div>

      <span className="lp-job-role">{listing.role}</span>

      {listing.salary && (
        <span className="lp-job-salary">
          <CurrencyDollar size={12} weight="bold" /> {listing.salary}
        </span>
      )}

      <ul className="lp-job-facts">
        <li>
          <MapPin size={12} weight="bold" />
          <span>{listing.location}</span>
        </li>
        <li>
          <Clock size={12} weight="bold" />
          <span>Posted {postedLabel(listing.daysAgo)}</span>
        </li>
        <li>
          <Briefcase size={12} weight="bold" />
          <span>{listing.type} · {listing.season}</span>
        </li>
        <li>
          <Tag size={12} weight="bold" />
          <span>{listing.category}</span>
        </li>
      </ul>

      {(listing.faang || listing.visa) && (
        <div className="lp-job-badges">
          {listing.faang && <span>FAANG+</span>}
          {listing.visa && <span className="lp-job-badge-visa">H-1B sponsor</span>}
        </div>
      )}

      <div className="lp-job-foot">
        <span className="lp-job-apply">
          Apply <ArrowSquareOut size={11} weight="bold" />
        </span>
        <span className="lp-job-view">View listing →</span>
      </div>
    </article>
  );
}

export function JobBoardToolbar({
  listingCount,
  countdown,
  children,
}: {
  listingCount: number | null;
  countdown: string;
  children?: ReactNode;
}) {
  return (
    <>
      <div className="lp-status-row">
        <span className="lp-refresh">Refreshes in: {countdown}</span>
      </div>
      <div className="results-header">
        <p className="lp-result-count">
          {listingCount !== null ? listingCount.toLocaleString() : "24,539"} listings found
        </p>
        <div className="results-controls">{children}</div>
      </div>
    </>
  );
}
