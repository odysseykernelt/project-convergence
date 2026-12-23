// 覆盖：payload 构造可测（personaId 留空不清空已绑定值）、memoryRoot 选项，
// 以及 Node 侧兼容门识别 bridge 的判定失败（compatible:false / compatErrors）。
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { randomUUID } from 'node:crypto'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const PLUGIN_ROOT = path.resolve(HERE, '..')
const WORKSPACE = path.resolve(PLUGIN_ROOT, '..')

// 每次运行独立目录，避免并行测试互相清理；不用 mkdtempSync（沙箱下受限 ACL）
const tmpRoot = path.join(WORKSPACE, '.conv-tuner-round5-' + randomUUID())
fs.mkdirSync(tmpRoot, { recursive: true })
const dshHome = path.join(tmpRoot, 'dsh-home')
fs.mkdirSync(dshHome, { recursive: true })
process.env.DSH_HOME = dshHome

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
const payload = await import('../lib/payload.js')
const TOKEN = mod.ensureHttpToken()

function makeRes() {
  const box = { status: 0, body: null, raw: '' }
  const res = {
    statusCode: 0,
    setHeader() {},
    writeHead(status) { box.status = status; return res; },
    end(text) {
      if (!box.status) box.status = res.statusCode || 0; box.raw = text || ''; box.body = text ? JSON.parse(text) : null },
  }
  return { box, res }
}

async function call(handler, method, body, extraHeaders) {
  const { box, res } = makeRes()
  const chunks = body === undefined ? [] : [Buffer.from(JSON.stringify(body))]
  const headers = extraHeaders === null ? {} : { 'x-convergence-token': TOKEN, ...(extraHeaders || {}) }
  const req = { method, headers, async *[Symbol.asyncIterator]() { for (const c of chunks) yield c } }
  await handler(req, res)
  return box
}

// 期望值取自仓库根 compat.json，契约升级时测试自动跟随。
const REPO = [
  process.env.CONVERGENCE_REPO,
  WORKSPACE,
  path.resolve(WORKSPACE, 'project-convergence'),
].filter(Boolean).find((dir) => fs.existsSync(path.join(dir, 'compat.json')))
const _COMPAT_JSON = JSON.parse(fs.readFileSync(path.join(REPO, 'compat.json'), 'utf8'))
const GOOD_COMPAT = {
  runtimeVersion: _COMPAT_JSON.runtimeVersion,
  serviceVersion: _COMPAT_JSON.serviceVersion,
  storeSchema: _COMPAT_JSON.schema,
  expectedStoreSchema: _COMPAT_JSON.schema,
  registrySchema: null,
  admissionPolicy: _COMPAT_JSON.admissionPolicy,
  portsSchema: 1,
  pluginVersion: '0.1.0',
}

test('payload：personaId 留空不下发（不清空已绑定人格库），填了才提交', () => {
  assert.deepEqual(
    payload.buildPersonaSwitchPayload({ personaEnabled: false, personaId: '  ' }),
    { personaEnabled: false },
    '空/空白 personaId 不应出现在请求体里'
  )
  assert.deepEqual(
    payload.buildPersonaSwitchPayload({ personaEnabled: true, personaId: 'my-persona' }),
    { personaEnabled: true, personaId: 'my-persona' }
  )
  assert.deepEqual(
    payload.buildMemoryPathPayload('projectDir', '  '),
    {},
    '路径留空不下发'
  )
  assert.deepEqual(
    payload.buildMemoryPathPayload('personaDir', 'D:\\personas'),
    { personaDir: 'D:\\personas' }
  )
})

test('payload：自定义记忆库根的五种分支', () => {
  // 默认未启用未勾选：不下发
  assert.deepEqual(
    payload.buildTunerConfigPayload({ python: 'python', memoryRootChecked: false, memoryRoot: '', memoryRootSet: false }).body,
    { python: 'python' }
  )
  // 已设置但取消勾选：下发 '' 清除（唯一清除入口）
  assert.deepEqual(
    payload.buildTunerConfigPayload({ python: 'python', memoryRootChecked: false, memoryRoot: '', memoryRootSet: true }).body,
    { python: 'python', memoryRoot: '' }
  )
  // 勾选且填路径：下发 trim 后的值
  assert.deepEqual(
    payload.buildTunerConfigPayload({ python: 'python', memoryRootChecked: true, memoryRoot: ' D:\\mem-root ', memoryRootSet: false }).body,
    { python: 'python', memoryRoot: 'D:\\mem-root' }
  )
  // 勾选但留空且已设置：不下发（保持现有路径）
  assert.deepEqual(
    payload.buildTunerConfigPayload({ python: 'python', memoryRootChecked: true, memoryRoot: '', memoryRootSet: true }).body,
    { python: 'python' }
  )
  // 勾选但留空且未设置：不提交，给明确提示
  const bad = payload.buildTunerConfigPayload({ python: 'python', memoryRootChecked: true, memoryRoot: '', memoryRootSet: false })
  assert.ok(bad.error && /绝对路径/.test(bad.error))
})

