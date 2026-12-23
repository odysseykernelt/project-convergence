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
const TMP = path.join(WORKSPACE, '.conv-mem-route-tests')

process.env.DSH_HOME = path.join(TMP, 'dsh-home')
fs.rmSync(TMP, { recursive: true, force: true })
fs.mkdirSync(process.env.DSH_HOME, { recursive: true })

const util = await import('../lib/util.js')

// lib/index.js 顶层 import '@deepseek-ai/dsh-tools'（peer 依赖，测试环境未安装）。
// 用运行时 module.register 的 resolve 钩子把该裸说明符指向 data:URL 形式的恒等 defineTool，
// 钩子只影响本测试进程内之后动态加载的模块。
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
  const fn = async (command, payload) => {
    calls.push({ command, payload })
    return responder(command, payload, calls.length)
  }
  fn.calls = calls
  return fn
}

// 兼容门为精确匹配（runtimeVersion/serviceVersion/admissionPolicy 全等 + registry schema 一致）。
// 期望值取自仓库根 compat.json。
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

function makeServer(handler) {
  return new Promise((resolve) => {
    const server = http.createServer(handler)
    server.listen(0, '127.0.0.1', () => resolve(server))
  })
}

async function post(server, routePath, body, headers = {}) {
  const port = server.address().port
  const res = await fetch(`http://127.0.0.1:${port}${routePath}`, {
    method: 'POST',
    headers: { 'content-type': 'application/json', 'sec-fetch-site': 'same-origin', ...headers },
    body: JSON.stringify(body),
  })
  return { status: res.status, json: await res.json() }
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

test('tool-prompts / anchor-proposals: 鉴权、方法与 action/scope/decision 校验', async () => {
  writeBaseConfig() // personaEnabled=false
  const token = util.ensureHttpToken()
  const bridge = mockBridge(() => okToolPrompts())
  const server = await makeServer(plugin.createHandler('tool-prompts', { bridge }))
  const server2 = await makeServer(plugin.createHandler('anchor-proposals', { bridge }))
  const authHeaders = { 'x-convergence-token': token }

  try {
    // 未带 token → 403 {ok:false}
    const denied1 = await post(server, plugin.ROUTES.toolPrompts, { action: 'get', scope: 'project' })
    assert.equal(denied1.status, 403)
    assert.equal(denied1.json.ok, false)
    const denied2 = await post(server2, plugin.ROUTES.anchorProposals, { action: 'list', scope: 'project' })
    assert.equal(denied2.status, 403)
    assert.equal(denied2.json.ok, false)

    // GET 无副作用：不调 bridge，返回 {ok:false}
    const port = server.address().port
    const getRes = await fetch(`http://127.0.0.1:${port}${plugin.ROUTES.toolPrompts}`)
    const getJson = await getRes.json()
    assert.equal(getJson.ok, false)
    assert.equal(bridge.calls.length, 0)

    // persona 未开启 → 不调 bridge，固定文案
    const personaOff = await post(server, plugin.ROUTES.toolPrompts, { action: 'get', scope: 'persona' }, authHeaders)
    assert.equal(personaOff.json.ok, false)
    assert.equal(personaOff.json.error, '人格记忆未开启')
    assert.equal(bridge.calls.length, 0)
    const personaOff2 = await post(server2, plugin.ROUTES.anchorProposals, { action: 'list', scope: 'persona' }, authHeaders)
    assert.equal(personaOff2.json.error, '人格记忆未开启')
    assert.equal(bridge.calls.length, 0)

    // 非法 action / scope / decision
    const badAction = await post(server, plugin.ROUTES.toolPrompts, { action: 'nope', scope: 'project' }, authHeaders)
    assert.equal(badAction.json.error, '未知 tool-prompts 操作：nope')
    const badScope = await post(server, plugin.ROUTES.toolPrompts, { action: 'get', scope: 'world' }, authHeaders)
    assert.equal(badScope.json.error, 'scope 只能是 persona 或 project')
    const badAnchorAction = await post(server2, plugin.ROUTES.anchorProposals, { action: 'nope', scope: 'project' }, authHeaders)
    assert.equal(badAnchorAction.json.error, '未知 anchor-proposals 操作：nope')
    const badDecision = await post(server2, plugin.ROUTES.anchorProposals, { action: 'decide', scope: 'project', id: 'a1', decision: 'maybe' }, authHeaders)
    assert.equal(badDecision.json.error, 'decision 只能是 approve 或 reject')
    assert.equal(bridge.calls.length, 0)
  } finally {
    server.close()
    server2.close()
  }
})

const SYNC_STUB = (command) => (command === 'tool_prompts' ? okToolPrompts() : { ok: false, error: 'unexpected sync call: ' + command })

test('tool-prompts: action 分发到正确的 bridge 命令与 payload', async () => {
  writeBaseConfig({ personaEnabled: true, personaId: 'p1' })
  const token = util.ensureHttpToken()
  const bridge = mockBridge((command) => (command === 'version' ? OK_VERSION : okToolPrompts()))
  const server = await makeServer(plugin.createHandler('tool-prompts', { bridge }))
  const authHeaders = { 'x-convergence-token': token }
  try {
    const g = await post(server, plugin.ROUTES.toolPrompts, { action: 'get', scope: 'persona' }, authHeaders)
    assert.equal(g.json.ok, true)
    assert.deepEqual(bridge.calls.at(-1), { command: 'tool_prompts', payload: { scope: 'persona', store_id: '', persona_id: 'p1' } })

    const s = await post(server, plugin.ROUTES.toolPrompts, {
      action: 'save', scope: 'project', tool: 'note', md: '# 模板 {{text}}', title: '随手记', enabled: false,
    }, authHeaders)
    assert.equal(s.json.ok, true)
    assert.deepEqual(bridge.calls.at(-1), {
      command: 'tool_prompts_save',
      payload: { scope: 'project', store_id: '', tool: 'note', md: '# 模板 {{text}}', title: '随手记', enabled: false },
    })

    const r = await post(server, plugin.ROUTES.toolPrompts, { action: 'restore', scope: 'project', tool: 'summary' }, authHeaders)
    assert.equal(r.json.ok, true)
    assert.deepEqual(bridge.calls.at(-1), { command: 'tool_prompts_restore', payload: { scope: 'project', store_id: '', tool: 'summary' } })

    const h = await post(server, plugin.ROUTES.toolPrompts, { action: 'history', scope: 'project', tool: 'note' }, authHeaders)
    assert.equal(h.json.ok, true)
    assert.deepEqual(bridge.calls.at(-1), { command: 'tool_prompts_history', payload: { scope: 'project', store_id: '', tool: 'note' } })

    // storeId 驼峰别名
    await post(server, plugin.ROUTES.toolPrompts, { action: 'get', scope: 'project', storeId: 's9' }, authHeaders)
    assert.equal(bridge.calls.at(-1).payload.store_id, 's9')
  } finally {
    server.close()
  }
})

test('anchor-proposals: list/decide payload 正确；decide 成功触发 ACTIVE_AGENTS 刷新', async () => {
  writeBaseConfig({ personaEnabled: true, personaId: 'p1' })
  const token = util.ensureHttpToken()
  const bridge = mockBridge((command) => {
    if (command === 'anchor_proposals') return { ok: true, proposals: [] }
    if (command === 'anchor_proposals_decide') {
      return { ok: true, proposal: { id: 'ap1', kind: 'preface', status: 'approved' } }
    }
    if (command === 'ensure') return { ok: true, project: { id: 'proj-1' }, session: { id: 'sess-anchor' } }
    return OK_VERSION
  })
  let refreshed = 0
  const opts = { bridge, refresh: () => { refreshed += 1 } }
  const server = await makeServer(plugin.createHandler('anchor-proposals', opts))
  const authHeaders = { 'x-convergence-token': token }

  const agent = makeFakeAgent('sess-anchor')
  plugin.installAgent(agent, {}, { ...opts, bridgeSync: SYNC_STUB })
  await new Promise((r) => setTimeout(r, 20))
  assert.ok(agent.registered.length >= 2, 'memory_store + 记录工具都应注册')

  try {
    const l = await post(server, plugin.ROUTES.anchorProposals, { action: 'list', scope: 'persona', status: 'pending' }, authHeaders)
    assert.equal(l.json.ok, true)
    assert.deepEqual(bridge.calls.at(-1), { command: 'anchor_proposals', payload: { scope: 'persona', store_id: '', persona_id: 'p1', status: 'pending' } })

    const before = refreshed
    const d = await post(server, plugin.ROUTES.anchorProposals, { action: 'decide', scope: 'persona', id: 'ap1', decision: 'reject' }, authHeaders)
    assert.equal(d.json.ok, true)
    assert.deepEqual(bridge.calls.at(-1), { command: 'anchor_proposals_decide', payload: { scope: 'persona', store_id: '', persona_id: 'p1', id: 'ap1', decision: 'reject' } })
    assert.ok(refreshed > before, 'decide 成功后应触发全部 agent 刷新')

    // decide 失败不刷新
    const before2 = refreshed
    bridge.calls.length = 0
    const failBridge = mockBridge(() => ({ ok: false, error: '该提案已处理过' }))
    const server3 = await makeServer(plugin.createHandler('anchor-proposals', { bridge: failBridge, refresh: () => { refreshed += 1 } }))
    try {
      const f = await post(server3, plugin.ROUTES.anchorProposals, { action: 'decide', scope: 'project', id: 'ap1', decision: 'approve' }, authHeaders)
      assert.equal(f.json.ok, false)
      assert.equal(refreshed, before2)
    } finally {
      server3.close()
    }
  } finally {
    server.close()
  }
})

test('六个记录工具：注册过滤、payload 组装、兼容闸与成功文案', async () => {
  // 人格开启 → 工具走 persona scope；notebook 被面板禁用 → 不注册
  writeBaseConfig({ personaEnabled: true, personaId: 'p1' })
  const recordOut = (tool) => {
    if (tool === 'note') return { ok: true, tool, entry: { date: '2026-12-16', slot: '下午', line: '2026-12-16 下午：写记忆插件' } }
    if (tool === 'summary') return { ok: true, tool, entry: { id: 'sm1', date: '2026-12-16', content: '小结' } }
    if (tool === 'notebook') return { ok: true, tool, entry: { summary: '长期笔记' } }
    return { ok: true, tool, proposal: { id: 'ap-' + tool, kind: tool, status: 'pending' } }
  }
  const bridge = mockBridge((command, payload) => {
    if (command === 'version') return OK_VERSION
    if (command === 'ensure') return { ok: true, project: { id: 'proj-1' }, session: { id: payload.session_id } }
    if (command === 'record') return recordOut(payload.tool)
    return { ok: true }
  })
  const bridgeSync = (command, payload) => {
    if (command !== 'tool_prompts') return { ok: false, error: 'unexpected' }
    const res = okToolPrompts()
    res.tools.find((x) => x.id === 'notebook').enabled = false
    return res
  }
  const agent = makeFakeAgent('sess-tools')
  plugin.installAgent(agent, {}, { bridge, bridgeSync })
  await new Promise((r) => setTimeout(r, 20))

  const names = agent.registered.map((x) => x.name)
  assert.equal(names.filter((n) => n === 'memory_store').length, 1)
  for (const n of ['memory_note', 'memory_summary', 'memory_anchor_preface', 'memory_anchor_profile', 'memory_anchor_rules']) {
    assert.ok(names.includes(n), '应注册 ' + n)
  }
  assert.ok(!names.includes('memory_notebook'), 'enabled=false 的 memory_notebook 不应注册')

  // description 取面板渲染结果；notebook 缺席不影响其他
  const noteTool = agent.registered.find((x) => x.name === 'memory_note')
  assert.equal(noteTool.description, 'rendered:note')

  const out = await noteTool.execute({ text: '写记忆插件' }, { agent })
  assert.equal(out.ok, true)
  assert.match(out.text, /已记下这一条/)
  const rec = bridge.calls.find((c) => c.command === 'record')
  assert.deepEqual(rec.payload, {
    tool: 'note', scope: 'persona', persona_id: 'p1', store_id: '', session_id: 'sess-tools', text: '写记忆插件',
  })

  // persona 关闭 → project scope，store_id 取 ensure 回填的 projectId
  util.writeConfig({ personaEnabled: false })
  bridge.calls.length = 0
  const summaryTool = agent.registered.find((x) => x.name === 'memory_summary')
  const out2 = await summaryTool.execute({ content: '一段小结', keywords: 'k1 k2', topic: '记忆插件' }, { agent })
  assert.equal(out2.ok, true)
  assert.match(out2.text, /已记作小结（sm1）/)
  const rec2 = bridge.calls.find((c) => c.command === 'record')
  assert.deepEqual(rec2.payload, {
    tool: 'summary', scope: 'project', persona_id: '', store_id: 'proj-1', session_id: 'sess-tools',
    content: '一段小结', keywords: 'k1 k2', topic: '记忆插件',
  })

  // anchor 工具：提案成功文案
  bridge.calls.length = 0
  const prefaceTool = agent.registered.find((x) => x.name === 'memory_anchor_preface')
  const out3 = await prefaceTool.execute({ content: '新的前言', reason: '更贴近期望' }, { agent })
  assert.equal(out3.ok, true)
  assert.match(out3.text, /已提交〈前言〉修改提案（ap-preface），等用户在设置面板批准后生效/)
  const rec3 = bridge.calls.find((c) => c.command === 'record')
  assert.equal(rec3.payload.tool, 'preface')
  assert.equal(rec3.payload.scope, 'project')

  // 兼容校验失败：不调 record，返回失败文本
  const badVersionBridge = mockBridge((command) => {
    if (command === 'version') return { ok: false, error: 'runtime 炸了' }
    return { ok: true }
  })
  const gateAgent = makeFakeAgent('sess-gate')
  plugin.installAgent(gateAgent, {}, { bridge: badVersionBridge, bridgeSync: SYNC_STUB })
  await new Promise((r) => setTimeout(r, 20))
  const gateTool = gateAgent.registered.find((x) => x.name === 'memory_note')
  const out4 = await gateTool.execute({ text: 'x' }, { agent: gateAgent })
  assert.equal(out4.ok, false)
  assert.match(out4.text, /记忆运行时版本不兼容/)
  assert.ok(!badVersionBridge.calls.some((c) => c.command === 'record'), '兼容闸失败不应调 record')
})

test('L1.5 / 跨库搜索工具：注册、payload 组装、读/写输出文案', async () => {
  writeBaseConfig()
  const bridge = mockBridge((command, payload) => {
    if (command === 'version') return OK_VERSION
    if (command === 'ensure') return { ok: true, project: { id: 'proj-1' }, session: { id: payload.session_id } }
    if (command === 'search') {
      if (payload.query === '空') return { ok: true, query: '空', total: 0, hits: [], hint: 'query 没有命中。', nearby: ['相近的一条'] }
      return {
        ok: true, query: payload.query, total: 1, hits: [{
          date: '2026-12-20', time: '10:00', store: 'proj', session_id: 'sess-x', role: 'user', field: 'L1 原文', snippet: 'hello ' + payload.query,
        }],
      }
    }
    if (command === 'activity') {
      if (payload.summary) {
        return { ok: true, scope: 'project', store: 'proj', saved: true, activity: { summary: payload.summary, key_quotes: [], open_items: [] } }
      }
      return { ok: true, scope: 'project', store: 'proj', saved: false, activity: { summary: '进行中话题', key_quotes: ['原话一枚'], open_items: ['还没做完'] } }
    }
    return { ok: true }
  })
  const agent = makeFakeAgent('sess-newtools')
  plugin.installAgent(agent, {}, { bridge, bridgeSync: SYNC_STUB })
  await new Promise((r) => setTimeout(r, 20))

  const names = agent.registered.map((x) => x.name)
  assert.ok(names.includes('memory_search'), '应注册 memory_search')
  assert.ok(names.includes('memory_activity'), '应注册 memory_activity')

  const searchTool = agent.registered.find((x) => x.name === 'memory_search')
  const out = await searchTool.execute({ query: 'x y', scope: 'project', limit: 5, start: '2026-12', end: '2026-12-31' }, { agent })
  assert.equal(out.ok, true)
  assert.match(out.text, /命中 1 条/)
  assert.match(out.text, /hello x y/)
  assert.deepEqual(bridge.calls.find((c) => c.command === 'search').payload, {
    session_id: 'sess-newtools', project_store_id: 'proj-1', query: 'x y', scope: 'project', limit: 5, start: '2026-12', end: '2026-12-31',
  })

  // 没命中：hint + 联想线索
  const miss = await searchTool.execute({ query: '空' }, { agent })
  assert.equal(miss.ok, true)
  assert.match(miss.text, /没有命中/)
  assert.match(miss.text, /相近的一条/)
  // 默认参数
  assert.deepEqual(bridge.calls.filter((c) => c.command === 'search').at(-1).payload, {
    session_id: 'sess-newtools', project_store_id: 'proj-1', query: '空', scope: 'all', limit: 10, start: '', end: '',
  })

  const actTool = agent.registered.find((x) => x.name === 'memory_activity')
  const readOut = await actTool.execute({}, { agent })
  assert.equal(readOut.ok, true)
  assert.match(readOut.text, /进行中话题/)
  assert.match(readOut.text, /原话一枚/)
  assert.match(readOut.text, /还没做完/)
  assert.deepEqual(bridge.calls.filter((c) => c.command === 'activity').at(-1).payload, {
    session_id: 'sess-newtools', project_store_id: 'proj-1',
  })

  const writeOut = await actTool.execute({ summary: '新摘要', key_quotes: ['q'], open_items: ['t'], closed: ['c'], date: '2026-12-23' }, { agent })
  assert.equal(writeOut.ok, true)
  assert.match(writeOut.text, /已保存/)
  assert.deepEqual(bridge.calls.filter((c) => c.command === 'activity').at(-1).payload, {
    session_id: 'sess-newtools', project_store_id: 'proj-1',
    summary: '新摘要', key_quotes: ['q'], open_items: ['t'], closed: ['c'], date: '2026-12-23',
  })
})
