import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import http from 'node:http'
import { register } from 'node:module'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const PLUGIN_ROOT = path.resolve(HERE, '..')
const WORKSPACE = path.resolve(PLUGIN_ROOT, '..')
const REPO = [
  process.env.CONVERGENCE_REPO,
  WORKSPACE,
  path.resolve(WORKSPACE, 'project-convergence'),
].filter(Boolean).find((dir) => fs.existsSync(path.join(dir, 'runtime', 'memory_stores.py')))
const TMP = path.join(WORKSPACE, '.conv-mem-e-tests')

process.env.DSH_HOME = path.join(TMP, 'dsh-home')
fs.rmSync(TMP, { recursive: true, force: true })
fs.mkdirSync(process.env.DSH_HOME, { recursive: true })

const util = await import('../lib/util.js')

// lib/index.js 顶层 import '@deepseek-ai/dsh-tools'（peer 依赖，测试环境未安装）：
// 用运行时 resolve 钩子把该说明符指向 data:URL 形式的恒等 defineTool。
const STUB_HOOK = `export async function resolve(specifier, context, next) {
  if (specifier === '@deepseek-ai/dsh-tools') {
    return { url: 'data:text/javascript,' + encodeURIComponent('export const defineTool = (def) => def'), shortCircuit: true }
  }
  return next(specifier, context)
}`
register('data:text/javascript,' + encodeURIComponent(STUB_HOOK))
const plugin = await import('../lib/index.js')

test.after(() => {
  try { fs.rmSync(TMP, { recursive: true, force: true }) } catch {}
})

function writeBaseConfig(extra = {}) {
  const patch = util.validateConfigPatch({
    repoDir: REPO,
    memoryRoot: path.join(TMP, 'stores'),
    python: 'python',
    ...extra,
  })
  return util.writeConfig(patch)
}

function mockBridge(responder) {
  const calls = []
  // 捕获第三参 opts：兼容门与事务桥调用会带 { config }，用于断言校验使用的配置
  const fn = async (command, payload, opts) => {
    calls.push({ command, payload, opts })
    return responder(command, payload, calls.length, opts)
  }
  fn.calls = calls
  return fn
}

// 期望值取自仓库根 compat.json，避免与实现漂移
const _COMPAT_JSON = JSON.parse(fs.readFileSync(path.join(REPO, 'compat.json'), 'utf8'))
const OK_VERSION = {
  ok: true,
  runtimeVersion: _COMPAT_JSON.runtimeVersion,
  serviceVersion: _COMPAT_JSON.serviceVersion,
  storeSchema: _COMPAT_JSON.schema,
  expectedStoreSchema: _COMPAT_JSON.schema,
  registrySchema: _COMPAT_JSON.schema,
  admissionPolicy: _COMPAT_JSON.admissionPolicy,
}

function okToolPrompts(extra = {}) {
  return {
    ok: true,
    scope: 'project',
    store: { id: 'proj-1', name: 'proj' },
    tools: ['note', 'summary', 'notebook', 'preface', 'profile', 'rules'].map((id) => ({
      id, title: id, enabled: true, md: '', rendered: `rendered:${id}`, isDefault: true, updatedAt: '', archiveCount: 0,
    })),
    ...extra,
  }
}

const SYNC_STUB = (command) => (command === 'tool_prompts' ? okToolPrompts() : { ok: false, error: 'unexpected sync call: ' + command })

function makeServer(handler) {
  return new Promise((resolve) => {
    const server = http.createServer(handler)
    server.on('clientError', (err, socket) => {
      socket.end('HTTP/1.1 400 Bad Request\r\n\r\n')
    })
    server.listen(0, '127.0.0.1', () => resolve(server))
  })
}

async function request(server, method, routePath, body, headers = {}) {
  const port = server.address().port
  const res = await fetch(`http://127.0.0.1:${port}${routePath}`, {
    method,
    headers: { 'content-type': 'application/json', 'sec-fetch-site': 'same-origin', ...headers },
    body: body === undefined ? undefined : (typeof body === 'string' ? body : JSON.stringify(body)),
  })
  const text = await res.text()
  let json = null
  try { json = JSON.parse(text) } catch {}
  return { status: res.status, json, text, headers: res.headers }
}

/** 原生 http 请求：用于伪造或省略 content-length（chunked）的用例。 */
function rawRequest(server, method, routePath, headers, body, label = 'raw') {
  return new Promise((resolve, reject) => {
    const port = server.address().port
    const req = http.request({ host: '127.0.0.1', port, path: routePath, method, headers }, (res) => {
      let text = ''
      res.on('data', (d) => { text += d })
      res.on('end', () => resolve({ status: res.statusCode, text }))
    })
    req.on('error', (e) => reject(new Error(`[${label}] ` + e.message)))
    if (body) req.write(body)
    req.end()
  })
}

function makeFakeAgent(sessionId) {
  const registered = []
  const agent = {
    id: sessionId,
    session: { id: sessionId, header: { cwd: TMP } },
    ctx: {
      inject(deps, fn) {
        if (deps[0] === 'tools') fn({ tools: { register: (t) => registered.push(t) } })
        else if (deps[0] === 'systemPrompt') fn({ systemPrompt: { context: () => {} } })
      },
    },
    registered,
  }
  return agent
}

/** 清空插件内部表：避免前一个用例的活跃 Agent 影响下一个用例的 ACTIVE_AGENTS 断言。 */
function clearAgents() {
  const { ACTIVE_AGENTS, SESSIONS, SEEN, PENDING } = plugin.queueInternals()
  for (const st of ACTIVE_AGENTS.values()) {
    if (st && st.refreshTimer) { try { clearTimeout(st.refreshTimer) } catch {} }
  }
  ACTIVE_AGENTS.clear()
  SESSIONS.clear()
  SEEN.clear()
  PENDING.clear()
}

function installAgents(bridge, sessionIds, extraOpts = {}) {
  const refreshCalls = []
  const opts = { bridge, bridgeSync: SYNC_STUB, refresh: (st) => refreshCalls.push(st.sessionId), ...extraOpts }
  const agents = sessionIds.map((id) => makeFakeAgent(id))
  for (const agent of agents) plugin.installAgent(agent, {}, opts)
  return { agents, opts, refreshCalls }
}

