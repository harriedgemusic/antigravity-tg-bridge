import { type ChildProcessByStdio, execFile, spawn } from 'node:child_process'
import * as fs from 'node:fs'
import * as https from 'node:https'
import * as os from 'node:os'
import * as path from 'node:path'
import type { Readable } from 'node:stream'
import { StringDecoder } from 'node:string_decoder'
import * as vscode from 'vscode'
import { type IpcCommand, LeaderCoordinator, writeFileAtomic0600 } from './ipc'
import {
  type PythonProbeResult,
  checkMacAccessibility,
  detectPython,
  installDependenciesIntoVenv,
  isLifecycleHookInstalled,
} from './pythonEnv'
import { SecretStore } from './secrets'
import {
  isLoopbackHost,
  isValidBotToken,
  isValidHookPort,
  isValidHostOrIp,
  normalizeForumChatId,
  parseAllowedUserIds,
  parseDotEnv,
  scrubSecrets,
} from './security'
import {
  readBridgeSettings,
  resolveUiLanguage,
  updateBridgeSettings,
  validateBridgeSetting,
  validateBridgeSettingsPatch,
} from './settingsStore'
import type {
  BotTestResult,
  BridgeSecrets,
  BridgeSettings,
  BridgeStatus,
  DiagnosticsInfo,
  SettingsPayload,
} from './types'

const MAX_RAPID_RESTARTS = 8
const HEALTHY_UPTIME_MS = 60_000
const FOLLOWER_POLL_MS = 1_500
const DIAGNOSTICS_CACHE_TTL_MS = 30_000
const MIN_HOOK_TOKEN_LENGTH = 16
const MAX_OUTPUT_LINE_BUF = 16 * 1024
const PRIVILEGED_ENV_KEYS = new Set([
  'ANTIGRAVITY_IDE_CLI',
  'AGY_CLI_PATH',
  'ALLOW_UNRESTRICTED_FS',
  'HOOK_SERVER_HOST',
  'HOOK_SERVER_PORT',
])

export class BridgeManager implements vscode.Disposable {
  private readonly output: vscode.OutputChannel
  private readonly runtimeDir: string
  private readonly inboxDir: string
  private readonly stateFile: string
  private readonly hookTargetFile: string
  private readonly coordinator: LeaderCoordinator
  private readonly onStatusEmitter = new vscode.EventEmitter<BridgeStatus>()
  readonly onDidChangeStatus = this.onStatusEmitter.event

  private child: ChildProcessByStdio<null, Readable, Readable> | null = null
  private stopRequested = false
  private restartTimer: NodeJS.Timeout | null = null
  private healthyTimer: NodeJS.Timeout | null = null
  private followerTimer: NodeJS.Timeout | null = null
  private lastStderrTail = ''
  private lastPythonProbe: PythonProbeResult = {
    executable: null,
    version: null,
    usingManagedVenv: false,
    depsOk: false,
    missingDeps: ['aiogram', 'aiohttp', 'python-dotenv', 'watchfiles'],
  }
  private lastAccessibility: boolean | null = null
  private cachedDiagnostics: DiagnosticsInfo | null = null
  private diagnosticsCachedAt = 0
  private diagnosticsPromise: Promise<DiagnosticsInfo> | null = null
  private diagnosticsGen = 0
  private lastTestResult: BotTestResult | undefined
  private installingDeps = false
  private disposed = false
  private status: BridgeStatus = {
    phase: 'stopped',
    role: 'none',
    pid: null,
    leaderPid: null,
    startedAt: null,
    message: 'Initializing…',
    lastError: null,
    botUsername: null,
    restartAttempt: 0,
    updatedAt: Date.now(),
  }

  constructor(
    private readonly context: vscode.ExtensionContext,
    readonly secretStore: SecretStore,
  ) {
    this.output = vscode.window.createOutputChannel('Antigravity Telegram Bridge')
    this.runtimeDir = path.join(context.globalStorageUri.fsPath, 'runtime')
    this.inboxDir = path.join(this.runtimeDir, 'inbox')
    this.stateFile = path.join(this.runtimeDir, 'state.json')
    this.hookTargetFile = path.join(this.runtimeDir, 'hook_target.json')
    fs.mkdirSync(this.runtimeDir, { recursive: true, mode: 0o700 })
    fs.mkdirSync(this.inboxDir, { recursive: true, mode: 0o700 })

    this.coordinator = new LeaderCoordinator(
      this.runtimeDir,
      (cmd) => this.handleIpcCommand(cmd),
      (snapshot) => this.applyFollowerSnapshot(snapshot),
    )
  }

  getStatus(): BridgeStatus {
    return { ...this.status }
  }

  getLastTestResult(): BotTestResult | undefined {
    return this.lastTestResult
  }

  getRuntimeDir(): string {
    return this.runtimeDir
  }

  showLogs(): void {
    this.output.show(true)
  }

  private logPreScrubbed(clean: string): void {
    const ts = new Date().toISOString().slice(11, 19)
    this.output.appendLine(`[${ts}] ${clean}`)
  }

  log(message: string): void {
    this.logPreScrubbed(this.secretStore.scrub(message))
  }

  getCachedDiagnostics(): DiagnosticsInfo | null {
    return this.cachedDiagnostics
  }

  invalidateDiagnostics(): void {
    this.diagnosticsGen++
    this.cachedDiagnostics = null
    this.diagnosticsCachedAt = 0
    this.diagnosticsPromise = null
  }

  private setStatus(partial: Partial<BridgeStatus>): void {
    this.status = {
      ...this.status,
      ...partial,
      updatedAt: Date.now(),
    }
    this.coordinator.writeStatusFile(this.status)
    this.onStatusEmitter.fire({ ...this.status })
  }

  private applyFollowerSnapshot(snapshot: BridgeStatus): void {
    if (this.coordinator.isLeader()) return
    const leaderPid = this.coordinator.getLeaderPid()
    const phase = snapshot.phase === 'running' ? 'shared' : snapshot.phase
    const role = leaderPid ? 'follower' : 'none'
    const prev = this.status
    if (
      prev.updatedAt === snapshot.updatedAt &&
      prev.phase === phase &&
      prev.role === role &&
      prev.leaderPid === leaderPid &&
      prev.pid === snapshot.pid &&
      prev.botUsername === snapshot.botUsername &&
      prev.message === snapshot.message &&
      prev.lastError === snapshot.lastError
    ) {
      return
    }
    this.status = {
      ...snapshot,
      phase,
      role,
      leaderPid,
    }
    this.onStatusEmitter.fire({ ...this.status })
  }

