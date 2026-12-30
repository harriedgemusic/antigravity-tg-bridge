import type {
  BotTestResult,
  BridgePhase,
  BridgeSettings,
  SettingsIncomingMessage,
  SettingsOutgoingMessage,
  SettingsPayload,
} from '../extension/types'
import { clear, el } from './dom'
import { getStrings } from './i18n'

declare function acquireVsCodeApi(): {
  postMessage(msg: SettingsIncomingMessage): void
}

const vscode = acquireVsCodeApi()
const root = document.getElementById('root') as HTMLElement

interface DraftState {
  botToken: string
  clearBotToken: boolean
  allowedUserIds: string
  forumChatId: string
  hookServerToken: string
  clearHookServerToken: boolean
  showBotToken: boolean
  showHookToken: boolean
  settings: BridgeSettings
}

let currentData: SettingsPayload | null = null
let draft: DraftState | null = null
let dirty = false
let busyAction: string | null = null
let lastTest: BotTestResult | null = null
let toastState: { level: 'info' | 'success' | 'error'; text: string } | null = null
let toastTimer: number | null = null
let advancedOpen = false
let lastStateSnapshot = ''
let lastFormSnapshot = ''
let toastEl: HTMLElement | null = null
let testResultSlot: HTMLElement | null = null

interface BusyRefs {
  startBtn: HTMLButtonElement
  stopBtn: HTMLButtonElement
  testBtn: HTMLButtonElement
  busyBtns: HTMLButtonElement[]
}
interface StatusRefs {
  dot: HTMLElement
  phaseText: HTMLElement
  pillsWrap: HTMLElement
  messageEl: HTMLElement
}
let busyRefs: BusyRefs | null = null
let statusRefs: StatusRefs | null = null

