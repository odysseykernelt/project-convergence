import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import vm from 'node:vm'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const PLUGIN_ROOT = path.resolve(HERE, '..')
const WORKSPACE = path.resolve(PLUGIN_ROOT, '..')
const REPO = [
  process.env.CONVERGENCE_REPO,
  WORKSPACE,
  path.resolve(WORKSPACE, 'project-convergence'),
].filter(Boolean).find((dir) => fs.existsSync(path.join(dir, 'runtime', 'tuning.py')))

const tmpRoot = path.resolve(PLUGIN_ROOT, '..', '.tmp-tests', 'node-tuner')
fs.rmSync(tmpRoot, { recursive: true, force: true })
const dataDir = path.join(tmpRoot, 'data')
fs.mkdirSync(dataDir, { recursive: true })
fs.mkdirSync(path.join(tmpRoot, 'data', 'agent_memory'), { recursive: true })
process.env.DSH_HOME = path.join(tmpRoot, 'dsh-home')
fs.mkdirSync(process.env.DSH_HOME, { recursive: true })

import { register as __stubRegister } from 'node:module'
const __STUB_HOOK = `export async function resolve(specifier, context, next) {
  if (specifier === '@deepseek-ai/dsh-tools') {
    return { url: 'data:text/javascript,' + encodeURIComponent('export const defineTool = (def) => def'), shortCircuit: true }
  }
  return next(specifier, context)
}`
__stubRegister('data:text/javascript,' + encodeURIComponent(__STUB_HOOK))
const mod = await import('../lib/index.js')
const tuner = await import('../lib/tuner.js')

function makeRes() {
  const box = { status: 0, body: null }
  const res = {
    statusCode: 0,
    setHeader() {},
    writeHead(status) { box.status = status; return res; },
    end(text) {
      if (!box.status) box.status = res.statusCode || 0; box.body = text ? JSON.parse(text) : null },
  }
  return { box, res }
}

const TOKEN = mod.ensureHttpToken()

async function call(handler, method, body, extraHeaders) {
  const { box, res } = makeRes()
  const chunks = body === undefined ? [] : [Buffer.from(JSON.stringify(body))]
  const headers = extraHeaders === null ? {} : { 'x-convergence-token': TOKEN, ...(extraHeaders || {}) }
  const req = {
    method,
    headers,
    async *[Symbol.asyncIterator]() { for (const c of chunks) yield c },
  }
  await handler(req, res)
  return box
}

test.after(() => {
  try { fs.rmSync(tmpRoot, { recursive: true, force: true }) } catch {}
})

test('config: validate + roundtrip + repo detection', async () => {
  assert.equal(mod.isRepoDir(REPO), true)
  assert.equal(mod.isRepoDir(path.join(tmpRoot, 'nope')), false)

  assert.throws(() => mod.validateConfigPatch({ repoDir: path.join(tmpRoot, 'nope') }), /不存在/)
  const patch = mod.validateConfigPatch({
    repoDir: REPO,
    dataDir,
    python: process.env.PYTHON || 'python',
  })
  assert.equal(patch.repoDir, REPO)
  assert.equal(patch.dataDir, dataDir)

  mod.writeConfig(patch)
  const cfg = mod.readConfig()
  assert.equal(cfg.repoDir, REPO)
  assert.equal(cfg.dataDir, dataDir)
  assert.equal(mod.resolveRepoDir(cfg), REPO)

  // 没配 repoDir、当前目录也不在仓库附近时，仍能从插件自己的位置认出上一级仓库
  const auto = mod.resolveRepoDir({ repoDir: '' }, {
    cwd: path.parse(REPO).root,
    pluginRoot: path.join(REPO, 'dsh-convergence-tuner'),
    env: {},
  })
  assert.equal(auto, REPO)
})

let canSpawn = true
try { const r = spawnSync('python', ['--version']); canSpawn = !r.error } catch { canSpawn = false }

