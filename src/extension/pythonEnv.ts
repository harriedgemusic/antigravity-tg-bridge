import { execFile, spawn } from 'node:child_process'
import * as fs from 'node:fs'
import * as os from 'node:os'
import * as path from 'node:path'
import { StringDecoder } from 'node:string_decoder'

export interface PythonProbeResult {
  executable: string | null
  version: string | null
  usingManagedVenv: boolean
  depsOk: boolean
  missingDeps: string[]
}

const REQUIRED_IMPORTS: ReadonlyArray<{ module: string; pkg: string }> = [
  { module: 'aiogram', pkg: 'aiogram' },
  { module: 'aiohttp', pkg: 'aiohttp' },
  { module: 'dotenv', pkg: 'python-dotenv' },
  { module: 'watchfiles', pkg: 'watchfiles' },
]

function expandHome(p: string): string {
  const clean = p.trim()
  if (clean === '~') return os.homedir()
  if (clean.startsWith('~/')) return path.join(os.homedir(), clean.slice(2))
  return clean
}

function safePythonEnv(): NodeJS.ProcessEnv {
  return { ...process.env, PYTHONSAFEPATH: '1' }
}

function execFileAsync(
  cmd: string,
  args: string[],
  timeoutMs = 8000,
): Promise<{ stdout: string; stderr: string; ok: boolean }> {
  return new Promise((resolve) => {
    execFile(
      cmd,
      args,
      {
        cwd: os.homedir(),
        env: safePythonEnv(),
        timeout: timeoutMs,
        encoding: 'utf8',
        maxBuffer: 256 * 1024,
      },
      (err, stdout, stderr) => {
        resolve({ stdout: stdout ?? '', stderr: stderr ?? '', ok: !err })
      },
    )
  })
}

export function getManagedVenvDir(globalStorageDir: string): string {
  return path.join(globalStorageDir, 'venv')
}

export function getManagedVenvPython(globalStorageDir: string): string {
  const venvDir = getManagedVenvDir(globalStorageDir)
  return process.platform === 'win32'
    ? path.join(venvDir, 'Scripts', 'python.exe')
    : path.join(venvDir, 'bin', 'python')
}

function canonicalizeCandidate(exe: string): string {
  try {
    return fs.realpathSync(exe)
  } catch {
    return exe
  }
}

function collectPythonCandidates(configuredPath: string, globalStorageDir: string): Array<{ exe: string; isVenv: boolean }> {
  const list: Array<{ exe: string; isVenv: boolean }> = []
  const seen = new Set<string>()
  const add = (raw: string, isVenv: boolean): void => {
    const exe = expandHome(raw)
    if (!exe) return
    if (exe.includes(path.sep) && !fs.existsSync(exe)) return
    const key = canonicalizeCandidate(exe)
    if (seen.has(key)) return
    seen.add(key)
    list.push({ exe, isVenv })
  }

  if (configuredPath.trim()) {
    add(configuredPath, false)
  }
  add(getManagedVenvPython(globalStorageDir), true)
  if (process.platform === 'darwin') {
    add('/Library/Frameworks/Python.framework/Versions/3.13/bin/python3', false)
    add('/Library/Frameworks/Python.framework/Versions/3.12/bin/python3', false)
    add('/Library/Frameworks/Python.framework/Versions/3.11/bin/python3', false)
    add('/opt/homebrew/bin/python3', false)
    add('/usr/local/bin/python3', false)
  }
  add('python3', false)
  add('/usr/bin/python3', false)
  return list
}

async function probeSinglePython(
  exe: string,
  verifyImports = false,
): Promise<{ executable: string | null; version: string | null; missingDeps: string[] } | null> {
  const checks = verifyImports
    ? REQUIRED_IMPORTS.map(
        (item) =>
          `try:\n    import ${item.module}\nexcept Exception:\n    missing.append(${JSON.stringify(item.pkg)})`,
      )
    : REQUIRED_IMPORTS.map(
        (item) =>
          `try:\n    if importlib.util.find_spec(${JSON.stringify(item.module)}) is None:\n        missing.append(${JSON.stringify(item.pkg)})\nexcept Exception:\n    missing.append(${JSON.stringify(item.pkg)})`,
      )
  const script = [
    verifyImports ? 'import json, sys' : 'import importlib.util, json, sys',
    'if sys.path and sys.path[0] == "":\n    sys.path.pop(0)',
    'missing = []',
    ...checks,
    'print(json.dumps({"executable": sys.executable, "version": f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}", "major": sys.version_info[0], "minor": sys.version_info[1], "missing": missing}))',
  ].join('\n')

  const res = await execFileAsync(exe, ['-c', script], 8000)
  if (!res.ok) return null
  try {
    const line = res.stdout.trim().split(/\r?\n/).pop() ?? ''
    const data = JSON.parse(line) as {
      executable?: string
      version?: string
      major?: number
      minor?: number
      missing?: string[]
    }
    if (typeof data.major !== 'number' || typeof data.minor !== 'number') return null
    if (data.major < 3 || (data.major === 3 && data.minor < 10)) return null
    const resolvedExe =
      typeof data.executable === 'string' && path.isAbsolute(data.executable)
        ? data.executable
        : null
    return {
      executable: resolvedExe,
      version: typeof data.version === 'string' ? data.version : null,
      missingDeps: Array.isArray(data.missing) ? data.missing.map(String) : [],
    }
  } catch {
    return null
  }
}