test('validateConfigPatch：memoryRoot 相对路径/不存在/非目录拒绝，存在的绝对目录与空串通过，缺省不影响旧配置', () => {
  const realDir = path.join(tmpRoot, 'mem-root')
  fs.mkdirSync(realDir, { recursive: true })
  const realFile = path.join(tmpRoot, 'not-a-dir.txt')
  fs.writeFileSync(realFile, 'x')

  assert.throws(() => mod.validateConfigPatch({ memoryRoot: 'relative/dir' }), /绝对路径/)
  assert.throws(() => mod.validateConfigPatch({ memoryRoot: path.join(tmpRoot, 'no-such-parent', 'no-such-dir') }), /不存在/)
  assert.throws(() => mod.validateConfigPatch({ memoryRoot: realFile }), /目录/)
  // 允许预先指定尚不存在、但父目录已存在的根目录（memory 侧首次写入时创建）
  assert.equal(mod.validateConfigPatch({ memoryRoot: path.join(tmpRoot, 'new-root') }).memoryRoot, path.resolve(tmpRoot, 'new-root'))
  assert.equal(mod.validateConfigPatch({ memoryRoot: realDir + path.sep }).memoryRoot, path.resolve(realDir))
  assert.equal(mod.validateConfigPatch({ memoryRoot: '' }).memoryRoot, '', '空串 = 清除，允许')

  // 缺省字段：不影响旧配置（不产生 memoryRoot 键）
  const patch = mod.validateConfigPatch({ python: 'py' })
  assert.equal('memoryRoot' in patch, false)
  assert.equal(patch.python, 'py')
})

test('buildBridgeArgs：配置了 memoryRoot 才追加 --memory-root，未配置不追加且参数不变', () => {
  const base = { repoDir: 'D:\\repo', dataDir: '', memoryRoot: '' }
  const a1 = tuner.buildTunerBridgeArgs('version', base)
  assert.deepEqual(a1.slice(1), ['--repo', 'D:\\repo', 'version'])
  const a2 = tuner.buildTunerBridgeArgs('version', { ...base, dataDir: 'D:\\data' })
  assert.deepEqual(a2.slice(1), ['--repo', 'D:\\repo', '--data', 'D:\\data', 'version'])
  const a3 = tuner.buildTunerBridgeArgs('apply', { ...base, dataDir: 'D:\\data', memoryRoot: 'D:\\mem-root' })
  assert.deepEqual(a3.slice(1), ['--repo', 'D:\\repo', '--data', 'D:\\data', '--memory-root', 'D:\\mem-root', 'apply'])
})

test('Node 门：bridge 返回 compatible:false / compatErrors 时拒绝写，即使字段值看起来正常', async () => {
  const { bridge, calls } = (() => {
    const calls = []
    return {
      calls,
      bridge: async (command) => {
        calls.push(command)
        if (command === 'version') {
          return { ok: true, compat: { ...GOOD_COMPAT }, compatible: false, compatErrors: ['登记表 registry.json 存在但读不出 schema（文件损坏或缺 schema 键），拒绝写入'] }
        }
        throw new Error('不应调用 ' + command)
      },
    }
  })()
  const a = await call(tuner.createTunerHandler('apply', { bridge }), 'POST', { key: 'MEM_TOKEN_TRIGGER', value: 15000 })
  assert.equal(a.status, 409, a.raw)
  assert.match(a.body.error, /版本不兼容/)
  assert.match(a.body.error, /读不出 schema/)
  const r = await call(tuner.createTunerHandler('reset', { bridge }), 'POST', {})
  assert.equal(r.status, 409)
  assert.equal(calls.filter((x) => x === 'apply').length, 0)
  assert.equal(calls.filter((x) => x === 'reset').length, 0)

  // compat.error（桥级错误）也要认
  const bridge2 = async (command) => {
    if (command === 'version') return { ok: true, compat: { ...GOOD_COMPAT, error: '读取登记表失败' }, compatible: false, compatErrors: ['读取登记表失败'] }
    throw new Error('不应调用 ' + command)
  }
  const c = await call(tuner.createTunerHandler('config', { bridge: bridge2 }), 'POST', { python: 'py' })
  assert.equal(c.status, 409)
})

function makeMockBridge(commands) {
  const calls = []
  const bridge = async (command) => {
    calls.push(command)
    const h = commands[command]
    if (!h) throw new Error('mock bridge: 未注册命令 ' + command)
    return typeof h === 'function' ? h() : h
  }
  return { calls, bridge }
}

