import type { JobStatus, TrackedJob } from '../components/TrackerContext';
import { normalizeStatus, statusLabel } from './jobStatus';
import { isoDate } from './tracker';

export function csvCell(value: unknown): string {
    const text = value === undefined || value === null ? '' : String(value);
    return `"${text.replace(/"/g, '""')}"`;
}

export function exportJobsCsv(jobs: TrackedJob[]): string {
    const headers = [
        'Company', 'Role', 'Location', 'Status', 'Date Added', 'Date Applied', 'Link', 'Notes',
        'Next Step', 'Next Step Date', 'Priority', 'Resume', 'Compensation', 'Contact', 'Archived',
    ];
    const rows = jobs.map(job => [
        csvCell(job.company),
        csvCell(job.role),
        csvCell(job.location),
        csvCell(statusLabel(job.status)),
        csvCell(job.dateAdded ? isoDate(new Date(job.dateAdded)) : ''),
        csvCell(job.dateApplied ? (job.dateApplied.slice(0, 10)) : ''),
        csvCell(job.link),
        csvCell(job.notes),
        csvCell(job.nextStep),
        csvCell(job.nextStepDate),
        csvCell(job.priority ?? ''),
        csvCell(job.resumeVersion),
        csvCell(job.compensation),
        csvCell(job.contact),
        csvCell(job.archived ? 'yes' : ''),
    ]);
    return '\uFEFF' + [headers.map(csvCell).join(','), ...rows.map(row => row.join(','))].join('\n');
}

/** Parse RFC-4180-ish CSV into rows. Handles quotes, commas, and newlines in cells. */
export function parseCsv(text: string): string[][] {
    const rows: string[][] = [];
    let row: string[] = [];
    let cell = '';
    let inQuotes = false;
    const input = text.replace(/^\uFEFF/, '');
    for (let i = 0; i < input.length; i++) {
        const ch = input[i];
        if (inQuotes) {
            if (ch === '"') {
                if (input[i + 1] === '"') { cell += '"'; i++; }
                else inQuotes = false;
            } else cell += ch;
        } else if (ch === '"') {
            inQuotes = true;
        } else if (ch === ',') {
            row.push(cell); cell = '';
        } else if (ch === '\n' || ch === '\r') {
            if (ch === '\r' && input[i + 1] === '\n') i++;
            row.push(cell); cell = '';
            if (row.some(value => value.trim() !== '')) rows.push(row);
            row = [];
        } else {
            cell += ch;
        }
    }
    if (cell !== '' || row.length > 0) {
        row.push(cell);
        if (row.some(value => value.trim() !== '')) rows.push(row);
    }
    return rows;
}

type CsvField = 'company' | 'role' | 'location' | 'status' | 'dateAdded' | 'dateApplied' | 'link' | 'notes'
    | 'nextStep' | 'nextStepDate' | 'priority' | 'resumeVersion' | 'compensation' | 'contact' | 'archived';

const HEADER_MAP: Record<string, CsvField> = {
    company: 'company', 'company name': 'company', employer: 'company',
    role: 'role', title: 'role', position: 'role', 'job title': 'role',
    location: 'location', city: 'location', places: 'location',
    status: 'status', stage: 'status',
    'date added': 'dateAdded', dateadded: 'dateAdded', added: 'dateAdded', 'saved date': 'dateAdded',
    'date applied': 'dateApplied', dateapplied: 'dateApplied', applied: 'dateApplied', 'applied date': 'dateApplied',
    link: 'link', url: 'link', 'job link': 'link', 'job url': 'link',
    notes: 'notes', note: 'notes', comments: 'notes',
    'next step': 'nextStep', nextstep: 'nextStep', 'next action': 'nextStep',
    'next step date': 'nextStepDate', nextstepdate: 'nextStepDate', deadline: 'nextStepDate', 'follow up date': 'nextStepDate',
    priority: 'priority', rating: 'priority', excitement: 'priority',
    resume: 'resumeVersion', 'resume version': 'resumeVersion', resumeversion: 'resumeVersion', 'resume used': 'resumeVersion',
    compensation: 'compensation', salary: 'compensation', pay: 'compensation',
    contact: 'contact', 'contact name': 'contact', recruiter: 'contact', referral: 'contact',
    archived: 'archived', archive: 'archived',
};

