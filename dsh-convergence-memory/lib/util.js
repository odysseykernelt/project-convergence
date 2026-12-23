/**
 * 纯工具（不依赖 @deepseek-ai/*，便于单测）：配置、Python 桥调用、session 事件提取。
 */
import fs from 'node:fs'
import path from 'node:path'
import os from 'node:os'
import crypto from 'node:crypto'
import { spawn, spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
export const BRIDGE_PATH = path.join(HERE, '..', 'python', 'bridge.py')

export function dshHome() {
  return process.env.DSH_HOME || path.join(os.homedir(), '.dsh')
}

export function configFile() {
  return path.join(dshHome(), 'convergence-memory.json')
}

export function defaultMemoryRoot() {
  return path.join(dshHome(), 'convergence-memory')
}

export function isRepoDir(dir) {
  try {
    return !!dir && fs.statSync(path.join(dir, 'runtime', 'memory_stores.py')).isFile()
  } catch {
    return false
  }
}

/**
 * 候选仓库目录：先看插件自己的位置（随仓库分发时上一级就是仓库根），再看当前工作目录及其父目录。
 * opts 只给测试用（cwd / pluginRoot）。
 */
export function repoCandidates(opts = {}) {
  const out = []
  const seen = new Set()
  const add = (dir) => {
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

/** 已知字段的类型约束：读配置时校验，类型不对按"字段类型非法"处理，不静默回退。 */
const CONFIG_FIELD_TYPES = {
  repoDir: 'string', memoryRoot: 'string', projectDir: 'string', personaDir: 'string',
  personaId: 'string', dataDir: 'string', python: 'string',
  personaEnabled: 'boolean', notesInjectionEnabled: 'boolean',
  userLabel: 'string', assistantLabel: 'string',
}

let _LAST_CONFIG_STATUS = { ok: true, kind: 'missing', error: '' }
let _LAST_RECOVERY = null // 最近一次"损坏配置备份后恢复写入"事件（进程内粘性，供状态接口提示）

/**
 * 最近一次配置读取/写入状态。kind：missing（首次安装，正常）| ok |
 * corrupt（JSON 损坏/截断/空文件）| invalid（非对象或字段类型非法）| access（无读取权限）。
 * lastRecovery：最近一次写入时备份损坏原件的记录（*.corrupt-<timestamp> 的文件名），
 * 供状态接口提示「原件已备份，可显式恢复」。供 /state 的 configStatus 使用；
 * 错误信息不含敏感绝对路径。
 */
export function configLoadStatus() {
  return { ..._LAST_CONFIG_STATUS, lastRecovery: _LAST_RECOVERY ? { ..._LAST_RECOVERY } : null }
}

/**
 * 读配置文件的原始状态：区分"文件不存在"与"存在但读不出/读不对"。
 * 存在但异常时 raw 为 null——绝不把损坏配置当默认配置静默用。
 */
function readConfigFileStatus() {
  const file = configFile()
  const name = path.basename(file)
  let text = ''
  try {
    text = fs.readFileSync(file, 'utf8')
  } catch (err) {
    if (err && err.code === 'ENOENT') return { ok: true, kind: 'missing', raw: null, error: '' }
    return {
      ok: false, kind: 'access', raw: null,
      error: name + ' 无法读取（' + (err && err.code ? err.code : '未知错误') + '），已保留原文件不覆盖',
    }
  }
  let raw
  try {
    raw = JSON.parse(text)
  } catch {
    return { ok: false, kind: 'corrupt', raw: null, error: name + ' 不是合法 JSON（损坏/截断/空文件），拒绝静默回退到默认配置' }
  }
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return { ok: false, kind: 'invalid', raw: null, error: name + ' 顶层必须是 JSON 对象' }
  }
  const bad = []
  for (const key of Object.keys(CONFIG_FIELD_TYPES)) {
    if (key in raw && typeof raw[key] !== CONFIG_FIELD_TYPES[key]) {
      bad.push(key + '（期望 ' + CONFIG_FIELD_TYPES[key] + '，实际 ' + (raw[key] === null ? 'null' : typeof raw[key]) + '）')
    }
  }
  if (bad.length) {
    return { ok: false, kind: 'invalid', raw: null, error: name + ' 字段类型非法：' + bad.join('、') }
  }
  return { ok: true, kind: 'ok', raw, error: '' }
}

/** 迁移回退：旧 dsh-convergence-tuner 插件单独一份 convergence-tuner.json（只读，不写）。 */
export function legacyTunerConfigFile() {
  return path.join(dshHome(), 'convergence-tuner.json')
}

function readLegacyTunerConfig() {
  try {
    const raw = JSON.parse(fs.readFileSync(legacyTunerConfigFile(), 'utf8'))
    if (raw && typeof raw === 'object' && !Array.isArray(raw)) return raw
  } catch {}
  return {}
}

export function readConfig() {
  const st = readConfigFileStatus()
  const raw = st.raw || {}
  // 合并插件前 tuner 有自己那份配置：新配置里显式给了字段就按新配置，
  // 字段缺失（新文件里没有这个键）且旧文件有值则回退读旧值；写只写新文件。
  let legacy = {}
  if (['repoDir', 'memoryRoot', 'dataDir', 'python'].some((k) => !(k in raw))) {
    legacy = readLegacyTunerConfig()
  }
  const cfg = {
    repoDir: typeof raw.repoDir === 'string' ? raw.repoDir.trim() : '',
    memoryRoot: typeof raw.memoryRoot === 'string' ? raw.memoryRoot.trim() : '',
    projectDir: typeof raw.projectDir === 'string' ? raw.projectDir.trim() : '',
    personaDir: typeof raw.personaDir === 'string' ? raw.personaDir.trim() : '',
    personaEnabled: raw.personaEnabled === true,
    personaId: typeof raw.personaId === 'string' ? raw.personaId.trim() : '',
    userLabel: typeof raw.userLabel === 'string' ? raw.userLabel.trim() : '',
    assistantLabel: typeof raw.assistantLabel === 'string' ? raw.assistantLabel.trim() : '',
    // 笔记注入默认开：只有显式 false 才关
    notesInjectionEnabled: raw.notesInjectionEnabled !== false,
    dataDir: typeof raw.dataDir === 'string' ? raw.dataDir.trim() : '',
    python: typeof raw.python === 'string' && raw.python.trim() ? raw.python.trim() : 'python',
  }
  for (const key of ['repoDir', 'memoryRoot', 'dataDir', 'python']) {
    if (!(key in raw) && typeof legacy[key] === 'string' && legacy[key].trim()) cfg[key] = legacy[key].trim()
  }
  // 配置读取状态随对象暴露：调用方可据此拒绝用默认路径执行写操作；
  // runBridge/runBridgeSync 见到 ok:false 会拒绝执行，writeConfig 落盘前会剥掉本字段。
  cfg.configStatus = st.ok
    ? { ok: true, kind: st.kind }
    : { ok: false, kind: st.kind, error: st.error }
  _LAST_CONFIG_STATUS = { ok: st.ok, kind: st.kind, error: st.error || '' }
  return cfg
}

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
    if (!isRepoDir(dir)) throw new Error('repoDir 里找不到 runtime/memory_stores.py：' + dir)
    out.repoDir = path.resolve(dir)
  }
  if ('memoryRoot' in patch) {
    if (typeof patch.memoryRoot !== 'string') throw new Error('memoryRoot 必须是字符串')
    const dir = patch.memoryRoot.trim()
    if (dir) {
      if (!path.isAbsolute(dir)) throw new Error('memoryRoot 必须是绝对路径：' + dir)
      if (fs.existsSync(dir)) {
        if (!fs.statSync(dir).isDirectory()) throw new Error('memoryRoot 不是目录：' + dir)
      } else {
        const parent = path.dirname(path.resolve(dir))
        if (!fs.existsSync(parent)) throw new Error('memoryRoot 的父目录不存在：' + parent)
      }
    }
    out.memoryRoot = dir ? path.resolve(dir) : ''
  }
  if ('projectDir' in patch) {
    if (typeof patch.projectDir !== 'string') throw new Error('项目目录必须是文字')
    const dir = patch.projectDir.trim()
    if (dir) {
      if (!fs.existsSync(dir) || !fs.statSync(dir).isDirectory()) throw new Error('项目目录不存在：' + dir)
      out.projectDir = path.resolve(dir)
    } else {
      out.projectDir = ''
    }
  }
  if ('personaDir' in patch) {
    if (typeof patch.personaDir !== 'string') throw new Error('人格文件夹必须是文字')
    const dir = patch.personaDir.trim()
    if (dir) {
      if (!fs.existsSync(dir) || !fs.statSync(dir).isDirectory()) throw new Error('人格文件夹不存在：' + dir)
      out.personaDir = path.resolve(dir)
    } else {
      out.personaDir = ''
    }
  }
  if ('personaEnabled' in patch) {
    if (typeof patch.personaEnabled !== 'boolean') throw new Error('personaEnabled 必须是 true 或 false')
    out.personaEnabled = patch.personaEnabled
  }
  if ('personaId' in patch) {
    if (typeof patch.personaId !== 'string') throw new Error('personaId 必须是字符串')
    out.personaId = patch.personaId.trim()
  }
  if ('notesInjectionEnabled' in patch) {
    if (typeof patch.notesInjectionEnabled !== 'boolean') throw new Error('notesInjectionEnabled 必须是 true 或 false')
    out.notesInjectionEnabled = patch.notesInjectionEnabled
  }
  for (const key of ['userLabel', 'assistantLabel']) {
    if (key in patch) {
      if (typeof patch[key] !== 'string') throw new Error(key + ' 必须是字符串')
      const label = patch[key].trim()
      if (label.length > 16) throw new Error(key + ' 最多 16 个字')
      if (/[\r\n\t\x00-\x1f\x7f]/.test(label)) throw new Error(key + ' 不能包含换行或控制字符')
      out[key] = label
    }
  }
  if ('dataDir' in patch) {
    // 和 tuner 插件共用 AGENT_DATA_DIR：constraints.jsonl 与记忆数据根目录指向同一个位置
    if (typeof patch.dataDir !== 'string') throw new Error('dataDir 必须是字符串')
    const dir = patch.dataDir.trim()
    if (dir) {
      if (!fs.existsSync(dir) || !fs.statSync(dir).isDirectory()) throw new Error('dataDir 不存在或不是目录：' + dir)
      out.dataDir = path.resolve(dir)
    } else {
      out.dataDir = ''
    }
  }
  if ('python' in patch) {
    if (typeof patch.python !== 'string' || !patch.python.trim()) throw new Error('python 不能为空')
    out.python = patch.python.trim()
  }
  return out
}