const waitReady = () => new Promise((r) => setTimeout(r, 40))
const sessionState = (sessionId) => plugin.queueInternals().SESSIONS.get(sessionId)

// ---------- 每个路由的 HTTP 方法白名单 ----------

test('A-06 方法白名单：声明方法放行，其余 405+Allow 且零桥调用；HEAD 等价 GET 无响应体', async () => {
  writeBaseConfig()
  plugin.resetDiagnostics()
  const token = util.ensureHttpToken()
  const auth = { 'x-convergence-token': token }
  const bridge = mockBridge((command) => {
    if (command === 'version') return OK_VERSION
    if (command === 'status') return { ok: true, stores: [] }
    if (command === 'candidates') return { ok: true, entries: [], hits: [] }
    if (command === 'l3_get') return { ok: true, L3: {} }
    if (command === 'l3_update') return { ok: true }
    if (command === 'approve' || command === 'reject') return { ok: true, decided: command }
    if (command === 'rename') return { ok: true, store: { id: 's1' } }
    if (command === 'tool_prompts') return okToolPrompts()
    if (command === 'anchor_proposals') return { ok: true, proposals: [] }
    return { ok: true }
  })
  // 各路由方法契约（与 lib/index.js 的 ROUTE_METHODS 一致，按路由语义分别声明）
  const ALLOWED = {
    auth: ['GET', 'HEAD'],
    state: ['GET', 'HEAD'],
    candidates: ['GET', 'HEAD', 'POST'],
    approve: ['POST'],
    reject: ['POST'],
    l3: ['GET', 'HEAD', 'POST'],
    toolPrompts: ['POST'],
    anchorProposals: ['POST'],
    rename: ['POST'],
    config: ['GET', 'HEAD', 'POST'],
  }
  const POST_BODIES = {
    candidates: {},
    approve: { store_id: 's1', id: 'e1' },
    reject: { store_id: 's1', id: 'e1' },
    l3: { action: 'get', store_id: 's1' },
    toolPrompts: { action: 'get', scope: 'project' },
    anchorProposals: { action: 'list', scope: 'project' },
    rename: { store_id: 's1', name: 'n1' },
    config: {},
  }
  // ROUTES 键是 camelCase，createHandler 分支键是 kebab-case：做一次映射
  const HANDLER_KINDS = { toolPrompts: 'tool-prompts', anchorProposals: 'anchor-proposals' }
  const servers = {}
  for (const kind of Object.keys(ALLOWED)) {
    servers[kind] = await makeServer(plugin.createHandler(HANDLER_KINDS[kind] || kind, { bridge }))
  }
  try {
    for (const [kind, allowed] of Object.entries(ALLOWED)) {
      const routePath = plugin.ROUTES[kind]
      for (const method of ['GET', 'HEAD', 'POST', 'PUT', 'PATCH', 'DELETE']) {
        const before = bridge.calls.length
        const body = (method === 'GET' || method === 'HEAD') ? undefined : (POST_BODIES[kind] ?? {})
        const res = await request(servers[kind], method, routePath, body, auth)
        if (allowed.includes(method)) {
          assert.notEqual(res.status, 405, `${kind} ${method} 在白名单内不应 405（实际 ${res.status}）`)
        } else {
          assert.equal(res.status, 405, `${kind} ${method} 应 405（实际 ${res.status}：${res.text.slice(0, 120)}）`)
          assert.equal(res.headers.get('allow'), allowed.join(', '), `${kind} 405 应带正确 Allow 头`)
          if (method !== 'HEAD') {
            assert.equal(res.json && res.json.ok, false, `${kind} 405 响应体应 ok:false`)
          }
          assert.equal(bridge.calls.length, before, `${kind} ${method} 被拒后不得触发任何 bridge 调用`)
        }
      }
    }
    // HEAD 读取语义：config/state HEAD 返回 200 且无响应体；l3 HEAD 走 get 而非 update
    const headCfg = await request(servers.config, 'HEAD', plugin.ROUTES.config, undefined, auth)
    assert.equal(headCfg.status, 200)
    assert.equal(headCfg.text, '', 'HEAD 响应不应有 body')
    const headState = await request(servers.state, 'HEAD', plugin.ROUTES.state, undefined, auth)
    assert.equal(headState.status, 200)
    assert.equal(headState.text, '')
    const l3GetBefore = bridge.calls.filter((c) => c.command === 'l3_get').length
    const headL3 = await request(servers.l3, 'HEAD', plugin.ROUTES.l3, undefined, auth)
    assert.equal(headL3.status, 200)
    assert.equal(bridge.calls.filter((c) => c.command === 'l3_get').length, l3GetBefore + 1, 'HEAD /l3 应走只读 get')
    assert.ok(!bridge.calls.some((c) => c.command === 'l3_update'), 'HEAD /l3 绝不触发 l3_update 写入')
    // 鉴权优先：匿名请求无论方法先 403，不暴露方法契约信息
    const anonPut = await request(servers.config, 'PUT', plugin.ROUTES.config, {})
    assert.equal(anonPut.status, 403)
  } finally {
    for (const s of Object.values(servers)) s.close()
    clearAgents()
  }
})

// ---------- readJsonBody 请求体大小上限 ----------

