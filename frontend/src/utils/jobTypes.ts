export type JobTypeKey =
  | 'internship'
  | 'newgrad'
  | 'fulltime'
  | 'parttime'
  | 'contract'
  | 'temporary'
  | 'other'

export const JOB_TYPE_OPTIONS: { key: JobTypeKey; label: string }[] = [
  { key: 'internship', label: 'Internship' },
  { key: 'newgrad', label: 'New Grad' },
  { key: 'fulltime', label: 'Full-time' },
  { key: 'parttime', label: 'Part-time' },
  { key: 'contract', label: 'Contract' },
  { key: 'temporary', label: 'Temporary' },
  { key: 'other', label: 'Other' },
]

const LABELS: Record<JobTypeKey, string> = Object.fromEntries(
  JOB_TYPE_OPTIONS.map(option => [option.key, option.label])
) as Record<JobTypeKey, string>

export function normalizeJobType(value?: string): JobTypeKey {
  const raw = (value ?? '').trim().toLowerCase()
  const compact = raw.replace(/[\s_-]+/g, '')
  if (compact === 'intern' || compact === 'interns' || compact === 'internships' || compact === 'internship') return 'internship'
  if (compact === 'newgrad' || compact === 'graduate') return 'newgrad'
  if (compact === 'fulltime') return 'fulltime'
  if (compact === 'parttime') return 'parttime'
  if (compact === 'contract' || compact === 'contractor' || compact === 'contracts') return 'contract'
  if (compact === 'temporary' || compact === 'temp' || compact === 'temps') return 'temporary'
  return 'other'
}

export function jobTypeLabel(value?: string): string {
  return LABELS[normalizeJobType(value)]
}

export function jsonLdEmploymentType(value?: string): string | undefined {
  switch (normalizeJobType(value)) {
    case 'internship': return 'INTERN'
    case 'newgrad':
    case 'fulltime': return 'FULL_TIME'
    case 'parttime': return 'PART_TIME'
    case 'contract': return 'CONTRACTOR'
    case 'temporary': return 'TEMPORARY'
    default: return undefined
  }
}

export function defaultTypeFilters(): Record<JobTypeKey, boolean> {
  return Object.fromEntries(JOB_TYPE_OPTIONS.map(option => [option.key, true])) as Record<JobTypeKey, boolean>
}
