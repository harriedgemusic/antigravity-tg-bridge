export const TELEGRAM_TOKEN_RE = /^\d{6,}:[A-Za-z0-9_-]{30,}$/
const TELEGRAM_TOKEN_GLOBAL_RE = /\b\d{6,}:[A-Za-z0-9_-]{30,}\b/g
const GITHUB_TOKEN_GLOBAL_RE = /\bgh[pousr]_[A-Za-z0-9]{20,}\b/g
const FORUM_LINK_RE = /t\.me\/c\/(\d+)(?:\/\d+)?/

export function isValidBotToken(token: string): boolean {
  return TELEGRAM_TOKEN_RE.test(token.trim())
}

export function maskSecret(value: string): string {
  const clean = value.trim()
  if (!clean) return ''
  if (clean.length <= 6) return '••••••'
  return `••••${clean.slice(-4)}`
}

export function scrubSecrets(text: string, knownSecrets: ReadonlyArray<string | undefined>): string {
  let out = text
  for (const secret of knownSecrets) {
    if (secret && secret.length >= 6 && out.includes(secret)) {
      out = out.split(secret).join('[REDACTED]')
    }
  }
  out = out.replace(TELEGRAM_TOKEN_GLOBAL_RE, '[REDACTED]')
  out = out.replace(GITHUB_TOKEN_GLOBAL_RE, '[REDACTED]')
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