test('D-10 readJsonBody：正常/恰好 1MB 放行；超限、伪造 content-length、chunked 超限一律 413 且零桥调用', async () => {
  writeBaseConfig()
  const token = util.ensureHttpToken()
  const auth = { 'x-convergence-token': token }
  const MAX = 1048576
  const bridge = mockBridge((command) => {
    if (command === 'version') return OK_VERSION
    if (command === 'rename') return { ok: true, store: { id: 's1' } }
    return { ok: true }
  })
  const server = await makeServer(plugin.createHandler('rename', { bridge }))
  try {
    // 正常 JSON：走到桥
    const okRes = await request(server, 'POST', plugin.ROUTES.rename, { store_id: 's1', name: 'n1' }, auth)
    assert.equal(okRes.status, 200)
    assert.equal(okRes.json.ok, true)
    assert.equal(bridge.calls.filter((c) => c.command === 'rename').length, 1)

    // 恰好 1MB（上限内）：放行并正常处理
    const base = Buffer.byteLength(JSON.stringify({ store_id: 's1', name: '' }))
    const exactBody = JSON.stringify({ store_id: 's1', name: 'x'.repeat(MAX - base) })
    assert.equal(Buffer.byteLength(exactBody), MAX)
    const exactRes = await request(server, 'POST', plugin.ROUTES.rename, exactBody, auth)
    assert.equal(exactRes.status, 200, '恰好 1MB 应放行（实际 ' + exactRes.status + '）')
    assert.equal(exactRes.json.ok, true)

    // 超过 1MB（content-length 声明超限）：413，不解析、不触桥
    const before = bridge.calls.length
    const bigRes = await request(server, 'POST', plugin.ROUTES.rename, { store_id: 's1', name: 'x'.repeat(MAX) }, auth)
    assert.equal(bigRes.status, 413)
    assert.equal(bigRes.json.ok, false)
    assert.match(bigRes.json.error, /上限|1MB|1048576/)
    assert.equal(bridge.calls.length, before, '超限请求不得触发 bridge')

    // 伪造 content-length（声明超限、实际很小）：413，连流都不读
    const fake = await rawRequest(server, 'POST', plugin.ROUTES.rename, {
      'content-type': 'application/json',
      'x-convergence-token': token,
      'content-length': String(MAX + 1),
    }, Buffer.from('{"store_id":"s1","name":"tiny"}'), 'fake-content-length')
    assert.equal(fake.status, 413, '伪造超限 content-length 应 413（实际 ' + fake.status + '）')
    assert.match(fake.text, /上限|1MB|1048576/)

    // chunked（无 content-length）累计字节超限：流读取中断并 413
    const chunked = await rawRequest(server, 'POST', plugin.ROUTES.rename, {
      'content-type': 'application/json',
      'x-convergence-token': token,
    }, Buffer.alloc(MAX + 100, 0x61), 'chunked-oversize')
    assert.equal(chunked.status, 413, 'chunked 累计超限应 413（实际 ' + chunked.status + '：' + chunked.text.slice(0, 200) + '）')
    assert.equal(bridge.calls.length, before, '413 全程不得触发 bridge')
  } finally {
    server.close()
  }
})

// ---------- 配置事务与回滚可观测性 ----------

const DIRS = {}

test.before(() => {
  DIRS.old = path.join(TMP, 'proj-old')
  DIRS.new = path.join(TMP, 'proj-new')
  DIRS.persona = path.join(TMP, 'persona-src')
  for (const d of Object.values(DIRS)) fs.mkdirSync(d, { recursive: true })
  // 两个假 repo（含 runtime/memory_stores.py 桩），验证导入校验使用保存后的新配置跑 version
  DIRS.oldRepo = path.join(TMP, 'repo-old')
  DIRS.newRepo = path.join(TMP, 'repo-new')
  for (const d of [DIRS.oldRepo, DIRS.newRepo]) {
    fs.mkdirSync(path.join(d, 'runtime'), { recursive: true })
    fs.writeFileSync(path.join(d, 'runtime', 'memory_stores.py'), '# stub repo for tests\n')
  }
})

test('A-07 ①：bind 成功 + 人格导入失败 → config/Registry/AgentState 三者一致回滚，导入不可逆显式上报', async () => {
  writeBaseConfig({ projectDir: DIRS.old, personaEnabled: false })
  plugin.resetDiagnostics()
  const token = util.ensureHttpToken()
  const auth = { 'x-convergence-token': token }
  const bridge = mockBridge((command, payload) => {
    if (command === 'version') return OK_VERSION
    if (command === 'ensure') return { ok: true, project: { id: 'proj-old', name: 'old' }, session: { id: payload.session_id } }
    if (command === 'bind') return { ok: true, project: { id: payload.cwd === DIRS.old ? 'proj-old' : 'proj-new', name: payload.cwd === DIRS.old ? 'old' : 'new' } }
    if (command === 'import_persona') return { ok: false, error: '导入炸了' }
    if (command === 'tool_prompts') return okToolPrompts()
    return { ok: true }
  })
  const { agents, refreshCalls } = installAgents(bridge, ['sess-tx1'])
  await waitReady()
  assert.equal(sessionState('sess-tx1').projectId, 'proj-old', '前置：ensure 回填 proj-old')
  const server = await makeServer(plugin.createHandler('config', { bridge, refresh: (st) => refreshCalls.push(st.sessionId) }))
  try {
    const res = await request(server, 'POST', plugin.ROUTES.config, {
      projectDir: DIRS.new, personaEnabled: true, personaDir: DIRS.persona,
    }, auth)
    assert.equal(res.status, 400)
    assert.equal(res.json.ok, false)
    // ① config：未提交（保持旧 projectDir/personaEnabled）
    assert.equal(util.readConfig().projectDir, DIRS.old, 'config 应回滚（未提交新 projectDir）')
    assert.equal(util.readConfig().personaEnabled, false, 'personaEnabled 不应被半保存')
    // ② Registry：bind 成功过 → 必须用既有 bind 接口绑回旧目录
    const binds = bridge.calls.filter((c) => c.command === 'bind')
    assert.equal(binds.length, 2, '应有 bind(新) + bind(回滚旧) 两次')
    assert.equal(binds[0].payload.cwd, DIRS.new)
    assert.equal(binds[1].payload.cwd, DIRS.old, '回滚应把注册表绑回旧项目')
    // ③ AgentState：projectId 回到变更前快照
    assert.equal(sessionState('sess-tx1').projectId, 'proj-old', 'AgentState.projectId 应回滚')
    // 提交前不刷新；catch 路径也不自动刷新
    assert.equal(refreshCalls.length, 0, '失败事务不得触发 Agent 注入刷新')
    // 可观测性：transaction id / 阶段 / 回滚详情 / 不可逆导入标注 / 脱敏
    assert.match(res.json.transaction.id, /^cfgtx-/)
    assert.equal(res.json.transaction.stage, 'APPLY_IMPORT')
    assert.deepEqual(res.json.transaction.stages, ['PREPARE', 'VALIDATE', 'APPLY_REGISTRY', 'APPLY_IMPORT'])
    assert.equal(res.json.rolledBack, true)
    assert.equal(res.json.rollback_failed, false)
    assert.equal(res.json.rollback.importApplied, false, '导入失败未落库，不算已应用')
    assert.equal(res.json.rollback.importReversible, false, '事务记录仍标注人格导入的可逆性')
    assert.equal(res.json.configConsistencyWarning, undefined, '导入未落库就没有遗留，无需一致性告警')
    assert.match(res.json.error, /导入炸了/)
    for (const needle of [REPO, TMP, DIRS.old, DIRS.new]) {
      assert.ok(!res.text.includes(needle), '失败响应不得泄漏本机路径：' + needle)
    }
  } finally {
    server.close()
    clearAgents()
  }
})