const VALID_PHASES = new Set<string>([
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

function isValidSettingsPayload(data: unknown): data is SettingsPayload {
  if (!isPlainObject(data)) return false
  if (!isPlainObject(data.status)) return false
  if (typeof data.status.phase !== 'string' || !VALID_PHASES.has(data.status.phase)) return false
  if (typeof data.status.message !== 'string' || typeof data.status.role !== 'string') return false
  if (!isPlainObject(data.secrets)) return false
  if (typeof data.secrets.hasBotToken !== 'boolean') return false
  if (typeof data.secrets.allowedUserIds !== 'string') return false
  if (typeof data.secrets.forumChatId !== 'string') return false
  if (!isPlainObject(data.settings)) return false
  if (!isPlainObject(data.diagnostics)) return false
  if (typeof data.diagnostics.depsOk !== 'boolean') return false
  if (data.resolvedLanguage !== 'en' && data.resolvedLanguage !== 'ru') return false
  if (typeof data.platform !== 'string') return false
  return true
}

function formSnapshotOf(data: SettingsPayload): string {
  return JSON.stringify({
    secrets: data.secrets,
    settings: data.settings,
    diagnostics: data.diagnostics,
    resolvedLanguage: data.resolvedLanguage,
    platform: data.platform,
  })
}

function updateToastUi(): void {
  if (!toastState) {
    if (toastEl) {
      toastEl.remove()
      toastEl = null
    }
    return
  }
  const cls =
    toastState.level === 'success'
      ? 'toast ok'
      : toastState.level === 'error'
        ? 'toast err'
        : 'toast'
  if (!toastEl) {
    toastEl = el('div', { className: cls, textContent: toastState.text })
    document.body.appendChild(toastEl)
  } else {
    toastEl.className = cls
    toastEl.textContent = toastState.text
  }
}

function showToast(level: 'info' | 'success' | 'error', text: string): void {
  toastState = { level, text }
  if (toastTimer !== null) window.clearTimeout(toastTimer)
  toastTimer = window.setTimeout(() => {
    toastState = null
    updateToastUi()
  }, 5000)
  updateToastUi()
}

function updateBusyUi(): void {
  if (!busyRefs || !currentData || !draft) return
  const busy = busyAction !== null
  const phase = currentData.status.phase
  const isActive = phase === 'running' || phase === 'shared' || phase === 'starting'
  busyRefs.startBtn.disabled = busy || isActive
  busyRefs.startBtn.className = isActive ? '' : 'primary'
  busyRefs.stopBtn.disabled = busy || !isActive
  busyRefs.testBtn.disabled =
    busy || (!currentData.secrets.hasBotToken && !draft.botToken.trim())
  for (const btn of busyRefs.busyBtns) {
    btn.disabled = busy
  }
}

function updateStatusUi(data: SettingsPayload): void {
  if (!statusRefs) return
  const t = getStrings(data.resolvedLanguage)
  const { status, diagnostics } = data
  const roleLabel =
    status.role === 'leader' ? t.roleLeader : status.role === 'follower' ? t.roleFollower : null
  statusRefs.dot.className = dotClass(status.phase)
  statusRefs.phaseText.textContent = t.phaseLabels[status.phase]
  clear(statusRefs.pillsWrap)
  const pills: Array<Node | null> = [
    status.botUsername ? el('span', { className: 'pill ok', textContent: status.botUsername }) : null,
    roleLabel ? el('span', { className: 'pill', textContent: roleLabel }) : null,
    status.pid ? el('span', { className: 'pill', textContent: `PID ${status.pid}` }) : null,
    el('span', {
      className: `pill ${diagnostics.depsOk ? 'ok' : 'warn'}`,
      textContent: diagnostics.depsOk ? t.depsOk : t.depsMissing,
    }),
    diagnostics.accessibilityTrusted !== null
      ? el('span', {
          className: `pill ${diagnostics.accessibilityTrusted ? 'ok' : 'warn'}`,
          textContent: diagnostics.accessibilityTrusted ? t.accessOk : t.accessMissing,
        })
      : null,
  ]
  for (const pill of pills) {
    if (pill) statusRefs.pillsWrap.appendChild(pill)
  }
  statusRefs.messageEl.textContent = status.lastError
    ? `${status.message} — ${status.lastError}`
    : status.message
}

function updateTestResultUi(): void {
  if (!testResultSlot || !currentData) return
  clear(testResultSlot)
  if (!lastTest) return
  const t = getStrings(currentData.resolvedLanguage)
  testResultSlot.appendChild(
    el('div', {
      className: `test-result ${lastTest.ok ? 'ok' : 'err'}`,
      textContent: lastTest.ok
        ? t.testOk(lastTest.username ?? '', lastTest.botId ? String(lastTest.botId) : '')
        : t.testFail(lastTest.error ?? ''),
    }),
  )
}

function initDraft(data: SettingsPayload, preserveEdits: boolean): void {
  if (!draft || !preserveEdits) {
    draft = {
      botToken: '',
      clearBotToken: false,
      allowedUserIds: data.secrets.allowedUserIds,
      forumChatId: data.secrets.forumChatId,
      hookServerToken: '',
      clearHookServerToken: false,
      showBotToken: draft?.showBotToken ?? false,
      showHookToken: draft?.showHookToken ?? false,
      settings: { ...data.settings },
    }
    dirty = false
  }
}

function dotClass(phase: BridgePhase): string {
  if (phase === 'running' || phase === 'shared') return 'dot ok'
  if (phase === 'conflict' || phase === 'error') return 'dot err'
  if (phase === 'needs_setup' || phase === 'starting' || phase === 'stopping') return 'dot warn'
  return 'dot'
}

function makeButton(
  label: string,
  onClick: () => void,
  opts?: { cls?: string; disabled?: boolean },
): HTMLButtonElement {
  const b = el('button', {
    type: 'button',
    className: opts?.cls,
    textContent: label,
    disabled: Boolean(opts?.disabled),
  })
  b.addEventListener('click', onClick)
  return b
}

function textField(
  label: string,
  value: string,
  onInput: (val: string) => void,
  opts?: { placeholder?: string; hint?: string; full?: boolean },
): HTMLElement {
  const input = el('input', {
    type: 'text',
    value,
    placeholder: opts?.placeholder,
  })
  input.value = value
  input.addEventListener('input', () => {
    onInput(input.value)
    dirty = true
  })
  return el('div', { className: opts?.full ? 'field full' : 'field' }, [
    el('label', { textContent: label }),
    input,
    opts?.hint ? el('div', { className: 'hint', textContent: opts.hint }) : null,
  ])
}

function numberField(
  label: string,
  value: number,
  onInput: (val: number) => void,
  opts?: { min?: number; max?: number; step?: number },
): HTMLElement {
  const input = el('input', {
    type: 'number',
    min: opts?.min,
    max: opts?.max,
    step: opts?.step ?? 1,
  })
  input.value = String(value)
  input.addEventListener('input', () => {
    const n = Number(input.value)
    if (Number.isFinite(n)) {
      onInput(n)
      dirty = true
    }
  })
  return el('div', { className: 'field' }, [el('label', { textContent: label }), input])
}

function selectField<T extends string>(
  label: string,
  value: T,
  options: Array<{ value: T; label: string }>,
  onChange: (val: T) => void,
): HTMLElement {
  const select = el('select')
  for (const opt of options) {
    const o = el('option', { value: opt.value, textContent: opt.label })
    if (opt.value === value) o.selected = true
    select.appendChild(o)
  }
  select.addEventListener('change', () => {
    onChange(select.value as T)
    dirty = true
  })
  return el('div', { className: 'field' }, [el('label', { textContent: label }), select])
}

function checkboxField(label: string, checked: boolean, onChange: (val: boolean) => void): HTMLElement {
  const cb = el('input', { type: 'checkbox' })
  cb.checked = checked
  cb.addEventListener('change', () => {
    onChange(cb.checked)
    dirty = true
  })
  return el('label', { className: 'checkbox-row' }, [cb, el('span', { textContent: label })])
}

function saveConfig(restart: boolean): void {
  if (!draft) return
  vscode.postMessage({
    type: 'save',
    restart,
    secrets: {
      botToken: draft.botToken || undefined,
      clearBotToken: draft.clearBotToken || undefined,
      allowedUserIds: draft.allowedUserIds,
      forumChatId: draft.forumChatId,
      hookServerToken: draft.hookServerToken || undefined,
      clearHookServerToken: draft.clearHookServerToken || undefined,
    },
    settings: draft.settings,
  })
}

function render(): void {
  if (!currentData || !draft) return
  const data = currentData
  const d = draft
  const t = getStrings(data.resolvedLanguage)
  const { status, diagnostics, secrets } = data
  const busy = busyAction !== null
  const isActive = status.phase === 'running' || status.phase === 'shared' || status.phase === 'starting'

  const scrollY = window.scrollY
  clear(root)

  const container = el('div', { className: 'container' })
  const busyBtns: HTMLButtonElement[] = []
  const trackBusy = (b: HTMLButtonElement): HTMLButtonElement => {
    busyBtns.push(b)
    return b
  }

  // Header
  const langEn = makeButton('EN', () => vscode.postMessage({ type: 'setLanguage', language: 'en' }), {
    cls: data.resolvedLanguage === 'en' ? 'active' : undefined,
  })
  const langRu = makeButton('RU', () => vscode.postMessage({ type: 'setLanguage', language: 'ru' }), {
    cls: data.resolvedLanguage === 'ru' ? 'active' : undefined,
  })
  container.appendChild(
    el('header', {}, [
      el('div', { className: 'title-group' }, [
        el('h1', { textContent: t.title }),
        el('p', { textContent: t.subtitle }),
      ]),
      el('div', { className: 'lang-toggle' }, [langEn, langRu]),
    ]),
  )

  // Status Card
  const dot = el('span', { className: dotClass(status.phase) })
  const phaseText = el('strong', { textContent: t.phaseLabels[status.phase] })
  const pillsWrap = el('span', { className: 'status-bar' })
  const messageEl = el('div', { className: 'hint' })
  statusRefs = { dot, phaseText, pillsWrap, messageEl }
  updateStatusUi(data)

  const startBtn = makeButton(t.start, () => vscode.postMessage({ type: 'start' }), {
    cls: isActive ? undefined : 'primary',
    disabled: busy || isActive,
  })
  const stopBtn = makeButton(t.stop, () => vscode.postMessage({ type: 'stop' }), {
    disabled: busy || !isActive,
  })
  const statusCard = el('section', { className: 'card' }, [
    el('div', { className: 'card-header' }, [
      el('div', {}, [
        el('h2', { textContent: t.statusTitle }),
        el('div', { className: 'status-bar' }, [dot, phaseText, pillsWrap]),
      ]),
      el('div', { className: 'btn-row' }, [
        startBtn,
        stopBtn,
        trackBusy(
          makeButton(t.restart, () => vscode.postMessage({ type: 'restart' }), { disabled: busy }),
        ),
        trackBusy(
          makeButton(t.refresh, () => vscode.postMessage({ type: 'refresh' }), { disabled: busy }),
        ),
        makeButton(t.showLogs, () => vscode.postMessage({ type: 'showLogs' })),
      ]),
    ]),
    messageEl,
  ])
  container.appendChild(statusCard)

  // Telegram Auth Card
  const testBtn = makeButton(
    t.testConn,
    () => vscode.postMessage({ type: 'testConnection', botTokenOverride: d.botToken || undefined }),
    { disabled: busy || (!secrets.hasBotToken && !d.botToken.trim()) },
  )
  const botTokenInput = el('input', {
    type: d.showBotToken ? 'text' : 'password',
    autocomplete: 'off',
    spellcheck: false,
    placeholder:
      secrets.hasBotToken && !d.clearBotToken
        ? t.botTokenSaved(secrets.botTokenHint)
        : '123456789:ABCdefGHIjklMNOpqrsTUVwxyz',
  })
  botTokenInput.value = d.botToken
  botTokenInput.addEventListener('input', () => {
    d.botToken = botTokenInput.value
    if (d.botToken) d.clearBotToken = false
    dirty = true
    updateBusyUi()
  })

  const hookTokenInput = el('input', {
    type: d.showHookToken ? 'text' : 'password',
    autocomplete: 'off',
    spellcheck: false,
    placeholder:
      secrets.hasHookServerToken && !d.clearHookServerToken
        ? t.hookTokenSaved(secrets.hookServerTokenHint)
        : '',
  })
  hookTokenInput.value = d.hookServerToken
  hookTokenInput.addEventListener('input', () => {
    d.hookServerToken = hookTokenInput.value
    if (d.hookServerToken) d.clearHookServerToken = false
    dirty = true
  })

  testResultSlot = el('div')
  updateTestResultUi()

  const authCard = el('section', { className: 'card' }, [
    el('div', { className: 'card-header' }, [
      el('div', {}, [
        el('h2', { textContent: t.authTitle }),
        el('div', { className: 'card-sub', textContent: t.authSub }),
      ]),
      el('div', { className: 'btn-row' }, [
        trackBusy(
          makeButton(t.importEnv, () => vscode.postMessage({ type: 'importEnv' }), {
            disabled: busy,
          }),
        ),
        testBtn,
      ]),
    ]),
    el('div', { className: 'security-note', textContent: t.securityNote }),
    el('div', { className: 'grid' }, [
      el('div', { className: 'field full' }, [
        el('label', { textContent: t.botToken }),
        el('div', { className: 'input-group' }, [
          botTokenInput,
          makeButton(d.showBotToken ? t.hide : t.show, () => {
            d.showBotToken = !d.showBotToken
            render()
          }),
          secrets.hasBotToken && !d.clearBotToken
            ? makeButton(
                t.clearToken,
                () => {
                  d.botToken = ''
                  d.clearBotToken = true
                  dirty = true
                  render()
                },
                { cls: 'danger' },
              )
            : null,
        ]),
        el('div', { className: 'hint', textContent: t.botTokenHint }),
      ]),
      textField(
        t.allowedUserIds,
        d.allowedUserIds,
        (val) => {
          d.allowedUserIds = val
        },
        { placeholder: '123456789, 987654321', hint: t.allowedUserIdsHint },
      ),
      textField(
        t.forumChatId,
        d.forumChatId,
        (val) => {
          d.forumChatId = val
        },
        { placeholder: '-1001234567890', hint: t.forumChatIdHint },
      ),
      el('div', { className: 'field full' }, [
        el('label', { textContent: t.hookToken }),
        el('div', { className: 'input-group' }, [
          hookTokenInput,
          makeButton(d.showHookToken ? t.hide : t.show, () => {
            d.showHookToken = !d.showHookToken
            render()
          }),
          makeButton(t.generate, () => vscode.postMessage({ type: 'generateHookToken' })),
          secrets.hasHookServerToken && !d.clearHookServerToken
            ? makeButton(
                t.clearToken,
                () => {
                  d.hookServerToken = ''
                  d.clearHookServerToken = true
                  dirty = true
                  render()
                },
                { cls: 'danger' },
              )
            : null,
        ]),
        el('div', { className: 'hint', textContent: t.hookTokenHint }),
      ]),
    ]),
    testResultSlot,
  ])
  container.appendChild(authCard)

  // Behavior & IDE Control
  const s = d.settings
  container.appendChild(
    el('section', { className: 'card' }, [
      el('div', {}, [
        el('h2', { textContent: t.behaviorTitle }),
        el('div', { className: 'card-sub', textContent: t.behaviorSub }),
      ]),
      el('div', { className: 'checkbox-grid' }, [
        checkboxField(t.autoStart, s.autoStart, (v) => { s.autoStart = v }),
        checkboxField(t.autoSubmit, s.autoSubmit, (v) => { s.autoSubmit = v }),
        checkboxField(t.mirrorEnabled, s.mirrorEnabled, (v) => { s.mirrorEnabled = v }),
        checkboxField(t.showProgress, s.showProgress, (v) => { s.showProgress = v }),
        checkboxField(t.sendTempMedia, s.sendTempMedia, (v) => { s.sendTempMedia = v }),
        checkboxField(t.restoreClipboard, s.restoreClipboard, (v) => { s.restoreClipboard = v }),
        checkboxField(t.allowUnrestrictedFs, s.allowUnrestrictedFs, (v) => { s.allowUnrestrictedFs = v }),
      ]),
      el('div', { className: 'grid' }, [
        selectField(
          t.focusChatShortcut,
          s.focusChatShortcut,
          [
            { value: 'cmd+l', label: 'cmd+l' },
            { value: 'cmd+shift+l', label: 'cmd+shift+l' },
            { value: 'none', label: 'none' },
          ],
          (v) => { s.focusChatShortcut = v },
        ),
        selectField(
          t.submitKey,
          s.submitKey,
          [
            { value: 'ctrl+enter', label: 'ctrl+enter' },
            { value: 'cmd+enter', label: 'cmd+enter' },
            { value: 'enter', label: 'enter' },
          ],
          (v) => { s.submitKey = v },
        ),
        textField(t.projectsRoots, s.projectsRoots, (v) => { s.projectsRoots = v }),
        textField(t.browserDefaultDir, s.browserDefaultDir, (v) => { s.browserDefaultDir = v }),
      ]),
    ]),
  )

  // Advanced collapsible card (Sync + Hooks + Paths)
  const details = el('details', { className: 'card', open: advancedOpen })
  details.addEventListener('toggle', () => {
    advancedOpen = details.open
  })
  details.appendChild(el('summary', { textContent: `${t.syncTitle} & ${t.pathsTitle}` }))
  details.appendChild(
    el('div', { className: 'details-body' }, [
      el('div', { className: 'checkbox-grid' }, [
        checkboxField(t.realtimeSyncEnabled, s.realtimeSyncEnabled, (v) => { s.realtimeSyncEnabled = v }),
        checkboxField(t.hookServerEnabled, s.hookServerEnabled, (v) => { s.hookServerEnabled = v }),
      ]),
      el('div', { className: 'grid' }, [
        numberField(t.realtimeDebounceMs, s.realtimeDebounceMs, (v) => { s.realtimeDebounceMs = v }, { min: 10, max: 2000 }),
        numberField(t.pollIntervalSec, s.pollIntervalSec, (v) => { s.pollIntervalSec = v }, { min: 0.25, max: 30, step: 0.1 }),
        numberField(t.pollFallbackIntervalSec, s.pollFallbackIntervalSec, (v) => { s.pollFallbackIntervalSec = v }, { min: 0.5, max: 60, step: 0.5 }),
        numberField(t.topicSyncIntervalSec, s.topicSyncIntervalSec, (v) => { s.topicSyncIntervalSec = v }, { min: 1, max: 300 }),
        numberField(t.infoDeleteDelaySec, s.infoDeleteDelaySec, (v) => { s.infoDeleteDelaySec = v }, { min: 0.1, max: 30, step: 0.1 }),
        textField(t.hookServerHost, s.hookServerHost, (v) => { s.hookServerHost = v }),
        numberField(t.hookServerPort, s.hookServerPort, (v) => { s.hookServerPort = Math.round(v) }, { min: 1, max: 65535 }),
        textField(t.pythonPath, s.pythonPath, (v) => { s.pythonPath = v }, { hint: t.pythonPathHint }),
        textField(t.appName, s.appName, (v) => { s.appName = v }),
        textField(t.ideCliPath, s.ideCliPath, (v) => { s.ideCliPath = v }),
        textField(t.agyCliPath, s.agyCliPath, (v) => { s.agyCliPath = v }),
        textField(t.dataDir, s.dataDir, (v) => { s.dataDir = v }),
        textField(t.storageJsonPath, s.storageJsonPath, (v) => { s.storageJsonPath = v }, { full: true }),
      ]),
    ]),
  )
  container.appendChild(details)

  // Diagnostics Card
  const pySummary = diagnostics.pythonExecutable
    ? `${diagnostics.pythonExecutable} (${diagnostics.pythonVersion ?? '?'})${diagnostics.usingManagedVenv ? ' [venv]' : ''}`
    : 'Not found'
  const depsSummary = diagnostics.depsOk ? t.depsOk : `${t.depsMissing}: ${diagnostics.missingDeps.join(', ')}`
  const accSummary =
    diagnostics.accessibilityTrusted === null
      ? t.accessNA
      : diagnostics.accessibilityTrusted
        ? t.accessOk
        : t.accessMissing

  container.appendChild(
    el('section', { className: 'card' }, [
      el('h2', { textContent: t.diagTitle }),
      el('div', { className: 'kv-list' }, [
        el('div', { className: 'kv-k', textContent: t.pythonLabel }),
        el('div', { className: 'kv-v', textContent: pySummary }),
        el('div', { className: 'kv-k', textContent: t.depsLabel }),
        el('div', { className: 'kv-v', textContent: depsSummary }),
        el('div', { className: 'kv-k', textContent: t.accessLabel }),
        el('div', { className: 'kv-v', textContent: accSummary }),
        el('div', { className: 'kv-k', textContent: t.hooksLabel }),
        el('div', { className: 'kv-v', textContent: diagnostics.hooksInstalled ? t.hooksInstalled : t.hooksNotInstalled }),
        el('div', { className: 'kv-k', textContent: t.legacyEnvLabel }),
        el('div', { className: 'kv-v', textContent: diagnostics.hasLegacyEnv ? t.legacyEnvFound : t.legacyEnvMissing }),
        el('div', { className: 'kv-k', textContent: t.runtimeDir }),
        el('div', { className: 'kv-v', textContent: diagnostics.runtimeDir }),
      ]),
      el('div', { className: 'btn-row' }, [
        trackBusy(
          makeButton(t.installDeps, () => vscode.postMessage({ type: 'installDependencies' }), {
            disabled: busy,
          }),
        ),
        diagnostics.hooksInstalled
          ? trackBusy(
              makeButton(t.removeHooks, () => vscode.postMessage({ type: 'removeHooks' }), {
                disabled: busy,
                cls: 'danger',
              }),
            )
          : trackBusy(
              makeButton(t.installHooks, () => vscode.postMessage({ type: 'installHooks' }), {
                disabled: busy,
              }),
            ),
        data.platform === 'darwin'
          ? makeButton(t.openAccessibility, () => vscode.postMessage({ type: 'openAccessibilitySettings' }))
          : null,
      ]),
    ]),
  )

  // Sticky Save Footer
  container.appendChild(
    el('div', { className: 'save-footer' }, [
      trackBusy(makeButton(t.save, () => saveConfig(false), { disabled: busy })),
      trackBusy(
        makeButton(t.saveAndRestart, () => saveConfig(true), { cls: 'primary', disabled: busy }),
      ),
    ]),
  )

  busyRefs = { startBtn, stopBtn, testBtn, busyBtns }
  root.appendChild(container)
  updateToastUi()
  window.scrollTo(0, scrollY)
}

window.addEventListener('message', (event: MessageEvent) => {
  if (!isTrustedHostMessage(event)) return
  const msg = event.data as SettingsOutgoingMessage & Record<string, unknown>
  switch (msg.type) {
    case 'state': {
      if (!isValidSettingsPayload(msg.data)) return
      const fullSnap = JSON.stringify(msg.data)
      if (fullSnap === lastStateSnapshot) return
      const nextFormSnap = formSnapshotOf(msg.data)
      currentData = msg.data
      initDraft(msg.data, dirty)
      lastStateSnapshot = fullSnap
      if (nextFormSnap === lastFormSnapshot && statusRefs && busyRefs) {
        updateStatusUi(msg.data)
        updateBusyUi()
      } else {
        lastFormSnapshot = nextFormSnap
        render()
      }
      break
    }
    case 'busy':
      if (msg.action !== null && typeof msg.action !== 'string') return
      busyAction = msg.action
      updateBusyUi()
      break
    case 'toast':
      if (
        (msg.level !== 'info' && msg.level !== 'success' && msg.level !== 'error') ||
        typeof msg.text !== 'string'
      ) {
        return
      }
      showToast(msg.level, msg.text)
      break
    case 'testResult':
      if (!isPlainObject(msg.result) || typeof msg.result.ok !== 'boolean') return
      lastTest = msg.result
      updateTestResultUi()
      break
    case 'generatedHookToken':
      if (typeof msg.token !== 'string') return
      if (draft) {
        draft.hookServerToken = msg.token
        draft.clearHookServerToken = false
        draft.showHookToken = true
        dirty = true
        render()
      }
      break
    case 'saved':
      dirty = false
      lastStateSnapshot = ''
      lastFormSnapshot = ''
      if (draft) {
        draft.botToken = ''
        draft.clearBotToken = false
        draft.hookServerToken = ''
        draft.clearHookServerToken = false
      }
      break
    case 'importedEnv':
      if (typeof msg.count !== 'number' || !Number.isFinite(msg.count)) return
      if (currentData) {
        initDraft(currentData, false)
        render()
      }
      break
  }
})

vscode.postMessage({ type: 'ready' })
