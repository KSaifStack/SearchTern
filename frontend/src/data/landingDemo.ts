import type { JobStatus, TrackedJob } from "../components/TrackerContext";

const isoDaysAgo = (days: number) => new Date(Date.now() - days * 86_400_000).toISOString();

// Sample rows for the marketing previews, built with the same TrackedJob shape
// the real board renders. Dates are relative so the cards read like a live
// tracker.
export const SAMPLE_TRACKED: Record<JobStatus, TrackedJob[]> = {
  Saved: [
    { id: "s1", company: "Google", role: "Software Engineer Intern", location: "Mountain View, CA", status: "Saved", dateAdded: isoDaysAgo(2) },
    { id: "s2", company: "Stripe", role: "Backend Engineer Intern", location: "Remote", status: "Saved", dateAdded: isoDaysAgo(3) },
    { id: "s3", company: "IBM", role: "Data Analyst Intern", location: "Remote", status: "Saved", dateAdded: isoDaysAgo(5) },
  ],
  Applied: [
    { id: "a1", company: "Microsoft", role: "Software Engineer Intern", location: "Redmond, WA", status: "Applied", dateAdded: isoDaysAgo(9), dateApplied: isoDaysAgo(6) },
    { id: "a2", company: "Airbnb", role: "Product Design Intern", location: "San Francisco, CA", status: "Applied", dateAdded: isoDaysAgo(12), dateApplied: isoDaysAgo(8) },
  ],
  Interview: [
    { id: "i1", company: "Nvidia", role: "Deep Learning Intern", location: "Santa Clara, CA", status: "Interview", dateAdded: isoDaysAgo(16), dateApplied: isoDaysAgo(14) },
  ],
  Offer: [
    { id: "o1", company: "Databricks", role: "Software Engineering Intern", location: "Bellevue, WA", status: "Offer", dateAdded: isoDaysAgo(21), dateApplied: isoDaysAgo(18) },
  ],
  Rejected: [
    { id: "r1", company: "ManTech", role: "Junior Software Developer", location: "St Inigoes, MD", status: "Rejected", dateAdded: isoDaysAgo(26), dateApplied: isoDaysAgo(24) },
  ],
  OA: [
    { id: "oa1", company: "Figma", role: "Product Design Intern", location: "New York, NY", status: "OA", dateAdded: isoDaysAgo(10), dateApplied: isoDaysAgo(8) },
  ],
  Ghosted: [
    { id: "g1", company: "Oracle", role: "Cloud Engineer Early Career", location: "Austin, TX", status: "Ghosted", dateAdded: isoDaysAgo(40), dateApplied: isoDaysAgo(38) },
  ],
  Withdrawn: [
    { id: "w1", company: "IBM", role: "Data Analyst Intern", location: "Remote", status: "Withdrawn", dateAdded: isoDaysAgo(30), dateApplied: isoDaysAgo(28) },
  ],
};

export const SAMPLE_BOARD_ORDER: JobStatus[] = ["Saved", "Applied", "OA", "Interview", "Offer"];

export const CLOSED_STAGE_SUMMARY: Array<{ status: JobStatus; count: number }> = [
  { status: "Rejected", count: 1 },
  { status: "Ghosted", count: 1 },
  { status: "Withdrawn", count: 1 },
];

// The application that walks across the board in the tracking demo.
export const DEMO_MOVE_JOB: TrackedJob = {
  id: "demo-move",
  company: "Spotify",
  role: "Frontend Engineer Intern",
  location: "New York, NY",
  status: "Saved",
  dateAdded: isoDaysAgo(1),
};

// Listings for the Jobs preview — the same card fields the live job grid shows.
export type SampleListing = {
  company: string;
  role: string;
  location: string;
  daysAgo: number;
  type: "Internship" | "New Grad";
  season: string;
  category: string;
  salary?: string;
  faang?: boolean;
  visa?: boolean;
  saved?: boolean;
};

