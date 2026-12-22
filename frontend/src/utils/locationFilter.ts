import { COUNTRIES } from './countries'

export interface ParsedLocation {
  countries: string[]
  states: string[]
}

export const US_STATES: Record<string, string> = {
  AL: 'Alabama', AK: 'Alaska', AZ: 'Arizona', AR: 'Arkansas', CA: 'California',
  CO: 'Colorado', CT: 'Connecticut', DE: 'Delaware', FL: 'Florida', GA: 'Georgia',
  HI: 'Hawaii', ID: 'Idaho', IL: 'Illinois', IN: 'Indiana', IA: 'Iowa',
  KS: 'Kansas', KY: 'Kentucky', LA: 'Louisiana', ME: 'Maine', MD: 'Maryland',
  MA: 'Massachusetts', MI: 'Michigan', MN: 'Minnesota', MS: 'Mississippi', MO: 'Missouri',
  MT: 'Montana', NE: 'Nebraska', NV: 'Nevada', NH: 'New Hampshire', NJ: 'New Jersey',
  NM: 'New Mexico', NY: 'New York', NC: 'North Carolina', ND: 'North Dakota', OH: 'Ohio',
  OK: 'Oklahoma', OR: 'Oregon', PA: 'Pennsylvania', RI: 'Rhode Island', SC: 'South Carolina',
  SD: 'South Dakota', TN: 'Tennessee', TX: 'Texas', UT: 'Utah', VT: 'Vermont',
  VA: 'Virginia', WA: 'Washington', WV: 'West Virginia', WI: 'Wisconsin', WY: 'Wyoming',
  DC: 'District of Columbia',
}

const NAME_TO_CODE = new Map(Object.entries(US_STATES).map(([name, code]) => [name, code]))

// City hints keep ambiguous city-only listings useful without guessing a country
// for unknown strings. Country names, codes and aliases come from the full ISO
// list, so every country can be detected and filtered.
const CITY_HINTS: Record<string, string[]> = {
  US: ['new york', 'nyc', 'san francisco', 'sf', 'la', 'los angeles', 'seattle', 'boston', 'austin', 'chicago', 'washington', 'washington dc', 'atlanta', 'dallas', 'houston', 'miami', 'denver', 'phoenix', 'silicon valley', 'palo alto', 'mountain view', 'cupertino', 'redmond', 'bellevue', 'cambridge', 'irvine', 'san diego', 'philadelphia', 'pittsburgh', 'minneapolis', 'detroit', 'orlando', 'tampa', 'raleigh', 'durham', 'charlotte', 'nashville', 'salt lake city'],
  GB: ['london', 'edinburgh', 'manchester', 'birmingham', 'cambridge', 'oxford'],
  CA: ['toronto', 'vancouver', 'montreal', 'ottawa', 'calgary', 'ontario', 'quebec', 'waterloo'],
  DE: ['berlin', 'munich', 'hamburg', 'stuttgart', 'frankfurt'],
  IN: ['bangalore', 'bengaluru', 'hyderabad', 'mumbai', 'pune', 'chennai', 'gurgaon', 'noida', 'delhi'],
  SG: ['singapore'],
  FR: ['paris', 'lyon'],
  NL: ['amsterdam', 'rotterdam', 'eindhoven'],
  CH: ['zurich', 'geneva', 'basel'],
  IE: ['dublin', 'cork'],
  AU: ['sydney', 'melbourne', 'canberra', 'perth', 'brisbane'],
  JP: ['tokyo', 'osaka', 'kyoto'],
  MX: ['mexico city', 'guadalajara', 'monterrey'],
  CN: ['beijing', 'shanghai', 'shenzhen', 'hangzhou', 'guangzhou'],
  AE: ['dubai', 'abu dhabi'],
  BR: ['sao paulo', 'são paulo', 'rio de janeiro'],
  ES: ['madrid', 'barcelona'],
  IT: ['milan', 'rome'],
  PL: ['warsaw', 'krakow', 'wroclaw'],
  SE: ['stockholm', 'gothenburg'],
  KR: ['seoul'],
  IL: ['tel aviv', 'jerusalem'],
  NG: ['lagos', 'abuja'],
  KE: ['nairobi'],
  ZA: ['cape town', 'johannesburg'],
}

const KEYWORDS: Array<[string, string[]]> = [
  ['Remote', ['remote']],
  ...COUNTRIES.map((country): [string, string[]] => [
    country.name,
    [country.name, country.code, ...country.aliases, ...(CITY_HINTS[country.code] ?? [])],
  ]),
]

const COUNTRY_TOKENS = new Set<string>(
  ['remote', ...COUNTRIES.flatMap(c => [c.name, c.code, ...c.aliases])].map(s => s.toLowerCase())
)

function isCountryToken(tok: string): boolean {
  return COUNTRY_TOKENS.has(tok.trim().toLowerCase())
}

