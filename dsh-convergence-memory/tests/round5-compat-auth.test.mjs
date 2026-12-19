import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import http from 'node:http'
import { register } from 'node:module'
import os from 'node:os'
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
const TMP = fs.mkdtempSync(path.join(os.tmpdir(), 'conv-mem-round5-'))
process.on('exit', () => {
  try {
    fs.rmSync(TMP, { recursive: true, force: true })
  } catch {}
})

process.env.DSH_HOME = path.join(TMP, 'dsh-home')
fs.mkdirSync(process.env.DSH_HOME, { recursive: true })

const util = await import('../lib/util.js')

const STUB_HOOK = `export async function resolve(specifier, context, next) {
  if (specifier === '@deepseek-ai/dsh-tools') {
    return { url: 'data:text/javascript,' + encodeURIComponent('export const defineTool = (def) => def'), shortCircuit: true }
  }
  return next(specifier, context)
}`
register('data:text/javascript,' + encodeURIComponent(STUB_HOOK))
const plugin = await import('../lib/index.js')

// 兼容门为精确匹配：runtimeVersion / serviceVersion / admissionPolicy 全等 + registry schema 一致。
// 期望值取自仓库根 compat.json，契约升级时测试自动跟随。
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
const BAD_VERSION = {
  ok: true,
  runtimeVersion: '0.9.0',
  serviceVersion: '0.2.0',
  storeSchema: 2,
  expectedStoreSchema: 1,
  registrySchema: 2,
  admissionPolicy: 'admission-99999999.9',
}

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
  const fn = async (command, payload) => {
    calls.push({ command, payload })
    return responder(command, payload, calls.length)
  }
  fn.calls = calls
  return fn
}

const SYNC_STUB = (command) => (command === 'tool_prompts' ? okToolPrompts() : { ok: false, error: 'unexpected sync call: ' + command })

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

function makeServer(handler) {
  return new Promise((resolve) => {
    const server = http.createServer(handler)
    server.listen(0, '127.0.0.1', () => resolve(server))
  })
}

