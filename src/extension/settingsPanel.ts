import * as vscode from 'vscode'
import type { BridgeManager } from './bridgeManager'
import { createNonce } from './security'
import { updateBridgeSettings } from './settingsStore'
import type { SettingsIncomingMessage, SettingsOutgoingMessage } from './types'

export class SettingsPanel implements vscode.Disposable {
  private static current: SettingsPanel | undefined
  private readonly panel: vscode.WebviewPanel
  private readonly disposables: vscode.Disposable[] = []
  private disposed = false

  static show(context: vscode.ExtensionContext, manager: BridgeManager): void {
    if (SettingsPanel.current) {
      SettingsPanel.current.panel.reveal(vscode.ViewColumn.Active)
      if (SettingsPanel.current.panel.visible) {
        void SettingsPanel.current.pushState({ skipDiagnosticsRefresh: true })
      }
      return
    }
    const panel = vscode.window.createWebviewPanel(
      'antigravityTgBridge.settings',
      'Antigravity Telegram Bridge — Settings',
      vscode.ViewColumn.Active,
      {
        enableScripts: true,
        retainContextWhenHidden: true,
        localResourceRoots: [vscode.Uri.joinPath(context.extensionUri, 'dist')],
      },
    )
    SettingsPanel.current = new SettingsPanel(context, manager, panel)
  }

  private constructor(
    private readonly context: vscode.ExtensionContext,
    private readonly manager: BridgeManager,
    panel: vscode.WebviewPanel,
  ) {
    this.panel = panel
    this.panel.webview.html = this.buildHtml(panel.webview)

    this.disposables.push(
      panel.onDidDispose(() => this.dispose()),
      panel.onDidChangeViewState((e) => {
        if (e.webviewPanel.visible) {
          void this.pushState({ skipDiagnosticsRefresh: true })
        }
      }),
      panel.webview.onDidReceiveMessage((msg: SettingsIncomingMessage) => {
        void this.handleMessage(msg)
      }),
      manager.onDidChangeStatus(() => {
        void this.pushState({ skipDiagnosticsRefresh: true })
      }),
    )
  }

  private post(msg: SettingsOutgoingMessage): void {
    if (this.disposed) return
    void this.panel.webview.postMessage(msg)
  }

  async pushState(opts?: {
    forceDiagnostics?: boolean
    skipDiagnosticsRefresh?: boolean
  }): Promise<void> {
    if (this.disposed || !this.panel.visible) return
    const data = await this.manager.buildSettingsPayload(opts)
    if (this.disposed || !this.panel.visible) return
    this.post({ type: 'state', data })
  }

  private async handleMessage(msg: SettingsIncomingMessage): Promise<void> {
    if (!msg || typeof msg !== 'object' || typeof msg.type !== 'string') return
    try {
      switch (msg.type) {
        case 'ready':
          await this.pushState()
          break
        case 'refresh':
          await this.pushState({ forceDiagnostics: true })
          break
        case 'setLanguage':
          if (msg.language === 'auto' || msg.language === 'en' || msg.language === 'ru') {
            await updateBridgeSettings({ uiLanguage: msg.language })
            await this.pushState({ skipDiagnosticsRefresh: true })
          }
          break
        case 'save': {
          this.post({ type: 'busy', action: 'save' })
          const res = await this.manager.saveFromSettings(
            msg.secrets && typeof msg.secrets === 'object' ? msg.secrets : {},
            msg.settings && typeof msg.settings === 'object' ? msg.settings : {},
            Boolean(msg.restart),
          )
          this.post({ type: 'saved' })
          await this.pushState()
          if (res.warnings.length > 0) {
            this.post({ type: 'toast', level: 'info', text: res.warnings.join(' ') })
          } else {
            this.post({
              type: 'toast',
              level: 'success',
              text: msg.restart ? 'Settings saved and bot restarted.' : 'Settings saved securely.',
            })
          }
          break
        }
        case 'start':
          this.post({ type: 'busy', action: 'start' })
          await this.manager.start()
          break
        case 'stop':
          this.post({ type: 'busy', action: 'stop' })
          await this.manager.stop()
          break
        case 'restart':
          this.post({ type: 'busy', action: 'restart' })
          await this.manager.restart()
          break
        case 'testConnection': {
          this.post({ type: 'busy', action: 'test' })
          const override =
            typeof msg.botTokenOverride === 'string' ? msg.botTokenOverride : undefined
          const result = await this.manager.testConnection(override)
          this.post({ type: 'testResult', result })
          break
        }
        case 'generateHookToken':
          this.post({
            type: 'generatedHookToken',
            token: this.manager.secretStore.generateHookToken(),
          })
          break
        case 'installDependencies':
          this.post({ type: 'busy', action: 'deps' })
          await this.manager.installDependencies()
          await this.pushState({ skipDiagnosticsRefresh: true })
          this.post({ type: 'toast', level: 'success', text: 'Python dependencies installed.' })
          break
        case 'importEnv': {
          this.post({ type: 'busy', action: 'importEnv' })
          const count = await this.manager.importEnvFile()
          await this.pushState()
          if (count > 0) {
            this.post({ type: 'importedEnv', count })
            this.post({
              type: 'toast',
              level: 'success',
              text: `Imported ${count} value(s) into Keychain & IDE settings.`,
            })
          }
          break
        }
        case 'installHooks':
          this.post({ type: 'busy', action: 'hooks' })
          await this.manager.installHooks()
          await this.pushState()
          this.post({ type: 'toast', level: 'success', text: 'Lifecycle hooks installed.' })
          break
        case 'removeHooks':
          this.post({ type: 'busy', action: 'hooks' })
          await this.manager.removeHooks()
          await this.pushState()
          this.post({ type: 'toast', level: 'info', text: 'Lifecycle hooks removed.' })
          break
        case 'showLogs':
          this.manager.showLogs()
          break
        case 'openAccessibilitySettings':
          if (process.platform === 'darwin') {
            await vscode.env.openExternal(
              vscode.Uri.parse('x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility'),
            )
          }
          break
      }
    } catch (err: unknown) {
      const raw = err instanceof Error ? err.message : String(err)
      const safe = this.manager.secretStore.scrub(raw)
      this.post({ type: 'toast', level: 'error', text: safe })
      this.manager.log(`Settings action failed (${msg.type}): ${safe}`)
    } finally {
      this.post({ type: 'busy', action: null })
    }
  }

