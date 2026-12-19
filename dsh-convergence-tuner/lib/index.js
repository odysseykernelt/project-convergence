/**
 * dsh-convergence-tuner — 宿主侧（Node）：
 *
 * 把 DSH 设置面板的调参请求转给 project-convergence 的约束层。
 * 写入一律走 core.ports.ConstraintPort.slider() -> core.constraints.ConstraintLayer
 * （带哈希链的约束记录 <DATA_ROOT>/constraints.jsonl）；读取走同一接口的 policy_snapshot()。
 * 运行时消费方是仓库里的 runtime/tuning.py：tiered.py 的每个入口调用
 * tuning.refresh(globals())，所以记录一写入，下一轮入口即生效，无需重启宿主。
 *
 * HTTP 路由（同 memory 插件：settings wire 不代理插件命名空间，面板直连本插件路由）：
 *   GET  /api/convergence-tuner/auth    同源取一次访问令牌
 *   GET  /api/convergence-tuner/state   读策略表 + 链完整性 + 最近调参事件
 *   POST /api/convergence-tuner/apply   { key, value, reason } 写一条 slider 事件
 *   POST /api/convergence-tuner/reset   { key? } 恢复某个（或全部）为默认值
 *   GET  /api/convergence-tuner/config  读插件配置（只回是否已设置，不回路径）
 *   POST /api/convergence-tuner/config  保存插件配置
 *
 * 鉴权：除 /auth 外所有路由（含 GET/HEAD）都要求 x-convergence-token，
 * 跨站/缺令牌/错令牌一律返回 403，失败响应不带令牌文件路径。
 * 脱敏：state/config 响应不含 repoDir/dataDir/绝对路径；错误文本里的仓库根/数据目录
 * 会被替换成占位符。
 * 兼容性检查：apply/reset/config(POST) 写入口先核对 runtime 的版本字段
 * （storeSchema/expectedStoreSchema/registrySchema/runtimeVersion/serviceVersion/
 * admissionPolicy 必须精确全等），不兼容则拒绝写入；Python 桥在写命令里再做一次同样检查。
 * 期望值的唯一来源是仓库根 compat.json。
 *
 * 插件配置：<DSH_HOME>/convergence-tuner.json
 *   { "repoDir": "<project-convergence 目录>", "dataDir": "<AGENT_DATA_DIR，空=用仓库自己的>", "python": "python" }
 */
import fs from 'node:fs'
import path from 'node:path'
import os from 'node:os'
import crypto from 'node:crypto'
import { spawn } from 'node:child_process'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const BRIDGE_PATH = path.join(HERE, '..', 'python', 'bridge.py')
const ROUTE_BASE = '/api/convergence-tuner'

export const name = 'convergence-tuner'
export const ROUTES = {
  auth: ROUTE_BASE + '/auth',
  state: ROUTE_BASE + '/state',
  apply: ROUTE_BASE + '/apply',
  reset: ROUTE_BASE + '/reset',
  config: ROUTE_BASE + '/config',
}

export function dshHome() {
  return process.env.DSH_HOME || path.join(os.homedir(), '.dsh')
}

export function configFile() {
  return path.join(dshHome(), 'convergence-tuner.json')
}

// ---------- HTTP 写入口鉴权 ----------
// 和 memory 插件共用同一份每实例令牌文件（<DSH_HOME>/convergence-http-token，0600）；
// 设置面板通过同源 fetch 取一次，之后所有写请求带 x-convergence-token。
export const HTTP_TOKEN_HEADER = 'x-convergence-token'

export function httpTokenFile() {
  return path.join(dshHome(), 'convergence-http-token')
}

export function ensureHttpToken() {
  try {
    const existing = fs.readFileSync(httpTokenFile(), 'utf8').trim()
    if (existing) return existing
  } catch {}
  const file = httpTokenFile()
  fs.mkdirSync(path.dirname(file), { recursive: true })
  const token = crypto.randomBytes(32).toString('hex')
  fs.writeFileSync(file, token + '\n', { mode: 0o600 })
  return token
}