test('routes: state -> apply -> state -> reset end to end', { skip: canSpawn ? false : '当前沙箱禁止 Node 子进程（spawn EPERM），路由的 Python 桥由 tests/test_tuning_wiring.py 与安装后的 curl 验证' }, async () => {
  const stateHandler = tuner.createTunerHandler('state')
  const applyHandler = tuner.createTunerHandler('apply')
  const resetHandler = tuner.createTunerHandler('reset')

  const s0 = await call(stateHandler, 'GET')
  assert.equal(s0.status, 200, JSON.stringify(s0.body))
  assert.equal(s0.body.ok, true)
  assert.equal(s0.body.knobs.length, 23)
  // 脱敏：state 响应不带任何仓库/数据目录绝对路径
  assert.equal('repoDir' in s0.body, false)
  assert.equal('dataRoot' in s0.body, false)
  assert.equal('constraintsPath' in s0.body, false)
  assert.ok(s0.body.versions && s0.body.versions.runtimeVersion, JSON.stringify(s0.body.versions))
  assert.equal(s0.body.chain.ok, true)
  const trigger0 = s0.body.knobs.find((k) => k.key === 'MEM_TOKEN_TRIGGER')
  assert.equal(trigger0.value, 12000)
  assert.equal(trigger0.source, 'default')

  const a = await call(applyHandler, 'POST', { key: 'MEM_TOKEN_TRIGGER', value: 15000, reason: 'node-test' })
  assert.equal(a.status, 200, JSON.stringify(a.body))
  assert.equal(a.body.ok, true)
  assert.equal(a.body.event.value, 15000)
  assert.equal(a.body.event.oldValue, 12000)

  const s1 = await call(stateHandler, 'GET')
  assert.equal(s1.body.ok, true)
  const trigger1 = s1.body.knobs.find((k) => k.key === 'MEM_TOKEN_TRIGGER')
  assert.equal(trigger1.value, 15000)
  assert.equal(trigger1.source, 'ledger')
  assert.equal(trigger1.actor, 'dsh-settings')
  assert.equal(s1.body.events.length, 1)
  assert.equal(s1.body.events[0].reason, 'node-test')
  assert.equal(s1.body.chain.ok, true)

  // 非法值：范围外 / 非数值 / 未知 key 都拒绝，且不写入记录
  const bad1 = await call(applyHandler, 'POST', { key: 'MEM_TOKEN_TRIGGER', value: 999999 })
  assert.equal(bad1.status, 400)
  assert.match(bad1.body.error, /超出范围/)
  const bad2 = await call(applyHandler, 'POST', { key: 'MEM_TOKEN_TRIGGER', value: 'abc' })
  assert.equal(bad2.status, 400)
  const bad3 = await call(applyHandler, 'POST', { key: 'NOPE', value: 1 })
  assert.equal(bad3.status, 400)
  const sBad = await call(stateHandler, 'GET')
  assert.equal(sBad.body.events.length, 1)

  // 浮点滑杆接受 0.5，但拒绝把浮点值传给整数滑杆
  const f = await call(applyHandler, 'POST', { key: 'DECAY_THRESHOLD', value: 0.5 })
  assert.equal(f.status, 200, JSON.stringify(f.body))
  const badInt = await call(applyHandler, 'POST', { key: 'MEM_KEEP_RECENT', value: 40.5 })
  assert.equal(badInt.status, 400)
  assert.match(badInt.body.error, /整数/)

  // 单 key 恢复默认
  const r = await call(resetHandler, 'POST', { key: 'MEM_TOKEN_TRIGGER' })
  assert.equal(r.status, 200, JSON.stringify(r.body))
  assert.equal(r.body.reset, 1)
  const trigger2 = r.body.state.knobs.find((k) => k.key === 'MEM_TOKEN_TRIGGER')
  assert.equal(trigger2.value, 12000)
  const decay = r.body.state.knobs.find((k) => k.key === 'DECAY_THRESHOLD')
  assert.equal(decay.value, 0.5)

  // 全部恢复默认：只有 DECAY_THRESHOLD 一项是修改过的
  const rAll = await call(resetHandler, 'POST', {})
  assert.equal(rAll.body.reset, 1)
  assert.equal(rAll.body.state.knobs.every((k) => k.value === k.default), true)
  assert.equal(rAll.body.state.chain.ok, true)
})