export async function detectPython(
  configuredPath: string,
  globalStorageDir: string,
  opts?: { verifyImports?: boolean },
): Promise<PythonProbeResult> {
  const candidates = collectPythonCandidates(configuredPath, globalStorageDir)
  let fallback: PythonProbeResult | null = null
  const verifyImports = opts?.verifyImports ?? false

  for (const cand of candidates) {
    const probed = await probeSinglePython(cand.exe, verifyImports)
    if (!probed) continue
    const result: PythonProbeResult = {
      executable: probed.executable ?? cand.exe,
      version: probed.version,
      usingManagedVenv: cand.isVenv,
      depsOk: probed.missingDeps.length === 0,
      missingDeps: probed.missingDeps,
    }
    if (result.depsOk) {
      return result
    }
    if (!fallback) {
      fallback = result
    }
  }

  return (
    fallback ?? {
      executable: null,
      version: null,
      usingManagedVenv: false,
      depsOk: false,
      missingDeps: REQUIRED_IMPORTS.map((r) => r.pkg),
    }
  )
}

function runStreamed(
  exe: string,
  args: string[],
  log: (line: string) => void,
): Promise<number> {
  return new Promise((resolve, reject) => {
    const child = spawn(exe, args, {
      cwd: os.homedir(),
      env: safePythonEnv(),
      stdio: ['ignore', 'pipe', 'pipe'],
    })
    const makeForwarder = () => {
      const decoder = new StringDecoder('utf8')
      let pending = ''
      let flushed = false
      return {
        push(chunk: Buffer): void {
          pending += decoder.write(chunk)
          let idx: number
          while ((idx = pending.indexOf('\n')) !== -1) {
            const line = pending.slice(0, idx).replace(/\r$/, '')
            pending = pending.slice(idx + 1)
            if (line.trim()) log(line)
          }
        },
        flush(): void {
          if (flushed) return
          flushed = true
          pending += decoder.end()
          const line = pending.replace(/\r$/, '')
          pending = ''
          if (line.trim()) log(line)
        },
      }
    }
    const outFwd = makeForwarder()
    const errFwd = makeForwarder()
    child.stdout.on('data', (chunk: Buffer) => outFwd.push(chunk))
    child.stderr.on('data', (chunk: Buffer) => errFwd.push(chunk))
    child.on('error', reject)
    child.on('close', (code) => {
      outFwd.flush()
      errFwd.flush()
      resolve(code ?? 1)
    })
  })
}

export async function installDependenciesIntoVenv(
  basePython: string,
  globalStorageDir: string,
  requirementsPath: string,
  log: (line: string) => void,
): Promise<string> {
  const venvDir = getManagedVenvDir(globalStorageDir)
  const venvPython = getManagedVenvPython(globalStorageDir)
  fs.mkdirSync(globalStorageDir, { recursive: true, mode: 0o700 })

  if (!fs.existsSync(venvPython)) {
    log(`Creating virtual environment at ${venvDir}...`)
    const code = await runStreamed(basePython, ['-m', 'venv', venvDir], log)
    if (code !== 0) {
      throw new Error(`Failed to create venv (exit code ${code}).`)
    }
  }

  log(`Installing dependencies from ${requirementsPath}...`)
  const installCode = await runStreamed(
    venvPython,
    ['-m', 'pip', 'install', '--isolated', '-r', requirementsPath],
    log,
  )
  if (installCode !== 0) {
    throw new Error(`pip install failed (exit code ${installCode}).`)
  }
  log('Python dependencies installed successfully.')
  return venvPython
}

export async function checkMacAccessibility(): Promise<boolean | null> {
  if (process.platform !== 'darwin') return null
  const script = 'ObjC.import("ApplicationServices"); Boolean($.AXIsProcessTrusted());'
  const res = await execFileAsync('osascript', ['-l', 'JavaScript', '-e', script], 5000)
  if (!res.ok) return null
  const out = res.stdout.trim().toLowerCase()
  if (out === 'true') return true
  if (out === 'false') return false
  return null
}

export function isLifecycleHookInstalled(): boolean {
  try {
    const hooksPath = path.join(os.homedir(), '.gemini', 'config', 'hooks.json')
    if (!fs.existsSync(hooksPath)) return false
    const data = JSON.parse(fs.readFileSync(hooksPath, 'utf8')) as Record<string, unknown>
    return Boolean(data && typeof data === 'object' && 'antigravity-tg-bridge' in data)
  } catch {
    return false
  }
}