test('脱敏：config GET/POST 与 state GET 只回 memoryRootSet 布尔，不含绝对路径', async () => {
  const leakyDir = path.join(tmpRoot, 'leaky-root')
  fs.mkdirSync(leakyDir, { recursive: true })
  mod.writeConfig({ memoryRoot: leakyDir })
  const { bridge } = makeMockBridge({
    version: { ok: true, compat: GOOD_COMPAT },
    state: { ok: true, fileExists: false, chain: { ok: true }, groups: [], knobs: [], events: [], versions: GOOD_COMPAT },
  })
  const g = await call(tuner.createTunerHandler('config', { bridge }), 'GET')
  assert.equal(g.status, 200)
  assert.deepEqual(g.body.config, { repoDirSet: false, dataDirSet: false, python: 'python', memoryRootSet: true })
  assert.equal(g.raw.includes(leakyDir), false, 'config 响应不应含 memoryRoot 绝对路径')

  const s = await call(tuner.createTunerHandler('state', { bridge }), 'GET')
  assert.equal(s.status, 200)
  assert.equal(s.body.memoryRootSet, true)
  assert.equal(s.raw.includes(leakyDir), false, 'state 响应不应含 memoryRoot 绝对路径')

  // 清掉，避免影响其他用例
  mod.writeConfig({ memoryRoot: '' })
  assert.equal(mod.readConfig().memoryRoot, '')
})

test('state 兼容显示：versions.registryError 非空时 compat.ok=false，不把损坏登记表报成兼容', async () => {
  const { bridge } = makeMockBridge({
    version: { ok: true, compat: GOOD_COMPAT },
    state: {
      ok: true, fileExists: true, chain: { ok: true }, groups: [], knobs: [], events: [],
      versions: { ...GOOD_COMPAT, registryError: '登记表 registry.json 存在但读不出 schema（文件损坏或缺 schema 键）' },
    },
  })
  const s = await call(tuner.createTunerHandler('state', { bridge }), 'GET')
  assert.equal(s.status, 200, s.raw)
  assert.equal(s.body.compat.ok, false)
  assert.ok(s.body.compat.errors.some((x) => /读不出 schema/.test(x)), JSON.stringify(s.body.compat))
  assert.equal(s.raw.includes('registryError'), false, '不应把内部 registryError 字段原样透传')
})

// ---------- payload 一致性 ----------

test('D-11：client.js 内联载荷构造与 lib/payload.js 导出逐字段一致（两份不漂移）', async () => {
  const vm = await import('node:vm')
  const code = fs.readFileSync(path.join(PLUGIN_ROOT, 'lib', 'client.js'), 'utf8')
  let definition = null
  vm.runInNewContext(code, { window: { __ModuleLoader__: { load(def) { definition = def } } } })
  assert.ok(definition, 'client.js 应注册 ModuleLoader 定义')
  const React = { createElement() { return null }, useState() { return [null, () => {}] }, useEffect() {} }
  const loaded = definition.factory((name) => {
    assert.equal(name, 'react')
    return React
  })
  const client = loaded.__test
  assert.equal(typeof client.buildPersonaSwitchPayload, 'function', 'client __test 应暴露 buildPersonaSwitchPayload')
  assert.equal(typeof client.buildMemoryPathPayload, 'function', 'client __test 应暴露 buildMemoryPathPayload')
  assert.equal(typeof client.buildTunerConfigPayload, 'function', 'client __test 应暴露 buildTunerConfigPayload')

  const casesPersona = [
    { personaEnabled: false, personaId: '  ' },
    { personaEnabled: true, personaId: '' },
    { personaEnabled: true, personaId: 'my-persona' },
    { personaEnabled: false, personaId: 'kept-id' },
    {},
  ]
  for (const c of casesPersona) {
    assert.equal(
      JSON.stringify(payload.buildPersonaSwitchPayload(c)),
      JSON.stringify(client.buildPersonaSwitchPayload(c)),
      'persona 开关载荷不一致: ' + JSON.stringify(c),
    )
  }

  const casesPath = [
    ['projectDir', '  '],
    ['projectDir', ''],
    ['personaDir', 'D:\\personas'],
    ['personaDir', ' C:\\x\\y '],
  ]
  for (const [field, value] of casesPath) {
    assert.equal(
      JSON.stringify(payload.buildMemoryPathPayload(field, value)),
      JSON.stringify(client.buildMemoryPathPayload(field, value)),
      '路径载荷不一致: ' + field,
    )
  }

  const casesConfig = [
    { python: 'python', memoryRootChecked: false, memoryRoot: '', memoryRootSet: false },
    { python: 'py ', memoryRootChecked: false, memoryRoot: '', memoryRootSet: true },
    { python: '', memoryRootChecked: true, memoryRoot: ' D:\\mem-root ', memoryRootSet: false },
    { python: 'python', memoryRootChecked: true, memoryRoot: '', memoryRootSet: true },
    { python: 'python', memoryRootChecked: true, memoryRoot: '', memoryRootSet: false },
    { python: 'python', memoryRootChecked: false, memoryRoot: 'D:\\kept', memoryRootSet: true },
  ]
  for (const c of casesConfig) {
    assert.equal(
      JSON.stringify(payload.buildTunerConfigPayload(c)),
      JSON.stringify(client.buildTunerConfigPayload(c)),
      'tuner 配置载荷不一致: ' + JSON.stringify(c),
    )
  }
})

test.after(() => {
  try { fs.rmSync(tmpRoot, { recursive: true, force: true }) } catch {}
})