  async initialize(): Promise<void> {
    await this.secretStore.load()
    await this.refreshDiagnostics()

    const settings = readBridgeSettings()
    const secrets = this.secretStore.getCached()

    const becameLeader = await this.coordinator.tryAcquireLeadership()
    if (becameLeader) {
      this.log('Acquired bridge leader role for this IDE window.')
      if (!secrets.botToken || !isValidBotToken(secrets.botToken)) {
        this.setStatus({
          phase: 'needs_setup',
          role: 'leader',
          pid: null,
          leaderPid: process.pid,
          message: 'Telegram Bot Token is not configured yet.',
          lastError: null,
        })
      } else if (settings.autoStart && this.lastPythonProbe.depsOk) {
        await this.startLocal()
      } else if (!this.lastPythonProbe.depsOk) {
        this.setStatus({
          phase: 'needs_setup',
          role: 'leader',
          pid: null,
          leaderPid: process.pid,
          message: 'Python dependencies missing.',
          lastError: `Missing: ${this.lastPythonProbe.missingDeps.join(', ')}`,
        })
      } else {
        this.setStatus({
          phase: 'stopped',
          role: 'leader',
          pid: null,
          leaderPid: process.pid,
          message: 'Auto-start is disabled.',
          lastError: null,
        })
      }
    } else {
      const existing = this.coordinator.readStatusFile()
      if (existing) {
        this.applyFollowerSnapshot(existing)
      } else {
        this.setStatus({
          phase: 'shared',
          role: 'follower',
          leaderPid: this.coordinator.getLeaderPid(),
          message: 'Managed by another Antigravity IDE window.',
        })
      }
      this.log('Running in follower mode; another IDE window manages the bot process.')
      this.startFollowerWatcher()
    }
  }

  private stopFollowerWatcher(): void {
    if (this.followerTimer) {
      clearInterval(this.followerTimer)
      this.followerTimer = null
    }
  }

  private startFollowerWatcher(): void {
    this.stopFollowerWatcher()
    if (this.coordinator.isLeader() || this.disposed) return
    this.followerTimer = setInterval(() => {
      void this.tickCoordinator()
    }, FOLLOWER_POLL_MS)
  }

  private async tickCoordinator(): Promise<void> {
    if (this.disposed) return
    if (this.coordinator.isLeader()) {
      this.stopFollowerWatcher()
      return
    }
    const leaderPid = this.coordinator.getLeaderPid()
    if (!leaderPid) {
      const acquired = await this.coordinator.tryAcquireLeadership()
      if (acquired) {
        this.stopFollowerWatcher()
        this.log('Previous leader window closed; promoted this window to leader.')
        await this.secretStore.load()
        await this.refreshDiagnostics()
        const settings = readBridgeSettings()
        const secrets = this.secretStore.getCached()
        if (!secrets.botToken || !isValidBotToken(secrets.botToken)) {
          this.setStatus({
            phase: 'needs_setup',
            role: 'leader',
            pid: null,
            leaderPid: process.pid,
            message: 'Telegram Bot Token is not configured yet.',
          })
        } else if (settings.autoStart && this.lastPythonProbe.depsOk) {
          await this.startLocal()
        } else {
          this.setStatus({
            phase: 'stopped',
            role: 'leader',
            pid: null,
            leaderPid: process.pid,
            message: 'Leader ready (stopped).',
          })
        }
      }
      return
    }

    const snap = this.coordinator.readStatusFile()
    if (snap) {
      this.applyFollowerSnapshot(snap)
    }
  }

  private async handleIpcCommand(cmd: IpcCommand): Promise<BridgeStatus> {
    await this.secretStore.load()
    if (cmd === 'status') return this.getStatus()
    if (cmd === 'start') {
      await this.startLocal()
      return this.getStatus()
    }
    if (cmd === 'stop') {
      await this.stopLocal()
      return this.getStatus()
    }
    if (cmd === 'restart') {
      await this.restartLocal()
      return this.getStatus()
    }
    if (cmd === 'reload') {
      await this.refreshDiagnostics({ force: true })
      await this.syncHookTargetFileIfInstalled()
      if (this.child) {
        await this.restartLocal()
      } else if (
        isValidBotToken(this.secretStore.getCached().botToken) &&
        readBridgeSettings().autoStart &&
        this.lastPythonProbe.depsOk
      ) {
        await this.startLocal()
      }
      return this.getStatus()
    }
    return this.getStatus()
  }

  async refreshDiagnostics(opts?: { force?: boolean; verifyImports?: boolean }): Promise<DiagnosticsInfo> {
    const force = Boolean(opts?.force)
    const verifyImports = Boolean(opts?.verifyImports)
    if (
      !force &&
      !verifyImports &&
      this.cachedDiagnostics &&
      Date.now() - this.diagnosticsCachedAt < DIAGNOSTICS_CACHE_TTL_MS
    ) {
      return this.cachedDiagnostics
    }
    if (!force && !verifyImports && this.diagnosticsPromise) {
      return this.diagnosticsPromise
    }

    const gen = ++this.diagnosticsGen
    const settings = readBridgeSettings()
    const run = (async (): Promise<DiagnosticsInfo> => {
      const [probe, trusted] = await Promise.all([
        detectPython(settings.pythonPath, this.context.globalStorageUri.fsPath, {
          verifyImports,
        }),
        checkMacAccessibility(),
      ])
      const legacyEnvPath = this.findLegacyEnvPath()
      const info: DiagnosticsInfo = {
        pythonExecutable: probe.executable,
        pythonVersion: probe.version,
        usingManagedVenv: probe.usingManagedVenv,
        depsOk: probe.depsOk,
        missingDeps: probe.missingDeps,
        accessibilityTrusted: trusted,
        hooksInstalled: isLifecycleHookInstalled(),
        runtimeDir: this.runtimeDir,
        hasLegacyEnv: Boolean(legacyEnvPath),
        legacyEnvPath: legacyEnvPath ?? '',
      }
      if (gen === this.diagnosticsGen) {
        this.lastPythonProbe = probe
        this.lastAccessibility = trusted
        this.cachedDiagnostics = info
        this.diagnosticsCachedAt = Date.now()
      }
      return info
    })()

    this.diagnosticsPromise = run
    try {
      return await run
    } finally {
      if (this.diagnosticsPromise === run) {
        this.diagnosticsPromise = null
      }
    }
  }

  private findLegacyEnvPath(): string | null {
    const candidates = [
      path.join(this.context.extensionPath, '.env'),
      ...(vscode.workspace.workspaceFolders ?? []).map((f) => path.join(f.uri.fsPath, '.env')),
    ]
    for (const p of candidates) {
      if (fs.existsSync(p) && fs.statSync(p).isFile()) {
        return p
      }
    }
    return null
  }

