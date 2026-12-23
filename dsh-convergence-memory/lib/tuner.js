/**
 * 记忆调节（原 dsh-convergence-tuner 宿主侧，合并进 dsh-convergence-memory）。
 *
 * 把 DSH 设置面板的调参请求转给 project-convergence 的约束层：
 * 写入走 core.ports.ConstraintPort.slider() -> core.constraints.ConstraintLayer
 * （带哈希链的约束记录 <DATA_ROOT>/constraints.jsonl）；读取走 policy_snapshot()。
 * 运行时消费方是 runtime/tuning.py：tiered.py 在每个入口调用 tuning.refresh(globals())。
 *
 * 与记忆插件共用：
 *   - 配置文件 <DSH_HOME>/convergence-memory.json（未迁移的老 convergence-tuner.json 只读回退）
 *   - 每实例 HTTP 令牌 <DSH_HOME>/convergence-http-token
 *   - compat.json 期望值（lib/util.js 的 loadCompat）
 *
 * HTTP 路由挂在 /api/convergence-memory/tuner 下：
 *   GET  .../auth    同源取一次访问令牌
 *   GET  .../state   读策略表 + 链完整性 + 最近调参事件
 *   POST .../apply   { key, value, reason } 写一条 slider 事件
 *   POST .../reset   { key? } 恢复某个（或全部）为默认值
 *   GET  .../config  读插件配置（只回是否已设置，不回路径）
 *   POST .../config  保存插件配置
 */
import fs from 'node:fs'
import path from 'node:path'
import { spawn } from 'node:child_process'
import { fileURLToPath } from 'node:url'
import {
  configFile, readConfig, resolveRepoDir, validateConfigPatch, writeConfig,
  ensureHttpToken, guardHttp, checkSameOrigin, loadCompat,
} from './util.js'

const HERE = path.dirname(fileURLToPath(import.meta.url))
export const TUNER_BRIDGE_PATH = path.join(HERE, '..', 'python', 'tuner_bridge.py')
export const TUNER_ROUTE_BASE = '/api/convergence-memory/tuner'

export const TUNER_ROUTES = {
  auth: TUNER_ROUTE_BASE + '/auth',
  state: TUNER_ROUTE_BASE + '/state',
  apply: TUNER_ROUTE_BASE + '/apply',
  reset: TUNER_ROUTE_BASE + '/reset',
  config: TUNER_ROUTE_BASE + '/config',
}

export function isTunerRepoDir(dir) {
  try {
    return !!dir && fs.statSync(path.join(dir, 'runtime', 'tuning.py')).isFile()
  } catch {
    return false
  }
}

// ---------- 写入口兼容性检查 ----------
// 与 util.checkRuntimeCompat 使用同一套字段与判定；tuner 的 version 响应把字段
// 放在 info.compat 下，并带桥自己的 compatErrors / compatible / pluginVersion / portsSchema。

function compatCheck(errors, name, actual, expected) {
  if (actual === undefined || actual === null || actual === '') {
    errors.push('runtime 缺少字段 ' + name + '（期望 ' + JSON.stringify(expected) + '）')
    return
  }
  if (actual !== expected) {
    errors.push(name + ' 不匹配：实际 ' + JSON.stringify(actual) + '，期望 ' + JSON.stringify(expected))
  }
}