test('A-07 ②：bind 失败 → 无补偿动作、config/AgentState 原样、事务报告指向 APPLY_REGISTRY', async () => {
  writeBaseConfig({ projectDir: DIRS.old, personaEnabled: false })
  const token = util.ensureHttpToken()
  const auth = { 'x-convergence-token': token }
  const bridge = mockBridge((command, payload) => {
    if (command === 'version') return OK_VERSION
    if (command === 'ensure') return { ok: true, project: { id: 'proj-old', name: 'old' }, session: { id: payload.session_id } }
    if (command === 'bind') return { ok: false, error: '绑定炸了' }
    if (command === 'tool_prompts') return okToolPrompts()
    return { ok: true }
  })
  const { refreshCalls } = installAgents(bridge, ['sess-tx2'])
  await waitReady()
  const server = await makeServer(plugin.createHandler('config', { bridge, refresh: (st) => refreshCalls.push(st.sessionId) }))
  try {
    const res = await request(server, 'POST', plugin.ROUTES.config, { projectDir: DIRS.new }, auth)
    assert.equal(res.status, 400)
    assert.equal(res.json.ok, false)
    assert.equal(util.readConfig().projectDir, DIRS.old, 'config 不应被改动')
    assert.equal(sessionState('sess-tx2').projectId, 'proj-old', 'AgentState 不应被改动')
    assert.equal(refreshCalls.length, 0)
    assert.equal(res.json.transaction.stage, 'APPLY_REGISTRY')
    assert.equal(res.json.rolledBack, true)
    assert.equal(res.json.rollback_failed, false)
    const binds = bridge.calls.filter((c) => c.command === 'bind')
    assert.equal(binds.length, 1, 'bind 失败不应再触发回滚 bind')
    assert.equal(res.json.rollback.notes.length, 0, '没有任何一步成功就无需补偿')
  } finally {
    server.close()
    clearAgents()
  }
})

test('A-07 ③：config 写入失败（文件不可读）→ Registry/AgentState 补偿回滚；导入成功但未提交 → 不可逆遗留显式告警', async () => {
  writeBaseConfig({ projectDir: DIRS.old, personaEnabled: false })
  const token = util.ensureHttpToken()
  const auth = { 'x-convergence-token': token }
  const bridge = mockBridge((command, payload) => {
    if (command === 'version') return OK_VERSION
    if (command === 'ensure') return { ok: true, project: { id: 'proj-old', name: 'old' }, session: { id: payload.session_id } }
    if (command === 'bind') return { ok: true, project: { id: payload.cwd === DIRS.old ? 'proj-old' : 'proj-new', name: 'x' } }
    if (command === 'import_persona') return { ok: true, files: ['a.md', 'b.md'], chars: 200 }
    if (command === 'tool_prompts') return okToolPrompts()
    return { ok: true }
  })
  const { refreshCalls } = installAgents(bridge, ['sess-tx3'])
  await waitReady()
  // 注入故障：config 文件被替换为目录 → writeConfig 在 COMMIT_CONFIG 阶段抛错
  const cfgFile = util.configFile()
  fs.rmSync(cfgFile)
  fs.mkdirSync(cfgFile)
  const server = await makeServer(plugin.createHandler('config', { bridge, refresh: (st) => refreshCalls.push(st.sessionId) }))
  try {
    const res = await request(server, 'POST', plugin.ROUTES.config, {
      projectDir: DIRS.new, personaEnabled: true, personaDir: DIRS.persona,
    }, auth)
    assert.equal(res.status, 400)
    assert.equal(res.json.ok, false)
    assert.equal(res.json.transaction.stage, 'COMMIT_CONFIG')
    assert.equal(res.json.rolledBack, true, 'COMMIT 失败：Registry/AgentState 均已补偿回滚')
    assert.equal(res.json.rollback_failed, false)
    // 导入已落库但 config 未提交：不可逆，不得静默
    assert.equal(res.json.rollback.importApplied, true)
    assert.equal(res.json.rollback.importReversible, false)
    assert.ok(Array.isArray(res.json.configConsistencyWarning) && res.json.configConsistencyWarning.some((w) => w.includes('不可逆')), '导入已落库但配置未提交必须显式告警')
    assert.ok(fs.statSync(cfgFile).isDirectory(), 'config 文件保持原状（未被半写）')
    assert.equal(sessionState('sess-tx3').projectId, 'proj-old', 'AgentState.projectId 应回滚')
    assert.equal(refreshCalls.length, 0, '失败事务不得触发刷新')
  } finally {
    server.close()
    // 清理故障注入并恢复可用配置
    try { fs.rmdirSync(cfgFile) } catch {}
    writeBaseConfig({ projectDir: DIRS.old, personaEnabled: false })
    clearAgents()
  }
})