test('routes: unknown route / wrong method / bad json', async () => {
  const unknown = await call(tuner.createTunerHandler('nope'), 'GET')
  assert.equal(unknown.status, 404)
  const wrongMethod = await call(tuner.createTunerHandler('state'), 'POST', {})
  assert.equal(wrongMethod.status, 405)
  const { box, res } = makeRes()
  const req = {
    method: 'POST',
    headers: { 'x-convergence-token': TOKEN },
    async *[Symbol.asyncIterator]() { yield Buffer.from('{not json') },
  }
  await tuner.createTunerHandler('apply')(req, res)
  assert.equal(box.status, 400)
  assert.equal(box.body.ok, false)
})

test('D-10：请求体超过 1MB 直接 413（超限先于 JSON 解析，不整段缓冲）', async () => {
  const handler = tuner.createTunerHandler('apply')
  const raw = async (text) => {
    const { box, res } = makeRes()
    const req = {
      method: 'POST',
      headers: { 'x-convergence-token': TOKEN },
      async *[Symbol.asyncIterator]() { yield Buffer.from(text) },
    }
    await handler(req, res)
    return box
  }
  const over = await raw('{"key":"MEM_TOKEN_TRIGGER","value":"' + 'a'.repeat(1024 * 1024 + 128) + '"}')
  assert.equal(over.status, 413, over.raw)
  assert.match(over.body.error, /1MB/)
  // 1MB 以内不误伤：坏 JSON 仍是 400（不会因为接近上限被误判）
  const under = await raw('{"key":"MEM_TOKEN_TRIGGER","value":"' + 'a'.repeat(1024 * 1024 - 256))
  assert.equal(under.status, 400, under.raw)
})

test('A-01 鉴权：无令牌/跨站的写请求返回 403，同源取令牌可用', async () => {
  const noToken = await call(tuner.createTunerHandler('apply'), 'POST', { key: 'MEM_TOKEN_TRIGGER', value: 15000 }, null)
  assert.equal(noToken.status, 403)
  assert.match(noToken.body.error, /令牌/)
  const wrongToken = await call(tuner.createTunerHandler('apply'), 'POST', { key: 'MEM_TOKEN_TRIGGER', value: 15000 }, { 'x-convergence-token': 'nope' })
  assert.equal(wrongToken.status, 403)
  const crossSite = await call(tuner.createTunerHandler('apply'), 'POST', { key: 'MEM_TOKEN_TRIGGER', value: 15000 }, { 'sec-fetch-site': 'cross-site' })
  assert.equal(crossSite.status, 403)
  const badReset = await call(tuner.createTunerHandler('reset'), 'POST', {}, null)
  assert.equal(badReset.status, 403)
  const badConfig = await call(tuner.createTunerHandler('config'), 'POST', { python: 'python' }, null)
  assert.equal(badConfig.status, 403)
  // 取令牌：跨站被拒，同源可拿
  const authCross = await call(tuner.createTunerHandler('auth'), 'GET', undefined, { 'sec-fetch-site': 'cross-site' })
  assert.equal(authCross.status, 403)
  const authSame = await call(tuner.createTunerHandler('auth'), 'GET', undefined, { 'sec-fetch-site': 'same-origin', host: '127.0.0.1:1' })
  assert.equal(authSame.status, 200)
  assert.equal(authSame.body.token, TOKEN)
  // 只读 state 也需鉴权：匿名 GET/HEAD 一律 403，失败响应不带令牌文件路径
  const stAnon = await call(tuner.createTunerHandler('state'), 'GET', undefined, null)
  assert.equal(stAnon.status, 403)
  assert.match(stAnon.body.error, /令牌/)
  assert.equal('tokenFile' in stAnon.body, false)
  const stAnonHead = await call(tuner.createTunerHandler('state'), 'HEAD', undefined, null)
  assert.equal(stAnonHead.status, 403)
  const cfgAnon = await call(tuner.createTunerHandler('config'), 'GET', undefined, null)
  assert.equal(cfgAnon.status, 403)
})