  async buildSettingsPayload(opts?: {
    forceDiagnostics?: boolean
    skipDiagnosticsRefresh?: boolean
  }): Promise<SettingsPayload> {
    const secretsPromise = this.secretStore.load()
    const diagPromise =
      opts?.skipDiagnosticsRefresh && this.cachedDiagnostics
        ? Promise.resolve(this.cachedDiagnostics)
        : this.refreshDiagnostics({ force: opts?.forceDiagnostics })
    const [, diagnostics] = await Promise.all([secretsPromise, diagPromise])
    const settings = readBridgeSettings()
    return {
      status: this.getStatus(),
      secrets: this.secretStore.getSummary(),
      settings,
      diagnostics,
      resolvedLanguage: resolveUiLanguage(settings.uiLanguage),
      platform: process.platform,
    }
  }

  async start(): Promise<void> {
    if (!this.coordinator.isLeader()) {
      const resp = await this.coordinator.sendCommand('start')
      if (resp.ok) return
      const acquired = await this.coordinator.tryAcquireLeadership()
      if (!acquired) {
        this.log(`Could not send start command to leader: ${resp.error ?? 'unknown'}`)
        return
      }
    }
    await this.startLocal()
  }

  async stop(): Promise<void> {
    if (!this.coordinator.isLeader()) {
      const resp = await this.coordinator.sendCommand('stop')
      if (!resp.ok) {
        this.log(`Could not send stop command to leader: ${resp.error ?? 'unknown'}`)
      }
      return
    }
    await this.stopLocal()
  }

  async restart(): Promise<void> {
    if (!this.coordinator.isLeader()) {
      const resp = await this.coordinator.sendCommand('restart')
      if (resp.ok) return
      const acquired = await this.coordinator.tryAcquireLeadership()
      if (!acquired) {
        this.log(`Could not send restart command to leader: ${resp.error ?? 'unknown'}`)
        return
      }
    }
    await this.restartLocal()
  }

  async reloadAfterConfigChange(): Promise<void> {
    if (!this.coordinator.isLeader()) {
      await this.coordinator.sendCommand('reload')
      return
    }
    await this.handleIpcCommand('reload')
  }

  private clearTimers(): void {
    if (this.restartTimer) {
      clearTimeout(this.restartTimer)
      this.restartTimer = null
    }
    if (this.healthyTimer) {
      clearTimeout(this.healthyTimer)
      this.healthyTimer = null
    }
  }

  private buildChildEnv(secrets: BridgeSecrets, settings: BridgeSettings): NodeJS.ProcessEnv {
    const env: NodeJS.ProcessEnv = { ...process.env }
    // Strip any ambient credentials before injecting Keychain-sourced values.
    delete env.TELEGRAM_BOT_TOKEN
    delete env.ALLOWED_USER_IDS
    delete env.FORUM_CHAT_ID
    delete env.HOOK_SERVER_TOKEN

    env.PYTHONUNBUFFERED = '1'
    env.PYTHONIOENCODING = 'utf-8'
    env.AG_TG_SKIP_DOTENV = '1'
    env.AG_TG_MANAGED_BY_EXTENSION = '1'
    env.AG_TG_RUNTIME_DIR = this.runtimeDir
    env.AG_TG_INBOX_DIR = this.inboxDir
    env.AG_TG_STATE_FILE = this.stateFile

    env.TELEGRAM_BOT_TOKEN = secrets.botToken
    env.ALLOWED_USER_IDS = secrets.allowedUserIds
    env.FORUM_CHAT_ID = secrets.forumChatId
    env.HOOK_SERVER_TOKEN = secrets.hookServerToken

    env.ANTIGRAVITY_DATA_DIR = settings.dataDir
    env.ANTIGRAVITY_IDE_CLI = settings.ideCliPath
    env.AGY_CLI_PATH = settings.agyCliPath
    env.ANTIGRAVITY_APP_NAME = settings.appName
    env.ANTIGRAVITY_STORAGE_JSON = settings.storageJsonPath
    env.PROJECTS_ROOTS = settings.projectsRoots
    env.BROWSER_DEFAULT_DIR = settings.browserDefaultDir
    env.ALLOW_UNRESTRICTED_FS = String(settings.allowUnrestrictedFs)
    env.IDE_FOCUS_CHAT_SHORTCUT = settings.focusChatShortcut
    env.IDE_SUBMIT_KEY = settings.submitKey
    env.AUTO_SUBMIT = String(settings.autoSubmit)
    env.MIRROR_ENABLED = String(settings.mirrorEnabled)
    env.SHOW_PROGRESS = String(settings.showProgress)
    env.SEND_TEMP_MEDIA = String(settings.sendTempMedia)
    env.RESTORE_CLIPBOARD = String(settings.restoreClipboard)
    env.REALTIME_SYNC_ENABLED = String(settings.realtimeSyncEnabled)
    env.REALTIME_DEBOUNCE_MS = String(settings.realtimeDebounceMs)
    env.POLL_INTERVAL_SEC = String(settings.pollIntervalSec)
    env.POLL_FALLBACK_INTERVAL_SEC = String(settings.pollFallbackIntervalSec)
    env.TOPIC_SYNC_INTERVAL_SEC = String(settings.topicSyncIntervalSec)
    env.INFO_DELETE_DELAY_SEC = String(settings.infoDeleteDelaySec)
    env.HOOK_SERVER_ENABLED = String(settings.hookServerEnabled)
    env.HOOK_SERVER_HOST = settings.hookServerHost
    env.HOOK_SERVER_PORT = String(settings.hookServerPort)
    return env
  }