test('A-07 ④：Agent refresh 失败 → 配置保持已提交、不继续自动刷新、返回一致性警告；三者状态一致', async () => {
  writeBaseConfig({ projectDir: DIRS.old, personaEnabled: false })
  const token = util.ensureHttpToken()
  const auth = { 'x-convergence-token': token }
  const bridge = mockBridge((command, payload) => {
    if (command === 'version') return OK_VERSION
    if (command === 'ensure') return { ok: true, project: { id: 'proj-old', name: 'old' }, session: { id: payload.session_id } }
    if (command === 'bind') return { ok: true, project: { id: 'proj-new', name: 'new' } }
    if (command === 'tool_prompts') return okToolPrompts()
    return { ok: true }
  })
  let refreshCount = 0
  const opts = {
    bridge, bridgeSync: SYNC_STUB,
    refresh: () => { refreshCount++; if (refreshCount === 1) throw new Error('刷新炸了') },
  }
  installAgents(bridge, ['sess-tx4a', 'sess-tx4b'], opts)
  await waitReady()
  const server = await makeServer(plugin.createHandler('config', opts))
  try {
    const res = await request(server, 'POST', plugin.ROUTES.config, { projectDir: DIRS.new }, auth)
    // 提交已成功：不回滚，用一致性警告上报
    assert.equal(res.status, 200)
    assert.equal(res.json.ok, true)
    assert.match(res.json.transaction.id, /^cfgtx-/)
    assert.ok(Array.isArray(res.json.configConsistencyWarning) && res.json.configConsistencyWarning.some((w) => w.includes('刷新炸了')), 'refresh 失败要有一致性警告')
    assert.equal(refreshCount, 1, '状态不确定时不得继续自动刷新其余 Agent')
    // 三者一致：config 已提交 + Registry 已绑定 + 两个 Agent 的 projectId 都已同步
    assert.equal(util.readConfig().projectDir, DIRS.new)
    assert.equal(sessionState('sess-tx4a').projectId, 'proj-new')
    assert.equal(sessionState('sess-tx4b').projectId, 'proj-new')
  } finally {
    server.close()
    clearAgents()
  }
})

test('A-07 ⑤：两个 Agent 共用项目配置时改绑 → 两个 Agent 同步新 projectId 且都被刷新', async () => {
  writeBaseConfig({ projectDir: DIRS.old, personaEnabled: false })
  const token = util.ensureHttpToken()
  const auth = { 'x-convergence-token': token }
  const bridge = mockBridge((command, payload) => {
    if (command === 'version') return OK_VERSION
    if (command === 'ensure') return { ok: true, project: { id: 'proj-old', name: 'old' }, session: { id: payload.session_id } }
    if (command === 'bind') return { ok: true, project: { id: 'proj-new', name: 'new' } }
    if (command === 'tool_prompts') return okToolPrompts()
    return { ok: true }
  })
  const { refreshCalls } = installAgents(bridge, ['sess-tx5a', 'sess-tx5b'])
  await waitReady()
  const server = await makeServer(plugin.createHandler('config', { bridge, refresh: (st) => refreshCalls.push(st.sessionId) }))
  try {
    const res = await request(server, 'POST', plugin.ROUTES.config, { projectDir: DIRS.new }, auth)
    assert.equal(res.status, 200)
    assert.equal(res.json.ok, true)
    assert.equal(res.json.project.id, 'proj-new')
    assert.equal(res.json.config.projectDirSet, true)
    assert.equal(util.readConfig().projectDir, DIRS.new)
    assert.deepEqual(refreshCalls, ['sess-tx5a', 'sess-tx5b'], '提交后两个 Agent 都要刷新')
    assert.equal(sessionState('sess-tx5a').projectId, 'proj-new')
    assert.equal(sessionState('sess-tx5b').projectId, 'proj-new')
    const prompts = bridge.calls.filter((c) => c.command === 'tool_prompts' && c.payload.store_id === 'proj-new')
    assert.ok(prompts.length >= 2, '工具提示词按新库重载（每 Agent 一次）')
  } finally {
    server.close()
    clearAgents()
  }
})

test('A-08：回滚失败必须可观测（rollback_failed + 阶段 + 诊断记录），且不自动刷新 Agent', async () => {
  writeBaseConfig({ projectDir: DIRS.old, personaEnabled: false })
  plugin.resetDiagnostics()
  const token = util.ensureHttpToken()
  const auth = { 'x-convergence-token': token }
  let bindCount = 0
  const bridge = mockBridge((command, payload) => {
    if (command === 'version') return OK_VERSION
    if (command === 'ensure') return { ok: true, project: { id: 'proj-old', name: 'old' }, session: { id: payload.session_id } }
    if (command === 'bind') {
      bindCount++
      return bindCount === 1 ? { ok: true, project: { id: 'proj-new', name: 'new' } } : { ok: false, error: '恢复绑定炸了' }
    }
    if (command === 'import_persona') return { ok: false, error: '导入炸了' }
    if (command === 'tool_prompts') return okToolPrompts()
    return { ok: true }
  })
  const { refreshCalls } = installAgents(bridge, ['sess-tx6'])
  await waitReady()
  const server = await makeServer(plugin.createHandler('config', { bridge, refresh: (st) => refreshCalls.push(st.sessionId) }))
  try {
    const res = await request(server, 'POST', plugin.ROUTES.config, {
      projectDir: DIRS.new, personaEnabled: true, personaDir: DIRS.persona,
    }, auth)
    assert.equal(res.status, 400)
    assert.equal(res.json.ok, false)
    assert.equal(res.json.rolledBack, false, '回滚未全部成功时 rolledBack 不得谎报 true')
    assert.equal(res.json.rollback_failed, true, 'A-08：错误响应必须带 rollback_failed 状态')
    assert.deepEqual(res.json.rollback.failedStages, ['ROLLBACK_REGISTRY'])
    assert.ok(res.json.rollback.notes.some((n) => n.includes('ROLLBACK_REGISTRY 失败')), '回滚异常要独立记录（阶段 + 错误）')
    assert.ok(Array.isArray(res.json.configConsistencyWarning) && res.json.configConsistencyWarning.some((w) => w.includes('状态不确定')))
    assert.match(res.json.transaction.id, /^cfgtx-/)
    // 状态不确定 → 不继续自动刷新 Agent
    assert.equal(refreshCalls.length, 0)
    // RESTORE_AGENT_STATE 独立于 Registry 回滚结果：AgentState 仍按快照恢复
    assert.equal(sessionState('sess-tx6').projectId, 'proj-old')
    assert.equal(util.readConfig().projectDir, DIRS.old)
    // 回滚异常进入结构化诊断通道（独立于 HTTP 响应）
    const diags = plugin.queueInternals().DIAGNOSTICS
    assert.ok(diags.some((d) => d.stage === 'config_rollback_failed' && String(d.reason || '').includes('ROLLBACK_REGISTRY')), '诊断通道应有 config_rollback_failed 记录')
    // 脱敏：错误与回滚详情不含本机绝对路径
    for (const needle of [REPO, TMP, DIRS.old, DIRS.new]) {
      assert.ok(!res.text.includes(needle), '回滚失败响应不得泄漏路径：' + needle)
    }
  } finally {
    server.close()
    clearAgents()
  }
})