function sameToken(a, b) {
  if (!a || !b) return false
  const ha = crypto.createHash('sha256').update(String(a)).digest()
  const hb = crypto.createHash('sha256').update(String(b)).digest()
  return crypto.timingSafeEqual(ha, hb)
}

export function checkSameOrigin(req) {
  const h = (req && req.headers) || {}
  const site = String(h['sec-fetch-site'] || '').trim().toLowerCase()
  const origin = String(h.origin || '').trim()
  const host = String(h.host || '').trim()
  if (site) return site === 'same-origin' ? { ok: true } : { ok: false, status: 403, error: '拒绝跨站请求' }
  if (!origin) return { ok: false, status: 403, error: '缺少同源来源证明' }
  try {
    if (!host || new URL(origin).host !== host) return { ok: false, status: 403, error: '拒绝跨源请求' }
  } catch {
    return { ok: false, status: 403, error: 'Origin 不合法' }
  }
  return { ok: true }
}

export function checkHttpAuth(req, opts = {}) {
  const h = (req && req.headers) || {}
  const deny = (error) => ({ ok: false, status: 403, error })
  const site = String(h['sec-fetch-site'] || '').trim().toLowerCase()
  if (site && site !== 'same-origin' && site !== 'none') return deny('拒绝跨站请求')
  const origin = String(h.origin || '').trim()
  if (origin) {
    const host = String(h.host || '').trim()
    let originHost = ''
    try { originHost = new URL(origin).host } catch { return deny('Origin 不合法') }
    if (!host || originHost !== host) return deny('拒绝跨源请求')
  }
  let expected = ''
  if (opts.token !== undefined) expected = String(opts.token)
  else { try { expected = fs.readFileSync(httpTokenFile(), 'utf8').trim() } catch {} }
  if (!expected) return deny('访问令牌还没生成（打开一次设置面板会自动生成）')
  const supplied = String(h[HTTP_TOKEN_HEADER] || '').trim()
    || (String(h.authorization || '').match(/^Bearer\s+(.+)$/i) || [])[1] || ''
  if (!supplied || !sameToken(supplied, expected)) return deny('缺少或错误的访问令牌')
  return { ok: true }
}

export function isRepoDir(dir) {
  try {
    return !!dir && fs.statSync(path.join(dir, 'runtime', 'tuning.py')).isFile()
  } catch {
    return false
  }
}

// ---------- 写入口兼容性检查 ----------
// 与 dsh-convergence-memory/lib/util.js 的 checkRuntimeCompat 使用同一套字段、
// 同一套精确匹配判定（字段值全等；registrySchema 缺字段拒绝、显式 null 放行、
// 有值必须等于 storeSchema）。
// 期望值的唯一来源是仓库根 compat.json：
// Node 插件与两个 Python 桥都从它读。找不到仓库 / compat.json 缺失或损坏时
// 按不兼容处理（fail closed：EXPECTED_RUNTIME 为空对象，核对必然报错并写明原因），不静默放行。
export function compatFilePath(repoDir) {
  return path.join(repoDir, 'compat.json')
}

const COMPAT_FIELDS = ['schema', 'runtimeVersion', 'serviceVersion', 'admissionPolicy']

/** 解析并校验 compat.json 文本：缺字段/类型不对都报错，不猜默认值。 */
export function parseCompatJson(text) {
  const raw = JSON.parse(text)
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    throw new Error('compat.json 顶层必须是 JSON 对象')
  }
  const out = {}
  for (const key of COMPAT_FIELDS) {
    const v = raw[key]
    if (key === 'schema') {
      if (typeof v !== 'number' || !Number.isFinite(v)) throw new Error('compat.json 缺少合法字段 schema（数字）')
    } else if (typeof v !== 'string' || !v.trim()) {
      throw new Error('compat.json 缺少合法字段 ' + key + '（非空字符串）')
    }
    out[key] = v
  }
  return out
}