export const postedLabel = (days: number) => {
  if (days <= 0) return "today";
  if (days === 1) return "1 day ago";
  return `${days} days ago`;
};

export const SAMPLE_LISTINGS: SampleListing[] = [
  { company: "SAS", role: "Econometrics Intern", location: "Cary, NC", daysAgo: 0, type: "Internship", season: "Summer 2027", category: "Data Science", saved: true },
  { company: "Roblox", role: "Data Scientist PhD Early Career - Safety", location: "San Mateo, CA", daysAgo: 0, type: "New Grad", season: "Summer 2027", category: "Data Science" },
  { company: "ManTech", role: "Junior Software Developer", location: "St Inigoes, MD", daysAgo: 1, type: "New Grad", season: "Summer 2027", category: "Software Engineering" },
  { company: "Quest Analytics", role: "Software Engineer Intern - C# - ASP.NET", location: "Overland Park, KS", daysAgo: 1, type: "Internship", season: "Summer 2027", category: "Software Engineering" },
  { company: "AfterQuery", role: "Software Engineering Intern", location: "San Francisco, CA", daysAgo: 2, type: "Internship", season: "Summer 2027", category: "Software Engineering", salary: "$28-$45/hr", saved: true },
  { company: "LinkedIn", role: "Systems & Infrastructure Engineer Intern", location: "Mountain View, CA", daysAgo: 2, type: "Internship", season: "Summer 2027", category: "Software Engineering", faang: true },
  { company: "Stripe", role: "Backend Engineer Intern", location: "Remote", daysAgo: 1, type: "Internship", season: "Summer 2027", category: "Software Engineering", salary: "$45-$60/hr", visa: true },
  { company: "Figma", role: "Product Design Intern", location: "New York, NY", daysAgo: 1, type: "Internship", season: "Summer 2027", category: "Product Design" },
  { company: "Spotify", role: "Frontend Engineer Intern", location: "New York, NY", daysAgo: 1, type: "Internship", season: "Summer 2027", category: "Software Engineering", faang: true },
  { company: "Nvidia", role: "Deep Learning Intern", location: "Santa Clara, CA", daysAgo: 2, type: "Internship", season: "Summer 2027", category: "Data Science", faang: true },
  { company: "IBM", role: "Data Analyst Intern", location: "Remote", daysAgo: 2, type: "Internship", season: "Summer 2027", category: "Data Science", visa: true },
  { company: "Airbnb", role: "Software Engineer Intern", location: "San Francisco, CA", daysAgo: 3, type: "Internship", season: "Summer 2027", category: "Software Engineering", faang: true },
  { company: "Databricks", role: "Software Engineering Intern", location: "Bellevue, WA", daysAgo: 4, type: "Internship", season: "Summer 2027", category: "Software Engineering", visa: true },
  { company: "HubSpot", role: "Product Analyst Co-op", location: "Cambridge, MA", daysAgo: 9, type: "Internship", season: "Summer 2027", category: "Product Design" },
  { company: "Oracle", role: "Cloud Engineer Early Career", location: "Austin, TX", daysAgo: 12, type: "New Grad", season: "Summer 2027", category: "Software Engineering" },
];

// Role categories the demo filter offers — the same values the Jobs page derives
// from listing categories.
export const DEMO_CATEGORIES = Array.from(new Set(SAMPLE_LISTINGS.map((listing) => listing.category)));

export const RECENCY_OPTIONS = [
  { days: 0, label: "Any time" },
  { days: 7, label: "Past 7 days" },
  { days: 14, label: "Past 14 days" },
] as const;

export type DemoFilters = {
  recencyDays: number;
  internship: boolean;
  newgrad: boolean;
  categories: string[];
  faangOnly: boolean;
  visaOnly: boolean;
};

export const EMPTY_FILTERS: DemoFilters = {
  recencyDays: 0,
  internship: true,
  newgrad: true,
  categories: [],
  faangOnly: false,
  visaOnly: false,
};