  private async startLocal(): Promise<void> {
    if (this.disposed) return
    this.clearTimers()
    if (this.child) {
      this.log('Bot is already running.')
      return
    }

    const secrets = await this.secretStore.load()
    const settings = readBridgeSettings()

    if (!secrets.botToken || !isValidBotToken(secrets.botToken)) {
      this.setStatus({
        phase: 'needs_setup',
        role: 'leader',
        pid: null,
        leaderPid: process.pid,
        startedAt: null,
        message: 'Enter a valid Telegram Bot Token in Settings.',
        lastError: null,
      })
      return
    }

    if (
      settings.hookServerEnabled &&
      (!isValidHostOrIp(settings.hookServerHost) || !isLoopbackHost(settings.hookServerHost))
    ) {
      this.setStatus({
        phase: 'error',
        role: 'leader',
        pid: null,
        leaderPid: process.pid,
        startedAt: null,
        message: 'Hook Server only supports loopback hosts (127.0.0.1, localhost, ::1).',
        lastError: 'Plaintext HTTP Hook Server cannot bind to a non-loopback or invalid host.',
      })
      return
    }

    if (
      settings.hookServerEnabled &&
      secrets.hookServerToken &&
      secrets.hookServerToken.length < MIN_HOOK_TOKEN_LENGTH
    ) {
      this.setStatus({
        phase: 'error',
        role: 'leader',
        pid: null,
        leaderPid: process.pid,
        startedAt: null,
        message: `Hook Server Token must be at least ${MIN_HOOK_TOKEN_LENGTH} characters.`,
        lastError: 'Generate or update the Hook Server Token in Settings.',
      })
      return
    }

    if (!isValidHookPort(settings.hookServerPort)) {
      this.setStatus({
        phase: 'error',
        role: 'leader',
        pid: null,
        leaderPid: process.pid,
        startedAt: null,
        message: 'Invalid Hook Server port.',
        lastError: 'Port must be between 1 and 65535.',
      })
      return
    }

    await this.refreshDiagnostics()
    if (!this.lastPythonProbe.executable || !this.lastPythonProbe.depsOk) {
      const msg = this.lastPythonProbe.executable
        ? `Missing Python packages: ${this.lastPythonProbe.missingDeps.join(', ')}`
        : 'Python 3.10+ not found.'
      this.setStatus({
        phase: 'needs_setup',
        role: 'leader',
        pid: null,
        leaderPid: process.pid,
        startedAt: null,
        message: msg,
        lastError: msg,
      })
      this.log(msg)
      return
    }

    const botScript = path.join(this.context.extensionPath, 'bot.py')
    if (!fs.existsSync(botScript)) {
      const msg = `bot.py not found at ${botScript}`
      this.setStatus({
        phase: 'error',
        role: 'leader',
        pid: null,
        leaderPid: process.pid,
        startedAt: null,
        message: msg,
        lastError: msg,
      })
      return
    }

    const hookWarning = await this.syncHookTargetFileIfInstalled()
    if (hookWarning) {
      this.log(hookWarning)
    }
    this.stopRequested = false
    this.lastStderrTail = ''

    this.setStatus({
      phase: 'starting',
      role: 'leader',
      pid: null,
      leaderPid: process.pid,
      startedAt: null,
      message: 'Starting Telegram bridge…',
      lastError: null,
    })

    const env = this.buildChildEnv(this.secretStore.getCached(), settings)
    const pythonExe = this.lastPythonProbe.executable
    this.log(`Starting bot.py via ${pythonExe}`)

    const proc = spawn(pythonExe, ['-u', botScript], {
      cwd: this.context.extensionPath,
      env,
      stdio: ['ignore', 'pipe', 'pipe'],
    })
    this.child = proc

    const startedAt = Date.now()
    this.setStatus({
      phase: 'running',
      role: 'leader',
      pid: proc.pid ?? null,
      leaderPid: process.pid,
      startedAt,
      message: 'Bot process running.',
      lastError: null,
    })

    this.healthyTimer = setTimeout(() => {
      if (this.child === proc) {
        this.status.restartAttempt = 0
        this.coordinator.writeStatusFile(this.status)
      }
    }, HEALTHY_UPTIME_MS)

    const createStreamHandler = (isErr: boolean) => {
      const decoder = new StringDecoder('utf8')
      let pending = ''
      let flushed = false

      const emitLine = (rawLine: string): void => {
        if (!rawLine.trim()) return
        const clean = this.secretStore.scrub(rawLine)
        if (isErr) {
          this.lastStderrTail = (this.lastStderrTail + clean + '\n').slice(-4096)
        }
        this.logPreScrubbed(clean)
        const botMatch = /Run polling for bot @([A-Za-z0-9_]+)/i.exec(clean)
        if (botMatch && botMatch[1]) {
          this.setStatus({ botUsername: `@${botMatch[1]}` })
        }
      }

      return {
        onData(chunk: Buffer): void {
          pending += decoder.write(chunk)
          let newlineIdx: number
          while ((newlineIdx = pending.indexOf('\n')) !== -1) {
            const line = pending.slice(0, newlineIdx).replace(/\r$/, '')
            pending = pending.slice(newlineIdx + 1)
            emitLine(line)
          }
          while (pending.length > MAX_OUTPUT_LINE_BUF) {
            let cut = MAX_OUTPUT_LINE_BUF
            const wsIdx = pending.lastIndexOf(' ', MAX_OUTPUT_LINE_BUF)
            if (wsIdx >= MAX_OUTPUT_LINE_BUF - 512) cut = wsIdx + 1
            const slice = pending.slice(0, cut)
            pending = pending.slice(cut)
            emitLine(slice)
          }
        },
        flush(): void {
          if (flushed) return
          flushed = true
          pending += decoder.end()
          if (pending.length > 0) {
            const rest = pending.replace(/\r$/, '')
            pending = ''
            emitLine(rest)
          }
        },
      }
    }

    const stdoutHandler = createStreamHandler(false)
    const stderrHandler = createStreamHandler(true)

    proc.stdout.on('data', (chunk: Buffer) => stdoutHandler.onData(chunk))
    proc.stdout.on('end', () => stdoutHandler.flush())
    proc.stderr.on('data', (chunk: Buffer) => stderrHandler.onData(chunk))
    proc.stderr.on('end', () => stderrHandler.flush())

    proc.on('error', (err) => {
      this.log(`Failed to spawn bot process: ${err.message}`)
      if (this.child === proc) this.child = null
      this.setStatus({
        phase: 'error',
        role: 'leader',
        pid: null,
        leaderPid: process.pid,
        startedAt: null,
        message: 'Failed to launch Python process.',
        lastError: this.secretStore.scrub(err.message),
      })
    })

    proc.on('close', (code, signal) => {
      stdoutHandler.flush()
      stderrHandler.flush()
      if (this.child === proc) this.child = null
      if (this.healthyTimer) {
        clearTimeout(this.healthyTimer)
        this.healthyTimer = null
      }
      const tail = this.lastStderrTail
      this.log(`bot.py exited (code=${code ?? 'null'}, signal=${signal ?? 'null'})`)

      if (!this.stopRequested && !this.disposed && /ModuleNotFoundError|ImportError/.test(tail)) {
        void this.refreshDiagnostics({ force: true, verifyImports: true })
      }

      if (this.stopRequested || this.disposed) {
        this.setStatus({
          phase: 'stopped',
          role: 'leader',
          pid: null,
          leaderPid: process.pid,
          startedAt: null,
          message: 'Stopped.',
          lastError: null,
          restartAttempt: 0,
        })
        return
      }

      if (/TelegramConflictError|terminated by other getUpdates/i.test(tail)) {
        this.setStatus({
          phase: 'conflict',
          role: 'leader',
          pid: null,
          leaderPid: process.pid,
          startedAt: null,
          message: 'Another bot instance is polling Telegram with this token.',
          lastError: 'Stop any standalone bot.py process or second client using this token, then restart.',
        })
        return
      }

      if (/Unauthorized|TELEGRAM_BOT_TOKEN is missing or invalid|TokenValidationError/i.test(tail)) {
        this.setStatus({
          phase: 'error',
          role: 'leader',
          pid: null,
          leaderPid: process.pid,
          startedAt: null,
          message: 'Telegram rejected the bot token.',
          lastError: 'Verify your @BotFather token in Settings and restart.',
        })
        return
      }

      const attempt = this.status.restartAttempt + 1
      if (attempt > MAX_RAPID_RESTARTS) {
        this.setStatus({
          phase: 'error',
          role: 'leader',
          pid: null,
          leaderPid: process.pid,
          startedAt: null,
          message: `Bot crashed repeatedly (${MAX_RAPID_RESTARTS} retries exhausted).`,
          lastError: 'Inspect Logs for details and fix configuration before restarting.',
          restartAttempt: attempt,
        })
        return
      }

      const delaySec = Math.min(30, 2 ** Math.min(attempt, 5))
      this.setStatus({
        phase: 'starting',
        role: 'leader',
        pid: null,
        leaderPid: process.pid,
        startedAt: null,
        message: `Exited unexpectedly; restarting in ${delaySec}s (attempt ${attempt}/${MAX_RAPID_RESTARTS})…`,
        lastError: `Exit code ${code ?? signal ?? 'unknown'}`,
        restartAttempt: attempt,
      })
      this.restartTimer = setTimeout(() => {
        this.restartTimer = null
        void this.startLocal()
      }, delaySec * 1000)
    })
  }