/** 核对 tuner 桥的 version 响应（或 state 里的 versions）。 */
export function checkTunerRuntimeCompat(info) {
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
  const src = loadCompat()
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
  // registrySchema：字段缺失视为缺证据拒绝；显式 null（还没读到登记表）放行；
  // 有值且与存储 schema 不一致直接报不兼容。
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

let _TUNER_GATE_CACHE = { ok: false, at: 0, result: null }
const TUNER_GATE_TTL_MS = 10000

/** 写入口兼容性检查：结果缓存 10 秒，只有成功的核对进缓存。bridge 只给测试注入用；force 跳过缓存。 */
export async function checkTunerCompatGate(bridge = runTunerBridge, opts = {}) {
  if (!opts.force) {
    const cached = _TUNER_GATE_CACHE
    if (cached.result && cached.ok && Date.now() - cached.at < TUNER_GATE_TTL_MS) {
      return cached.result
    }
  }
  let info
  try {
    info = await bridge('version', {})
  } catch (err) {
    info = { ok: false, error: err && err.message ? err.message : String(err) }
  }
  const c = checkTunerRuntimeCompat(info)
  let result
  if (!c.ok) {
    result = {
      ok: false,
      compat: c,
      error: '运行时版本不兼容，已拒绝写入：' + c.errors.join('；')
        + '。请升级 dsh-convergence-memory 插件或 project-convergence runtime 后重试。',
    }
  } else {
    result = { ok: true, compat: c }
    _TUNER_GATE_CACHE = { ok: true, at: Date.now(), result }
  }
  return result
}

/** 拼接 tuner 桥的命令行参数（纯函数，方便单测）：配置了 memoryRoot 才追加 --memory-root。 */
export function buildTunerBridgeArgs(command, cfg, opts = {}) {
  const repoDir = opts.repoDir !== undefined ? opts.repoDir : (cfg.repoDir || resolveRepoDir(cfg))
  const args = [TUNER_BRIDGE_PATH, '--repo', repoDir]
  if (cfg.dataDir) args.push('--data', cfg.dataDir)
  if (cfg.memoryRoot) args.push('--memory-root', cfg.memoryRoot)
  args.push(command)
  return args
}

function killProcessTree(child) {
  if (process.platform === 'win32' && child.pid) {
    try {
      spawn('taskkill', ['/PID', String(child.pid), '/T', '/F'], { stdio: 'ignore', windowsHide: true })
    } catch {}
  }
  try { child.kill() } catch {}
}

function configStatusRefusal(cfg) {
  const status = cfg && cfg.configStatus
  if (!status || status.ok !== false) return ''
  return '插件配置文件读取失败（' + status.kind + '），已拒绝执行以免误用默认路径：'
    + (status.error || '未知原因') + '；请先在设置面板保存一次配置（会自动备份损坏原件）或手动修复配置文件'
}

/** 调一次 tuner 桥；返回桥的 JSON（ok:false 也是合法结果）。 */
export function runTunerBridge(command, payload, opts = {}) {
  const timeoutMs = opts.timeoutMs || 20000
  const cfg = opts.config || readConfig()
  const refuse = configStatusRefusal(cfg)
  if (refuse) return Promise.resolve({ ok: false, error: refuse })
  const repoDir = opts.repoDir || resolveRepoDir(cfg)
  const args = buildTunerBridgeArgs(command, cfg, { repoDir })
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
export function sanitizeTunerState(out) {
  if (!out || out.ok !== true) {
    return { ok: false, error: (out && out.error) ? String(out.error) : '读取状态失败' }
  }
  const compat = checkTunerRuntimeCompat({ ok: true, compat: out.versions || {} })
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
export function createTunerHandler(route, opts = {}) {
  const bridge = opts.bridge || runTunerBridge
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
      if (!guardHttp(req, res, opts)) return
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
        const view = sanitizeTunerState(out)
        view.memoryRootSet = !!cfg0.memoryRoot
        if (!view.ok) view.error = scrub(view.error)
        return sendJson(res, view.ok ? 200 : 500, view)
      }
      if (route === 'apply') {
        if (req.method !== 'POST') return sendJson(res, 405, { ok: false, error: '只支持 POST' })
        const body = await readJsonBody(req)
        const gate = await checkTunerCompatGate(bridge, { force: opts.force === true })
        if (!gate.ok) return sendJson(res, 409, { ok: false, error: scrub(gate.error), compat: gate.compat })
        const out = await serial(() => bridge('apply', {
          key: body.key,
          value: body.value,
          reason: typeof body.reason === 'string' ? body.reason : '',
          actor: 'dsh-settings',
        }))
        if (out.ok !== true) return sendJson(res, 400, { ok: false, error: scrub(out.error) })
        return sendJson(res, 200, { ok: true, event: out.event, state: sanitizeTunerState(out.state) })
      }
      if (route === 'reset') {
        if (req.method !== 'POST') return sendJson(res, 405, { ok: false, error: '只支持 POST' })
        const body = await readJsonBody(req)
        const gate = await checkTunerCompatGate(bridge, { force: opts.force === true })
        if (!gate.ok) return sendJson(res, 409, { ok: false, error: scrub(gate.error), compat: gate.compat })
        const out = await serial(() => bridge('reset', {
          key: body.key,
          reason: '恢复默认',
          actor: 'dsh-settings',
        }))
        if (out.ok !== true) return sendJson(res, 400, { ok: false, error: scrub(out.error) })
        return sendJson(res, 200, { ok: true, reset: out.reset, events: out.events, state: sanitizeTunerState(out.state) })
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
          const gate = await checkTunerCompatGate(bridge, { force: opts.force === true })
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

export default createTunerHandler
