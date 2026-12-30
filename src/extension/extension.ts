import * as vscode from 'vscode'
import { BridgeManager } from './bridgeManager'
import { SecretStore } from './secrets'
import { SettingsPanel } from './settingsPanel'
import { SidebarViewProvider } from './sidebarView'
import type { BridgeStatus } from './types'

function formatStatusBar(status: BridgeStatus): { text: string; tooltip: string; color?: vscode.ThemeColor } {
  switch (status.phase) {
    case 'running':
      return {
        text: `$(radio-tower) TG: On${status.botUsername ? ` (${status.botUsername})` : ''}`,
        tooltip: `Antigravity Telegram Bridge running (PID ${status.pid ?? '?'}) — Click for Settings`,
      }
    case 'shared':
      return {
        text: `$(radio-tower) TG: Shared${status.botUsername ? ` (${status.botUsername})` : ''}`,
        tooltip: `Antigravity Telegram Bridge managed by leader window (PID ${status.leaderPid ?? '?'}) — Click for Settings`,
      }
    case 'starting':
      return {
        text: '$(sync~spin) TG: Starting…',
        tooltip: status.message,
      }
    case 'stopping':
      return {
        text: '$(sync~spin) TG: Stopping…',
        tooltip: status.message,
      }
    case 'needs_setup':
      return {
        text: '$(key) TG: Setup',
        tooltip: `${status.message} — Click to open Settings`,
        color: new vscode.ThemeColor('statusBarItem.warningForeground'),
      }
    case 'conflict':
      return {
        text: '$(warning) TG: Conflict',
        tooltip: status.lastError || status.message,
        color: new vscode.ThemeColor('statusBarItem.errorForeground'),
      }
    case 'error':
      return {
        text: '$(error) TG: Error',
        tooltip: status.lastError || status.message,
        color: new vscode.ThemeColor('statusBarItem.errorForeground'),
      }
    default:
      return {
        text: '$(circle-slash) TG: Off',
        tooltip: 'Antigravity Telegram Bridge is stopped — Click for Settings',
      }
  }
}

export async function activate(context: vscode.ExtensionContext): Promise<void> {
  const secretStore = new SecretStore(context.secrets)
  const manager = new BridgeManager(context, secretStore)
  const sidebar = new SidebarViewProvider(context, manager)

  const statusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 95)
  statusBar.command = 'antigravityTgBridge.openSettings'
  statusBar.show()

  const applyStatusBar = (status: BridgeStatus): void => {
    const view = formatStatusBar(status)
    statusBar.text = view.text
    statusBar.tooltip = view.tooltip
    statusBar.color = view.color
  }

  context.subscriptions.push(
    manager,
    sidebar,
    statusBar,
    manager.onDidChangeStatus(applyStatusBar),
    secretStore.onDidChange(() => {
      void sidebar.pushState()
    }),
    vscode.window.registerWebviewViewProvider(SidebarViewProvider.viewType, sidebar),
    vscode.commands.registerCommand('antigravityTgBridge.openSettings', () => {
      SettingsPanel.show(context, manager)
    }),
    vscode.commands.registerCommand('antigravityTgBridge.start', async () => {
      await manager.start()
    }),
    vscode.commands.registerCommand('antigravityTgBridge.stop', async () => {
      await manager.stop()
    }),
    vscode.commands.registerCommand('antigravityTgBridge.restart', async () => {
      await manager.restart()
    }),
    vscode.commands.registerCommand('antigravityTgBridge.showLogs', () => {
      manager.showLogs()
    }),
    vscode.commands.registerCommand('antigravityTgBridge.testConnection', async () => {
      const res = await manager.testConnection()
      if (res.ok) {
        void vscode.window.showInformationMessage(
          `Telegram Bot connected${res.username ? `: ${res.username}` : ''}.`,
        )
      } else {
        void vscode.window.showErrorMessage(`Telegram connection failed: ${res.error ?? 'Unknown error'}`)
      }
    }),
    vscode.commands.registerCommand('antigravityTgBridge.installDependencies', async () => {
      try {
        await manager.installDependencies()
        void vscode.window.showInformationMessage('Python dependencies installed for Telegram Bridge.')
      } catch (err: unknown) {
        const msg = err instanceof Error ? err.message : String(err)
        void vscode.window.showErrorMessage(`Failed to install dependencies: ${manager.secretStore.scrub(msg)}`)
      }
    }),
    vscode.commands.registerCommand('antigravityTgBridge.importEnv', async () => {
      try {
        const count = await manager.importEnvFile()
        if (count > 0) {
          void vscode.window.showInformationMessage(`Imported ${count} value(s) securely from .env.`)
          await manager.restart()
        }
      } catch (err: unknown) {
        const msg = err instanceof Error ? err.message : String(err)
        void vscode.window.showErrorMessage(`Failed to import .env: ${manager.secretStore.scrub(msg)}`)
      }
    }),
    vscode.commands.registerCommand('antigravityTgBridge.installHooks', async () => {
      try {
        await manager.installHooks()
        void vscode.window.showInformationMessage('Antigravity lifecycle hooks installed.')
      } catch (err: unknown) {
        const msg = err instanceof Error ? err.message : String(err)
        void vscode.window.showErrorMessage(`Failed to install hooks: ${manager.secretStore.scrub(msg)}`)
      }
    }),
    vscode.commands.registerCommand('antigravityTgBridge.removeHooks', async () => {
      try {
        await manager.removeHooks()
        void vscode.window.showInformationMessage('Antigravity lifecycle hooks removed.')
      } catch (err: unknown) {
        const msg = err instanceof Error ? err.message : String(err)
        void vscode.window.showErrorMessage(`Failed to remove hooks: ${manager.secretStore.scrub(msg)}`)
      }
    }),
  )

  await manager.initialize()
  applyStatusBar(manager.getStatus())

  if (manager.getStatus().phase === 'needs_setup' && !secretStore.getSummary().hasBotToken) {
    void vscode.window
      .showInformationMessage(
        'Antigravity Telegram Bridge needs your Telegram Bot Token to start.',
        'Open Settings',
      )
      .then((pick) => {
        if (pick === 'Open Settings') {
          SettingsPanel.show(context, manager)
        }
      })
  }
}

export function deactivate(): void {
  // Disposal of BridgeManager stops the child process and releases leader lock.
}