/**
 * 定位仓库根（找 compat.json 用）：显式 opts.repoDir → DSH_CONVERGENCE_REPO →
 * 配置里的 repoDir → 插件位置/cwd 向上找。opts 只给测试用。
 */
export function findCompatRepo(opts = {}) {
  if (opts.repoDir) return opts.repoDir
  const env = opts.env || process.env
  if (env.DSH_CONVERGENCE_REPO) return env.DSH_CONVERGENCE_REPO
  let cfg = {}
  try { cfg = readConfig() } catch {}
  if (cfg.repoDir && isRepoDir(cfg.repoDir)) return cfg.repoDir
  const pluginRoot = opts.pluginRoot || path.resolve(HERE, '..')
  let dir = pluginRoot
  for (let i = 0; i < 4 && dir; i++) {
    if (isRepoDir(dir)) return dir
    const parent = path.dirname(dir)
    if (parent === dir) break
    dir = parent
  }
  dir = opts.cwd || process.cwd()
  for (let i = 0; i < 4 && dir; i++) {
    if (isRepoDir(dir)) return dir
    const parent = path.dirname(dir)
    if (parent === dir) break
    dir = parent
  }
  return ''
}

let _COMPAT = null // { ok, values?, error?, repo }

/**
 * 读（并缓存）仓库根 compat.json。失败不长期缓存：下次核对时重试，
 * 配好 repoDir / 放好 compat.json 后自动恢复。opts.repoDir 只给测试注入用。
 */
export function loadCompat(opts = {}) {
  const repo = findCompatRepo(opts)
  if (!repo) {
    _COMPAT = { ok: false, error: '找不到 project-convergence 仓库，读不到 compat.json（可在设置里填 repoDir）' }
    return _COMPAT
  }
  try {
    _COMPAT = { ok: true, values: parseCompatJson(fs.readFileSync(compatFilePath(repo), 'utf8')), repo }
  } catch (err) {
    const reason = err && err.code === 'ENOENT'
      ? 'compat.json 不存在'
      : (err && err.message ? err.message : String(err))
    _COMPAT = { ok: false, error: 'compat.json 读取失败（' + reason + '）', repo }
  }
  return _COMPAT
}

function compatSource() {
  if (!_COMPAT || !_COMPAT.ok) loadCompat()
  return _COMPAT || { ok: false, error: 'compat.json 尚未加载' }
}

/** 模块加载即读一次；失败时为空对象（checkRuntimeCompat 会写明原因，fail closed）。 */
export const EXPECTED_RUNTIME = (loadCompat().ok && _COMPAT.values) || {}

/** 单项核对：缺字段与不等都算错，写清实际值/期望值。 */
function compatCheck(errors, name, actual, expected) {
  if (actual === undefined || actual === null || actual === '') {
    errors.push('runtime 缺少字段 ' + name + '（期望 ' + JSON.stringify(expected) + '）')
    return
  }
  if (actual !== expected) {
    errors.push(name + ' 不匹配：实际 ' + JSON.stringify(actual) + '，期望 ' + JSON.stringify(expected))
  }
}