  private async stopLocal(): Promise<void> {
    this.clearTimers()
    this.stopRequested = true
    const proc = this.child
    if (!proc) {
      this.setStatus({
        phase: 'stopped',
        role: 'leader',
        pid: null,
        leaderPid: process.pid,
        startedAt: null,
        message: 'Stopped.',
        lastError: null,
        restartAttempt: 0,
      })
      return
    }

    this.setStatus({
      phase: 'stopping',
      role: 'leader',
      message: 'Stopping bot…',
    })

    await new Promise<void>((resolve) => {
      let finished = false
      const done = (): void => {
        if (finished) return
        finished = true
        clearTimeout(killTimer)
        resolve()
      }
      proc.once('close', done)
      try {
        proc.kill('SIGTERM')
      } catch {
        done()
        return
      }
      const killTimer = setTimeout(() => {
        if (!finished) {
          this.log('Force-killing unresponsive bot process (SIGKILL).')
          try {
            proc.kill('SIGKILL')
          } catch {
            // Ignore.
          }
          setTimeout(done, 400)
        }
      }, 5000)
    })
    if (this.child === proc) this.child = null
  }

  private async restartLocal(): Promise<void> {
    await this.stopLocal()
    this.status.restartAttempt = 0
    await this.startLocal()
  }

  async testConnection(tokenOverride?: string): Promise<BotTestResult> {
    const token = (tokenOverride?.trim() || (await this.secretStore.load()).botToken).trim()
    if (!token) {
      return { ok: false, error: 'Bot token is empty.' }
    }
    if (!isValidBotToken(token)) {
      return { ok: false, error: 'Invalid token format (expected digits:alphanumeric from @BotFather).' }
    }

    const result = await new Promise<BotTestResult>((resolve) => {
      const req = https.request(
        {
          hostname: 'api.telegram.org',
          path: `/bot${token}/getMe`,
          method: 'GET',
          timeout: 10_000,
        },
        (res) => {
          let body = ''
          res.setEncoding('utf8')
          res.on('data', (chunk) => {
            if (body.length < 64 * 1024) body += chunk
          })
          res.on('end', () => {
            try {
              const parsed = JSON.parse(body) as {
                ok?: boolean
                description?: string
                result?: { id?: number; username?: string; first_name?: string }
              }
              if (parsed.ok && parsed.result) {
                resolve({
                  ok: true,
                  botId: parsed.result.id,
                  username: parsed.result.username ? `@${parsed.result.username}` : undefined,
                  firstName: parsed.result.first_name,
                })
              } else {
                const desc = scrubSecrets(String(parsed.description || `HTTP ${res.statusCode ?? 0}`), [token])
                resolve({ ok: false, error: desc })
              }
            } catch {
              resolve({ ok: false, error: `Unexpected Telegram API response (HTTP ${res.statusCode ?? 0}).` })
            }
          })
        },
      )
      req.on('timeout', () => {
        req.destroy()
        resolve({ ok: false, error: 'Request to api.telegram.org timed out.' })
      })
      req.on('error', (err) => {
        resolve({ ok: false, error: scrubSecrets(err.message, [token]) })
      })
      req.end()
    })

    this.lastTestResult = result
    if (result.ok && result.username && this.coordinator.isLeader()) {
      this.setStatus({ botUsername: result.username })
    }
    this.log(
      result.ok
        ? `Telegram connection check succeeded (${result.username ?? 'bot ok'}).`
        : `Telegram connection check failed: ${result.error ?? 'unknown error'}`,
    )
    return result
  }

  async installDependencies(): Promise<void> {
    if (this.installingDeps) {
      throw new Error('Dependency installation is already running.')
    }
    this.installingDeps = true
    try {
      const settings = readBridgeSettings()
      const probe = await detectPython(settings.pythonPath, this.context.globalStorageUri.fsPath)
      if (!probe.executable) {
        throw new Error('Python 3.10+ executable not found. Install Python 3.10+ or set Python Path.')
      }
      const reqPath = path.join(this.context.extensionPath, 'requirements.txt')
      this.showLogs()
      await installDependenciesIntoVenv(
        probe.executable,
        this.context.globalStorageUri.fsPath,
        reqPath,
        (line) => this.log(`[pip] ${line}`),
      )
      await this.refreshDiagnostics({ force: true, verifyImports: true })
    } finally {
      this.installingDeps = false
    }
  }

  private formatHookUrl(host: string, port: number): string {
    const cleanHost = host.trim()
    if (!isValidHostOrIp(cleanHost)) {
      throw new Error(`Invalid Hook Server host: ${cleanHost}`)
    }
    if (!isLoopbackHost(cleanHost)) {
      throw new Error(
        'Refusing non-loopback plaintext HTTP Hook Server host; use 127.0.0.1, localhost, or ::1.',
      )
    }
    if (!isValidHookPort(port)) {
      throw new Error('Hook Server Port must be an integer between 1 and 65535.')
    }
    const urlHost =
      cleanHost.includes(':') && !cleanHost.startsWith('[') ? `[${cleanHost}]` : cleanHost
    return `http://${urlHost}:${port}/hook`
  }

