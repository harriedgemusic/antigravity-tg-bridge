import * as crypto from 'node:crypto'
import * as fs from 'node:fs'
import * as net from 'node:net'
import * as os from 'node:os'
import * as path from 'node:path'
import { isProcessAlive } from './security.ts'
import type { BridgeStatus } from './types.ts'

export type IpcCommand = 'status' | 'start' | 'stop' | 'restart' | 'reload'

interface LockFileData {
  pid: number
  socketPath: string
  ipcToken: string
  startedAt: number
}

interface IpcRequest {
  token: string
  cmd: IpcCommand
}

interface IpcResponse {
  ok: boolean
  error?: string
  status?: BridgeStatus
}

function getUidString(): string {
  return typeof process.getuid === 'function' ? String(process.getuid()) : 'user'
}

export function computeSocketPath(runtimeDir: string): string {
  // macOS sun_path is capped at 104 bytes; keep socket under /tmp/ag-tg-<uid>/ (mode 0700).
  const dir = path.join(os.tmpdir(), `ag-tg-${getUidString()}`)
  let st: fs.Stats
  try {
    st = fs.lstatSync(dir)
  } catch (err: unknown) {
    if ((err as NodeJS.ErrnoException | null)?.code !== 'ENOENT') {
      throw err
    }
    try {
      fs.mkdirSync(dir, { mode: 0o700 })
    } catch (mkErr: unknown) {
      if ((mkErr as NodeJS.ErrnoException | null)?.code !== 'EEXIST') {
        throw mkErr
      }
    }
    st = fs.lstatSync(dir)
  }
  if (st.isSymbolicLink() || !st.isDirectory()) {
    throw new Error(`Unsafe IPC socket directory: ${dir}`)
  }
  if (typeof process.getuid === 'function' && st.uid !== process.getuid()) {
    throw new Error(`IPC socket directory is owned by unexpected uid: ${dir}`)
  }
  if ((st.mode & 0o077) !== 0) {
    fs.chmodSync(dir, 0o700)
    st = fs.lstatSync(dir)
    if (st.isSymbolicLink() || !st.isDirectory()) {
      throw new Error(`Unsafe IPC socket directory: ${dir}`)
    }
    if (typeof process.getuid === 'function' && st.uid !== process.getuid()) {
      throw new Error(`IPC socket directory is owned by unexpected uid: ${dir}`)
    }
    if ((st.mode & 0o077) !== 0) {
      throw new Error(`IPC socket directory has unsafe permissions: ${dir}`)
    }
  }
  const hash = crypto.createHash('sha256').update(runtimeDir).digest('hex').slice(0, 10)
  return path.join(dir, `b-${hash}.sock`)
}

export function writeFileAtomic0600(
  filePath: string,
  content: string,
  opts?: { fsync?: boolean },
): void {
  const doFsync = opts?.fsync ?? true
  const dir = path.dirname(filePath)
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 })
  const tmp = path.join(dir, `.${path.basename(filePath)}.${process.pid}.${crypto.randomBytes(4).toString('hex')}.tmp`)
  const fd = fs.openSync(tmp, 'w', 0o600)
  try {
    fs.writeFileSync(fd, content, 'utf8')
    if (doFsync) {
      fs.fsyncSync(fd)
    }
  } finally {
    fs.closeSync(fd)
  }
  fs.renameSync(tmp, filePath)
  try {
    fs.chmodSync(filePath, 0o600)
  } catch {
    // Best-effort.
  }
}

export class LeaderCoordinator {
  private readonly lockPath: string
  private readonly statusPath: string
  private readonly socketPath: string
  private readonly onCommand: (cmd: IpcCommand) => Promise<BridgeStatus>
  private readonly onStatusSnapshot?: (status: BridgeStatus) => void
  private server: net.Server | null = null
  private ipcToken = ''
  private leader = false
  private disposed = false