  private buildHtml(webview: vscode.Webview): string {
    const nonce = createNonce()
    const scriptUri = webview.asWebviewUri(
      vscode.Uri.joinPath(this.context.extensionUri, 'dist', 'settings.js'),
    )
    return `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'nonce-${nonce}'; style-src 'nonce-${nonce}'; img-src ${webview.cspSource} data:;" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Antigravity Telegram Bridge — Settings</title>
  <style nonce="${nonce}">
    :root {
      color-scheme: light dark;
      --radius: 10px;
      --border: var(--vscode-widget-border, rgba(128, 128, 128, 0.25));
      --surface: var(--vscode-editorWidget-background, rgba(128, 128, 128, 0.06));
      --muted: var(--vscode-descriptionForeground);
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 24px 28px 64px;
      font-family: var(--vscode-font-family);
      font-size: 13px;
      line-height: 1.5;
      color: var(--vscode-foreground);
      background: var(--vscode-editor-background);
    }
    .container {
      max-width: 920px;
      margin: 0 auto;
      display: flex;
      flex-direction: column;
      gap: 18px;
    }
    header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 16px;
      flex-wrap: wrap;
      border-bottom: 1px solid var(--border);
      padding-bottom: 14px;
    }
    .title-group h1 {
      margin: 0;
      font-size: 20px;
      font-weight: 650;
      letter-spacing: -0.01em;
    }
    .title-group p {
      margin: 4px 0 0;
      color: var(--muted);
      font-size: 12.5px;
    }
    .lang-toggle {
      display: inline-flex;
      border: 1px solid var(--border);
      border-radius: 6px;
      overflow: hidden;
    }
    .lang-toggle button {
      border: none;
      border-radius: 0;
      padding: 5px 10px;
      background: transparent;
      color: var(--muted);
      font-size: 12px;
      font-weight: 600;
    }
    .lang-toggle button.active {
      background: var(--vscode-button-background);
      color: var(--vscode-button-foreground);
    }
    .card {
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: var(--radius);
      padding: 18px 20px;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }
    .card-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      flex-wrap: wrap;
    }
    .card h2 {
      margin: 0;
      font-size: 14.5px;
      font-weight: 650;
    }
    .card-sub {
      color: var(--muted);
      font-size: 12px;
      margin: 2px 0 0;
    }
    .status-bar {
      display: flex;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
    }
    .dot {
      width: 10px;
      height: 10px;
      border-radius: 999px;
      background: var(--vscode-disabledForeground);
      flex-shrink: 0;
    }
    .dot.ok { background: #2ea043; }
    .dot.warn { background: #d29922; }
    .dot.err { background: #f85149; }
    .pill {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      font-size: 11.5px;
      padding: 2px 8px;
      border-radius: 999px;
      border: 1px solid var(--border);
      color: var(--muted);
    }
    .pill.ok { color: #3fb950; border-color: rgba(63,185,80,0.45); }
    .pill.warn { color: #e3b341; border-color: rgba(227,179,65,0.45); }
    .pill.err { color: #f85149; border-color: rgba(248,81,73,0.45); }
    .btn-row {
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      align-items: center;
    }
    button {
      border: 1px solid var(--vscode-button-border, transparent);
      border-radius: 6px;
      padding: 6px 12px;
      font-family: inherit;
      font-size: 12.5px;
      cursor: pointer;
      background: var(--vscode-button-secondaryBackground);
      color: var(--vscode-button-secondaryForeground);
    }
    button:hover:not(:disabled) {
      background: var(--vscode-button-secondaryHoverBackground);
    }
    button.primary {
      background: var(--vscode-button-background);
      color: var(--vscode-button-foreground);
      font-weight: 600;
    }
    button.primary:hover:not(:disabled) {
      background: var(--vscode-button-hoverBackground);
    }
    button.danger {
      color: #f85149;
      border-color: rgba(248, 81, 73, 0.35);
      background: transparent;
    }
    button:disabled {
      opacity: 0.5;
      cursor: default;
    }
    .security-note {
      font-size: 12px;
      padding: 10px 12px;
      border-radius: 7px;
      border: 1px solid rgba(46, 160, 67, 0.35);
      background: rgba(46, 160, 67, 0.08);
      color: var(--vscode-foreground);
    }
    .grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 14px;
    }
    @media (max-width: 720px) {
      .grid { grid-template-columns: 1fr; }
    }
    .field {
      display: flex;
      flex-direction: column;
      gap: 5px;
    }
    .field.full { grid-column: 1 / -1; }
    label {
      font-size: 12.5px;
      font-weight: 600;
    }
    .hint {
      font-size: 11.5px;
      color: var(--muted);
    }
    input[type="text"],
    input[type="password"],
    input[type="number"],
    select {
      width: 100%;
      padding: 7px 9px;
      border-radius: 6px;
      border: 1px solid var(--vscode-input-border, var(--border));
      background: var(--vscode-input-background);
      color: var(--vscode-input-foreground);
      font-family: inherit;
      font-size: 12.5px;
    }
    input:focus, select:focus {
      outline: 1px solid var(--vscode-focusBorder);
      outline-offset: -1px;
    }
    .input-group {
      display: flex;
      gap: 6px;
      align-items: center;
    }
    .input-group input { flex: 1; }
    .checkbox-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(230px, 1fr));
      gap: 10px;
    }
    .checkbox-row {
      display: flex;
      align-items: flex-start;
      gap: 8px;
      font-size: 12.5px;
      cursor: pointer;
    }
    .checkbox-row input {
      margin-top: 3px;
    }
    details > summary {
      cursor: pointer;
      font-weight: 650;
      font-size: 13.5px;
      list-style: none;
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    details > summary::after {
      content: '▾';
      color: var(--muted);
    }
    details:not([open]) > summary::after {
      content: '▸';
    }
    details .details-body {
      margin-top: 14px;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }
    .save-footer {
      position: sticky;
      bottom: 0;
      display: flex;
      justify-content: flex-end;
      gap: 10px;
      padding: 12px 16px;
      border: 1px solid var(--border);
      border-radius: var(--radius);
      background: var(--vscode-editor-background);
      box-shadow: 0 -6px 18px rgba(0, 0, 0, 0.14);
    }
    .toast {
      position: fixed;
      top: 14px;
      right: 18px;
      max-width: 420px;
      padding: 10px 14px;
      border-radius: 8px;
      font-size: 12.5px;
      border: 1px solid var(--border);
      background: var(--vscode-notifications-background, var(--surface));
      color: var(--vscode-notifications-foreground, var(--vscode-foreground));
      box-shadow: 0 6px 24px rgba(0, 0, 0, 0.25);
      z-index: 100;
    }
    .toast.ok { border-color: rgba(63,185,80,0.6); }
    .toast.err { border-color: rgba(248,81,73,0.7); }
    .test-result {
      font-size: 12px;
      padding: 7px 10px;
      border-radius: 6px;
      border: 1px solid var(--border);
    }
    .test-result.ok { border-color: rgba(63,185,80,0.5); color: #3fb950; }
    .test-result.err { border-color: rgba(248,81,73,0.5); color: #f85149; }
    .kv-list {
      display: grid;
      grid-template-columns: max-content 1fr;
      gap: 6px 14px;
      font-size: 12px;
    }
    .kv-k { color: var(--muted); }
    .kv-v { font-family: var(--vscode-editor-font-family, monospace); word-break: break-all; }
  </style>
</head>
<body>
  <div id="root"></div>
  <script nonce="${nonce}" src="${scriptUri}"></script>
</body>
</html>`
  }

  dispose(): void {
    if (this.disposed) return
    this.disposed = true
    if (SettingsPanel.current === this) {
      SettingsPanel.current = undefined
    }
    this.panel.dispose()
    for (const d of this.disposables) d.dispose()
  }
}
