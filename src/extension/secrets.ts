import * as crypto from 'node:crypto'
import * as vscode from 'vscode'
import { maskSecret, scrubSecrets } from './security'
import type { BridgeSecrets, SecretSummary } from './types'

const KEY_BOT_TOKEN = 'antigravityTgBridge.secret.botToken'
const KEY_ALLOWED_USER_IDS = 'antigravityTgBridge.secret.allowedUserIds'
const KEY_FORUM_CHAT_ID = 'antigravityTgBridge.secret.forumChatId'
const KEY_HOOK_SERVER_TOKEN = 'antigravityTgBridge.secret.hookServerToken'

export class SecretStore {
  private cached: BridgeSecrets = {
    botToken: '',
    allowedUserIds: '',
    forumChatId: '',
    hookServerToken: '',
  }
  private cachedSensitiveIds: string[] = []

  constructor(private readonly secrets: vscode.SecretStorage) {}

  private rebuildSensitiveIds(): void {
    const ids: string[] = []
    for (const part of this.cached.allowedUserIds.split(/[,\s]+/)) {
      const clean = part.trim()
      if (/^\d{5,}$/.test(clean)) ids.push(clean)
    }
    for (const part of this.cached.forumChatId.split(/[,\s]+/)) {
      const clean = part.trim()
      if (/^-?\d+$/.test(clean) && clean.replace(/^-/, '').length >= 5) {
        ids.push(clean)
        if (clean.startsWith('-100') && clean.length >= 9) {
          ids.push(clean.slice(4))
        }
      }
    }
    this.cachedSensitiveIds = ids
  }

  async load(): Promise<BridgeSecrets> {
    const [botToken, allowedUserIds, forumChatId, hookServerToken] = await Promise.all([
      this.secrets.get(KEY_BOT_TOKEN),
      this.secrets.get(KEY_ALLOWED_USER_IDS),
      this.secrets.get(KEY_FORUM_CHAT_ID),
      this.secrets.get(KEY_HOOK_SERVER_TOKEN),
    ])
    this.cached = {
      botToken: (botToken ?? '').trim(),
      allowedUserIds: (allowedUserIds ?? '').trim(),
      forumChatId: (forumChatId ?? '').trim(),
      hookServerToken: (hookServerToken ?? '').trim(),
    }
    this.rebuildSensitiveIds()
    return { ...this.cached }
  }

  getCached(): BridgeSecrets {
    return { ...this.cached }
  }

  getSummary(): SecretSummary {
    return {
      hasBotToken: Boolean(this.cached.botToken),
      botTokenHint: maskSecret(this.cached.botToken),
      allowedUserIds: this.cached.allowedUserIds,
      hasForumChatId: Boolean(this.cached.forumChatId),
      forumChatId: this.cached.forumChatId,
      hasHookServerToken: Boolean(this.cached.hookServerToken),
      hookServerTokenHint: maskSecret(this.cached.hookServerToken),
    }
  }

  async setBotToken(token: string): Promise<void> {
    const clean = token.trim()
    if (!clean) {
      await this.secrets.delete(KEY_BOT_TOKEN)
    } else {
      await this.secrets.store(KEY_BOT_TOKEN, clean)
    }
    this.cached.botToken = clean
  }

  async setAllowedUserIds(value: string): Promise<void> {
    const clean = value.trim()
    if (!clean) {
      await this.secrets.delete(KEY_ALLOWED_USER_IDS)
    } else {
      await this.secrets.store(KEY_ALLOWED_USER_IDS, clean)
    }
    this.cached.allowedUserIds = clean
    this.rebuildSensitiveIds()
  }

  async setForumChatId(value: string): Promise<void> {
    const clean = value.trim()
    if (!clean) {
      await this.secrets.delete(KEY_FORUM_CHAT_ID)
    } else {
      await this.secrets.store(KEY_FORUM_CHAT_ID, clean)
    }
    this.cached.forumChatId = clean
    this.rebuildSensitiveIds()
  }

  async setHookServerToken(value: string): Promise<void> {
    const clean = value.trim()
    if (!clean) {
      await this.secrets.delete(KEY_HOOK_SERVER_TOKEN)
    } else {
      await this.secrets.store(KEY_HOOK_SERVER_TOKEN, clean)
    }
    this.cached.hookServerToken = clean
  }

  generateHookToken(): string {
    return crypto.randomBytes(24).toString('base64url')
  }

  scrub(text: string): string {
    return scrubSecrets(
      text,
      [this.cached.botToken, this.cached.hookServerToken],
      this.cachedSensitiveIds,
    )
  }

  onDidChange(listener: () => void): vscode.Disposable {
    return this.secrets.onDidChange((e) => {
      if (
        e.key === KEY_BOT_TOKEN ||
        e.key === KEY_ALLOWED_USER_IDS ||
        e.key === KEY_FORUM_CHAT_ID ||
        e.key === KEY_HOOK_SERVER_TOKEN
      ) {
        listener()
      }
    })
  }
}