async function request(server, method, routePath, body, headers = {}) {
  const port = server.address().port
  const res = await fetch(`http://127.0.0.1:${port}${routePath}`, {
    method,
    headers: { 'content-type': 'application/json', 'sec-fetch-site': 'same-origin', ...headers },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  const text = await res.text()
  let json = null
  try { json = JSON.parse(text) } catch {}
  return { status: res.status, json, text }
}
const post = (server, routePath, body, headers) => request(server, 'POST', routePath, body, headers)
const get = (server, routePath, headers) => request(server, 'GET', routePath, undefined, headers)

function makeFakeAgent(sessionId) {
  const registered = []
  let systemContext = null
  const agent = {
    id: sessionId,
    session: { id: sessionId, header: { cwd: TMP } },
    ctx: {
      inject(deps, fn) {
        if (deps[0] === 'tools') fn({ tools: { register: (t) => registered.push(t) } })
        else if (deps[0] === 'systemPrompt') {
          fn({ systemPrompt: { context: (def) => { systemContext = def } } })
        }
      },
    },
    registered,
    systemText() { return systemContext && systemContext.text ? systemContext.text() : '' },
  }
  return agent
}

const PRIVACY_NEEDLES = ['convergence-http-token', REPO, TMP]

test('匿名 GET 全部 403；带 token 才 200；响应不含 tokenFile/绝对路径', async () => {
  writeBaseConfig()
  const token = util.ensureHttpToken()
  const auth = { 'x-convergence-token': token }
  const stateBridge = mockBridge((command) => {
    if (command === 'version') return OK_VERSION
    if (command === 'status') {
      return {
        ok: true,
        root: path.join(TMP, 'stores'),
        repoDir: REPO,
        dataRoot: path.join(TMP, 'data'),
        strictMode: true,
        stores: [{ id: 'proj-1', kind: 'project', name: 'proj', cwd_bindings: [TMP], previous_names: ['old'] }],
        ...OK_VERSION,
      }
    }
    if (command === 'l3_get') return { ok: true, L3: { identity: 'i' } }
    if (command === 'candidates') return { ok: true, entries: [], hits: [] }
    return { ok: true }
  })
  const servers = {}
  for (const kind of ['state', 'config', 'candidates', 'l3', 'toolPrompts', 'anchorProposals']) {
    servers[kind] = await makeServer(plugin.createHandler(kind, { bridge: stateBridge }))
  }
  try {
    for (const [kind, server] of Object.entries(servers)) {
      const anon = await get(server, plugin.ROUTES[kind])
      assert.equal(anon.status, 403, kind + ' 匿名 GET 应 403')
      assert.equal(anon.json.ok, false)
      for (const needle of PRIVACY_NEEDLES) {
        assert.ok(!anon.text.includes(needle), kind + ' 403 响应不应包含 ' + needle)
      }
      const authed = await get(server, plugin.ROUTES[kind], auth)
      assert.equal(authed.status, 200, kind + ' 带 token GET 应 200')
      for (const needle of PRIVACY_NEEDLES) {
        assert.ok(!authed.text.includes(needle), kind + ' 200 响应不应包含 ' + needle)
      }
    }
    // /state 脱敏后只留布尔/数量/版本/名称
    const st = (await get(servers.state, plugin.ROUTES.state, auth)).json
    assert.equal(st.ok, true)
    assert.equal(st.status.stores[0].name, 'proj')
    assert.equal(st.status.stores[0].cwd_bindings, undefined, 'store 视图不应带 cwd_bindings 路径')
    assert.equal(st.repoDir, undefined)
    assert.equal(st.memoryRoot, undefined)
    assert.equal(st.bridge, undefined)
    // /config 脱敏：只给布尔开关
    const cfg = (await get(servers.config, plugin.ROUTES.config, auth)).json
    assert.equal(cfg.config.personaEnabled, false)
    assert.equal(cfg.config.repoConfigured, true)
    assert.equal(cfg.config.repoDir, undefined)
    assert.equal(cfg.config.memoryRoot, undefined)
    assert.equal(cfg.config.personaId, undefined)
  } finally {
    for (const s of Object.values(servers)) s.close()
  }
})

test('版本不兼容：Agent 写工具 + HTTP 写路由全拒；读不受限；缺 serviceVersion/registry 不一致也拒', async () => {
  writeBaseConfig({ personaEnabled: true, personaId: 'p1' })
  const token = util.ensureHttpToken()
  const auth = { 'x-convergence-token': token }

  // 缺 serviceVersion → 拒（其余字段取 OK_VERSION 的当前契约值）
  const missing = util.checkRuntimeCompat({ ...OK_VERSION, serviceVersion: undefined })
  assert.equal(missing.ok, false)
  assert.ok(missing.errors.some((e) => e.includes('serviceVersion')))
  // registrySchema 与 storeSchema 不一致 → 拒
  const regMismatch = util.checkRuntimeCompat({ ...OK_VERSION, registrySchema: 3 })
  assert.equal(regMismatch.ok, false)
  assert.ok(regMismatch.errors.some((e) => e.includes('registry')))
  // 精确匹配：旧的前缀式通过不再有效
  assert.equal(util.checkRuntimeCompat({ ok: true, runtimeVersion: '0.1.9', serviceVersion: '0.1.0', storeSchema: 1, expectedStoreSchema: 1, registrySchema: 1, admissionPolicy: 'admission-20261216.1' }).ok, false)

  // Agent 工具：坏版本下写拒、读可
  const badBridge = mockBridge((command) => {
    if (command === 'version') return BAD_VERSION
    if (command === 'status') return { ok: true, stores: [] }
    if (command === 'recall') return { ok: true, hits: [] }
    if (command === 'timeline_skeleton') return { ok: true, text: 'skeleton-text' }
    if (command === 'read') return { ok: true, store: { id: 'x', name: 'n' }, L2: [], L3: {} }
    return { ok: true }
  })
  const agent = makeFakeAgent('sess-badver')
  plugin.installAgent(agent, {}, { bridge: badBridge, bridgeSync: SYNC_STUB })
  await new Promise((r) => setTimeout(r, 20))
  const t = (name) => agent.registered.find((x) => x.name === name)
  for (const [tool, args] of [
    ['memory_store', { action: 'remember', content: 'x' }],
    ['memory_store', { action: 'rename', name: 'n2' }],
    ['memory_note', { text: 'x' }],
    ['memory_annotate', { line_no: 3, text: 'x' }],
  ]) {
    const out = await t(tool).execute(args, { agent })
    assert.equal(out.ok, false, tool + ' 写在坏版本下应拒绝')
    assert.match(out.text, /记忆运行时版本不兼容/)
  }
  assert.ok(!badBridge.calls.some((c) => ['remember', 'rename', 'record', 'annotate'].includes(c.command)), '坏版本下不应发生写桥调用')
  for (const [tool, args] of [
    ['memory_store', { action: 'status' }],
    ['memory_store', { action: 'recall', query: 'x' }],
    ['memory_timeline', { action: 'skeleton' }],
  ]) {
    const out = await t(tool).execute(args, { agent })
    assert.equal(out.ok, true, tool + ' 只读不受兼容门限制')
  }

  // HTTP 写路由：400 + 错误带实际/期望值；读路由仍 200
  const srvRename = await makeServer(plugin.createHandler('rename', { bridge: badBridge }))
  const srvApprove = await makeServer(plugin.createHandler('approve', { bridge: badBridge }))
  const srvReject = await makeServer(plugin.createHandler('reject', { bridge: badBridge }))
  const srvCand = await makeServer(plugin.createHandler('candidates', { bridge: badBridge }))
  const srvL3 = await makeServer(plugin.createHandler('l3', { bridge: badBridge }))
  const srvTP = await makeServer(plugin.createHandler('tool-prompts', { bridge: badBridge }))
  const srvAP = await makeServer(plugin.createHandler('anchor-proposals', { bridge: badBridge }))
  try {
    const ren = await post(srvRename, plugin.ROUTES.rename, { store_id: 's1', name: 'x' }, auth)
    assert.equal(ren.status, 400)
    assert.match(ren.text, /不匹配|缺少/)
    assert.equal((await post(srvApprove, plugin.ROUTES.approve, { store_id: 's1', id: 'e1' }, auth)).status, 400)
    assert.equal((await post(srvReject, plugin.ROUTES.reject, { store_id: 's1', id: 'e1' }, auth)).status, 400)
    assert.equal((await post(srvCand, plugin.ROUTES.candidates, { action: 'approve', store_id: 's1', id: 'e1' }, auth)).status, 400)
    assert.equal((await post(srvL3, plugin.ROUTES.l3, { action: 'update', store_id: 's1', identity: 'x' }, auth)).status, 400)
    assert.equal((await post(srvTP, plugin.ROUTES.toolPrompts, { action: 'save', scope: 'project', tool: 'note' }, auth)).status, 400)
    const ap = await post(srvAP, plugin.ROUTES.anchorProposals, { action: 'decide', scope: 'project', id: 'a1', decision: 'approve' }, auth)
    assert.equal(ap.status, 400)
    // 读不受限
    assert.equal((await get(srvCand, plugin.ROUTES.candidates, auth)).status, 200)
    assert.equal((await get(srvL3, plugin.ROUTES.l3, auth)).status, 200)
    assert.equal((await post(srvTP, plugin.ROUTES.toolPrompts, { action: 'get', scope: 'project' }, auth)).json.ok, true)
    assert.equal((await post(srvAP, plugin.ROUTES.anchorProposals, { action: 'list', scope: 'project' }, auth)).json.ok, true)
    // /candidates POST 只读 action（list/缺省）不拦
    assert.equal((await post(srvCand, plugin.ROUTES.candidates, {}, auth)).status, 200)
  } finally {
    for (const s of [srvRename, srvApprove, srvReject, srvCand, srvL3, srvTP, srvAP]) s.close()
  }
})

test('projectId 缺失：写工具报错且不调桥；改绑立即更新 state.projectId/工具描述，失败回滚', async () => {
  writeBaseConfig({ personaEnabled: false, personaId: '' })
  const token = util.ensureHttpToken()
  const auth = { 'x-convergence-token': token }

  // ensure 不返回 project → state.projectId 为空
  const bridge = mockBridge((command, payload) => {
    if (command === 'version') return OK_VERSION
    if (command === 'ensure') return { ok: true, session: { id: payload.session_id } }
    if (command === 'tool_prompts') return okToolPrompts()
    if (command === 'bind') return { ok: true, project: { id: 'proj-9', name: 'p9' } }
    if (command === 'record') return { ok: true, tool: payload.tool, entry: { id: 'e1' } }
    return { ok: true }
  })
  const agent = makeFakeAgent('sess-nostore')
  plugin.installAgent(agent, {}, { bridge, bridgeSync: SYNC_STUB })
  await new Promise((r) => setTimeout(r, 20))
  const t = (name) => agent.registered.find((x) => x.name === name)

  const out = await t('memory_note').execute({ text: 'x' }, { agent })
  assert.equal(out.ok, false)
  assert.match(out.text, /还没绑定项目记忆库/)
  assert.ok(!bridge.calls.some((c) => c.command === 'record'), '缺 store_id 不应调 record')
  const outR = await t('memory_store').execute({ action: 'remember', content: 'x' }, { agent })
  assert.equal(outR.ok, false)
  assert.match(outR.text, /还没绑定项目记忆库/)
  assert.ok(!bridge.calls.some((c) => c.command === 'remember'))

  // 改绑：POST /config 保存 projectDir → bind → 所有活跃 Agent 的 state.projectId 更新 + 描述刷新
  const newDir = path.join(TMP, 'rebind-proj')
  fs.mkdirSync(newDir, { recursive: true })
  bridge.calls.length = 0
  const srvCfg = await makeServer(plugin.createHandler('config', { bridge }))
  try {
    const saved = await post(srvCfg, plugin.ROUTES.config, { projectDir: newDir }, auth)
    assert.equal(saved.status, 200, saved.text)
    assert.equal(saved.json.ok, true)
    assert.equal(saved.json.project.id, 'proj-9')
    assert.ok(bridge.calls.some((c) => c.command === 'bind' && c.payload.cwd === newDir))
    // 后续写工具带上新 store_id
    const rec = await t('memory_note').execute({ text: '绑定后写入' }, { agent })
    assert.equal(rec.ok, true)
    const recCall = bridge.calls.filter((c) => c.command === 'record').pop()
    assert.equal(recCall.payload.store_id, 'proj-9')
    // 工具描述刷新：tool_prompts 用新 store_id 再取一遍
    assert.ok(bridge.calls.some((c) => c.command === 'tool_prompts' && c.payload.store_id === 'proj-9'))

    // 绑定失败 → 回滚配置 + 明确报错
    const otherDir = path.join(TMP, 'other-proj')
    fs.mkdirSync(otherDir, { recursive: true })
    bridge.calls.length = 0
    const failBridge = mockBridge((command) => {
      if (command === 'version') return OK_VERSION
      if (command === 'bind') return { ok: false, error: '绑定炸了' }
      return { ok: true }
    })
    const srvCfg2 = await makeServer(plugin.createHandler('config', { bridge: failBridge }))
    try {
      const failed = await post(srvCfg2, plugin.ROUTES.config, { projectDir: otherDir }, auth)
      assert.equal(failed.status, 400)
      assert.equal(failed.json.rolledBack, true)
      assert.equal(util.readConfig().projectDir, newDir, '失败后应回滚到旧 projectDir')
    } finally {
      srvCfg2.close()
    }
  } finally {
    srvCfg.close()
  }
})

test('notes/timeline/annotate/pin 的 payload 字段正确；记录工具不带自报证据字段', async () => {
  writeBaseConfig({ personaEnabled: true, personaId: 'p1' })
  const bridge = mockBridge((command, payload) => {
    if (command === 'version') return OK_VERSION
    if (command === 'ensure') return { ok: true, project: { id: 'proj-1' }, session: { id: payload.session_id } }
    if (command === 'tool_prompts') return okToolPrompts()
    if (command === 'notes') return { ok: true, notes: ['1. 笔记A', '2. 笔记B'] }
    if (command === 'derived_list') return { ok: true, derived: [{ content: '派生条目', status: 'derived' }] }
    if (command === 'timeline_skeleton') return { ok: true, text: 'skeleton' }
    if (command === 'timeline_month') return { ok: true, text: 'month-text' }
    if (command === 'timeline_search') return { ok: true, text: 'search-hit' }
    if (command === 'annotate') return { ok: true }
    if (command === 'record') return { ok: true, tool: payload.tool, entry: { id: 'e1', summary: 's' } }
    return { ok: true }
  })
  const agent = makeFakeAgent('sess-payload')
  plugin.installAgent(agent, {}, { bridge, bridgeSync: SYNC_STUB })
  await new Promise((r) => setTimeout(r, 20))
  const t = (name) => agent.registered.find((x) => x.name === name)
  const last = (cmd) => bridge.calls.filter((c) => c.command === cmd).pop()

  // notes
  const n = await t('memory_store').execute({ action: 'notes', query: '关键词', part: 'note', limit: 7 }, { agent })
  assert.equal(n.ok, true)
  assert.match(n.text, /笔记A/)
  const nCall = last('notes')
  assert.equal(nCall.payload.scope, 'persona')
  assert.equal(nCall.payload.persona_id, 'p1')
  assert.equal(nCall.payload.query, '关键词')
  assert.equal(nCall.payload.part, 'note')
  assert.equal(nCall.payload.limit, 7)

  // derived
  const d = await t('memory_store').execute({ action: 'derived' }, { agent })
  assert.equal(d.ok, true)
  assert.match(d.text, /派生条目/)
  assert.equal(last('derived_list').command, 'derived_list')

  // timeline 三动作
  const tl = t('memory_timeline')
  await tl.execute({ action: 'skeleton' }, { agent })
  assert.equal(last('timeline_skeleton').payload.persona_id, 'p1')
  await tl.execute({ action: 'month', month: '2026-12' }, { agent })
  const mCall = last('timeline_month')
  assert.equal(mCall.payload.month, '2026-12')
  assert.equal(mCall.payload.scope, 'persona')
  await tl.execute({ action: 'search', query: '发布', start: '2026-12-01', end: '2026-12-16', limit: 9 }, { agent })
  const sCall = last('timeline_search')
  assert.equal(sCall.payload.query, '发布')
  assert.equal(sCall.payload.start, '2026-12-01')
  assert.equal(sCall.payload.end, '2026-12-16')
  assert.equal(sCall.payload.limit, 9)

  // annotate：必须带 scope/persona_id；缺定位参数报错
  const a = await t('memory_annotate').execute({ line_no: 12, text: '补充说明' }, { agent })
  assert.equal(a.ok, true)
  const aCall = last('annotate')
  assert.equal(aCall.payload.scope, 'persona')
  assert.equal(aCall.payload.persona_id, 'p1')
  assert.equal(aCall.payload.line_no, 12)
  assert.equal(aCall.payload.text, '补充说明')
  const badA = await t('memory_annotate').execute({ text: 'x' }, { agent })
  assert.equal(badA.ok, false)
  assert.match(badA.text, /line_no|ref/)

  // notebook 带 pinned 透传；记录工具不传 Agent 自报的 evidence_refs / user_explicit_save
  await t('memory_notebook').execute({ content: '知识', summary: '摘要', pinned: true, evidence_refs: ['fake-1'], user_explicit_save: true }, { agent })
  const rCall = last('record')
  assert.equal(rCall.payload.pinned, true)
  assert.equal(rCall.payload.evidence_refs, undefined)
  assert.equal(rCall.payload.user_explicit_save, undefined)

  // project scope：payload 带 store_id 且 persona_id 为空
  util.writeConfig({ personaEnabled: false })
  bridge.calls.length = 0
  await t('memory_timeline').execute({ action: 'skeleton' }, { agent })
  const pCall = last('timeline_skeleton')
  assert.equal(pCall.payload.scope, 'project')
  assert.equal(pCall.payload.store_id, 'proj-1')
  assert.equal(pCall.payload.persona_id, '')
})

test('notesInjectionEnabled 默认开、可关、注入带 include_notes', () => {
  writeBaseConfig()
  assert.equal(util.readConfig().notesInjectionEnabled, true, '缺省应为 true')
  assert.equal(plugin.personaInjectOpts(util.readConfig()).include_notes, true)
  assert.throws(() => util.validateConfigPatch({ notesInjectionEnabled: 'yes' }), /notesInjectionEnabled/)
  util.writeConfig(util.validateConfigPatch({ notesInjectionEnabled: false }))
  assert.equal(util.readConfig().notesInjectionEnabled, false)
  assert.equal(plugin.personaInjectOpts(util.readConfig()).include_notes, false)
  // 人格关闭时注入开关也照带
  const opts = plugin.personaInjectOpts(util.readConfig())
  assert.equal(opts.include_persona, false)
  assert.equal(opts.include_notes, false)
})

test('summary/derived 结果文案区分可信与派生/候选', async () => {
  writeBaseConfig({ personaEnabled: true, personaId: 'p1' })
  const bridge = mockBridge((command, payload) => {
    if (command === 'version') return OK_VERSION
    if (command === 'ensure') return { ok: true, project: { id: 'proj-1' }, session: { id: payload.session_id } }
    if (command === 'tool_prompts') return okToolPrompts()
    if (command === 'record') {
      if (payload.tool === 'summary') return { ok: true, tool: 'summary', entry: { id: 'sm9', content: '候选小结', status: 'candidate' } }
      return { ok: true, tool: 'notebook', entry: { summary: '派生笔记', status: 'derived' } }
    }
    return { ok: true }
  })
  const agent = makeFakeAgent('sess-text')
  plugin.installAgent(agent, {}, { bridge, bridgeSync: SYNC_STUB })
  await new Promise((r) => setTimeout(r, 20))
  const t = (name) => agent.registered.find((x) => x.name === name)

  const s = await t('memory_summary').execute({ content: '候选小结' }, { agent })
  assert.equal(s.ok, true)
  assert.match(s.text, /候选记忆/)
  assert.match(s.text, /不进入默认召回/)
  assert.match(s.text, /设置页批准/)

  const nb = await t('memory_notebook').execute({ content: '派生笔记' }, { agent })
  assert.equal(nb.ok, true)
  assert.match(nb.text, /派生记忆/)
  assert.match(nb.text, /不进入默认召回/)

  // 可信记录走普通成功文案
  bridge.calls.length = 0
  const okBridge = mockBridge((command, payload) => {
    if (command === 'version') return OK_VERSION
    if (command === 'ensure') return { ok: true, project: { id: 'proj-1' }, session: { id: payload.session_id } }
    if (command === 'tool_prompts') return okToolPrompts()
    if (command === 'record') return { ok: true, tool: payload.tool, entry: { id: 'ok1', content: '可信小结', status: 'active' } }
    return { ok: true }
  })
  const agent2 = makeFakeAgent('sess-text2')
  plugin.installAgent(agent2, {}, { bridge: okBridge, bridgeSync: SYNC_STUB })
  await new Promise((r) => setTimeout(r, 20))
  const s2 = await agent2.registered.find((x) => x.name === 'memory_summary').execute({ content: '可信小结' }, { agent: agent2 })
  assert.equal(s2.ok, true)
  assert.doesNotMatch(s2.text, /候选|派生|不进入默认召回/)
})
