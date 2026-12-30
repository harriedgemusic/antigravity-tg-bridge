import * as vscode from 'vscode'
import { isValidHostOrIp } from './security'
import type { BridgeSettings, UiLanguage } from './types'

const SECTION = 'antigravityTgBridge'

type SettingValidator =
  | { kind: 'boolean' }
  | { kind: 'string'; validate?: (v: string) => boolean; reason?: string }
  | { kind: 'enum'; values: ReadonlyArray<string> }
  | { kind: 'number'; min: number; max: number; integer?: boolean }

const SETTINGS_SCHEMA: Record<keyof BridgeSettings, SettingValidator> = {
  autoStart: { kind: 'boolean' },
  pythonPath: { kind: 'string' },
  autoSubmit: { kind: 'boolean' },
  mirrorEnabled: { kind: 'boolean' },
  showProgress: { kind: 'boolean' },
  sendTempMedia: { kind: 'boolean' },
  restoreClipboard: { kind: 'boolean' },
  focusChatShortcut: { kind: 'enum', values: ['cmd+l', 'cmd+shift+l', 'none'] },
  submitKey: { kind: 'enum', values: ['ctrl+enter', 'cmd+enter', 'enter'] },
  projectsRoots: { kind: 'string' },
  browserDefaultDir: { kind: 'string' },
  allowUnrestrictedFs: { kind: 'boolean' },
  realtimeSyncEnabled: { kind: 'boolean' },
  realtimeDebounceMs: { kind: 'number', min: 10, max: 2000 },
  pollIntervalSec: { kind: 'number', min: 0.25, max: 30 },
  pollFallbackIntervalSec: { kind: 'number', min: 0.5, max: 60 },
  topicSyncIntervalSec: { kind: 'number', min: 1, max: 300 },
  infoDeleteDelaySec: { kind: 'number', min: 0.1, max: 30 },
  hookServerEnabled: { kind: 'boolean' },
  hookServerHost: {
    kind: 'string',
    validate: (v) => v.length > 0 && isValidHostOrIp(v),
    reason: 'must be a valid hostname, IPv4, or IPv6 literal',
  },
  hookServerPort: { kind: 'number', min: 1, max: 65535, integer: true },
  appName: { kind: 'string' },
  ideCliPath: { kind: 'string' },
  agyCliPath: { kind: 'string' },
  dataDir: { kind: 'string' },
  storageJsonPath: { kind: 'string' },
  uiLanguage: { kind: 'enum', values: ['auto', 'en', 'ru'] },
}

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

export function validateBridgeSetting(key: keyof BridgeSettings, value: unknown): string | null {
  const rule = SETTINGS_SCHEMA[key]
  switch (rule.kind) {
    case 'boolean':
      return typeof value === 'boolean' ? null : `Setting '${key}' must be a boolean.`
    case 'string':
      if (typeof value !== 'string') return `Setting '${key}' must be a string.`
      if (value.includes('\0')) return `Setting '${key}' must not contain NUL bytes.`
      if (rule.validate && !rule.validate(value)) {
        return `Setting '${key}' ${rule.reason ?? 'is invalid'}.`
      }
      return null
    case 'enum':
      return typeof value === 'string' && rule.values.includes(value)
        ? null
        : `Setting '${key}' must be one of: ${rule.values.join(', ')}.`
    case 'number':
      if (typeof value !== 'number' || !Number.isFinite(value)) {
        return `Setting '${key}' must be a finite number.`
      }
      if (rule.integer && !Number.isInteger(value)) {
        return `Setting '${key}' must be an integer.`
      }
      if (value < rule.min || value > rule.max) {
        return `Setting '${key}' must be between ${rule.min} and ${rule.max}.`
      }
      return null
  }
}

export function validateBridgeSettingsPatch(partial: unknown): Partial<BridgeSettings> {
  if (typeof partial !== 'object' || partial === null || Array.isArray(partial)) {
    throw new Error('Settings patch must be a plain object.')
  }
  const src = partial as Record<string, unknown>
  const clean: Record<string, unknown> = {}
  for (const key of SETTINGS_KEYS) {
    if (!Object.prototype.hasOwnProperty.call(src, key) || src[key] === undefined) continue
    let val = src[key]
    if (key === 'hookServerHost' && typeof val === 'string') {
      val = val.trim() || '127.0.0.1'
    }
    const err = validateBridgeSetting(key, val)
    if (err) {
      throw new Error(err)
    }
    clean[key] = val
  }
  return clean as Partial<BridgeSettings>
}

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
  const validated = validateBridgeSettingsPatch(partial)
  const cfg = vscode.workspace.getConfiguration(SECTION)
  const updates: PromiseLike<void>[] = []
  for (const key of SETTINGS_KEYS) {
    if (Object.prototype.hasOwnProperty.call(validated, key) && validated[key] !== undefined) {
      updates.push(cfg.update(key, validated[key], vscode.ConfigurationTarget.Global))
    }
  }
  await Promise.all(updates)
}

export function resolveUiLanguage(pref: 'auto' | 'en' | 'ru'): UiLanguage {
  if (pref === 'en' || pref === 'ru') return pref
  return vscode.env.language.toLowerCase().startsWith('ru') ? 'ru' : 'en'
}