export function writeConfig(patch) {
  const file = configFile()
  const st = readConfigFileStatus()
  let recoveredFrom = ''
  if (!st.ok) {
    if (st.kind === 'access') {
      // 权限错误：保留原配置并报告错误，不覆盖
      throw new Error('配置文件读取被拒绝（' + st.error + '），已保留原文件，不执行写入')
    }
    // 损坏/字段非法：先原子备份原件再写（损坏配置不得被无提示覆盖；
    // 原件保留为 *.corrupt-<timestamp>，可显式恢复）
    const backup = file + '.corrupt-' + Date.now() + '-' + process.pid
    try {
      fs.copyFileSync(file, backup)
      recoveredFrom = path.basename(backup)
    } catch (err) {
      throw new Error('检测到损坏配置，备份原件失败（'
        + (err && err.code ? err.code : (err && err.message) || '未知错误')
        + '），已拒绝写入以保留原件，请手动处理配置文件')
    }
  }
  const next = { ...readConfig(), ...patch }
  delete next.configStatus
  fs.mkdirSync(path.dirname(file), { recursive: true })
  const tmp = file + '.tmp-' + process.pid
  fs.writeFileSync(tmp, JSON.stringify(next, null, 2) + '\n', { mode: 0o600 })
  fs.renameSync(tmp, file)
  if (recoveredFrom) {
    next.configStatus = { ok: true, kind: 'ok', recoveredFrom }
    _LAST_RECOVERY = { recoveredFrom, at: new Date().toISOString() }
    _LAST_CONFIG_STATUS = { ok: true, kind: 'ok', error: '' }
  } else {
    _LAST_CONFIG_STATUS = { ok: true, kind: 'ok', error: '' }
  }
  return next
}