function normalizeHeader(value: string): string {
    return value.trim().toLowerCase().replace(/[_-]+/g, ' ').replace(/\s+/g, ' ');
}

function normalizeDate(value: string): string {
    const trimmed = value.trim();
    if (!trimmed) return '';
    // YYYY-MM-DD already matches the storage format.
    if (/^\d{4}-\d{2}-\d{2}/.test(trimmed)) return trimmed;
    const date = new Date(trimmed);
    return Number.isNaN(date.getTime()) ? '' : date.toISOString();
}

function normalizePriority(value: string): number | undefined {
    const trimmed = value.trim().toLowerCase();
    if (!trimmed) return undefined;
    if (trimmed === 'high' || trimmed === '1' || trimmed === 'p1') return 1;
    if (trimmed === 'medium' || trimmed === '2' || trimmed === 'p2') return 2;
    if (trimmed === 'low' || trimmed === '3' || trimmed === 'p3') return 3;
    const num = Number(trimmed);
    return Number.isFinite(num) && num >= 1 && num <= 3 ? Math.round(num) : undefined;
}

export interface ImportedCsvJob {
    company: string;
    role: string;
    location: string;
    status: JobStatus;
    dateAdded?: string;
    dateApplied?: string;
    link?: string;
    notes?: string;
    nextStep?: string;
    nextStepDate?: string;
    priority?: number;
    resumeVersion?: string;
    compensation?: string;
    contact?: string;
    archived?: boolean;
}

export function parseTrackerCsv(text: string): { jobs: ImportedCsvJob[]; skipped: number; error?: string } {
    const rows = parseCsv(text);
    if (rows.length === 0) return { jobs: [], skipped: 0, error: 'The CSV file is empty.' };
    if (rows.length === 1) return { jobs: [], skipped: 0, error: 'The CSV file has no data rows.' };

    const headers = rows[0].map(normalizeHeader);
    const fields = headers.map(header => HEADER_MAP[header]);
    const companyIndex = fields.indexOf('company');
    const roleIndex = fields.indexOf('role');
    if (companyIndex < 0 || roleIndex < 0) {
        return { jobs: [], skipped: 0, error: 'CSV needs Company and Role columns (exported SearchTern CSV works as-is).' };
    }

    const jobs: ImportedCsvJob[] = [];
    let skipped = 0;
    for (const cells of rows.slice(1)) {
        const get = (field: CsvField) => {
            const index = fields.indexOf(field);
            return index >= 0 ? (cells[index] ?? '').trim() : '';
        };
        const company = get('company');
        const role = get('role');
        if (!company || !role) { skipped += 1; continue; }
        const rawStatus = get('status');
        const status = normalizeStatus(rawStatus || 'Saved');
        const dateAdded = normalizeDate(get('dateAdded')) || new Date().toISOString();
        const dateApplied = normalizeDate(get('dateApplied'));
        const archivedValue = get('archived').toLowerCase();
        jobs.push({
            company,
            role,
            location: get('location'),
            status,
            dateAdded,
            dateApplied: dateApplied || undefined,
            link: get('link') || undefined,
            notes: get('notes') || undefined,
            nextStep: get('nextStep') || undefined,
            nextStepDate: normalizeDate(get('nextStepDate')).slice(0, 10) || undefined,
            priority: normalizePriority(get('priority')),
            resumeVersion: get('resumeVersion') || undefined,
            compensation: get('compensation') || undefined,
            contact: get('contact') || undefined,
            archived: ['yes', 'true', '1', 'y'].includes(archivedValue) || undefined,
        });
    }
    return { jobs, skipped };
}