// ---------- 配置事务响应脱敏；人格导入校验使用保存后的新配置 ----------

// JSON 文本里的路径是转义形态（C:\\Users），直接 includes 原始单反斜杠路径会假阴性；
// 用 JSON.stringify 取转义后的精确 needle，反斜杠/正斜杠两种写法都查。
function assertNoPath(text, ...paths) {
  for (const p of paths) {
    for (const v of [String(p), String(p).split('\\').join('/')]) {
      const needle = JSON.stringify(v).slice(1, -1)
      assert.ok(!text.includes(needle), '响应不得泄漏路径：' + needle)
    }
  }
}

// 响应 JSON 文本里 Windows 盘符路径形如 C:\\Users（反斜杠双写转义）；这些响应里没有 URL，无假阳性
const DRIVE_PATH = /[A-Za-z]:\\\\/

test('E2-1 (a)：validateConfigPatch 抛错时的新路径必须脱敏（patch 未赋值，从 body 取），且无盘符路径', async () => {
  writeBaseConfig()
  const token = util.ensureHttpToken()
  const auth = { 'x-convergence-token': token }
  const bridge = mockBridge(() => ({ ok: true }))
  const server = await makeServer(plugin.createHandler('config', { bridge }))
  const secretDir = path.join(TMP, 'secret-dir-xyz')
  const missingRepo = path.join(TMP, 'missing-repo-xyz')
  try {
    // repoDir 先校验：错误文案带 missingRepo 原始串；此时 patch 尚未赋值，脱敏只能靠 body
    const resRepo = await request(server, 'POST', plugin.ROUTES.config, {
      repoDir: missingRepo, projectDir: secretDir,
    }, auth)
    assert.equal(resRepo.status, 400)
    assert.equal(resRepo.json.ok, false)
    assert.match(resRepo.json.error, /repoDir 不存在/, '脱敏不得破坏错误语义')
    assertNoPath(resRepo.text, missingRepo, secretDir)
    assert.ok(!DRIVE_PATH.test(resRepo.text), '响应不得含盘符路径：' + resRepo.text.slice(0, 300))
    // 结构不回归：transaction/rollback/rollback_failed 照常
    assert.equal(resRepo.json.transaction.stage, 'VALIDATE')
    assert.equal(resRepo.json.rollback_failed, false)
    assert.ok(Array.isArray(resRepo.json.rollback.notes))

    // 只传不存在的 projectDir：错误文案带 secretDir 原始串
    const resProj = await request(server, 'POST', plugin.ROUTES.config, { projectDir: secretDir }, auth)
    assert.equal(resProj.status, 400)
    assert.match(resProj.json.error, /项目目录不存在/, '脱敏不得破坏错误语义')
    assertNoPath(resProj.text, secretDir)
    assert.ok(!DRIVE_PATH.test(resProj.text), '响应不得含盘符路径')
    assert.equal(bridge.calls.length, 0, '校验失败全程不触桥')
  } finally {
    server.close()
    clearAgents()
  }
})

test('E2-1 (b)：bridge bind 错误带出的新路径必须脱敏（error 出口 + 全响应体）', async () => {
  writeBaseConfig({ projectDir: DIRS.old, personaEnabled: false })
  const token = util.ensureHttpToken()
  const auth = { 'x-convergence-token': token }
  const bridge = mockBridge((command, payload) => {
    if (command === 'version') return OK_VERSION
    if (command === 'ensure') return { ok: true, project: { id: 'proj-old', name: 'old' }, session: { id: payload.session_id } }
    if (command === 'bind') return { ok: false, error: '绑定失败 at ' + DIRS.new }
    if (command === 'tool_prompts') return okToolPrompts()
    return { ok: true }
  })
  const { refreshCalls } = installAgents(bridge, ['sess-e2b'])
  await waitReady()
  const server = await makeServer(plugin.createHandler('config', { bridge, refresh: (st) => refreshCalls.push(st.sessionId) }))
  try {
    const res = await request(server, 'POST', plugin.ROUTES.config, { projectDir: DIRS.new }, auth)
    assert.equal(res.status, 400)
    assert.equal(res.json.ok, false)
    assert.match(res.json.error, /绑定失败/, 'bind 错误语义保留')
    assertNoPath(res.text, DIRS.new)
    assert.ok(!DRIVE_PATH.test(res.text), '响应不得含盘符路径')
    // 结构不回归
    assert.equal(res.json.transaction.stage, 'APPLY_REGISTRY')
    assert.equal(res.json.rollback_failed, false)
    assert.ok(Array.isArray(res.json.rollback.notes))
    assert.equal(res.json.configConsistencyWarning, undefined, 'bind 失败且无遗留时无需一致性告警')
  } finally {
    server.close()
    clearAgents()
  }
})

