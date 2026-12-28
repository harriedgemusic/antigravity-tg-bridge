import assert from 'node:assert/strict'
import * as fs from 'node:fs'
import * as os from 'node:os'
import * as path from 'node:path'
import { test } from 'node:test'
import { LeaderCoordinator, writeFileAtomic0600 } from '../src/extension/ipc.ts'
import {
  createNonce,
  isLoopbackHost,
  isValidBotToken,
  isValidHookPort,
  maskSecret,
  normalizeForumChatId,
  parseAllowedUserIds,
  parseDotEnv,
  scrubSecrets,
} from '../src/extension/security.ts'
import type { BridgeStatus } from '../src/extension/types.ts'

test('token validation and masking', () => {
  const fakeToken = '123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefg'
  assert.equal(isValidBotToken(fakeToken), true)
  assert.equal(isValidBotToken('invalid'), false)
  assert.equal(isValidBotToken('123:short'), false)
  assert.equal(maskSecret(fakeToken), '••••defg')
  assert.equal(maskSecret('short'), '••••••')
  assert.equal(maskSecret(''), '')
})

test('scrubSecrets redacts known values, Telegram tokens, and GitHub tokens', () => {
  const fakeTg = '987654321:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567'
  const fakeGh = 'ghp_1234567890abcdefghijklmnopqr'
  const fakeHook = 'super-secret-hook-value'
  const input = `GET https://api.telegram.org/bot${fakeTg}/getMe failed; hook=${fakeHook}; gh=${fakeGh}`
  const scrubbed = scrubSecrets(input, [fakeTg, fakeHook])
  assert.equal(scrubbed.includes(fakeTg), false)
  assert.equal(scrubbed.includes(fakeHook), false)
  assert.equal(scrubbed.includes(fakeGh), false)
  assert.match(scrubbed, /\[REDACTED\]/)
})

test('allowed user IDs and forum chat ID parsing', () => {
  assert.deepEqual(parseAllowedUserIds('111, 222 111\n333'), {
    value: '111,222,333',
    invalid: [],
  })
  assert.deepEqual(parseAllowedUserIds('111, bad, -5'), {
    value: '111',
    invalid: ['bad', '-5'],
  })
  assert.deepEqual(normalizeForumChatId('https://t.me/c/2050123456/42'), {
    value: '-1002050123456',
    valid: true,
  })
  assert.deepEqual(normalizeForumChatId('-100999888777'), {
    value: '-100999888777',
    valid: true,
  })
  assert.deepEqual(normalizeForumChatId('not-a-chat'), {
    value: 'not-a-chat',
    valid: false,
  })
  assert.deepEqual(normalizeForumChatId(''), { value: '', valid: true })
})

test('loopback, port, dotenv, and nonce helpers', () => {
  assert.equal(isLoopbackHost('127.0.0.1'), true)
  assert.equal(isLoopbackHost('localhost'), true)
  assert.equal(isLoopbackHost('::1'), true)
  assert.equal(isLoopbackHost('0.0.0.0'), false)
  assert.equal(isValidHookPort(8765), true)
  assert.equal(isValidHookPort(0), false)
  assert.equal(isValidHookPort(70000), false)

  const parsed = parseDotEnv(`
    # comment
    TELEGRAM_BOT_TOKEN="abc:def"
    export ALLOWED_USER_IDS='123,456'
    EMPTY=
    PLAIN=hello=world
  `)
  assert.equal(parsed.TELEGRAM_BOT_TOKEN, 'abc:def')
  assert.equal(parsed.ALLOWED_USER_IDS, '123,456')
  assert.equal(parsed.EMPTY, '')
  assert.equal(parsed.PLAIN, 'hello=world')

  const n1 = createNonce()
  const n2 = createNonce()
  assert.equal(n1.length, 32)
  assert.notEqual(n1, n2)
})

test('LeaderCoordinator atomic lock, permissions, and IPC roundtrip', async () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'ag-tg-ipc-test-'))
  const sampleStatus: BridgeStatus = {
    phase: 'running',
    role: 'leader',
    pid: 4242,
    leaderPid: process.pid,
    startedAt: Date.now(),
    message: 'ok',
    lastError: null,
    botUsername: '@test_bot',
    restartAttempt: 0,
    updatedAt: Date.now(),
  }

  let receivedCmd = ''
  const leader = new LeaderCoordinator(tmpDir, async (cmd) => {
    receivedCmd = cmd
    return sampleStatus
  })
  const follower = new LeaderCoordinator(tmpDir, async () => sampleStatus)

  try {
    const lockFile = path.join(tmpDir, 'leader.lock')
    // Write a stale lock referencing a definitely dead PID.
    writeFileAtomic0600(
      lockFile,
      JSON.stringify({ pid: 999999, socketPath: '/tmp/nonexistent.sock', ipcToken: 'stale' }),
    )
    const fileMode = fs.statSync(lockFile).mode & 0o777
    assert.equal(fileMode, 0o600)

    const acquired = await leader.tryAcquireLeadership()
    assert.equal(acquired, true)
    assert.equal(leader.isLeader(), true)

    const sockMode = fs.statSync(leader.getSocketPath()).mode & 0o777
    assert.equal(sockMode, 0o600)
    assert.ok(leader.getSocketPath().length < 100)

    const second = await follower.tryAcquireLeadership()
    assert.equal(second, false)

    leader.writeStatusFile(sampleStatus)
    assert.equal(follower.readStatusFile()?.botUsername, '@test_bot')

    const resp = await follower.sendCommand('restart')
    assert.equal(resp.ok, true)
    assert.equal(receivedCmd, 'restart')
    assert.equal(resp.status?.pid, 4242)
  } finally {
    follower.dispose()
    leader.dispose()
    fs.rmSync(tmpDir, { recursive: true, force: true })
  }
})