export function checkRuntimeCompat(info) {
  if (!info || info.ok !== true) {
    const reason = (info && info.error) ? String(info.error) : '读不到 runtime 版本信息'
    return {
      ok: false, errors: [reason],
      runtimeVersion: '', serviceVersion: '', storeSchema: null,
      expectedStoreSchema: null, registrySchema: null, admissionPolicy: '',
      pluginVersion: '', portsSchema: null,
      checkedAt: new Date().toISOString(),
    }
  }
  const c = info.compat || info
  const src = compatSource()
  const errors = []
  // 桥自己判定的失败（registry 损坏/缺接口等）优先采纳，不能只看字段值
  const bridgeErrors = []
  if (info && Array.isArray(info.compatErrors) && info.compatErrors.length) {
    bridgeErrors.push(...info.compatErrors.map(String))
  }
  if (info && info.compat && info.compat.error) bridgeErrors.push(String(info.compat.error))
  if (c && c.registryError) bridgeErrors.push(String(c.registryError))
  if (info && info.compatible === false && !bridgeErrors.length) {
    bridgeErrors.push('Python 桥判定版本不兼容，但没有给出原因')
  }
  if (bridgeErrors.length) errors.push(...bridgeErrors)
  if (!src.ok) {
    errors.push('兼容契约不可用，拒绝写入：' + src.error)
  } else {
    const e = src.values
    compatCheck(errors, 'storeSchema', c.storeSchema, e.schema)
    compatCheck(errors, 'expectedStoreSchema', c.expectedStoreSchema, e.schema)
    compatCheck(errors, 'runtimeVersion', c.runtimeVersion, e.runtimeVersion)
    compatCheck(errors, 'serviceVersion', c.serviceVersion, e.serviceVersion)
    compatCheck(errors, 'admissionPolicy', c.admissionPolicy, e.admissionPolicy)
  }
  // registrySchema：字段缺失视为缺少依据并拒绝；显式 null（还没读到登记表，如全新安装）放行；
  // 有值且与存储 schema 不一致则直接判为不兼容。
  if (c.registrySchema === undefined) {
    errors.push('runtime 缺少字段 registrySchema')
  } else if (c.registrySchema !== null && c.registrySchema !== c.storeSchema) {
    errors.push('registry schema 与存储 schema 不一致：实际 registrySchema=' + JSON.stringify(c.registrySchema)
      + '，storeSchema=' + JSON.stringify(c.storeSchema))
  }
  return {
    ok: !errors.length,
    errors,
    runtimeVersion: c.runtimeVersion || '',
    serviceVersion: c.serviceVersion || '',
    storeSchema: c.storeSchema ?? null,
    expectedStoreSchema: c.expectedStoreSchema ?? null,
    registrySchema: c.registrySchema ?? null,
    admissionPolicy: c.admissionPolicy || '',
    pluginVersion: String(c.pluginVersion || ''),
    portsSchema: c.portsSchema ?? null,
    checkedAt: new Date().toISOString(),
  }
}

/**
 * 写入口兼容性检查：向 Python 桥取 runtime 的版本字段并核对；不兼容（或读不到）拒绝写入。
 * 结果缓存 10 秒（与 memory 插件一致）：连续多次写入口不再每次都
 * spawn 一个 python 进程；只有成功的核对进缓存，失败/不兼容下次重查。bridge 参数只给
 * 测试注入用；force 跳过缓存。
 */
let _COMPAT_GATE_CACHE = { ok: false, at: 0, result: null }
const COMPAT_GATE_TTL_MS = 10000

export async function checkCompatGate(bridge = runBridge, opts = {}) {
  if (!opts.force) {
    const cached = _COMPAT_GATE_CACHE
    if (cached.result && cached.ok && Date.now() - cached.at < COMPAT_GATE_TTL_MS) {
      return cached.result
    }
  }
  let info
  try {
    info = await bridge('version', {})
  } catch (err) {
    info = { ok: false, error: err && err.message ? err.message : String(err) }
  }
  const c = checkRuntimeCompat(info)
  let result
  if (!c.ok) {
    result = {
      ok: false,
      compat: c,
      error: '运行时版本不兼容，已拒绝写入：' + c.errors.join('；')
        + '。请升级 dsh-convergence-tuner 插件或 project-convergence runtime 后重试。',
    }
  } else {
    result = { ok: true, compat: c }
    _COMPAT_GATE_CACHE = { ok: true, at: Date.now(), result }
  }
  return result
}

/**
 * 候选仓库目录：先看插件自己的位置，再看当前工作目录及其父目录。
 * 插件放在仓库的 dsh-convergence-tuner/ 里安装时，插件上一级就是仓库根；
 * 单独放在工作区里开发安装时，上一级通常是工作区，再找它下面的 project-convergence。
 * 是否有效由调用方用 isRepoDir() 判断；opts 只给测试用（cwd / pluginRoot）。
 */