test('client: module loader shape and settings.section registration', () => {
  const code = fs.readFileSync(path.join(PLUGIN_ROOT, 'lib', 'client.js'), 'utf8')
  let definition = null
  const sandbox = {
    window: { __ModuleLoader__: { load(def) { definition = def } } },
  }
  vm.runInNewContext(code, sandbox)
  assert.ok(definition)
  assert.equal(definition.id, 'dsh-convergence-memory')

  const React = {
    createElement() { return null },
    useState() { return [null, () => {}] },
    useEffect() {},
  }
  const loaded = definition.factory((name) => {
    assert.equal(name, 'react')
    return React
  })
  assert.equal(typeof loaded.apply, 'function')
  assert.deepEqual(Array.from(loaded.inject), ['slots', 'locale'])

  let registered = null
  let localeRegistered = null
  const ctx = {
    effect(fn) { fn() },
    locale: {
      register(ns, dict) { localeRegistered = { ns, dict } },
      getSnapshot() { return { active: 'zh' } },
    },
    slots: {
      inject(slot, fn) { fn() },
      register(meta, component) { registered = { meta, component }; return () => {} },
    },
  }
  loaded.apply(ctx)
  assert.ok(localeRegistered)
  assert.equal(localeRegistered.ns, 'convergence-tuner')
  assert.ok(registered)
  assert.equal(registered.meta.name, 'settings.section')
  assert.equal(registered.meta.id, 'convergence-tuner')
  assert.equal(registered.meta.label(), '记忆调节')
  assert.deepEqual(Object.keys(loaded.__test.DICTS.zh), ['sectionLabel'])
  assert.equal(loaded.__test.DICTS.zh.sectionLabel, '记忆调节')
  assert.equal(typeof registered.component, 'function')
})

function loadClientWithFetch(calls) {
  const code = fs.readFileSync(path.join(PLUGIN_ROOT, 'lib', 'client.js'), 'utf8')
  let definition = null
  const sandbox = {
    window: { __ModuleLoader__: { load(def) { definition = def } } },
    fetch: async (url, opts) => {
      calls.push({ url, opts: opts || {} })
      if (url === '/api/convergence-memory/tuner/auth') {
        return { ok: true, status: 200, json: async () => ({ ok: true, token: 'tok-1' }) }
      }
      const body = String((opts && opts.body) || '')
      if (url === '/api/convergence-memory/tool-prompts' && body.includes('"action":"save"') && body.includes('"md":""')) {
        return { ok: false, status: 400, json: async () => ({ ok: false, error: '模板不能为空' }) }
      }
      return { ok: true, status: 200, json: async () => ({ ok: true, url }) }
    },
  }
  vm.runInNewContext(code, sandbox)
  const React = {
    createElement() { return null },
    useState() { return [null, () => {}] },
    useEffect() {},
    useCallback() { return () => {} },
  }
  return definition.factory((name) => {
    assert.equal(name, 'react')
    return React
  })
}

