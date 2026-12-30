import type { SidebarIncomingMessage, SidebarOutgoingMessage } from '../extension/types'
import { clear, el } from './dom'
import { getStrings } from './i18n'

declare function acquireVsCodeApi(): {
  postMessage(msg: SidebarIncomingMessage): void
}

const vscode = acquireVsCodeApi()
const root = document.getElementById('root') as HTMLElement
let lastStateSnapshot = ''

const VALID_PHASES = new Set([
  'needs_setup',
  'stopped',
  'starting',
  'running',
  'shared',
  'stopping',
  'conflict',
  'error',
])

function isPlainObject(value: unknown): value is Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return false
  const proto = Object.getPrototypeOf(value)
  return proto === Object.prototype || proto === null
}

function isTrustedHostMessage(event: MessageEvent): boolean {
  if (window.parent !== window && event.source !== window.parent) return false
  if (
    event.origin &&
    event.origin !== location.origin &&
    !event.origin.startsWith('vscode-webview://')
  ) {
    return false
  }
  return isPlainObject(event.data) && typeof event.data.type === 'string'
}

function isValidSidebarState(data: unknown): data is SidebarOutgoingMessage {
  if (!isPlainObject(data) || data.type !== 'state') return false
  if (!isPlainObject(data.status)) return false
  if (typeof data.status.phase !== 'string' || !VALID_PHASES.has(data.status.phase)) return false
  if (typeof data.status.message !== 'string' || typeof data.status.role !== 'string') return false
  if (typeof data.hasBotToken !== 'boolean' || typeof data.depsOk !== 'boolean') return false
  if (data.accessibilityTrusted !== null && typeof data.accessibilityTrusted !== 'boolean') {
    return false
  }
  if (data.resolvedLanguage !== 'en' && data.resolvedLanguage !== 'ru') return false
  if (
    data.lastTest !== undefined &&
    (!isPlainObject(data.lastTest) || typeof data.lastTest.ok !== 'boolean')
  ) {
    return false
  }
  return true
}

function dotClass(phase: SidebarOutgoingMessage['status']['phase']): string {
  if (phase === 'running' || phase === 'shared') return 'dot ok'
  if (phase === 'conflict' || phase === 'error') return 'dot err'
  if (phase === 'needs_setup' || phase === 'starting' || phase === 'stopping') return 'dot warn'
  return 'dot'
}

function btn(label: string, onClick: () => void, cls?: string, disabled?: boolean): HTMLButtonElement {
  const b = el('button', { type: 'button', className: cls, textContent: label, disabled })
  b.addEventListener('click', onClick)
  return b
}

function render(state: SidebarOutgoingMessage): void {
  const t = getStrings(state.resolvedLanguage)
  const { status } = state
  const isActive = status.phase === 'running' || status.phase === 'shared' || status.phase === 'starting'
  clear(root)

  const roleText = status.role === 'leader' ? t.roleLeader : status.role === 'follower' ? t.roleFollower : ''
  const metaParts: string[] = []
  if (status.botUsername) metaParts.push(status.botUsername)
  if (roleText) metaParts.push(roleText)
  if (status.pid) metaParts.push(`PID ${status.pid}`)
  else if (status.leaderPid && status.role === 'follower') metaParts.push(`Leader PID ${status.leaderPid}`)

  const card = el('div', { className: 'card' }, [
    el('div', { className: 'status-row' }, [
      el('span', { className: dotClass(status.phase) }),
      el('span', { textContent: t.phaseLabels[status.phase] }),
    ]),
    metaParts.length > 0 ? el('div', { className: 'meta', textContent: metaParts.join(' · ') }) : null,
    el('div', {
      className: 'meta',
      textContent: !state.hasBotToken ? t.sidebarNoToken : status.lastError || status.message,
    }),
    el('div', { className: 'badges' }, [
      el('span', {
        className: `badge ${state.depsOk ? 'ok' : 'warn'}`,
        textContent: state.depsOk ? t.depsOk : t.depsMissing,
      }),
      state.accessibilityTrusted !== null
        ? el('span', {
            className: `badge ${state.accessibilityTrusted ? 'ok' : 'warn'}`,
            textContent: state.accessibilityTrusted ? t.accessOk : t.accessMissing,
          })
        : null,
    ]),
    state.lastTest
      ? el('div', {
          className: 'meta',
          textContent: state.lastTest.ok
            ? t.testOk(state.lastTest.username ?? '', state.lastTest.botId ? String(state.lastTest.botId) : '')
            : t.testFail(state.lastTest.error ?? ''),
        })
      : null,
    el('div', { className: 'btn-grid' }, [
      btn(t.openSettings, () => vscode.postMessage({ type: 'openSettings' }), 'primary'),
      btn(
        isActive ? t.stop : t.start,
        () => vscode.postMessage({ type: isActive ? 'stop' : 'start' }),
        undefined,
        !state.hasBotToken && !isActive,
      ),
      btn(t.restart, () => vscode.postMessage({ type: 'restart' }), undefined, !state.hasBotToken),
      btn(t.testConn, () => vscode.postMessage({ type: 'testConnection' }), undefined, !state.hasBotToken),
      btn(t.showLogs, () => vscode.postMessage({ type: 'showLogs' })),
    ]),
  ])

  root.appendChild(card)
}

window.addEventListener('message', (event: MessageEvent) => {
  if (!isTrustedHostMessage(event)) return
  if (isValidSidebarState(event.data)) {
    const snap = JSON.stringify(event.data)
    if (snap === lastStateSnapshot) return
    lastStateSnapshot = snap
    render(event.data)
  }
})

vscode.postMessage({ type: 'ready' })