export function repoCandidates(opts = {}) {
  const out = []
  const seen = new Set()
  const add = (dir, prefix) => {
    if (!dir) return
    const full = path.resolve(dir)
    if (seen.has(full)) return
    seen.add(full)
    out.push(full)
  }
  const addNear = (dir) => {
    add(dir)
    add(path.join(dir, 'project-convergence'))
  }
  const pluginRoot = opts.pluginRoot || path.resolve(HERE, '..')
  let dir = path.dirname(pluginRoot)
  for (let i = 0; i < 4 && dir; i++) {
    addNear(dir)
    const parent = path.dirname(dir)
    if (parent === dir) break
    dir = parent
  }
  addNear(pluginRoot)
  dir = opts.cwd || process.cwd()
  for (let i = 0; i < 4 && dir; i++) {
    addNear(dir)
    const parent = path.dirname(dir)
    if (parent === dir) break
    dir = parent
  }
  return out
}

export function readConfig() {
  let raw = {}
  try {
    raw = JSON.parse(fs.readFileSync(configFile(), 'utf8'))
  } catch {
    raw = {}
  }
  const cfg = {
    repoDir: typeof raw.repoDir === 'string' ? raw.repoDir.trim() : '',
    dataDir: typeof raw.dataDir === 'string' ? raw.dataDir.trim() : '',
    python: typeof raw.python === 'string' && raw.python.trim() ? raw.python.trim() : 'python',
    // 自定义记忆库根：可选；空 = 不启用，走 bridge 默认（DSH_HOME 或 ~/.dsh 下的 convergence-memory）
    memoryRoot: typeof raw.memoryRoot === 'string' ? raw.memoryRoot.trim() : '',
  }
  return cfg
}

/** 生效的仓库目录：配置的优先（即使无效也照用，让桥把错误报出来）；否则自动探测（插件位置 → 环境变量 → 当前工作目录）。 */
export function resolveRepoDir(cfg, opts = {}) {
  if (cfg.repoDir) return cfg.repoDir
  const env = opts.env || process.env
  if (env.DSH_CONVERGENCE_REPO) return env.DSH_CONVERGENCE_REPO
  for (const dir of repoCandidates(opts)) {
    if (isRepoDir(dir)) return dir
  }
  return ''
}

export function validateConfigPatch(patch) {
  const out = {}
  if (!patch || typeof patch !== 'object') throw new Error('配置体必须是 JSON 对象')
  if ('repoDir' in patch) {
    if (typeof patch.repoDir !== 'string') throw new Error('repoDir 必须是字符串')
    const dir = patch.repoDir.trim()
    if (!dir) throw new Error('repoDir 不能为空')
    if (!fs.existsSync(dir)) throw new Error('repoDir 不存在：' + dir)
    if (!isRepoDir(dir)) throw new Error('repoDir 里找不到 runtime/tuning.py：' + dir)
    out.repoDir = path.resolve(dir)
  }
  if ('dataDir' in patch) {
    if (typeof patch.dataDir !== 'string') throw new Error('dataDir 必须是字符串')
    const dir = patch.dataDir.trim()
    if (dir && !fs.existsSync(dir)) throw new Error('dataDir 不存在：' + dir)
    if (dir && !fs.statSync(dir).isDirectory()) throw new Error('dataDir 不是目录：' + dir)
    out.dataDir = dir ? path.resolve(dir) : ''
  }
  if ('python' in patch) {
    if (typeof patch.python !== 'string' || !patch.python.trim()) {
      throw new Error('python 不能为空')
    }
    out.python = patch.python.trim()
  }
  if ('memoryRoot' in patch) {
    if (typeof patch.memoryRoot !== 'string') throw new Error('memoryRoot 必须是字符串')
    const dir = patch.memoryRoot.trim()
    if (dir) {
      if (!path.isAbsolute(dir)) throw new Error('memoryRoot 必须是绝对路径（收到相对路径），留空表示不启用')
      if (!fs.existsSync(dir)) throw new Error('memoryRoot 目录不存在，请先创建再填写')
      if (!fs.statSync(dir).isDirectory()) throw new Error('memoryRoot 必须是一个目录，不是文件')
      out.memoryRoot = path.resolve(dir)
    } else {
      out.memoryRoot = '' // 空串 = 关闭自定义根（清除）
    }
  }
  return out
}