test('client: tool-prompts / anchor-proposals 常量、纯逻辑与 getJson 调用路径', async () => {
  const calls = []
  const loaded = loadClientWithFetch(calls)
  const t = loaded.__test

  assert.equal(t.MEM_TOOL_PROMPTS_URL, '/api/convergence-memory/tool-prompts')
  assert.equal(t.MEM_ANCHOR_PROPOSALS_URL, '/api/convergence-memory/anchor-proposals')

  // scope 可用性：项目永远可用，persona 只有人格开关打开才可用
  assert.equal(t.promptScopeUsable('project', false), true)
  assert.equal(t.promptScopeUsable('project', true), true)
  assert.equal(t.promptScopeUsable('persona', false), false)
  assert.equal(t.promptScopeUsable('persona', true), true)
  assert.match(t.PERSONA_SCOPE_HINT, /人格记忆未开启/)
  assert.equal(t.ANCHOR_KIND_TEXT.preface, '前言')
  assert.equal(t.ANCHOR_KIND_TEXT.profile, '画像')
  assert.equal(t.ANCHOR_KIND_TEXT.rules, '行为规则')
  assert.equal(t.ANCHOR_STATUS_TEXT.pending, '待处理')
  assert.equal(t.ANCHOR_STATUS_TEXT.approved, '已批准')
  assert.equal(t.ANCHOR_STATUS_TEXT.rejected, '已驳回')

  // 请求体构造（client 跑在 vm 里，原型不同，先 JSON 往返再比较）
  const plain = (x) => JSON.parse(JSON.stringify(x))
  assert.deepEqual(plain(t.buildToolPromptsBody('get', 'project')), { action: 'get', scope: 'project' })
  assert.deepEqual(
    plain(t.buildToolPromptsBody('save', 'persona', { tool: 'note', md: '# hi', title: '随手记', enabled: true })),
    { action: 'save', scope: 'persona', tool: 'note', md: '# hi', title: '随手记', enabled: true })
  assert.deepEqual(plain(t.buildToolPromptsBody('restore', 'project', { tool: 'rules' })), { action: 'restore', scope: 'project', tool: 'rules' })
  assert.deepEqual(plain(t.buildToolPromptsBody('history', 'persona', { tool: 'profile' })), { action: 'history', scope: 'persona', tool: 'profile' })
  assert.deepEqual(plain(t.buildAnchorProposalsBody('list', 'project')), { action: 'list', scope: 'project' })
  assert.deepEqual(
    plain(t.buildAnchorProposalsBody('decide', 'persona', { id: 'p1', decision: 'approve' })),
    { action: 'decide', scope: 'persona', id: 'p1', decision: 'approve' })
  assert.deepEqual(
    plain(t.buildAnchorProposalsBody('decide', 'project', { id: 'p2', decision: 'reject' })),
    { action: 'decide', scope: 'project', id: 'p2', decision: 'reject' })

  // 草稿初始化：enabled 缺省为 true
  assert.deepEqual(plain(t.initPromptDrafts([
    { id: 'note', md: 'm1', title: '随手记', enabled: false },
    { id: 'rules', md: '', title: '行为规则' },
  ])), {
    note: { md: 'm1', title: '随手记', enabled: false },
    rules: { md: '', title: '行为规则', enabled: true },
  })
  assert.deepEqual(plain(t.initPromptDrafts(null)), {})

  // getJson 调用路径：先取 token，再带 x-convergence-token 头 POST 到 tool-prompts
  calls.length = 0
  const got = await t.getJson('/api/convergence-memory/tool-prompts', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ action: 'get', scope: 'project' }),
  })
  assert.equal(got.ok, true)
  assert.equal(calls.length, 2)
  assert.equal(calls[0].url, '/api/convergence-memory/tuner/auth')
  assert.equal(calls[1].url, '/api/convergence-memory/tool-prompts')
  assert.equal(calls[1].opts.method, 'POST')
  assert.equal(calls[1].opts.headers['x-convergence-token'], 'tok-1')
  assert.deepEqual(JSON.parse(calls[1].opts.body), { action: 'get', scope: 'project' })

  // 第二次调用命中 token 缓存，不再请求 /auth
  calls.length = 0
  await t.getJson('/api/convergence-memory/anchor-proposals', {
    method: 'POST',
    headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ action: 'list', scope: 'project' }),
  })
  assert.equal(calls.length, 1)
  assert.equal(calls[0].url, '/api/convergence-memory/anchor-proposals')
  assert.equal(calls[0].opts.headers['x-convergence-token'], 'tok-1')

  // 错误透出：ok:false 时 getJson 抛后端 error 文案
  await assert.rejects(
    t.getJson('/api/convergence-memory/tool-prompts', {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ action: 'save', scope: 'project', tool: 'note', md: '', title: 'x', enabled: true }),
    }),
    /模板不能为空/
  )
})


