export const TELEGRAM_TOKEN_RE = /^\d{6,}:[A-Za-z0-9_-]{30,}$/
const TELEGRAM_TOKEN_GLOBAL_RE =
  /(?:(?<=\bbot)|(?<![A-Za-z0-9_]))\d{6,}:[A-Za-z0-9_-]{30,}(?![A-Za-z0-9_-])/g
const GITHUB_TOKEN_GLOBAL_RE = /\bgh[pousr]_[A-Za-z0-9]{20,}\b/g
const FORUM_LINK_RE = /t\.me\/c\/(\d+)(?:\/\d+)?/
const HOST_FORBIDDEN_RE = /[/?#@\s\u0000-\u001f\u007f]/
const IPV4_OCTET_RE = /^(?:0|[1-9]\d{0,2})$/
const HOST_LABEL_RE = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$/
const HEXTET_RE = /^[0-9A-Fa-f]{1,4}$/

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

function isValidIPv4(addr: string): boolean {
  const parts = addr.split('.')
  if (parts.length !== 4) return false
  for (const part of parts) {
    if (!IPV4_OCTET_RE.test(part)) return false
    const n = Number(part)
    if (n < 0 || n > 255) return false
  }
  return true
}

function isValidIPv6(addr: string): boolean {
  if (!addr || !/^[0-9A-Fa-f:.]+$/.test(addr)) return false
  let main = addr
  let ipv4Groups = 0
  const lastColon = addr.lastIndexOf(':')
  if (addr.includes('.')) {
    if (lastColon === -1) return false
    const tail = addr.slice(lastColon + 1)
    if (!isValidIPv4(tail)) return false
    ipv4Groups = 2
    main = addr.slice(0, lastColon + 1)
    if (main.endsWith(':') && !main.endsWith('::')) {
      main = main.slice(0, -1)
    }
  }
  const halves = main.split('::')
  if (halves.length > 2) return false
  const parseGroups = (segment: string): number | null => {
    if (!segment) return 0
    const groups = segment.split(':')
    for (const g of groups) {
      if (!HEXTET_RE.test(g)) return null
    }
    return groups.length
  }
  const left = parseGroups(halves[0] ?? '')
  if (left === null) return false
  if (halves.length === 2) {
    const right = parseGroups(halves[1] ?? '')
    if (right === null) return false
    return left + right + ipv4Groups < 8
  }
  return left + ipv4Groups === 8
}

export function isValidHostOrIp(host: string): boolean {
  if (typeof host !== 'string' || !host || HOST_FORBIDDEN_RE.test(host)) {
    return false
  }
  if (host.includes('[') || host.includes(']')) {
    if (!host.startsWith('[') || !host.endsWith(']')) return false
    return isValidIPv6(host.slice(1, -1))
  }
  if (host.includes(':')) {
    return isValidIPv6(host)
  }
  if (/^[\d.]+$/.test(host)) {
    return isValidIPv4(host)
  }
  if (host.length > 253) return false
  const labels = host.split('.')
  for (const label of labels) {
    if (!HOST_LABEL_RE.test(label)) return false
  }
  const last = labels[labels.length - 1]
  if (!last || /^\d+$/.test(last)) return false
  return true
}

export function isValidBotToken(token: string): boolean {
  return TELEGRAM_TOKEN_RE.test(token.trim())
}

export function maskSecret(value: string): string {
  const clean = value.trim()
  if (!clean) return ''
  if (clean.length <= 6) return '••••••'
  return `••••${clean.slice(-4)}`
}

export function scrubSecrets(
  text: string,
  knownSecrets: ReadonlyArray<string | undefined>,
  sensitiveIds?: ReadonlyArray<string | undefined>,
): string {
  let out = text
  for (const secret of knownSecrets) {
    if (secret && secret.length >= 6 && out.includes(secret)) {
      out = out.split(secret).join('[REDACTED]')
    }
  }
  out = out.replace(TELEGRAM_TOKEN_GLOBAL_RE, '[REDACTED]')
  out = out.replace(GITHUB_TOKEN_GLOBAL_RE, '[REDACTED]')
  if (sensitiveIds && sensitiveIds.length > 0) {
    const ids = Array.from(
      new Set(
        sensitiveIds
          .map((id) => (typeof id === 'string' ? id.trim() : ''))
          .filter((id) => /^-?\d+$/.test(id) && id.replace(/^-/, '').length >= 5),
      ),
    ).sort((a, b) => b.length - a.length)
    if (ids.length > 0) {
      const idRe = new RegExp(`(?<!\\d)(?:${ids.map(escapeRegExp).join('|')})(?!\\d)`, 'g')
      out = out.replace(idRe, '[REDACTED]')
    }
  }
  return out
}

export function parseAllowedUserIds(raw: string): { value: string; invalid: string[] } {
  const valid: string[] = []
  const invalid: string[] = []
  const seen = new Set<string>()
  for (const part of raw.split(/[,\s]+/)) {
    const trimmed = part.trim()
    if (!trimmed) continue
    if (/^\d+$/.test(trimmed)) {
      if (!seen.has(trimmed)) {
        seen.add(trimmed)
        valid.push(trimmed)
      }
    } else {
      invalid.push(trimmed)
    }
  }
  return { value: valid.join(','), invalid }
}

export function normalizeForumChatId(raw: string): { value: string; valid: boolean } {
  const s = raw.trim()
  if (!s) return { value: '', valid: true }
  const match = FORUM_LINK_RE.exec(s)
  if (match && match[1]) {
    return { value: `-100${match[1]}`, valid: true }
  }
  if (/^-?\d+$/.test(s)) {
    return { value: s, valid: true }
  }
  return { value: s, valid: false }
}

export function isLoopbackHost(host: string): boolean {
  const h = host.trim().toLowerCase()
  return h === 'localhost' || h === '127.0.0.1' || h === '::1' || h === '[::1]'
}

export function parseDotEnv(content: string): Record<string, string> {
  const out: Record<string, string> = {}
  for (const rawLine of content.split(/\r?\n/)) {
    const line = rawLine.trim()
    if (!line || line.startsWith('#')) continue
    const idx = line.indexOf('=')
    if (idx <= 0) continue
    const key = line.slice(0, idx).trim().replace(/^export\s+/, '')
    let val = line.slice(idx + 1).trim()
    if (
      (val.startsWith('"') && val.endsWith('"') && val.length >= 2) ||
      (val.startsWith("'") && val.endsWith("'") && val.length >= 2)
    ) {
      val = val.slice(1, -1)
    }
    if (key) {
      out[key] = val
    }
  }
  return out
}

export function createNonce(): string {
  const chars = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789'
  const buf = new Uint8Array(32)
  crypto.getRandomValues(buf)
  let out = ''
  for (const b of buf) {
    out += chars[b % chars.length]
  }
  return out
}

export function isProcessAlive(pid: number): boolean {
  if (!Number.isInteger(pid) || pid <= 0) return false
  try {
    process.kill(pid, 0)
    return true
  } catch (err: unknown) {
    const code = (err as NodeJS.ErrnoException | null)?.code
    return code === 'EPERM'
  }
}

export function isValidHookPort(port: number): boolean {
  return Number.isInteger(port) && port >= 1 && port <= 65535
}
