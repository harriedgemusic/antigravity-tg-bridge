import * as vscode from 'vscode'
import type { BridgeSettings, UiLanguage } from './types'

const SECTION = 'antigravityTgBridge'

export const SETTINGS_KEYS: ReadonlyArray<keyof BridgeSettings> = [
  'autoStart',
  'pythonPath',
  'autoSubmit',
  'mirrorEnabled',
  'showProgress',
  'sendTempMedia',
  'restoreClipboard',
  'focusChatShortcut',
  'submitKey',
  'projectsRoots',
  'browserDefaultDir',
  'allowUnrestrictedFs',
  'realtimeSyncEnabled',
  'realtimeDebounceMs',
  'pollIntervalSec',
  'pollFallbackIntervalSec',
  'topicSyncIntervalSec',
  'infoDeleteDelaySec',
  'hookServerEnabled',
  'hookServerHost',
  'hookServerPort',
  'appName',
  'ideCliPath',
  'agyCliPath',
  'dataDir',
  'storageJsonPath',
  'uiLanguage',
]

export function readBridgeSettings(): BridgeSettings {
  const cfg = vscode.workspace.getConfiguration(SECTION)
  return {
    autoStart: cfg.get<boolean>('autoStart', true),
    pythonPath: cfg.get<string>('pythonPath', '').trim(),
    autoSubmit: cfg.get<boolean>('autoSubmit', true),
    mirrorEnabled: cfg.get<boolean>('mirrorEnabled', true),
    showProgress: cfg.get<boolean>('showProgress', true),
    sendTempMedia: cfg.get<boolean>('sendTempMedia', true),
    restoreClipboard: cfg.get<boolean>('restoreClipboard', true),
    focusChatShortcut: cfg.get<'cmd+l' | 'cmd+shift+l' | 'none'>('focusChatShortcut', 'cmd+l'),
    submitKey: cfg.get<'ctrl+enter' | 'cmd+enter' | 'enter'>('submitKey', 'ctrl+enter'),
    projectsRoots: cfg.get<string>('projectsRoots', '~/Documents/repos').trim(),
    browserDefaultDir: cfg.get<string>('browserDefaultDir', '~/Documents/repos').trim(),
    allowUnrestrictedFs: cfg.get<boolean>('allowUnrestrictedFs', false),
    realtimeSyncEnabled: cfg.get<boolean>('realtimeSyncEnabled', true),
    realtimeDebounceMs: cfg.get<number>('realtimeDebounceMs', 40),
    pollIntervalSec: cfg.get<number>('pollIntervalSec', 0.8),
    pollFallbackIntervalSec: cfg.get<number>('pollFallbackIntervalSec', 5.0),
    topicSyncIntervalSec: cfg.get<number>('topicSyncIntervalSec', 15.0),
    infoDeleteDelaySec: cfg.get<number>('infoDeleteDelaySec', 1.0),
    hookServerEnabled: cfg.get<boolean>('hookServerEnabled', true),
    hookServerHost: cfg.get<string>('hookServerHost', '127.0.0.1').trim() || '127.0.0.1',
    hookServerPort: cfg.get<number>('hookServerPort', 8765),
    appName: cfg.get<string>('appName', 'Antigravity IDE').trim() || 'Antigravity IDE',
    ideCliPath: cfg
      .get<string>(
        'ideCliPath',
        '/Applications/Antigravity IDE.app/Contents/Resources/app/bin/antigravity-ide',
      )
      .trim(),
    agyCliPath: cfg.get<string>('agyCliPath', '~/.gemini/bin/agy').trim(),
    dataDir: cfg.get<string>('dataDir', '~/.gemini/antigravity').trim(),
    storageJsonPath: cfg
      .get<string>(
        'storageJsonPath',
        '~/Library/Application Support/Antigravity IDE/User/globalStorage/storage.json',
      )
      .trim(),
    uiLanguage: cfg.get<'auto' | 'en' | 'ru'>('uiLanguage', 'auto'),
  }
}

export async function updateBridgeSettings(partial: Partial<BridgeSettings>): Promise<void> {
  const cfg = vscode.workspace.getConfiguration(SECTION)
  const updates: PromiseLike<void>[] = []
  for (const key of SETTINGS_KEYS) {
    if (Object.prototype.hasOwnProperty.call(partial, key) && partial[key] !== undefined) {
      updates.push(cfg.update(key, partial[key], vscode.ConfigurationTarget.Global))
    }
  }
  await Promise.all(updates)
}

export function resolveUiLanguage(pref: 'auto' | 'en' | 'ru'): UiLanguage {
  if (pref === 'en' || pref === 'ru') return pref
  return vscode.env.language.toLowerCase().startsWith('ru') ? 'ru' : 'en'
}