test('E2-1 (b2)：回滚阶段的错误带新路径 → rollback.notes 与 configConsistencyWarning 出口也要脱敏', async () => {
  writeBaseConfig({ projectDir: DIRS.old, personaEnabled: false })
  plugin.resetDiagnostics()
  const token = util.ensureHttpToken()
  const auth = { 'x-convergence-token': token }
  let bindCount = 0
  const bridge = mockBridge((command, payload) => {
    if (command === 'version') return OK_VERSION
    if (command === 'ensure') return { ok: true, project: { id: 'proj-old', name: 'old' }, session: { id: payload.session_id } }
    if (command === 'bind') {
      bindCount++
      return bindCount === 1
        ? { ok: true, project: { id: 'proj-new', name: 'new' } }
        : { ok: false, error: '恢复绑定失败 at ' + DIRS.new }
    }
    if (command === 'import_persona') return { ok: false, error: '导入失败 at ' + DIRS.new }
    if (command === 'tool_prompts') return okToolPrompts()
    return { ok: true }
  })
  const { refreshCalls } = installAgents(bridge, ['sess-e2b2'])
  await waitReady()
  const server = await makeServer(plugin.createHandler('config', { bridge, refresh: (st) => refreshCalls.push(st.sessionId) }))
  try {
    const res = await request(server, 'POST', plugin.ROUTES.config, {
      projectDir: DIRS.new, personaEnabled: true, personaDir: DIRS.persona,
    }, auth)
    assert.equal(res.status, 400)
    assert.equal(res.json.ok, false)
    // 主错误来自 import_persona（带新路径）
    assert.match(res.json.error, /导入失败/, 'import_persona 错误语义保留')
    // 回滚 notes 来自 bind 回滚失败（带新路径）：notes 有实际内容，语义保留、路径脱敏
    assert.equal(res.json.rollback_failed, true)
    assert.deepEqual(res.json.rollback.failedStages, ['ROLLBACK_REGISTRY'])
    assert.ok(
      res.json.rollback.notes.some((n) => n.includes('ROLLBACK_REGISTRY 失败') && n.includes('恢复绑定失败')),
      '回滚错误要记入 notes（语义保留）',
    )
    // configConsistencyWarning 来自"回滚未全部成功"
    assert.ok(Array.isArray(res.json.configConsistencyWarning)
      && res.json.configConsistencyWarning.some((w) => w.includes('状态不确定')))
    // 全响应体（error + notes + warning）无新路径、无盘符
    assertNoPath(res.text, DIRS.new)
    assert.ok(!DRIVE_PATH.test(res.text), '响应不得含盘符路径')
    // 诊断通道里的 error 也要脱敏（诊断 error 是普通字符串，直接查原始路径）
    const diags = plugin.queueInternals().DIAGNOSTICS
    assert.ok(
      diags.some((d) => d.stage === 'config_rollback_failed' && !String(d.error || '').includes(DIRS.new)),
      '诊断 error 应已脱敏',
    )
  } finally {
    server.close()
    clearAgents()
  }
})

test('E2-1 (c)：refresh 异常带新路径 → 200 响应的 configConsistencyWarning 也要脱敏且字段仍在', async () => {
  writeBaseConfig({ projectDir: DIRS.old, personaEnabled: false })
  const token = util.ensureHttpToken()
  const auth = { 'x-convergence-token': token }
  const bridge = mockBridge((command, payload) => {
    if (command === 'version') return OK_VERSION
    if (command === 'ensure') return { ok: true, project: { id: 'proj-old', name: 'old' }, session: { id: payload.session_id } }
    if (command === 'bind') return { ok: true, project: { id: 'proj-new', name: 'new' } }
    if (command === 'tool_prompts') return okToolPrompts()
    return { ok: true }
  })
  let refreshCount = 0
  const opts = {
    bridge, bridgeSync: SYNC_STUB,
    refresh: () => { refreshCount++; if (refreshCount === 1) throw new Error('刷新炸了 ' + DIRS.new) },
  }
  installAgents(bridge, ['sess-e2c1', 'sess-e2c2'], opts)
  await waitReady()
  const server = await makeServer(plugin.createHandler('config', opts))
  try {
    const res = await request(server, 'POST', plugin.ROUTES.config, { projectDir: DIRS.new }, auth)
    // 提交已成功：200 + 一致性警告（不回滚）
    assert.equal(res.status, 200)
    assert.equal(res.json.ok, true)
    assert.ok(Array.isArray(res.json.configConsistencyWarning) && res.json.configConsistencyWarning.length >= 1, '警告字段仍在')
    assert.ok(res.json.configConsistencyWarning.some((w) => w.includes('刷新炸了')), 'refresh 失败语义保留')
    assertNoPath(res.text, DIRS.new)
    assert.ok(!DRIVE_PATH.test(res.text), '响应不得含盘符路径')
    assert.equal(refreshCount, 1, '状态不确定时停止继续自动刷新')
    assert.equal(util.readConfig().projectDir, DIRS.new, '配置保持已提交')
    assert.match(res.json.transaction.id, /^cfgtx-/)
  } finally {
    server.close()
    clearAgents()
  }
})

test('E2-2：人格导入兼容门用"保存后的新配置"跑 version —— 改 repoDir 修复旧运行时 + 导入一步生效', async () => {
  // 初始配置 repoDir 指向旧 repo；mock version 只接受 opts.config.repoDir === 新 repo 的调用：
  // 导入校验若仍用旧配置（或不带配置）跑 version 会返回失败，测试即失败
  writeBaseConfig({ repoDir: DIRS.oldRepo })
  const token = util.ensureHttpToken()
  const auth = { 'x-convergence-token': token }
  const bridge = mockBridge((command, payload, _i, opts) => {
    if (command === 'version') {
      if (opts && opts.config && opts.config.repoDir === DIRS.newRepo) return OK_VERSION
      return { ok: false, error: 'version 门未收到新配置（E2-2 负向哨兵）' }
    }
    if (command === 'ensure') return { ok: true, project: { id: 'proj-old', name: 'old' }, session: { id: payload.session_id } }
    if (command === 'bind') return { ok: true, project: { id: 'proj-new', name: 'new' } }
    if (command === 'import_persona') return { ok: true, files: ['p.md'], chars: 10 }
    if (command === 'tool_prompts') return okToolPrompts()
    return { ok: true }
  })
  const { refreshCalls } = installAgents(bridge, ['sess-e2gate'])
  await waitReady()
  const server = await makeServer(plugin.createHandler('config', { bridge, refresh: (st) => refreshCalls.push(st.sessionId) }))
  try {
    const res = await request(server, 'POST', plugin.ROUTES.config, {
      repoDir: DIRS.newRepo, projectDir: DIRS.new, personaEnabled: true, personaDir: DIRS.persona,
    }, auth)
    assert.equal(res.status, 200, '导入门应用新配置通过（实际 ' + res.status + '：' + res.text.slice(0, 200) + '）')
    assert.equal(res.json.ok, true)
    assert.ok(!res.text.includes('版本不兼容'), '若仍失败，必须不是旧配置造成的版本拒绝')
    // 导入门与 bind 门都用新配置跑 version
    const versions = bridge.calls.filter((c) => c.command === 'version')
    assert.ok(versions.length >= 2, '导入门 + bind 门各跑一次 version（实际 ' + versions.length + '）')
    for (const v of versions) {
      assert.ok(v.opts && v.opts.config && v.opts.config.repoDir === DIRS.newRepo, '每次 version 门都收到 repoDir=新值的配置')
    }
    // bind 收到新配置
    const binds = bridge.calls.filter((c) => c.command === 'bind')
    assert.equal(binds.length, 1)
    assert.ok(binds[0].opts && binds[0].opts.config && binds[0].opts.config.repoDir === DIRS.newRepo, 'bind 收到 config.repoDir === 新值')
    // import_persona 恰一次且用新配置
    const imports = bridge.calls.filter((c) => c.command === 'import_persona')
    assert.equal(imports.length, 1, '导入恰一次')
    assert.ok(imports[0].opts && imports[0].opts.config && imports[0].opts.config.repoDir === DIRS.newRepo)
    // 配置已提交新 repoDir；提交后刷新活跃 Agent
    assert.equal(util.readConfig().repoDir, DIRS.newRepo)
    assert.deepEqual(refreshCalls, ['sess-e2gate'])
    assert.equal(res.json.persona && res.json.persona.files, 1)
    assert.equal(res.json.project.id, 'proj-new')
  } finally {
    server.close()
    clearAgents()
  }
})