/** 超时杀掉整个子进程树（Windows 上 child.kill 只杀 python 主进程，孙进程会漏）。 */
function killProcessTree(child) {
  if (process.platform === 'win32' && child.pid) {
    try {
      spawn('taskkill', ['/PID', String(child.pid), '/T', '/F'], { stdio: 'ignore', windowsHide: true })
    } catch {}
  }
  try { child.kill() } catch {}
}

/** 配置读取失败时统一拒绝执行桥调用：不使用默认路径代替。 */
function configStatusRefusal(cfg) {
  const status = cfg && cfg.configStatus
  if (!status || status.ok !== false) return ''
  return '插件配置文件读取失败（' + status.kind + '），已拒绝执行以免误用默认路径：'
    + (status.error || '未知原因') + '；请先在设置面板保存一次配置（会自动备份损坏原件）或手动修复配置文件'
}

/** 调一次 python 桥；返回桥的 JSON（ok:false 也是合法结果）。 */
export function runBridge(command, payload, opts = {}) {
  const timeoutMs = opts.timeoutMs || 20000
  const cfg = opts.config || readConfig()
  const refuse = configStatusRefusal(cfg)
  if (refuse) return Promise.resolve({ ok: false, error: refuse })
  const repoDir = opts.repoDir || resolveRepoDir(cfg)
  const root = opts.memoryRoot || cfg.memoryRoot || defaultMemoryRoot()
  const dataDir = opts.dataDir !== undefined ? opts.dataDir : (cfg.dataDir || '')
  const args = [BRIDGE_PATH, '--repo', repoDir, '--root', root]
  if (dataDir) args.push('--data', dataDir)
  args.push(command)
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

/** 同步版桥调用：只供 prompt context 的同步回调回退使用，必须短超时。 */
export function runBridgeSync(command, payload, opts = {}) {
  const timeoutMs = opts.timeoutMs || 2000
  const cfg = opts.config || readConfig()
  const refuse = configStatusRefusal(cfg)
  if (refuse) return { ok: false, error: refuse }
  const repoDir = opts.repoDir || resolveRepoDir(cfg)
  const root = opts.memoryRoot || cfg.memoryRoot || defaultMemoryRoot()
  if (!repoDir) return { ok: false, error: '还没配置 project-convergence 仓库目录（设置里填 repoDir）' }
  try {
    const dataDir = opts.dataDir !== undefined ? opts.dataDir : (cfg.dataDir || '')
    const args = [BRIDGE_PATH, '--repo', repoDir, '--root', root]
    if (dataDir) args.push('--data', dataDir)
    args.push(command)
    const r = spawnSync(cfg.python || 'python', args, {
      input: JSON.stringify(payload || {}),
      encoding: 'utf8',
      timeout: timeoutMs,
      windowsHide: true,
      env: { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' },
    })
    if (r.error) return { ok: false, error: '启动 Python 失败：' + (r.error.message || String(r.error)) }
    const line = String(r.stdout || '').split(/\r?\n/).map((s) => s.trim()).filter(Boolean).pop()
    if (!line) return { ok: false, error: 'Python 桥没有输出' + (r.stderr ? '：' + String(r.stderr).trim() : '') }
    return JSON.parse(line)
  } catch (err) {
    return { ok: false, error: err && err.message ? err.message : String(err) }
  }
}

export function messageText(message) {
  if (!message || !Array.isArray(message.content)) return ''
  const parts = []
  for (const block of message.content) {
    if (block && typeof block === 'object' && typeof block.text === 'string') {
      if (block.type === 'text' || block.type === undefined) parts.push(block.text)
    }
  }
  return parts.join('\n').trim()
}

const SKIP_USER_SOURCES = new Set([
  'plugin', 'context', 'system', 'dsh-heart', 'dsh-memory', 'billion-context',
  'compaction', 'compression', 'summary', 'reminder', 'notice',
])

const MAX_ANCHOR_BYTES = 1024 * 1024

function isInsideDir(root, target) {
  const rel = path.relative(root, target)
  return rel !== '' && !rel.startsWith('..') && !path.isAbsolute(rel)
}

function readCallAnchors(message, cwd) {
  const anchors = []
  if (!message || !Array.isArray(message.content)) return anchors
  for (const block of message.content) {
    const btype = block && block.type
    if (btype !== 'tool-call' && btype !== 'tool_use' && btype !== 'tool_call') continue
    const toolName = String(block.name || block.tool || '')
    const lower = toolName.toLowerCase()
    const readLike = lower === 'read' || lower === 'read_file' || lower === 'read_text'
      || lower === 'view_file' || lower === 'ops_read_files' || lower.includes('read_file')
    if (!readLike) continue
    let args = block.arguments ?? block.input ?? block.args ?? {}
    if (typeof args === 'string') {
      try { args = JSON.parse(args) } catch { args = {} }
    }
    if (!args || typeof args !== 'object') continue
    const list = Array.isArray(args.files) ? args.files : [args]
    for (const item of list) {
      if (!item || typeof item !== 'object') continue
      const rawPath = item.path ?? item.file_path ?? item.filePath
      if (typeof rawPath !== 'string' || !rawPath.trim()) continue
      const full = path.resolve(cwd || '.', rawPath)
      // Security: only hash regular files inside the workspace, never
      // follow symlinks outside it, and never block on huge files.
      let realFull = full
      let sha = ''
      try {
        const rootReal = fs.realpathSync(cwd || '.')
        realFull = fs.realpathSync(full)
        if (!isInsideDir(rootReal, realFull)) continue
        const stat = fs.statSync(realFull)
        if (!stat.isFile() || stat.size > MAX_ANCHOR_BYTES) continue
        const data = fs.readFileSync(realFull)
        sha = crypto.createHash('sha256').update(data).digest('hex')
      } catch {
        // File moved/deleted/unreadable/outside: record the anchor path only,
        // with no hash and no content read.
        try {
          const rootReal = fs.realpathSync(cwd || '.')
          if (!isInsideDir(rootReal, full)) continue
        } catch {
          continue
        }
      }
      anchors.push({
        path: realFull,
        offset: item.offset ?? item.start ?? null,
        limit: item.limit ?? item.count ?? null,
        tool: toolName,
        sha256: sha || undefined,
      })
    }
  }
  return anchors
}

/**
 * 剥掉 DSH 注入的 system-reminder：
 * - 完整的 <system-reminder>...</system-reminder> 段剥掉，保留真人正文（可夹带）；
 * - 剥完只剩提醒 → 返回空串（上层据此返回 []，不把注入内容录成用户消息）；
 * - 兼容截断版：没有闭合标签时，从 <system-reminder> 开始到文本结尾都算注入。
 */
export function stripInjectedReminders(text) {
  const s = String(text || '')
  if (!s) return s
  let out = s.replace(/<system-reminder>[\s\S]*?<\/system-reminder>/g, '')
  const open = out.indexOf('<system-reminder>')
  if (open >= 0) out = out.slice(0, open)
  return out.trim()
}

/** 把一条 DSH session event 翻成要给 Python 桥的 append 事件列表。 */
export function extractEvents(event, message, cwd) {
  if (!event || typeof event !== 'object') return []
  const seq = event.seq
  const out = []
  if (event.type === 'user/message') {
    const msg = event.data && event.data.role ? event.data : message
    if (!msg || (msg.role && msg.role !== 'user')) return []
    const kind = msg.source && msg.source.kind
    if (kind && SKIP_USER_SOURCES.has(kind)) return []
    // 剥掉注入的 system-reminder：纯注入 → 空 → 返回 []（不入库、不污染 st.query）
    const text = stripInjectedReminders(messageText(msg))
    if (text) out.push({ type: 'message', role: 'user', text, source_seq: seq, message_id: msg.id })
    return out
  }
  if (event.type === 'assistant/message') {
    const msg = (event.data && (event.data.message || (event.data.role ? event.data : null))) || message
    if (!msg) return []
    const text = messageText(msg)
    if (text) out.push({ type: 'message', role: 'assistant', text, source_seq: seq, message_id: msg.id })
    for (const anchor of readCallAnchors(msg, cwd)) {
      out.push({ type: 'code_view', ...anchor, source_seq: seq })
    }
    return out
  }
  return out
}

/**
 * HTTP 写入口的访问令牌。每个 DSH 实例（每个 DSH_HOME）生成一份随机令牌，
 * 权限 0600；插件前端通过宿主设置面板拿到它，用 x-convergence-token 或 Bearer 带上。
 * 令牌只在本地文件里，不随 npm 包、不写日志、不写进配置。
 */
export const HTTP_TOKEN_HEADER = 'x-convergence-token'

export function httpTokenFile() {
  return path.join(dshHome(), 'convergence-http-token')
}

export function readHttpToken() {
  try {
    return fs.readFileSync(httpTokenFile(), 'utf8').trim()
  } catch {
    return ''
  }
}

/** 读不到就生成一份并落盘（0600）；返回当前令牌。 */
export function ensureHttpToken() {
  const existing = readHttpToken()
  if (existing) return existing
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

/**
 * 校验一个 Node http 请求是否来自本实例的可信前端。
 * - 来源：Sec-Fetch-Site 存在时必须是 same-origin / none；Origin 存在时必须与 Host 同源；
 * - 令牌：x-convergence-token 或 Authorization: Bearer，与服务端令牌比对（恒定时间）。
 * 返回 {ok:true} 或 {ok:false, status:403, error}；失败响应不携带令牌文件路径。
 */
export function checkHttpAuth(req, opts = {}) {
  const headers = (req && req.headers) || {}
  const get = (name) => {
    const v = headers[name] !== undefined ? headers[name] : headers[String(name).toLowerCase()]
    return Array.isArray(v) ? v[0] : (v === undefined ? '' : String(v))
  }
  const deny = (error) => ({ ok: false, status: 403, error })
  const site = get('sec-fetch-site').trim().toLowerCase()
  if (site && site !== 'same-origin' && site !== 'none') {
    return deny('拒绝跨站请求（Sec-Fetch-Site=' + site + '）')
  }
  const origin = get('origin').trim()
  if (origin) {
    const host = get('host').trim()
    let originHost = ''
    try { originHost = new URL(origin).host } catch { return deny('Origin 不合法') }
    if (!host || originHost !== host) return deny('拒绝跨源请求（Origin 与 Host 不一致）')
  }
  const expected = opts.token !== undefined ? String(opts.token) : readHttpToken()
  if (!expected) return deny('访问令牌还没生成（打开一次设置面板会自动生成）')
  const supplied = get(HTTP_TOKEN_HEADER).trim()
    || (get('authorization').match(/^Bearer\s+(.+)$/i) || [])[1]?.trim() || ''
  if (!supplied || !sameToken(supplied, expected)) return deny('缺少或错误的访问令牌')
  return { ok: true }
}

/** 供插件各自路由层统一套用的鉴权包装：失败返回 403 JSON，不泄漏内部细节与路径。 */
export function guardHttp(req, res, opts = {}) {
  const r = checkHttpAuth(req, opts)
  if (r.ok) return true
  try {
    res.statusCode = r.status || 403
    res.setHeader('content-type', 'application/json; charset=utf-8')
    res.end(JSON.stringify({ ok: false, error: r.error }))
  } catch {}
  return false
}

/**
 * 取令牌的入口只认「同源浏览器请求」：必须带 Sec-Fetch-Site: same-origin，
 * 或（个别环境不带该头时）Origin 与 Host 同源。本机裸 curl 拿不到令牌。
 */
export function checkSameOrigin(req) {
  const headers = (req && req.headers) || {}
  const get = (name) => {
    const v = headers[name] !== undefined ? headers[name] : headers[String(name).toLowerCase()]
    return Array.isArray(v) ? v[0] : (v === undefined ? '' : String(v))
  }
  const site = get('sec-fetch-site').trim().toLowerCase()
  const origin = get('origin').trim()
  const host = get('host').trim()
  const deny = (error) => ({ ok: false, status: 403, error })
  if (site) {
    if (site !== 'same-origin') return deny('拒绝跨站请求（Sec-Fetch-Site=' + site + '）')
    return { ok: true }
  }
  if (!origin) return deny('缺少同源来源证明')
  try {
    if (!host || new URL(origin).host !== host) return deny('拒绝跨源请求（Origin 与 Host 不一致）')
  } catch {
    return deny('Origin 不合法')
  }
  return { ok: true }
}

/**
 * runtime 兼容检查：插件读写的存储 schema、runtime 版本与准入策略版本。
 * 作为跨进程、跨版本的准入依据——版本读不到或不匹配时，写操作拒绝并说明原因。
 *
 * 期望值不写在本文件：唯一来源是仓库根的 compat.json，Node 插件与
 * 两个 Python 桥都从它读。找不到仓库 / compat.json 缺失或损坏时 fail closed
 * （EXPECTED_RUNTIME 为空对象，核对必然报错并写明原因），不静默放行。
 */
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

function isRepoDirLike(dir, marker) {
  try {
    return !!dir && fs.statSync(path.join(dir, 'runtime', marker)).isFile()
  } catch {
    return false
  }
}

/**
 * 定位仓库根（找 compat.json 用）：显式 opts.repoDir → DSH_CONVERGENCE_REPO →
 * 配置里的 repoDir → 插件位置/cwd 向上找。opts 只给测试用。
 */
export function findCompatRepo(opts = {}) {
  const marker = opts.repoMarker || 'memory_stores.py'
  if (opts.repoDir) return opts.repoDir
  const env = opts.env || process.env
  if (env.DSH_CONVERGENCE_REPO) return env.DSH_CONVERGENCE_REPO
  let cfg = {}
  try { cfg = readConfig() } catch {}
  if (cfg.repoDir && isRepoDirLike(cfg.repoDir, marker)) return cfg.repoDir
  const pluginRoot = opts.pluginRoot || path.resolve(HERE, '..')
  const probe = (dir) => {
    if (!dir) return ''
    if (isRepoDirLike(dir, marker)) return dir
    const nested = path.join(dir, 'project-convergence')
    return isRepoDirLike(nested, marker) ? nested : ''
  }
  let dir = pluginRoot
  for (let i = 0; i < 4 && dir; i++) {
    const hit = probe(dir)
    if (hit) return hit
    const parent = path.dirname(dir)
    if (parent === dir) break
    dir = parent
  }
  dir = opts.cwd || process.cwd()
  for (let i = 0; i < 4 && dir; i++) {
    const hit = probe(dir)
    if (hit) return hit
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
      checkedAt: new Date().toISOString(),
    }
  }
  const src = compatSource()
  const errors = []
  if (!src.ok) {
    errors.push('兼容契约不可用，拒绝写入：' + src.error)
  } else {
    const e = src.values
    compatCheck(errors, 'storeSchema', info.storeSchema, e.schema)
    compatCheck(errors, 'expectedStoreSchema', info.expectedStoreSchema, e.schema)
    compatCheck(errors, 'runtimeVersion', info.runtimeVersion, e.runtimeVersion)
    compatCheck(errors, 'serviceVersion', info.serviceVersion, e.serviceVersion)
    compatCheck(errors, 'admissionPolicy', info.admissionPolicy, e.admissionPolicy)
  }
  // registrySchema：字段缺失视为缺证据拒绝；显式 null（还没读到登记表）放行；
  // 有值且与存储 schema 不一致直接报不兼容。
  if (info.registrySchema === undefined) {
    errors.push('runtime 缺少字段 registrySchema')
  } else if (info.registrySchema !== null && info.registrySchema !== info.storeSchema) {
    errors.push('registry schema 与存储 schema 不一致：实际 registrySchema=' + JSON.stringify(info.registrySchema)
      + '，storeSchema=' + JSON.stringify(info.storeSchema))
  }
  return {
    ok: !errors.length,
    errors,
    runtimeVersion: info.runtimeVersion || '',
    serviceVersion: info.serviceVersion || '',
    storeSchema: info.storeSchema ?? null,
    expectedStoreSchema: info.expectedStoreSchema ?? null,
    registrySchema: info.registrySchema ?? null,
    admissionPolicy: info.admissionPolicy || '',
    checkedAt: new Date().toISOString(),
  }
}
