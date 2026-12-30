import * as vscode from 'vscode'
import type { BridgeManager } from './bridgeManager'
import { createNonce } from './security'
import { readBridgeSettings, resolveUiLanguage } from './settingsStore'
import type { SidebarIncomingMessage, SidebarOutgoingMessage } from './types'

export class SidebarViewProvider implements vscode.WebviewViewProvider, vscode.Disposable {
  static readonly viewType = 'antigravityTgBridge.statusView'
  private view: vscode.WebviewView | undefined
  private readonly disposables: vscode.Disposable[] = []
  private viewDisposables: vscode.Disposable[] = []

  constructor(
    private readonly context: vscode.ExtensionContext,
    private readonly manager: BridgeManager,
  ) {
    this.disposables.push(
      manager.onDidChangeStatus(() => {
        void this.pushState()
      }),
    )
  }

  private disposeViewListeners(): void {
    for (const d of this.viewDisposables) d.dispose()
    this.viewDisposables = []
  }

  resolveWebviewView(webviewView: vscode.WebviewView): void {
    this.disposeViewListeners()
    this.view = webviewView
    webviewView.webview.options = {
      enableScripts: true,
      localResourceRoots: [vscode.Uri.joinPath(this.context.extensionUri, 'dist')],
    }
    webviewView.webview.html = this.buildHtml(webviewView.webview)

    this.viewDisposables.push(
      webviewView.webview.onDidReceiveMessage((msg: SidebarIncomingMessage) => {
        void this.handleMessage(msg)
      }),
      webviewView.onDidChangeVisibility(() => {
        if (webviewView.visible) {
          void this.pushState()
        }
      }),
      webviewView.onDidDispose(() => {
        if (this.view === webviewView) {
          this.view = undefined
          this.disposeViewListeners()
        }
      }),
    )
  }

  private async handleMessage(msg: SidebarIncomingMessage): Promise<void> {
    if (!msg || typeof msg.type !== 'string') return
    switch (msg.type) {
      case 'ready':
        await this.pushState()
        break
      case 'openSettings':
        await vscode.commands.executeCommand('antigravityTgBridge.openSettings')
        break
      case 'start':
        await this.manager.start()
        break
      case 'stop':
        await this.manager.stop()
        break
      case 'restart':
        await this.manager.restart()
        break
      case 'testConnection': {
        const result = await this.manager.testConnection()
        await this.pushState(result)
        break
      }
      case 'showLogs':
        this.manager.showLogs()
        break
    }
  }

  async pushState(lastTest?: SidebarOutgoingMessage['lastTest']): Promise<void> {
    if (!this.view || !this.view.visible) return
    const diag =
      this.manager.getCachedDiagnostics() ?? (await this.manager.refreshDiagnostics())
    if (!this.view || !this.view.visible) return
    const settings = readBridgeSettings()
    const payload: SidebarOutgoingMessage = {
      type: 'state',
      status: this.manager.getStatus(),
      hasBotToken: this.manager.secretStore.getSummary().hasBotToken,
      depsOk: diag.depsOk,
      accessibilityTrusted: diag.accessibilityTrusted,
      resolvedLanguage: resolveUiLanguage(settings.uiLanguage),
      lastTest: lastTest ?? this.manager.getLastTestResult(),
    }
    void this.view.webview.postMessage(payload)
  }

  private buildHtml(webview: vscode.Webview): string {
    const nonce = createNonce()
    const scriptUri = webview.asWebviewUri(
      vscode.Uri.joinPath(this.context.extensionUri, 'dist', 'sidebar.js'),
    )
    return `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'nonce-${nonce}'; style-src 'nonce-${nonce}'; img-src ${webview.cspSource} data:;" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Telegram Bridge</title>
  <style nonce="${nonce}">
    :root {
      color-scheme: light dark;
    }
    body {
      margin: 0;
      padding: 12px;
      font-family: var(--vscode-font-family);
      font-size: var(--vscode-font-size);
      color: var(--vscode-foreground);
      background: var(--vscode-sideBar-background);
    }
    .card {
      border: 1px solid var(--vscode-widget-border, rgba(128,128,128,0.25));
      border-radius: 8px;
      padding: 12px;
      background: var(--vscode-editorWidget-background, rgba(128,128,128,0.06));
      display: flex;
      flex-direction: column;
      gap: 10px;
    }
    .status-row {
      display: flex;
      align-items: center;
      gap: 8px;
      font-weight: 600;
    }
    .dot {
      width: 9px;
      height: 9px;
      border-radius: 999px;
      background: var(--vscode-disabledForeground);
      flex-shrink: 0;
    }
    .dot.ok { background: #2ea043; }
    .dot.warn { background: #d29922; }
    .dot.err { background: #f85149; }
    .meta {
      font-size: 12px;
      color: var(--vscode-descriptionForeground);
      line-height: 1.45;
      word-break: break-word;
    }
    .badges {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
    }
    .badge {
      font-size: 11px;
      padding: 2px 7px;
      border-radius: 999px;
      border: 1px solid var(--vscode-widget-border, rgba(128,128,128,0.3));
      color: var(--vscode-descriptionForeground);
    }
    .badge.ok { color: #3fb950; border-color: rgba(63,185,80,0.45); }
    .badge.warn { color: #e3b341; border-color: rgba(227,179,65,0.45); }
    .btn-grid {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 6px;
    }
    button {
      border: 1px solid var(--vscode-button-border, transparent);
      border-radius: 5px;
      padding: 6px 8px;
      font-family: inherit;
      font-size: 12px;
      cursor: pointer;
      background: var(--vscode-button-secondaryBackground);
      color: var(--vscode-button-secondaryForeground);
    }
    button:hover { background: var(--vscode-button-secondaryHoverBackground); }
    button.primary {
      background: var(--vscode-button-background);
      color: var(--vscode-button-foreground);
      grid-column: 1 / -1;
      font-weight: 600;
    }
    button.primary:hover { background: var(--vscode-button-hoverBackground); }
    button:disabled { opacity: 0.5; cursor: default; }
  </style>
</head>
<body>
  <div id="root"></div>
  <script nonce="${nonce}" src="${scriptUri}"></script>
</body>
</html>`
  }

  dispose(): void {
    this.disposeViewListeners()
    for (const d of this.disposables) d.dispose()
  }
}