  constructor(
    runtimeDir: string,
    onCommand: (cmd: IpcCommand) => Promise<BridgeStatus>,
    onStatusSnapshot?: (status: BridgeStatus) => void,
  ) {
    this.onCommand = onCommand
    this.onStatusSnapshot = onStatusSnapshot
    fs.mkdirSync(runtimeDir, { recursive: true, mode: 0o700 })
    try {
      fs.chmodSync(runtimeDir, 0o700)
    } catch {
      // Best-effort.
    }
    this.lockPath = path.join(runtimeDir, 'leader.lock')
    this.statusPath = path.join(runtimeDir, 'bridge-status.json')
    this.socketPath = computeSocketPath(runtimeDir)
  }

  isLeader(): boolean {
    return this.leader
  }

  getSocketPath(): string {
    return this.socketPath
  }

  readStatusFile(): BridgeStatus | null {
    try {
      if (!fs.existsSync(this.statusPath)) return null
      const raw = JSON.parse(fs.readFileSync(this.statusPath, 'utf8')) as BridgeStatus
      if (raw && typeof raw === 'object' && typeof raw.phase === 'string') {
        return raw
      }
      return null
    } catch {
      return null
    }
  }

  writeStatusFile(status: BridgeStatus): void {
    if (!this.leader) return
    try {
      writeFileAtomic0600(this.statusPath, JSON.stringify(status, null, 2) + '\n', { fsync: false })
    } catch {
      // Ignore transient write failures on shutdown.
    }
  }

  private readLock(): LockFileData | null {
    try {
      const raw = JSON.parse(fs.readFileSync(this.lockPath, 'utf8')) as Partial<LockFileData>
      if (
        raw &&
        typeof raw.pid === 'number' &&
        typeof raw.socketPath === 'string' &&
        typeof raw.ipcToken === 'string'
      ) {
        return {
          pid: raw.pid,
          socketPath: raw.socketPath,
          ipcToken: raw.ipcToken,
          startedAt: typeof raw.startedAt === 'number' ? raw.startedAt : Date.now(),
        }
      }
      return null
    } catch {
      return null
    }
  }

  async tryAcquireLeadership(): Promise<boolean> {
    if (this.disposed) return false
    if (this.leader) return true

    for (let attempt = 0; attempt < 3; attempt++) {
      const token = crypto.randomBytes(16).toString('hex')
      const payload: LockFileData = {
        pid: process.pid,
        socketPath: this.socketPath,
        ipcToken: token,
        startedAt: Date.now(),
      }
      try {
        const fd = fs.openSync(this.lockPath, 'wx', 0o600)
        try {
          fs.writeFileSync(fd, JSON.stringify(payload) + '\n', 'utf8')
          fs.fsyncSync(fd)
        } finally {
          fs.closeSync(fd)
        }
        this.ipcToken = token
        this.leader = true
        const started = await this.startServer()
        if (!started) {
          this.releaseLeadership()
          return false
        }
        return true
      } catch (err: unknown) {
        const code = (err as NodeJS.ErrnoException | null)?.code
        if (code !== 'EEXIST') {
          return false
        }
        const existing = this.readLock()
        if (existing && isProcessAlive(existing.pid)) {
          return false
        }
        // Stale lock from a crashed window — clean up and retry.
        try {
          fs.unlinkSync(this.lockPath)
        } catch {
          return false
        }
      }
    }
    return false
  }

  private async startServer(): Promise<boolean> {
    if (this.server) return true
    try {
      if (fs.existsSync(this.socketPath)) {
        fs.unlinkSync(this.socketPath)
      }
    } catch {
      // Ignore.
    }

    return new Promise<boolean>((resolve, reject) => {
      const server = net.createServer((socket) => {
        let buf = ''
        socket.setEncoding('utf8')
        socket.on('data', (chunk) => {
          buf += chunk
          if (buf.length > 16 * 1024) {
            socket.destroy()
            return
          }
          const idx = buf.indexOf('\n')
          if (idx === -1) return
          const line = buf.slice(0, idx)
          buf = ''
          void this.handleSocketLine(socket, line)
        })
        socket.on('error', () => {
          // Ignore client disconnects.
        })
      })
      server.on('error', reject)
      server.listen(this.socketPath, () => {
        try {
          fs.chmodSync(this.socketPath, 0o600)
        } catch {
          // Best-effort.
        }
        this.server = server
        resolve(true)
      })
    }).catch(() => {
      // Release lock if socket listen fails.
      this.releaseLeadership()
      return false
    })
  }