// ---------- personaId 校验的 status 探测必须使用保存后的新配置 ----------

test('G-1：personaId 校验的 status 探测用保存后的新配置 —— handler 哨兵旧 config 不得覆盖 next', async () => {
  // 初始配置 repoDir 指向旧 repo；handler opts 再带一份旧 repo 配置。
  // status 探测必须使用保存后的新配置：opts 中的旧配置不得覆盖事务产生的 next。
  writeBaseConfig({ repoDir: DIRS.oldRepo })
  const token = util.ensureHttpToken()
  const auth = { 'x-convergence-token': token }
  const bridge = mockBridge((command, payload, _i, opts) => {
    if (command === 'version') return OK_VERSION
    if (command === 'status') return { ok: true, stores: [{ kind: 'persona', id: 'persona-1', name: 'persona-one' }] }
    if (command === 'ensure') return { ok: true, project: { id: 'proj-old', name: 'old' }, session: { id: payload.session_id } }
    if (command === 'tool_prompts') return okToolPrompts()
    return { ok: true }
  })
  const { refreshCalls } = installAgents(bridge, ['sess-g1'])
  await waitReady()
  const server = await makeServer(plugin.createHandler('config', {
    bridge, refresh: (st) => refreshCalls.push(st.sessionId),
    config: { repoDir: DIRS.oldRepo },
  }))
  try {
    const res = await request(server, 'POST', plugin.ROUTES.config, {
      repoDir: DIRS.newRepo, personaEnabled: true, personaId: 'persona-1',
    }, auth)
    assert.equal(res.status, 200, '保存应成功（实际 ' + res.status + '：' + res.text.slice(0, 200) + '）')
    assert.equal(res.json.ok, true)
    const statuses = bridge.calls.filter((c) => c.command === 'status')
    assert.equal(statuses.length, 1, 'personaId 校验恰一次 status 探测（实际 ' + statuses.length + '）')
    assert.ok(statuses[0].opts && statuses[0].opts.config, 'status 探测必须带 config')
    assert.equal(statuses[0].opts.config.repoDir, DIRS.newRepo, 'status 必须跑在保存后的新配置上')
    assert.notEqual(statuses[0].opts.config.repoDir, DIRS.oldRepo, '不得被 handler 哨兵旧配置覆盖')
    assert.equal(util.readConfig().repoDir, DIRS.newRepo, '配置确实落盘为新 repoDir')
    assert.deepEqual(refreshCalls, ['sess-g1'], '提交后活跃 Agent 正常刷新')
  } finally {
    server.close()
    clearAgents()
  }
})

// ---------- 称呼回归：POST config → 读回 → 注入缓存刷新 → inject 载荷带新称呼 ----------

test('L-1 称呼：POST config userLabel/assistantLabel → 读回 → 注入缓存清空并刷新 → inject 载荷带新称呼', async () => {
  writeBaseConfig()
  const token = util.ensureHttpToken()
  const auth = { 'x-convergence-token': token }
  const injectCalls = []
  const bridge = mockBridge((command, payload) => {
    if (command === 'version') return OK_VERSION
    if (command === 'ensure') return { ok: true, project: { id: 'proj-l1', name: 'l1' }, session: { id: payload.session_id } }
    if (command === 'inject') {
      injectCalls.push(payload)
      return { ok: true, text: `称呼：${payload.user_label}/${payload.assistant_label}` }
    }
    if (command === 'tool_prompts') return okToolPrompts()
    return { ok: true }
  })
  const { agents } = installAgents(bridge, ['sess-l1'])
  await waitReady()
  await new Promise((r) => setTimeout(r, 40))
  const st = sessionState('sess-l1')
  assert.equal(st.injection, '称呼：/')
  const beforeInject = injectCalls.length
  assert.ok(beforeInject >= 1)
  assert.equal(injectCalls.at(-1).user_label, '')
  assert.equal(injectCalls.at(-1).assistant_label, '')

  const server = await makeServer(plugin.createHandler('config', { bridge }))
  try {
    const res = await request(server, 'POST', plugin.ROUTES.config, { userLabel: '小黑猫', assistantLabel: '小肥鱼' }, auth)
    assert.equal(res.status, 200, res.text.slice(0, 200))
    assert.equal(res.json.ok, true)
    assert.equal(res.json.config.userLabel, '小黑猫')
    assert.equal(res.json.config.assistantLabel, '小肥鱼')

    // 读回（GET 与磁盘配置）
    const got = await request(server, 'GET', plugin.ROUTES.config, undefined, auth)
    assert.equal(got.json.config.userLabel, '小黑猫')
    assert.equal(got.json.config.assistantLabel, '小肥鱼')
    const fileCfg = util.readConfig()
    assert.equal(fileCfg.userLabel, '小黑猫')
    assert.equal(fileCfg.assistantLabel, '小肥鱼')

    // 缓存立即清掉，250ms 后按新称呼重新注入
    assert.equal(st.injection, '', '保存称呼后旧注入缓存必须立即清空')
    await new Promise((r) => setTimeout(r, 420))
    assert.equal(injectCalls.length, beforeInject + 1, '应触发一次带新称呼的 inject')
    assert.equal(injectCalls.at(-1).user_label, '小黑猫')
    assert.equal(injectCalls.at(-1).assistant_label, '小肥鱼')
    assert.equal(st.injection, '称呼：小黑猫/小肥鱼')
  } finally {
    server.close()
    clearAgents()
  }
})
