export type BridgePhase =
  | 'needs_setup'
  | 'stopped'
  | 'starting'
  | 'running'
  | 'shared'
  | 'stopping'
  | 'conflict'
  | 'error'

export type UiLanguage = 'en' | 'ru'

export interface BridgeSecrets {
  botToken: string
  allowedUserIds: string
  forumChatId: string
  hookServerToken: string
}

export interface SecretSummary {
  hasBotToken: boolean
  botTokenHint: string
  allowedUserIds: string
  hasForumChatId: boolean
  forumChatId: string
  hasHookServerToken: boolean
  hookServerTokenHint: string
}

export interface BridgeSettings {
  autoStart: boolean
  pythonPath: string
  autoSubmit: boolean
  mirrorEnabled: boolean
  showProgress: boolean
  sendTempMedia: boolean
  restoreClipboard: boolean
  focusChatShortcut: 'cmd+l' | 'cmd+shift+l' | 'none'
  submitKey: 'ctrl+enter' | 'cmd+enter' | 'enter'
  projectsRoots: string
  browserDefaultDir: string
  allowUnrestrictedFs: boolean
  realtimeSyncEnabled: boolean
  realtimeDebounceMs: number
  pollIntervalSec: number
  pollFallbackIntervalSec: number
  topicSyncIntervalSec: number
  infoDeleteDelaySec: number
  hookServerEnabled: boolean
  hookServerHost: string
  hookServerPort: number
  appName: string
  ideCliPath: string
  agyCliPath: string
  dataDir: string
  storageJsonPath: string
  uiLanguage: 'auto' | 'en' | 'ru'
}

export interface DiagnosticsInfo {
  pythonExecutable: string | null
  pythonVersion: string | null
  usingManagedVenv: boolean
  depsOk: boolean
  missingDeps: string[]
  accessibilityTrusted: boolean | null
  hooksInstalled: boolean
  runtimeDir: string
  hasLegacyEnv: boolean
  legacyEnvPath: string
}

export interface BotTestResult {
  ok: boolean
  username?: string
  firstName?: string
  botId?: number
  error?: string
}

export interface BridgeStatus {
  phase: BridgePhase
  role: 'leader' | 'follower' | 'none'
  pid: number | null
  leaderPid: number | null
  startedAt: number | null
  message: string
  lastError: string | null
  botUsername: string | null
  restartAttempt: number
  updatedAt: number
}

export interface SettingsPayload {
  status: BridgeStatus
  secrets: SecretSummary
  settings: BridgeSettings
  diagnostics: DiagnosticsInfo
  resolvedLanguage: UiLanguage
  platform: string
}

export type SettingsIncomingMessage =
  | { type: 'ready' }
  | { type: 'refresh' }
  | { type: 'setLanguage'; language: 'auto' | 'en' | 'ru' }
  | {
      type: 'save'
      restart: boolean
      secrets: {
        botToken?: string
        clearBotToken?: boolean
        allowedUserIds?: string
        forumChatId?: string
        hookServerToken?: string
        clearHookServerToken?: boolean
      }
      settings: Partial<BridgeSettings>
    }
  | { type: 'start' }
  | { type: 'stop' }
  | { type: 'restart' }
  | { type: 'testConnection'; botTokenOverride?: string }
  | { type: 'generateHookToken' }
  | { type: 'installDependencies' }
  | { type: 'importEnv' }
  | { type: 'installHooks' }
  | { type: 'removeHooks' }
  | { type: 'showLogs' }
  | { type: 'openAccessibilitySettings' }

export type SettingsOutgoingMessage =
  | { type: 'state'; data: SettingsPayload }
  | { type: 'toast'; level: 'info' | 'success' | 'error'; text: string }
  | { type: 'testResult'; result: BotTestResult }
  | { type: 'busy'; action: string | null }
  | { type: 'generatedHookToken'; token: string }
  | { type: 'importedEnv'; count: number }
  | { type: 'saved' }

export type SidebarIncomingMessage =
  | { type: 'ready' }
  | { type: 'openSettings' }
  | { type: 'start' }
  | { type: 'stop' }
  | { type: 'restart' }
  | { type: 'testConnection' }
  | { type: 'showLogs' }

export type SidebarOutgoingMessage = {
  type: 'state'
  status: BridgeStatus
  hasBotToken: boolean
  depsOk: boolean
  accessibilityTrusted: boolean | null
  resolvedLanguage: UiLanguage
  lastTest?: BotTestResult
}