function stateCode(tok: string): string | null {
  return US_STATES[tok] ? tok : (NAME_TO_CODE.get(tok) ?? null)
}

export function splitCommaLocations(location: string): string[] {
  const tokens = location.split(',').map(t => t.trim()).filter(Boolean)
  const groups: string[] = []
  let cur: string[] = []
  for (let i = 0; i < tokens.length; i++) {
    const tok = tokens[i]
    const next = tokens[i + 1] ?? ''
    cur.push(tok)
    const code = stateCode(tok)
    const continues =
      isCountryToken(next) ||
      (code !== null && code === stateCode(next))
    if (isCountryToken(tok) || !next || (code !== null && !continues)) {
      groups.push(cur.join(', '))
      cur = []
    }
  }
  if (cur.length) groups.push(cur.join(', '))
  return groups
}

export function trimLocations(location: string): string {
  let parts = location.split(/[;|]/).map(s => s.trim()).filter(Boolean)
  if (parts.length <= 3) parts = splitCommaLocations(location)
  if (parts.length <= 3) return location
  return parts.slice(0, 3).join('; ') + '...'
}

const STATE_NAME_TO_ABBR: Record<string, string> = Object.fromEntries(
  Object.entries(US_STATES).map(([abbr, name]) => [name.toLowerCase(), abbr])
)

const CITY_TO_STATE: Record<string, string> = {
  nyc: 'NY', 'new york': 'NY', sf: 'CA', 'san francisco': 'CA', la: 'CA', 'los angeles': 'CA',
  philly: 'PA', 'washington dc': 'DC', 'washington d.c.': 'DC', 'st louis': 'MO',
  'new orleans': 'LA', 'silicon valley': 'CA',
}

interface TrieNode {
  children: Map<number, TrieNode>
  countries: number[]
}

function newTrieNode(): TrieNode {
  return { children: new Map(), countries: [] }
}

const KEYWORD_TRIE = newTrieNode()
const KEYWORD_HIT = new Uint8Array(KEYWORDS.length)

for (let countryIndex = 0; countryIndex < KEYWORDS.length; countryIndex++) {
  for (const rawKeyword of KEYWORDS[countryIndex][1]) {
    const keyword = rawKeyword.toLowerCase()
    if (!keyword) continue
    let node = KEYWORD_TRIE
    for (let i = 0; i < keyword.length; i++) {
      const code = keyword.charCodeAt(i)
      let next = node.children.get(code)
      if (!next) {
        next = newTrieNode()
        node.children.set(code, next)
      }
      node = next
    }
    if (!node.countries.includes(countryIndex)) node.countries.push(countryIndex)
  }
}

// Same boundary semantics as the old `(?<![a-z0-9])kw(?![a-z0-9])` regexes on
// lowercased text; non-ASCII chars are boundaries, matching the old behavior.
const isAsciiAlnum = (code: number) =>
  (code >= 48 && code <= 57) || (code >= 97 && code <= 122)

function detectCountries(lower: string): string[] {
  const hits: number[] = []
  const length = lower.length
  for (let i = 0; i < length; i++) {
    if (i > 0 && isAsciiAlnum(lower.charCodeAt(i - 1))) continue
    let node: TrieNode | undefined = KEYWORD_TRIE
    for (let j = i; j < length; j++) {
      node = node.children.get(lower.charCodeAt(j))
      if (!node) break
      const end = j + 1
      if (node.countries.length && (end === length || !isAsciiAlnum(lower.charCodeAt(end)))) {
        for (const countryIndex of node.countries) {
          if (!KEYWORD_HIT[countryIndex]) {
            KEYWORD_HIT[countryIndex] = 1
            hits.push(countryIndex)
          }
        }
      }
    }
  }
  hits.sort((a, b) => a - b)
  const found = hits.map(countryIndex => KEYWORDS[countryIndex][0])
  for (const countryIndex of hits) KEYWORD_HIT[countryIndex] = 0
  return found
}

export function parseLocation(location: string): ParsedLocation {
  const raw = location || ''
  const lower = raw.toLowerCase()

  const countries = detectCountries(lower)
  const states = new Set<string>()

  const tokens = lower.split(/[;,\n/-]/).map(t => t.trim()).filter(Boolean)
  for (const token of tokens) {
    if (token.length === 2 && US_STATES[token.toUpperCase()]) {
      states.add(token.toUpperCase())
      continue
    }
    if (STATE_NAME_TO_ABBR[token]) {
      states.add(STATE_NAME_TO_ABBR[token])
      continue
    }
    if (CITY_TO_STATE[token]) {
      states.add(CITY_TO_STATE[token])
    }
  }

  if (states.has('NM') && /new mexico/.test(lower)) {
    const i = countries.indexOf('Mexico')
    if (i >= 0) countries.splice(i, 1)
  }

  if (states.size > 0 && !countries.includes('United States')) {
    countries.push('United States')
  }

  return { countries, states: [...states] }
}