export function writeConfig(patch) {
  const next = { ...readConfig(), ...patch }
  const file = configFile()
  fs.mkdirSync(path.dirname(file), { recursive: true })
  const tmp = file + '.tmp-' + process.pid
  fs.writeFileSync(tmp, JSON.stringify(next, null, 2) + '\n', { mode: 0o600 })
  fs.renameSync(tmp, file)
  return next
}

/** 拼接桥的命令行参数（纯函数，方便单测）：配置了 memoryRoot 才追加 --memory-root。 */
export function buildBridgeArgs(command, cfg) {
  const args = [BRIDGE_PATH, '--repo', cfg.repoDir]
  if (cfg.dataDir) args.push('--data', cfg.dataDir)
  if (cfg.memoryRoot) args.push('--memory-root', cfg.memoryRoot)
  args.push(command)
  return args
}

/** 超时杀掉整个子进程树（Windows 上 child.kill 只杀 python 主进程，孙进程会漏掉）。 */
function killProcessTree(child) {
  if (process.platform === 'win32' && child.pid) {
    try {
      spawn('taskkill', ['/PID', String(child.pid), '/T', '/F'], { stdio: 'ignore', windowsHide: true })
    } catch {}
  }
  try { child.kill() } catch {}
}

/** 调一次 python 桥；返回桥的 JSON（ok:false 也是合法结果）。 */
export function runBridge(command, payload, opts = {}) {
  const timeoutMs = opts.timeoutMs || 20000
  const cfg = readConfig()
  const repoDir = resolveRepoDir(cfg)
  const args = buildBridgeArgs(command, { ...cfg, repoDir })
  return new Promise((resolve) => {
    if (!repoDir) {
      resolve({ ok: false, error: '还没配置 project-convergence 仓库目录（设置里填 repoDir）' })
      return
    }
    let child
    try {
      child = spawn(cfg.python || 'python', args, {
        stdio: ['pipe', 'pipe', 'pipe'],
        windowsHide: true,
        env: { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' },
      })
    } catch (err) {
      resolve({ ok: false, error: '启动 Python 失败：' + (err && err.message ? err.message : String(err)) })
      return
    }
    let stdout = ''
    let stderr = ''
    let settled = false
    const timer = setTimeout(() => {
      if (settled) return
      settled = true
      killProcessTree(child)
      resolve({ ok: false, error: `Python 桥超时（${timeoutMs}ms）` })
    }, timeoutMs)
    const finish = (result) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      resolve(result)
    }
    child.stdout.setEncoding('utf8')
    child.stderr.setEncoding('utf8')
    child.stdout.on('data', (d) => { stdout += d })
    child.stderr.on('data', (d) => { stderr += d })
    child.on('error', (err) => {
      const hint = err && err.code === 'ENOENT'
        ? `找不到 Python 命令 "${cfg.python}"（设置里可以把 python 改成绝对路径或 py）`
        : String(err && err.message ? err.message : err)
      finish({ ok: false, error: '启动 Python 失败：' + hint })
    })
    child.on('close', () => {
      const line = stdout.split(/\r?\n/).map((s) => s.trim()).filter(Boolean).pop()
      if (!line) {
        finish({ ok: false, error: 'Python 桥没有输出' + (stderr.trim() ? '：' + stderr.trim() : '') })
        return
      }
      try {
        const obj = JSON.parse(line)
        if (obj && obj.ok === false && !obj.error && stderr.trim()) obj.error = stderr.trim()
        finish(obj)
      } catch {
        finish({ ok: false, error: 'Python 桥输出不是 JSON：' + line.slice(0, 300) })
      }
    })
    try {
      child.stdin.end(JSON.stringify(payload || {}))
    } catch {}
  })
}