  private async ensureHookToken(): Promise<string> {
    const existing = this.secretStore.getCached().hookServerToken
    if (existing) {
      if (existing.length < MIN_HOOK_TOKEN_LENGTH) {
        throw new Error(`Hook Server Token must be at least ${MIN_HOOK_TOKEN_LENGTH} characters.`)
      }
      return existing
    }
    const generated = this.secretStore.generateHookToken()
    await this.secretStore.setHookServerToken(generated)
    this.log('Auto-generated Hook Server Token and saved it in Keychain.')
    return generated
  }

  private async resolveAbsolutePythonExecutable(): Promise<string> {
    if (this.lastPythonProbe.executable && path.isAbsolute(this.lastPythonProbe.executable)) {
      return this.lastPythonProbe.executable
    }
    await this.refreshDiagnostics({ force: true })
    if (this.lastPythonProbe.executable && path.isAbsolute(this.lastPythonProbe.executable)) {
      return this.lastPythonProbe.executable
    }
    throw new Error('Could not resolve an absolute Python 3.10+ executable path.')
  }

  async saveFromSettings(
    secretsPatch: {
      botToken?: string
      clearBotToken?: boolean
      allowedUserIds?: string
      forumChatId?: string
      hookServerToken?: string
      clearHookServerToken?: boolean
    },
    settingsPatch: Partial<BridgeSettings>,
    shouldRestart: boolean,
  ): Promise<{ warnings: string[] }> {
    const warnings: string[] = []

    // Validate ALL inputs before mutating Keychain or IDE settings.
    let nextBotToken: string | undefined
    if (secretsPatch.clearBotToken) {
      nextBotToken = ''
    } else if (typeof secretsPatch.botToken === 'string' && secretsPatch.botToken.trim()) {
      const clean = secretsPatch.botToken.trim()
      if (!isValidBotToken(clean)) {
        throw new Error('Invalid Telegram Bot Token format.')
      }
      nextBotToken = clean
    }

    let nextAllowedUserIds: string | undefined
    if (typeof secretsPatch.allowedUserIds === 'string') {
      const parsed = parseAllowedUserIds(secretsPatch.allowedUserIds)
      if (parsed.invalid.length > 0) {
        throw new Error(`Invalid Allowed User IDs: ${parsed.invalid.join(', ')}`)
      }
      nextAllowedUserIds = parsed.value
    }

    let nextForumChatId: string | undefined
    if (typeof secretsPatch.forumChatId === 'string') {
      const parsed = normalizeForumChatId(secretsPatch.forumChatId)
      if (!parsed.valid) {
        throw new Error('Invalid Forum Supergroup Chat ID (use -100... or a t.me/c/... link).')
      }
      nextForumChatId = parsed.value
    }

    let nextHookServerToken: string | undefined
    if (secretsPatch.clearHookServerToken) {
      nextHookServerToken = ''
    } else if (
      typeof secretsPatch.hookServerToken === 'string' &&
      secretsPatch.hookServerToken.trim()
    ) {
      const clean = secretsPatch.hookServerToken.trim()
      if (clean.length < MIN_HOOK_TOKEN_LENGTH) {
        throw new Error(`Hook Server Token must be at least ${MIN_HOOK_TOKEN_LENGTH} characters.`)
      }
      nextHookServerToken = clean
    }

    if (
      settingsPatch.hookServerHost !== undefined &&
      typeof settingsPatch.hookServerHost !== 'string'
    ) {
      throw new Error('Hook Server Host must be a string.')
    }
    const validatedSettings = validateBridgeSettingsPatch(settingsPatch)

    const currentSettings = readBridgeSettings()
    const effectiveHost = validatedSettings.hookServerHost ?? currentSettings.hookServerHost
    const effectivePort = validatedSettings.hookServerPort ?? currentSettings.hookServerPort
    const effectiveHookEnabled =
      validatedSettings.hookServerEnabled ?? currentSettings.hookServerEnabled

    if (!isValidHostOrIp(effectiveHost)) {
      throw new Error(`Invalid Hook Server Host: ${effectiveHost}`)
    }
    if (!isValidHookPort(effectivePort)) {
      throw new Error('Hook Server Port must be an integer between 1 and 65535.')
    }
    if (effectiveHookEnabled && !isLoopbackHost(effectiveHost)) {
      throw new Error(
        'Refusing non-loopback plaintext HTTP Hook Server host; use 127.0.0.1, localhost, or ::1.',
      )
    }

    // All validation passed; persist Keychain secrets and settings.
    if (nextBotToken !== undefined) {
      await this.secretStore.setBotToken(nextBotToken)
    }
    if (nextAllowedUserIds !== undefined) {
      await this.secretStore.setAllowedUserIds(nextAllowedUserIds)
    }
    if (nextForumChatId !== undefined) {
      await this.secretStore.setForumChatId(nextForumChatId)
    }
    if (nextHookServerToken !== undefined) {
      await this.secretStore.setHookServerToken(nextHookServerToken)
    }

    await updateBridgeSettings(validatedSettings)
    await this.secretStore.load()
    this.invalidateDiagnostics()

    const hookWarning = await this.syncHookTargetFileIfInstalled()
    if (hookWarning) {
      warnings.push(hookWarning)
    }

    if (!this.secretStore.getCached().allowedUserIds) {
      warnings.push('Allowed User IDs is empty: send /start to your bot in Telegram to retrieve your ID.')
    }

    if (shouldRestart) {
      await this.restart()
    } else if (this.coordinator.isLeader() && !this.secretStore.getCached().botToken) {
      await this.stopLocal()
      this.setStatus({
        phase: 'needs_setup',
        role: 'leader',
        message: 'Telegram Bot Token is not configured yet.',
      })
    }

    return { warnings }
  }

