import { execFile, spawn } from 'node:child_process'
import * as fs from 'node:fs'
import * as os from 'node:os'
import * as path from 'node:path'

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

function execFileAsync(
  cmd: string,
  args: string[],
  timeoutMs = 8000,
): Promise<{ stdout: string; stderr: string; ok: boolean }> {
  return new Promise((resolve) => {
    execFile(
      cmd,
      args,
      { timeout: timeoutMs, encoding: 'utf8', maxBuffer: 256 * 1024 },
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

function collectPythonCandidates(configuredPath: string, globalStorageDir: string): Array<{ exe: string; isVenv: boolean }> {
  const list: Array<{ exe: string; isVenv: boolean }> = []
  const seen = new Set<string>()
  const add = (raw: string, isVenv: boolean): void => {
    const exe = expandHome(raw)
    if (!exe || seen.has(exe)) return
    if (exe.includes(path.sep) && !fs.existsSync(exe)) return
    seen.add(exe)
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

async function probeSinglePython(exe: string): Promise<{ version: string | null; missingDeps: string[] } | null> {
  const script = [
    'import json, sys',
    'missing = []',
    ...REQUIRED_IMPORTS.map(
      (item) =>
        `try:\n    import ${item.module}\nexcept Exception:\n    missing.append(${JSON.stringify(item.pkg)})`,
    ),
    'print(json.dumps({"version": f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}", "major": sys.version_info[0], "minor": sys.version_info[1], "missing": missing}))',
  ].join('\n')

  const res = await execFileAsync(exe, ['-c', script], 8000)
  if (!res.ok) return null
  try {
    const line = res.stdout.trim().split(/\r?\n/).pop() ?? ''
    const data = JSON.parse(line) as { version?: string; major?: number; minor?: number; missing?: string[] }
    if (typeof data.major !== 'number' || typeof data.minor !== 'number') return null
    if (data.major < 3 || (data.major === 3 && data.minor < 10)) return null
    return {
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
): Promise<PythonProbeResult> {
  const candidates = collectPythonCandidates(configuredPath, globalStorageDir)
  let fallback: PythonProbeResult | null = null

  for (const cand of candidates) {
    const probed = await probeSinglePython(cand.exe)
    if (!probed) continue
    const result: PythonProbeResult = {
      executable: cand.exe,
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
    const child = spawn(exe, args, { stdio: ['ignore', 'pipe', 'pipe'] })
    const forward = (chunk: Buffer): void => {
      const text = chunk.toString('utf8')
      for (const line of text.split(/\r?\n/)) {
        if (line.trim()) log(line)
      }
    }
    child.stdout.on('data', forward)
    child.stderr.on('data', forward)
    child.on('error', reject)
    child.on('close', (code) => resolve(code ?? 1))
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
  await runStreamed(venvPython, ['-m', 'pip', 'install', '--upgrade', 'pip'], log)
  const installCode = await runStreamed(
    venvPython,
    ['-m', 'pip', 'install', '-r', requirementsPath],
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