function sendJson(res, status, obj) {
  res.writeHead(status, {
    'content-type': 'application/json; charset=utf-8',
    'cache-control': 'no-store',
  })
  res.end(JSON.stringify(obj))
}

/** 请求体上限：1MB，超过直接返回 413，不整段缓冲后再抛 400。 */
const MAX_BODY_BYTES = 1024 * 1024

async function readJsonBody(req) {
  const chunks = []
  let size = 0
  for await (const chunk of req) {
    size += chunk.length
    if (size > MAX_BODY_BYTES) {
      const err = new Error('请求体超过 1MB 上限，已拒绝')
      err.status = 413
      throw err
    }
    chunks.push(chunk)
  }
  const raw = Buffer.concat(chunks).toString('utf8')
  if (!raw.trim()) return {}
  const obj = JSON.parse(raw)
  if (!obj || typeof obj !== 'object' || Array.isArray(obj)) throw new Error('请求体必须是 JSON 对象')
  return obj
}

/** state 响应脱敏：只返回白名单字段，repoDir/dataRoot/constraintsPath 等路径不返回给客户端。 */
export function sanitizeBridgeState(out) {
  if (!out || out.ok !== true) {
    return { ok: false, error: (out && out.error) ? String(out.error) : '读取状态失败' }
  }
  const compat = checkRuntimeCompat({ ok: true, compat: out.versions || {} })
  return {
    ok: true,
    fileExists: !!out.fileExists,
    schemaVersion: out.schemaVersion ?? null,
    engine: out.engine || null,
    chain: out.chain || { ok: false, brokenAt: null },
    groups: Array.isArray(out.groups) ? out.groups : [],
    knobs: Array.isArray(out.knobs) ? out.knobs : [],
    events: Array.isArray(out.events) ? out.events : [],
    now: out.now || '',
    versions: {
      runtimeVersion: compat.runtimeVersion,
      serviceVersion: compat.serviceVersion,
      storeSchema: compat.storeSchema,
      expectedStoreSchema: compat.expectedStoreSchema,
      registrySchema: compat.registrySchema,
      admissionPolicy: compat.admissionPolicy,
      portsSchema: compat.portsSchema,
      pluginVersion: compat.pluginVersion,
    },
    compat: { ok: compat.ok, errors: compat.errors },
  }
}