  async importEnvFile(explicitPath?: string): Promise<number> {
    let targetPath = explicitPath
    if (!targetPath) {
      const legacy = this.findLegacyEnvPath()
      const defaultUri = legacy ? vscode.Uri.file(legacy) : vscode.Uri.file(os.homedir())
      const picked = await vscode.window.showOpenDialog({
        canSelectMany: false,
        canSelectFolders: false,
        canSelectFiles: true,
        defaultUri,
        openLabel: 'Import .env Credentials',
        filters: { 'Environment files': ['env'], 'All files': ['*'] },
      })
      if (!picked || picked.length === 0 || !picked[0]) {
        return 0
      }
      targetPath = picked[0].fsPath
    }

    const raw = fs.readFileSync(targetPath, 'utf8')
    const parsed = parseDotEnv(raw)

    // Validate credentials BEFORE mutating Keychain.
    let nextBotToken: string | undefined
    if (parsed.TELEGRAM_BOT_TOKEN) {
      if (!isValidBotToken(parsed.TELEGRAM_BOT_TOKEN)) {
        throw new Error('TELEGRAM_BOT_TOKEN in selected .env file has invalid format.')
      }
      nextBotToken = parsed.TELEGRAM_BOT_TOKEN.trim()
    }

    let nextAllowedUserIds: string | undefined
    if (parsed.ALLOWED_USER_IDS !== undefined && parsed.ALLOWED_USER_IDS.trim() !== '') {
      const ids = parseAllowedUserIds(parsed.ALLOWED_USER_IDS)
      if (ids.invalid.length > 0) {
        throw new Error(`Invalid ALLOWED_USER_IDS in .env file: ${ids.invalid.join(', ')}`)
      }
      if (ids.value) {
        nextAllowedUserIds = ids.value
      }
    }

    let nextForumChatId: string | undefined
    if (parsed.FORUM_CHAT_ID) {
      const forum = normalizeForumChatId(parsed.FORUM_CHAT_ID)
      if (!forum.valid) {
        throw new Error('FORUM_CHAT_ID in selected .env file has invalid format.')
      }
      nextForumChatId = forum.value
    }

    let nextHookServerToken: string | undefined
    if (parsed.HOOK_SERVER_TOKEN) {
      const clean = parsed.HOOK_SERVER_TOKEN.trim()
      if (clean.length < MIN_HOOK_TOKEN_LENGTH) {
        throw new Error(
          `HOOK_SERVER_TOKEN in selected .env file must be at least ${MIN_HOOK_TOKEN_LENGTH} characters.`,
        )
      }
      nextHookServerToken = clean
    }

    const boolOf = (k: string): boolean | undefined => {
      const v = parsed[k]?.trim().toLowerCase()
      if (!v) return undefined
      if (['1', 'true', 'yes', 'on'].includes(v)) return true
      if (['0', 'false', 'no', 'off'].includes(v)) return false
      return undefined
    }
    const numOf = (k: string): number | undefined => {
      const v = parsed[k]?.trim()
      if (!v) return undefined
      const n = Number(v)
      return Number.isFinite(n) ? n : undefined
    }

    const nonCredCandidates: Array<[string, () => Partial<BridgeSettings>]> = [
      ['ANTIGRAVITY_DATA_DIR', () => ({ dataDir: parsed.ANTIGRAVITY_DATA_DIR })],
      ['ANTIGRAVITY_IDE_CLI', () => ({ ideCliPath: parsed.ANTIGRAVITY_IDE_CLI })],
      ['AGY_CLI_PATH', () => ({ agyCliPath: parsed.AGY_CLI_PATH })],
      ['ANTIGRAVITY_APP_NAME', () => ({ appName: parsed.ANTIGRAVITY_APP_NAME })],
      ['ANTIGRAVITY_STORAGE_JSON', () => ({ storageJsonPath: parsed.ANTIGRAVITY_STORAGE_JSON })],
      ['PROJECTS_ROOTS', () => ({ projectsRoots: parsed.PROJECTS_ROOTS })],
      ['BROWSER_DEFAULT_DIR', () => ({ browserDefaultDir: parsed.BROWSER_DEFAULT_DIR })],
      ['ALLOW_UNRESTRICTED_FS', () => { const b = boolOf('ALLOW_UNRESTRICTED_FS'); return b === undefined ? {} : { allowUnrestrictedFs: b } }],
      ['IDE_FOCUS_CHAT_SHORTCUT', () => {
        const v = parsed.IDE_FOCUS_CHAT_SHORTCUT?.trim().toLowerCase()
        return v === 'cmd+l' || v === 'cmd+shift+l' || v === 'none' ? { focusChatShortcut: v } : {}
      }],
      ['IDE_SUBMIT_KEY', () => {
        const v = parsed.IDE_SUBMIT_KEY?.trim().toLowerCase()
        return v === 'ctrl+enter' || v === 'cmd+enter' || v === 'enter' ? { submitKey: v } : {}
      }],
      ['AUTO_SUBMIT', () => { const b = boolOf('AUTO_SUBMIT'); return b === undefined ? {} : { autoSubmit: b } }],
      ['MIRROR_ENABLED', () => { const b = boolOf('MIRROR_ENABLED'); return b === undefined ? {} : { mirrorEnabled: b } }],
      ['SHOW_PROGRESS', () => { const b = boolOf('SHOW_PROGRESS'); return b === undefined ? {} : { showProgress: b } }],
      ['SEND_TEMP_MEDIA', () => { const b = boolOf('SEND_TEMP_MEDIA'); return b === undefined ? {} : { sendTempMedia: b } }],
      ['RESTORE_CLIPBOARD', () => { const b = boolOf('RESTORE_CLIPBOARD'); return b === undefined ? {} : { restoreClipboard: b } }],
      ['REALTIME_SYNC_ENABLED', () => { const b = boolOf('REALTIME_SYNC_ENABLED'); return b === undefined ? {} : { realtimeSyncEnabled: b } }],
      ['REALTIME_DEBOUNCE_MS', () => { const n = numOf('REALTIME_DEBOUNCE_MS'); return n === undefined ? {} : { realtimeDebounceMs: n } }],
      ['POLL_INTERVAL_SEC', () => { const n = numOf('POLL_INTERVAL_SEC'); return n === undefined ? {} : { pollIntervalSec: n } }],
      ['POLL_FALLBACK_INTERVAL_SEC', () => { const n = numOf('POLL_FALLBACK_INTERVAL_SEC'); return n === undefined ? {} : { pollFallbackIntervalSec: n } }],
      ['TOPIC_SYNC_INTERVAL_SEC', () => { const n = numOf('TOPIC_SYNC_INTERVAL_SEC'); return n === undefined ? {} : { topicSyncIntervalSec: n } }],
      ['INFO_DELETE_DELAY_SEC', () => { const n = numOf('INFO_DELETE_DELAY_SEC'); return n === undefined ? {} : { infoDeleteDelaySec: n } }],
      ['HOOK_SERVER_ENABLED', () => { const b = boolOf('HOOK_SERVER_ENABLED'); return b === undefined ? {} : { hookServerEnabled: b } }],
      ['HOOK_SERVER_HOST', () => ({ hookServerHost: parsed.HOOK_SERVER_HOST?.trim() })],
      ['HOOK_SERVER_PORT', () => { const n = numOf('HOOK_SERVER_PORT'); return n === undefined ? {} : { hookServerPort: n } }],
    ]

    const presentNonCredKeys = nonCredCandidates
      .filter(([k]) => parsed[k] !== undefined && parsed[k] !== '')
      .map(([k]) => k)

    let importNonCreds = false
    if (presentNonCredKeys.length > 0) {
      const privileged = presentNonCredKeys.filter((k) => PRIVILEGED_ENV_KEYS.has(k))
      const detail =
        privileged.length > 0
          ? `Privileged keys detected: ${privileged.join(', ')}. Other non-credential keys: ${presentNonCredKeys.filter((k) => !PRIVILEGED_ENV_KEYS.has(k)).join(', ') || 'none'}.`
          : `Non-credential keys detected: ${presentNonCredKeys.join(', ')}.`
      const choice = await vscode.window.showWarningMessage(
        `This .env file contains non-credential settings. Import only credentials by default, or import all keys? ${detail}`,
        { modal: true },
        'Import All',
        'Credentials Only',
      )
      importNonCreds = choice === 'Import All'
    }

    const settingsPatch: Partial<BridgeSettings> = {}
    let settingsCount = 0
    if (importNonCreds) {
      for (const [k, extract] of nonCredCandidates) {
        if (parsed[k] === undefined || parsed[k] === '') continue
        const piece = extract()
        for (const [sk, sv] of Object.entries(piece) as Array<[keyof BridgeSettings, unknown]>) {
          if (sv === undefined) continue
          const err = validateBridgeSetting(sk, sv)
          if (err) {
            throw new Error(`Invalid ${k} in .env file: ${err}`)
          }
          ;(settingsPatch as Record<string, unknown>)[sk] = sv
          settingsCount++
        }
      }

      if (settingsPatch.hookServerHost !== undefined) {
        if (!isValidHostOrIp(settingsPatch.hookServerHost)) {
          throw new Error(`Invalid HOOK_SERVER_HOST in .env file: ${settingsPatch.hookServerHost}`)
        }
      }
      const currentSettings = readBridgeSettings()
      const effectiveHost = settingsPatch.hookServerHost ?? currentSettings.hookServerHost
      const effectiveHookEnabled =
        settingsPatch.hookServerEnabled ?? currentSettings.hookServerEnabled
      if (effectiveHookEnabled && !isLoopbackHost(effectiveHost)) {
        throw new Error(
          'Refusing non-loopback HOOK_SERVER_HOST in .env file (plaintext HTTP only supports 127.0.0.1, localhost, or ::1).',
        )
      }
      await this.secretStore.load()
      const effectiveHookToken =
        nextHookServerToken ?? this.secretStore.getCached().hookServerToken
      if (effectiveHookToken && effectiveHookToken.length < MIN_HOOK_TOKEN_LENGTH) {
        throw new Error(
          `Hook Server Token must be at least ${MIN_HOOK_TOKEN_LENGTH} characters.`,
        )
      }
    }

    let count = 0
    if (nextBotToken !== undefined) {
      await this.secretStore.setBotToken(nextBotToken)
      count++
    }
    if (nextAllowedUserIds !== undefined) {
      await this.secretStore.setAllowedUserIds(nextAllowedUserIds)
      count++
    }
    if (nextForumChatId !== undefined) {
      await this.secretStore.setForumChatId(nextForumChatId)
      count++
    }
    if (nextHookServerToken !== undefined) {
      await this.secretStore.setHookServerToken(nextHookServerToken)
      count++
    }

    if (Object.keys(settingsPatch).length > 0) {
      await updateBridgeSettings(settingsPatch)
      count += settingsCount
    }

    await this.secretStore.load()
    this.invalidateDiagnostics()
    await this.syncHookTargetFileIfInstalled()
    this.log(`Imported ${count} setting(s) from .env into Keychain and IDE settings (values not logged).`)
    return count
  }