  private async handleSocketLine(socket: net.Socket, line: string): Promise<void> {
    let req: IpcRequest
    try {
      req = JSON.parse(line) as IpcRequest
    } catch {
      socket.end(JSON.stringify({ ok: false, error: 'invalid_json' } satisfies IpcResponse) + '\n')
      return
    }
    const provided = typeof req.token === 'string' ? Buffer.from(req.token, 'utf8') : Buffer.alloc(0)
    const expected = Buffer.from(this.ipcToken, 'utf8')
    if (provided.length !== expected.length || !crypto.timingSafeEqual(provided, expected)) {
      socket.end(JSON.stringify({ ok: false, error: 'unauthorized' } satisfies IpcResponse) + '\n')
      return
    }
    const allowed: IpcCommand[] = ['status', 'start', 'stop', 'restart', 'reload']
    if (!allowed.includes(req.cmd)) {
      socket.end(JSON.stringify({ ok: false, error: 'unknown_command' } satisfies IpcResponse) + '\n')
      return
    }
    try {
      const status = await this.onCommand(req.cmd)
      socket.end(JSON.stringify({ ok: true, status } satisfies IpcResponse) + '\n')
    } catch (err: unknown) {
      const msg = err instanceof Error ? err.message : String(err)
      socket.end(JSON.stringify({ ok: false, error: msg } satisfies IpcResponse) + '\n')
    }
  }

  getLeaderPid(): number | null {
    const lock = this.readLock()
    if (lock && isProcessAlive(lock.pid)) return lock.pid
    return null
  }

  async sendCommand(cmd: IpcCommand, timeoutMs = 4000): Promise<IpcResponse> {
    const lock = this.readLock()
    if (!lock || !isProcessAlive(lock.pid)) {
      return { ok: false, error: 'no_leader' }
    }
    return new Promise((resolve) => {
      let done = false
      const finish = (resp: IpcResponse): void => {
        if (done) return
        done = true
        resolve(resp)
      }
      const socket = net.createConnection(lock.socketPath)
      let buf = ''
      socket.setEncoding('utf8')
      socket.setTimeout(timeoutMs, () => {
        socket.destroy()
        finish({ ok: false, error: 'timeout' })
      })
      socket.on('connect', () => {
        socket.write(JSON.stringify({ token: lock.ipcToken, cmd } satisfies IpcRequest) + '\n')
      })
      socket.on('data', (chunk) => {
        buf += chunk
        const idx = buf.indexOf('\n')
        if (idx === -1) return
        try {
          const parsed = JSON.parse(buf.slice(0, idx)) as IpcResponse
          if (parsed.ok && parsed.status && this.onStatusSnapshot) {
            this.onStatusSnapshot(parsed.status)
          }
          finish(parsed)
        } catch {
          finish({ ok: false, error: 'invalid_response' })
        }
        socket.end()
      })
      socket.on('error', (err) => {
        finish({ ok: false, error: err.message })
      })
      socket.on('close', () => {
        finish({ ok: false, error: 'closed' })
      })
    })
  }

  releaseLeadership(): void {
    if (this.server) {
      try {
        this.server.close()
      } catch {
        // Ignore.
      }
      this.server = null
    }
    if (this.leader) {
      try {
        if (fs.existsSync(this.socketPath)) fs.unlinkSync(this.socketPath)
      } catch {
        // Ignore.
      }
      try {
        const lock = this.readLock()
        if (lock && lock.pid === process.pid) {
          fs.unlinkSync(this.lockPath)
        }
      } catch {
        // Ignore.
      }
      this.leader = false
      this.ipcToken = ''
    }
  }

  dispose(): void {
    this.disposed = true
    this.releaseLeadership()
  }
}