/** 纯路由处理（不依赖 ctx，方便单测）。opts.bridge 只给测试注入用。 */
export function createHandler(route, opts = {}) {
  const bridge = opts.bridge || runBridge
  let writeChain = Promise.resolve()
  const serial = (fn) => {
    const p = writeChain.then(fn, fn)
    writeChain = p.then(() => undefined, () => undefined)
    return p
  }
  return async (req, res) => {
    try {
      if (route === 'auth') {
        const same = checkSameOrigin(req)
        if (!same.ok) return sendJson(res, 403, { ok: false, error: same.error })
        return sendJson(res, 200, { ok: true, token: ensureHttpToken() })
      }
      // 除取令牌外，所有路由（含 GET/HEAD）都先过鉴权；失败响应不带令牌文件路径
      const auth = checkHttpAuth(req)
      if (!auth.ok) return sendJson(res, 403, { ok: false, error: auth.error })
      // 错误文本脱敏：仓库根/数据目录/自定义记忆库根的绝对路径换成占位符
      const cfg0 = readConfig()
      const scrub = (text) => {
        let s = String(text == null ? '' : text)
        const repoDir = cfg0.repoDir || resolveRepoDir(cfg0)
        if (repoDir) s = s.split(repoDir).join('<repoDir>')
        if (cfg0.dataDir) s = s.split(cfg0.dataDir).join('<dataDir>')
        if (cfg0.memoryRoot) s = s.split(cfg0.memoryRoot).join('<memoryRoot>')
        return s
      }
      if (route === 'state') {
        if (req.method !== 'GET') return sendJson(res, 405, { ok: false, error: '只支持 GET' })
        const out = await bridge('state')
        const view = sanitizeBridgeState(out)
        view.memoryRootSet = !!cfg0.memoryRoot
        if (!view.ok) view.error = scrub(view.error)
        return sendJson(res, view.ok ? 200 : 500, view)
      }
      if (route === 'apply') {
        if (req.method !== 'POST') return sendJson(res, 405, { ok: false, error: '只支持 POST' })
        const body = await readJsonBody(req)
        const gate = await checkCompatGate(bridge)
        if (!gate.ok) return sendJson(res, 409, { ok: false, error: scrub(gate.error), compat: gate.compat })
        const out = await serial(() => bridge('apply', {
          key: body.key,
          value: body.value,
          reason: typeof body.reason === 'string' ? body.reason : '',
          actor: 'dsh-settings',
        }))
        if (out.ok !== true) return sendJson(res, 400, { ok: false, error: scrub(out.error) })
        return sendJson(res, 200, { ok: true, event: out.event, state: sanitizeBridgeState(out.state) })
      }
      if (route === 'reset') {
        if (req.method !== 'POST') return sendJson(res, 405, { ok: false, error: '只支持 POST' })
        const body = await readJsonBody(req)
        const gate = await checkCompatGate(bridge)
        if (!gate.ok) return sendJson(res, 409, { ok: false, error: scrub(gate.error), compat: gate.compat })
        const out = await serial(() => bridge('reset', {
          key: body.key,
          reason: '恢复默认',
          actor: 'dsh-settings',
        }))
        if (out.ok !== true) return sendJson(res, 400, { ok: false, error: scrub(out.error) })
        return sendJson(res, 200, { ok: true, reset: out.reset, events: out.events, state: sanitizeBridgeState(out.state) })
      }
      if (route === 'config') {
        // 脱敏：只回是否已设置，不回绝对路径
        const configView = (cfg) => ({
          repoDirSet: !!cfg.repoDir,
          dataDirSet: !!cfg.dataDir,
          python: cfg.python,
          memoryRootSet: !!cfg.memoryRoot,
        })
        if (req.method === 'GET') {
          return sendJson(res, 200, { ok: true, config: configView(readConfig()) })
        }
        if (req.method === 'POST') {
          const gate = await checkCompatGate(bridge)
          if (!gate.ok) return sendJson(res, 409, { ok: false, error: scrub(gate.error), compat: gate.compat })
          const body = await readJsonBody(req)
          const patch = validateConfigPatch(body)
          writeConfig(patch)
          return sendJson(res, 200, { ok: true, config: configView(readConfig()) })
        }
        return sendJson(res, 405, { ok: false, error: '只支持 GET/POST' })
      }
      return sendJson(res, 404, { ok: false, error: '未知路由' })
    } catch (err) {
      // readJsonBody 的超限错误带 status=413，其余按坏请求 400 处理
      const status = err && (err.status === 413 || err.statusCode === 413) ? 413 : 400
      return sendJson(res, status, {
        ok: false,
        error: err && err.message ? err.message : String(err),
      })
    }
  }
}

export function apply(ctx) {
  // webServer 是可选的：headless 部署不挂路由，插件其余部分照常加载。
  ctx.inject(['webServer'], (webCtx) => {
    for (const route of Object.keys(ROUTES)) {
      try {
        const dispose = webCtx.webServer.register({
          kind: 'exact',
          path: ROUTES[route],
          handler: createHandler(route),
        })
        webCtx.effect(() => dispose, `convergence-tuner: route ${ROUTES[route]}`)
      } catch (err) {
        ctx.logger?.warn?.(`convergence-tuner: route ${ROUTES[route]} 注册失败: ${err && err.message}`)
      }
    }
    ctx.logger?.info?.('convergence-tuner: routes at ' + ROUTE_BASE)
  })
}

export default apply
