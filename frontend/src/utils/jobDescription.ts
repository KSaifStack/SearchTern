// Heuristic structuring of scraped job descriptions into quick-glance sections.
// This is NOT summarization — it reorganizes existing text under detected
// section headers (and a money-pattern fallback for compensation). Most
// legacy rows were scraped before the backend preserved line breaks, so
// everything arrives as one run-on paragraph; splitting on header phrases
// still works regardless of whitespace, which is why that's the signal used
// here instead of relying on bullets/newlines.

type Category = 'responsibilities' | 'qualifications' | 'compensation'

interface HeaderPattern {
  category: Category
  regex: RegExp
}

const HEADER_PATTERNS: HeaderPattern[] = [
  {
    category: 'responsibilities',
    regex: /\b(key responsibilities|responsibilities|what you(?:'|’)ll do|what you will do|duties and responsibilities|day-to-day responsibilities)\s*:?/gi,
  },
  {
    category: 'qualifications',
    regex: /\b(required qualifications|preferred qualifications|minimum qualifications|basic qualifications|qualifications|requirements|required skills|what we(?:'|’)re looking for|who you are)\s*:?/gi,
  },
  {
    category: 'compensation',
    regex: /\b(compensation|salary range|pay range|base salary|base pay|hourly rate|salary)\s*:?/gi,
  },
]

const MONEY_RE = /\$\s?\d[\d,]*(?:\.\d+)?\s?k?(?:\s?-\s?\$?\s?\d[\d,]*(?:\.\d+)?\s?k?)?(?:\s?\/?\s?(?:yr|year|hr|hour|annually))?/gi

export interface DescriptionSection {
  label: string
  items: string[]
}

function clampItem(raw: string, max = 220): string {
  let s = raw.replace(/\s+/g, ' ').trim()
  // A trailing dash with nothing after it is a leftover bullet marker from a
  // list that ran off the end of the source text, not real content.
  s = s.replace(/\s*-+\s*$/, '')
  // A header match can land mid-sentence, leaving the kept half starting
  // lowercase (e.g. "...hourly rate" cuts to "is determined..."); capitalize
  // so it still reads as a clean bullet.
  if (s) s = s[0].toUpperCase() + s.slice(1)
  if (s.length <= max) return s
  return s.slice(0, max).replace(/\s+\S*$/, '') + '…'
}

function extractItems(segment: string, max: number): string[] {
  // Some sources already flatten their own bullets to inline "- " markers
  // with no real line break (e.g. "...documentation. - Support monthly..."),
  // which would otherwise block sentence-splitting below since it needs an
  // uppercase letter right after the period, not a hyphen. Turn those back
  // into line breaks so the bullet path below can catch them.
  const trimmed = segment.trim().replace(/(^|[.!?]\s+)-\s+/g, (_m, pre: string) => `${pre}\n- `)
  if (!trimmed) return []

  // Real bullet lines survive only on rows scraped after the backend fix —
  // prefer them when present since they're already well-formed.
  const bulletLines = trimmed
    .split('\n')
    .map(l => l.replace(/^[-*]\s*/, '').trim())
    .filter(Boolean)
  if (bulletLines.length > 1) {
    return bulletLines.slice(0, max).map(l => clampItem(l))
  }

  // Legacy run-on text: fall back to sentence boundaries. A header match can
  // land mid-sentence (e.g. "hourly rate" inside a sentence already under
  // way), leaving a dangling, unpunctuated fragment at the segment's edge —
  // drop those rather than show a bullet that trails off mid-thought.
  const sentences = trimmed
    .replace(/\n+/g, ' ')
    .split(/(?<=[.?!])\s+(?=[A-Z0-9])/)
    .map(s => s.trim())
    .filter(s => s.length >= 12 && /[.?!]$/.test(s))

  return sentences.slice(0, max).map(s => clampItem(s))
}

function dedupe(items: string[]): string[] {
  return Array.from(new Set(items))
}

export function parseJobDescription(raw: string | null | undefined): DescriptionSection[] {
  if (!raw) return []
  const text = raw.replace(/\r\n/g, '\n')

  const matches: { index: number; end: number; category: Category }[] = []
  for (const { category, regex } of HEADER_PATTERNS) {
    regex.lastIndex = 0
    let m: RegExpExecArray | null
    while ((m = regex.exec(text))) {
      matches.push({ index: m.index, end: m.index + m[0].length, category })
    }
  }
  matches.sort((a, b) => a.index - b.index)

  const buckets: Record<'intro' | Category, string[]> = {
    intro: [],
    responsibilities: [],
    qualifications: [],
    compensation: [],
  }

  if (matches.length === 0) {
    buckets.intro = extractItems(text, 4)
  } else {
    const intro = text.slice(0, matches[0].index)
    if (intro.trim()) buckets.intro = extractItems(intro, 3)
    for (let i = 0; i < matches.length; i++) {
      const start = matches[i].end
      const end = i + 1 < matches.length ? matches[i + 1].index : text.length
      buckets[matches[i].category].push(...extractItems(text.slice(start, end), 4))
    }
  }

  if (buckets.compensation.length === 0) {
    const found = dedupe(Array.from(text.matchAll(MONEY_RE)).map(m => m[0].trim()).filter(Boolean))
    if (found.length) buckets.compensation = found.slice(0, 2)
  }

  // A compensation section exists to surface a number — when several
  // candidate sentences were found, keep the ones that actually contain a
  // figure ahead of generic filler like "This is a paid internship."
  const compensation = dedupe(buckets.compensation)
  const withNumbers = compensation.filter(s => /\d/.test(s))
  const rankedCompensation = (withNumbers.length ? withNumbers : compensation).slice(0, 2)

  const sections: DescriptionSection[] = []
  if (buckets.intro.length) sections.push({ label: 'Overview', items: buckets.intro })
  if (buckets.responsibilities.length) sections.push({ label: "What you'll do", items: dedupe(buckets.responsibilities).slice(0, 4) })
  if (buckets.qualifications.length) sections.push({ label: 'Qualifications', items: dedupe(buckets.qualifications).slice(0, 4) })
  if (rankedCompensation.length) sections.push({ label: 'Compensation', items: rankedCompensation })
  return sections
}

// ── Readable description blocks for the job overview page ──────────────────
// Feed descriptions arrive as one flattened line: bullets, markdown emphasis,
// section labels and paragraphs all run together. Rebuild headings, lists and
// paragraphs without dropping any text.

export type DescriptionBlock =
  | { type: 'heading'; text: string }
  | { type: 'paragraph'; text: string }
  | { type: 'list'; items: string[] }

const HEADING_LABELS = [
  'about us', 'about you', 'about the role', 'about the company', 'about the team',
  'about the position', 'about the job', 'about the opportunity', 'about the internship',
  'about this role', 'about the program', 'about the organisation', 'about the organization',
  'who we are', 'who we are and what we stand for', 'who you are',
  'role overview', 'role summary', 'role description', 'the role', 'the opportunity',
  'position summary', 'position overview', 'position responsibilities', 'position description',
  'job description', 'job summary', 'job overview', 'job responsibilities', 'job purpose',
  'company description', 'company overview', 'company profile', 'company summary',
  'responsibilities', 'key responsibilities', 'main responsibilities', 'your responsibilities',
  'primary responsibilities', 'responsibilities will include', 'responsibilities include',
  'duties', 'duties and responsibilities', 'essential functions', 'essential duties',
  'essential duties and responsibilities', 'your role',
  "what you'll do", 'what you will do', 'what will you do', "what you'll be doing",
  "what you'll be working on", "what challenges you'll be solving",
  'what you bring', "what you'll bring", 'what you need', "what you'll need",
  'what you will need to succeed', "what you'll need to succeed", 'what you need to succeed',
  "what we're looking for", 'what we offer', "what you'll get", 'what you get',
  'qualifications', 'basic qualifications', 'minimum qualifications', 'required qualifications',
  'preferred qualifications', 'desired qualifications', 'requirements', 'minimum requirements',
  'preferred requirements', 'required skills', 'skills', 'skills required', 'skills needed',
  'skills and abilities', 'skills and experience', 'your skills and experience',
  'nice to have', 'preferred skills', 'preferred experience', 'benefits', 'perks',
  'perks and benefits', 'your perks and benefits', 'compensation', 'compensation details',
  'salary range', 'working arrangements', 'working arrangement', 'work location',
  'working location', 'working hours', 'weekly working hours', 'how to apply',
  'application deadline', 'application process', 'summary', 'overview', 'description',
  'additional information', 'other requirements', 'the role at a glance',
  'the typical pay range for this role is',
]

const SORTED_HEADING_LABELS = [...HEADING_LABELS].sort((a, b) => b.length - a.length)

// Sections whose prose is really a list of duties or requirements; when no
// bullet markers survived, split the sentences into bullets instead.
const LIST_SECTIONS = /^(?:key |main |your |primary |position )?(?:responsibilities|duties|essential functions|essential duties)|what you(?:'|’)ll do|what you will do|qualifications|requirements|required skills|required requirements|preferred requirements|skills|nice to have|preferred skills|benefits|perks|what we offer|what you(?:'|’)ll get/i

const ABBREVIATION_RE = /(?:\b(?:Mr|Mrs|Ms|Dr|Jr|Sr|St|vs|etc|Inc|Ltd|Co|Corp|Dept|Univ|approx|e\.g|i\.e|U\.S|U\.K|a\.m|p\.m))\.$/i

const NAMED_ENTITIES: Record<string, string> = {
  amp: '&', lt: '<', gt: '>', quot: '"', apos: "'", nbsp: ' ', mdash: '—',
  ndash: '–', rsquo: '’', lsquo: '‘', rdquo: '”', ldquo: '“', hellip: '…',
  bull: '•', middot: '·', copy: '©', reg: '®', trade: '™',
}

function decodeEntities(text: string): string {
  return text.replace(/&(#x[0-9a-f]+|#\d+|[a-z]+);/gi, (match, code: string) => {
    if (code[0] === '#') {
      const hex = code[1].toLowerCase() === 'x'
      const value = parseInt(code.slice(hex ? 2 : 1), hex ? 16 : 10)
      return Number.isFinite(value) && value > 0 && value < 0x110000 ? String.fromCodePoint(value) : match
    }
    return NAMED_ENTITIES[code.toLowerCase()] ?? match
  })
}

function cleanDescription(raw: string): string {
  let text = raw.replace(/\r\n?/g, '\n').replace(/\u00a0/g, ' ')
  text = decodeEntities(text)
  // Stray HTML tags from a few sources; real punctuation like "<3" or "a < b" stays.
  text = text.replace(/<\/?[a-z][^>]*>/gi, ' ')
  // Markdown emphasis and links.
  text = text.replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
  text = text.replace(/\\([*_])/g, '$1')
  text = text.replace(/\*\*([^*]+)\*\*/g, '$1').replace(/__([^_]+)__/g, '$1')
  text = text.replace(/\*\*|__/g, '')
  // "JD: What you bring" → let "What you bring" stand as its own section.
  text = text.replace(/(^|[.!?]\s+)JD\s*:\s*/gi, '$1\n')
  // Markdown headings become line breaks.
  text = text.replace(/\s*#{1,6}\s+/g, '\n')
  // Inline bullet glyphs become real bullet lines.
  text = text.replace(/[•▪◦‣●·]/g, '\n• ')
  // Inline dash bullets after a sentence ("...documentation. - Support ...").
  text = text.replace(/([.!?;:])\s+[-–—]\s+(?=[A-Z0-9])/g, '$1\n- ')
  // Inline markdown asterisk bullets ("...deadline; * Good ...").
  text = text.replace(/\s+\*\s+(?=[A-Z0-9])/g, '\n* ')
  return text
}

function normalizeLine(line: string): string {
  return line.replace(/[ \t]+/g, ' ').trim()
}

// Returns the heading label at `pos`, or null. Labels only count when followed
// by the end of the text, a colon, or a capitalized/digit start so a sentence
// like "the role is based in..." is not split.
function headingAt(text: string, pos: number): string | null {
  const rest = text.slice(pos)
  const lower = rest.toLowerCase().replace(/[’‘´]/g, "'")
  for (const label of SORTED_HEADING_LABELS) {
    if (!lower.startsWith(label)) continue
    const after = rest.slice(label.length)
    if (after === '' || after[0] === ':') return rest.slice(0, label.length)
    if (/^\s+[^a-z]/.test(after)) return rest.slice(0, label.length)
  }
  // Company-name sections: "About BeeX", "Your role at Dollar Tree".
  const named = /^(?:About\s+[A-Z][\w&.'’-]*|Your\s+[Rr]ole\s+at\s+[A-Z][\w&.'’-]*(?:\s+[A-Z][\w&.'’-]*){0,2})/.exec(rest)
  if (named) {
    const after = rest.slice(named[0].length)
    if (after === '' || after[0] === ':' || /^\s+[^a-z]/.test(after)) return named[0]
  }
  return null
}

function isAllCapsHeading(text: string): boolean {
  if (text.length < 3 || text.length > 50 || text.split(' ').length > 6) return false
  if (/[a-z]/.test(text) || !/[A-Z]{2}/.test(text)) return false
  return !/[.!?,;:]$/.test(text)
}

function splitSentences(text: string): string[] {
  const pieces = text.split(/(?<=[.!?])\s+(?=[A-Z0-9("'“‘])/)
  const out: string[] = []
  for (const raw of pieces) {
    const piece = normalizeLine(raw)
    if (!piece) continue
    const prev = out[out.length - 1]
    // Keep abbreviations and very short lead-ins attached to the next sentence.
    if (prev !== undefined && (ABBREVIATION_RE.test(prev) || prev.length < 20)) {
      out[out.length - 1] = `${prev} ${piece}`
    } else {
      out.push(piece)
    }
  }
  return out
}

function groupParagraphs(sentences: string[], maxSentences = 3, maxChars = 480): string[] {
  const paragraphs: string[] = []
  let current = ''
  let count = 0
  for (const sentence of sentences) {
    if (current && (count >= maxSentences || current.length + sentence.length > maxChars)) {
      paragraphs.push(current)
      current = ''
      count = 0
    }
    current = current ? `${current} ${sentence}` : sentence
    count += 1
  }
  if (current) paragraphs.push(current)
  return paragraphs
}

export function formatJobDescription(raw: string | null | undefined): DescriptionBlock[] {
  if (!raw || !raw.trim()) return []
  const text = cleanDescription(raw)
  const blocks: DescriptionBlock[] = []
  let listItems: string[] = []
  let listableSection = false

  const pushList = (item: string) => {
    const clean = normalizeLine(item)
    if (clean) listItems.push(clean)
  }
  const flushList = () => {
    if (listItems.length) {
      blocks.push({ type: 'list', items: listItems })
      listItems = []
    }
  }
  const pushHeading = (label: string) => {
    flushList()
    const clean = normalizeLine(label)
    const last = blocks[blocks.length - 1]
    if (last && last.type === 'heading' && last.text.toLowerCase() === clean.toLowerCase()) return
    blocks.push({ type: 'heading', text: clean })
    listableSection = LIST_SECTIONS.test(clean.replace(/[’‘´]/g, "'"))
  }
  const pushContent = (content: string, explicitBullet: boolean) => {
    const clean = normalizeLine(content)
    if (!clean) return
    if (explicitBullet) {
      pushList(clean)
      return
    }
    const sentences = splitSentences(clean)
    if (listableSection && sentences.length) {
      sentences.forEach(pushList)
      return
    }
    for (const paragraph of groupParagraphs(sentences)) {
      flushList()
      blocks.push({ type: 'paragraph', text: paragraph })
    }
  }

  // Drop the colon and decoration (emoji) that can sit right after a heading.
  const stripHeadingTail = (text: string) =>
    text
      .replace(/^\s*:?\s*/, '')
      .replace(/^[\p{Extended_Pictographic}\u{1F3FB}-\u{1F3FF}]+\s*/u, '')

  // Split one line into text chunks around headings that follow a sentence or
  // start the line, then feed each chunk in order.
  const handleChunk = (chunk: string, explicitBullet: boolean) => {
    let rest = normalizeLine(chunk)
    let bullet = explicitBullet
    while (rest) {
      const head = headingAt(rest, 0)
      if (head) {
        pushHeading(head)
        rest = stripHeadingTail(rest.slice(head.length))
        bullet = false
        continue
      }
      // Look for a heading later in the line, right after sentence punctuation.
      let split: { index: number; label: string } | null = null
      const boundary = /[.!?;]["'”’)]?\s+/g
      let match: RegExpExecArray | null
      while ((match = boundary.exec(rest))) {
        const pos = match.index + match[0].length
        const label = headingAt(rest, pos)
        if (label) {
          split = { index: pos, label }
          break
        }
      }
      if (split) {
        const before = rest.slice(0, split.index).trim()
        if (before) pushContent(before, bullet)
        pushHeading(split.label)
        rest = stripHeadingTail(rest.slice(split.index + split.label.length))
        bullet = false
        continue
      }
      if (bullet) {
        if (isAllCapsHeading(rest)) pushHeading(rest)
        else pushList(rest)
      } else if (isAllCapsHeading(rest)) {
        pushHeading(rest)
      } else {
        pushContent(rest, false)
      }
      break
    }
  }

  for (const line of text.split('\n')) {
    const normalized = normalizeLine(line)
    if (!normalized) continue
    const bulletMatch = /^(?:[-*•▪◦‣●–—])\s+(.+)$/.exec(normalized)
    if (bulletMatch) handleChunk(bulletMatch[1], true)
    else handleChunk(normalized, false)
  }
  flushList()
  return blocks
}
