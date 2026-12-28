import type { SidebarIncomingMessage, SidebarOutgoingMessage } from '../extension/types'
import { clear, el } from './dom'
import { getStrings } from './i18n'

declare function acquireVsCodeApi(): {
  postMessage(msg: SidebarIncomingMessage): void
}

const vscode = acquireVsCodeApi()
const root = document.getElementById('root') as HTMLElement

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

window.addEventListener('message', (event: MessageEvent<SidebarOutgoingMessage>) => {
  if (event.data?.type === 'state') {
    render(event.data)
  }
})

vscode.postMessage({ type: 'ready' })