  private async syncHookTargetFileIfInstalled(): Promise<string | null> {
    if (!isLifecycleHookInstalled()) return null
    const settings = readBridgeSettings()
    try {
      const url = this.formatHookUrl(settings.hookServerHost, settings.hookServerPort)
      await this.secretStore.load()
      const token = await this.ensureHookToken()
      writeFileAtomic0600(
        this.hookTargetFile,
        JSON.stringify({ url, token }, null, 2) + '\n',
      )
      return null
    } catch (err: unknown) {
      const msg = this.secretStore.scrub(err instanceof Error ? err.message : String(err))
      this.log(`Failed to sync hook_target.json: ${msg}`)
      return `Failed to sync lifecycle hook target: ${msg}`
    }
  }

  async installHooks(): Promise<void> {
    const settings = readBridgeSettings()
    await this.secretStore.load()
    const url = this.formatHookUrl(settings.hookServerHost, settings.hookServerPort)
    const token = await this.ensureHookToken()
    const pythonExe = await this.resolveAbsolutePythonExecutable()
    writeFileAtomic0600(
      this.hookTargetFile,
      JSON.stringify({ url, token }, null, 2) + '\n',
    )
    const installer = path.join(this.context.extensionPath, 'hooks', 'install_hooks.py')
    await this.runHelper(pythonExe, [installer, '--python', pythonExe, '--hook-target-file', this.hookTargetFile])
    this.invalidateDiagnostics()
    this.log('Installed Antigravity lifecycle hooks in ~/.gemini/config/hooks.json.')
  }

  async removeHooks(): Promise<void> {
    const installer = path.join(this.context.extensionPath, 'hooks', 'install_hooks.py')
    const pythonExe = await this.resolveAbsolutePythonExecutable()
    await this.runHelper(pythonExe, [installer, '--remove'])
    try {
      if (fs.existsSync(this.hookTargetFile)) {
        fs.unlinkSync(this.hookTargetFile)
      }
    } catch {
      // Ignore.
    }
    this.invalidateDiagnostics()
    this.log('Removed Antigravity lifecycle hooks from ~/.gemini/config/hooks.json.')
  }

  private runHelper(exe: string, args: string[]): Promise<void> {
    return new Promise((resolve, reject) => {
      execFile(
        exe,
        args,
        {
          cwd: os.homedir(),
          env: { ...process.env, PYTHONSAFEPATH: '1' },
          timeout: 10_000,
          encoding: 'utf8',
        },
        (err, stdout, stderr) => {
          if (stdout?.trim()) this.log(stdout.trim())
          if (stderr?.trim()) this.log(stderr.trim())
          if (err) reject(new Error(this.secretStore.scrub(stderr || err.message)))
          else resolve()
        },
      )
    })
  }

  dispose(): void {
    this.disposed = true
    this.clearTimers()
    this.stopFollowerWatcher()
    if (this.child) {
      const proc = this.child
      this.child = null
      this.stopRequested = true
      try {
        proc.kill('SIGTERM')
      } catch {
        // Ignore.
      }
    }
    this.coordinator.dispose()
    this.onStatusEmitter.dispose()
    this.output.dispose()
  }
}