export const countFilters = (filters: DemoFilters) =>
  (filters.recencyDays > 0 ? 1 : 0) +
  (filters.internship && filters.newgrad ? 0 : 1) +
  (filters.categories.length > 0 ? 1 : 0) +
  (filters.faangOnly ? 1 : 0) +
  (filters.visaOnly ? 1 : 0);

export function matchesFilters(listing: SampleListing, filters: DemoFilters) {
  if (filters.internship && !filters.newgrad && listing.type !== "Internship") return false;
  if (filters.newgrad && !filters.internship && listing.type !== "New Grad") return false;
  if (!filters.internship && !filters.newgrad) return false;
  if (filters.recencyDays > 0 && listing.daysAgo > filters.recencyDays) return false;
  if (filters.categories.length > 0 && !filters.categories.includes(listing.category)) return false;
  if (filters.faangOnly && !listing.faang) return false;
  if (filters.visaOnly && !listing.visa) return false;
  return true;
}

// Recent activity shown on the sample home screen. It mirrors the events the
// real home feed records when a tracked job is saved or moved.
export const SAMPLE_ACTIVITY = [
  { text: "Moved Spotify → Applied", when: "yesterday" },
  { text: "Saved Google to tracker", when: "2 days ago" },
  { text: "Moved Figma → OA", when: "3 days ago" },
  { text: "Moved Databricks → Offer", when: "4 days ago" },
  { text: "Moved Nvidia → Interview", when: "6 days ago" },
  { text: "Moved Airbnb → Applied", when: "8 days ago" },
];

export type SampleMatch = {
  company: string;
  role: string;
  location: string;
  match: string;
  posted: string;
  visa?: boolean;
  faang?: boolean;
};

export const SAMPLE_FOR_YOU_MATCHES: SampleMatch[] = [
  { company: "Stripe", role: "Backend Engineer Intern", location: "Remote", match: "98%", posted: "2h ago", visa: true },
  { company: "Spotify", role: "Frontend Engineer Intern", location: "New York, NY", match: "95%", posted: "6h ago", faang: true },
  { company: "Databricks", role: "Software Engineering Intern", location: "Bellevue, WA", match: "93%", posted: "1d ago", visa: true },
  { company: "Nvidia", role: "Deep Learning Intern", location: "Santa Clara, CA", match: "91%", posted: "1d ago", faang: true },
  { company: "Airbnb", role: "Software Engineer Intern", location: "San Francisco, CA", match: "89%", posted: "2d ago", faang: true },
  { company: "IBM", role: "Data Analyst Intern", location: "Remote", match: "86%", posted: "2d ago", visa: true },
];

export const SAMPLE_FUNNEL: Array<{ status: JobStatus; count: number; pct: number }> = [
  { status: "Saved", count: 18, pct: 100 },
  { status: "Applied", count: 12, pct: 67 },
  { status: "OA", count: 5, pct: 28 },
  { status: "Interview", count: 3, pct: 17 },
  { status: "Offer", count: 1, pct: 6 },
];

// The tracker demo walks one application through these active stages.
export const TRACKER_STAGES: JobStatus[] = ["Saved", "Applied", "OA", "Interview", "Offer"];

export const STAGE_COPY: Record<JobStatus, string> = {
  Saved: "Save a role from the job board and it lands in Saved, with its link and location intact.",
  Applied: "When you submit the application, move the card to Applied and keep the date with it.",
  OA: "Track online assessments and timed screens separately so deadlines never sneak up.",
  Interview: "Interviews go in their own column, so you always know what needs prep this week.",
  Offer: "Offers sit at the end of the funnel, next to everything still in progress.",
  Rejected: "Closed applications stay out of the active board so history stays complete.",
  Ghosted: "Flag silent applications as Ghosted to keep your funnel metrics honest.",
  Withdrawn: "Log withdrawn roles when you accept another offer or change tracks.",
};
