// 覆盖：tuner 全路由匿名 GET/HEAD 返回 403（/auth 除外），带 token 可用，响应不泄漏 tokenFile 与绝对路径。
// 覆盖：兼容门为精确匹配——同主版本补丁漂移（0.1.9）、旧 admissionPolicy、缺 registrySchema 字段都必须拒绝；
//       拒绝发生在任何写命令调用之前，不触发写命令、不改配置。
// 隔离：mkdtempSync 创建独立临时目录并把 DSH_HOME 指向它，不使用真实 DSH_HOME。
// 断言：拒绝信息需同时包含缺失字段名与实际值。
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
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
].filter(Boolean).find((dir) => fs.existsSync(path.join(dir, 'runtime', 'tuning.py')))
assert.ok(REPO, '找不到 runtime 仓库目录')

// 期望值取自仓库根 compat.json，契约升级时测试自动跟随。
const _COMPAT_JSON = JSON.parse(fs.readFileSync(path.join(REPO, 'compat.json'), 'utf8'))
const _GOOD_COMPAT = {
  runtimeVersion: _COMPAT_JSON.runtimeVersion,
  serviceVersion: _COMPAT_JSON.serviceVersion,
  storeSchema: _COMPAT_JSON.schema,
  expectedStoreSchema: _COMPAT_JSON.schema,
  registrySchema: null, // 全新安装还没读到 registry.json：显式 null 放行
  admissionPolicy: _COMPAT_JSON.admissionPolicy,
  portsSchema: 1,
  pluginVersion: '0.1.0',
}

const TMP = fs.mkdtempSync(path.join(os.tmpdir(), 'audit5-tuner-'))
process.env.DSH_HOME = path.join(TMP, 'dsh-home')
fs.mkdirSync(process.env.DSH_HOME, { recursive: true })
test.after(() => { try { fs.rmSync(TMP, { recursive: true, force: true }) } catch {} })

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
const TOKEN = mod.ensureHttpToken()

function makeRes() {
  const box = { status: 0, raw: '' }
  const res = {
    statusCode: 0,
    setHeader() {},
    writeHead(status) { box.status = status; return res; },
    end(text) {
      if (!box.status) box.status = res.statusCode || 0; box.raw = text || '' },
  }
  return { box, res }
}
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

const PRIVACY = ['convergence-http-token', PLUGIN_ROOT, TMP, 'dsh-home']
const READ_ROUTES = Object.keys(tuner.TUNER_ROUTES).filter((k) => k !== 'auth')

test('P2-1: 除 /auth 外所有路由匿名 GET/HEAD 全 403，响应无 tokenFile/绝对路径', async () => {
  const bridge = async () => ({ ok: true })
  for (const kind of READ_ROUTES) {
    const handler = tuner.createTunerHandler(kind, { bridge })
    for (const method of ['GET', 'HEAD']) {
      // null = 完全匿名（不带 token、不带同源头）
      const anon = await call(handler, method, undefined, null)
      assert.equal(anon.status, 403, `${kind} ${method} 匿名应 403，实际 ${anon.status} ${anon.raw.slice(0, 120)}`)
      for (const needle of PRIVACY) {
        assert.ok(!anon.raw.includes(needle), `${kind} ${method} 403 响应不应包含 ${needle}`)
      }
    }
  }
  // /auth 是设置面板取 token 的唯一豁免路由：同源匿名可取，但不回显 tokenFile 文件名
  const authBox = await call(tuner.createTunerHandler('auth', { bridge }), 'GET', undefined,
    { 'sec-fetch-site': 'same-origin' })
  assert.equal(authBox.status, 200, 'auth 路由同源 GET 应 200')
  assert.ok(!authBox.raw.includes('convergence-http-token'), 'auth 响应不应包含 tokenFile 文件名')
})

test('P2-1: 带 token + 同源 GET 可用（200，仅读路由）；写路由带 token GET 返回 405；跨站 token 直接 403', async () => {
  const bridge = async (command) => {
    if (command === 'version') {
      return { ok: true, compat: _GOOD_COMPAT }
    }
    if (command === 'status') return { ok: true, stores: [], strictMode: false }
    return { ok: true }
  }
  for (const kind of READ_ROUTES) {
    const handler = tuner.createTunerHandler(kind, { bridge })
    const okBox = await call(handler, 'GET', undefined, { 'sec-fetch-site': 'same-origin' })
    if (kind === 'state' || kind === 'config') {
      assert.equal(okBox.status, 200, `${kind} 带 token 同源 GET 应 200，实际 ${okBox.status} ${okBox.raw.slice(0, 160)}`)
    } else {
      // apply/reset 只支持 POST：带 token 的 GET 应 405（方法不允许），而不是 403/泄漏
      assert.equal(okBox.status, 405, `${kind} 带 token GET 应 405，实际 ${okBox.status} ${okBox.raw.slice(0, 160)}`)
    }
    for (const needle of PRIVACY) {
      assert.ok(!okBox.raw.includes(needle), `${kind} 响应不应包含 ${needle}`)
    }
  }
  const cross = await call(tuner.createTunerHandler('apply', { bridge }), 'POST',
    { key: 'MEM_TOKEN_TRIGGER', value: 15000 }, { 'x-convergence-token': TOKEN, 'sec-fetch-site': 'cross-site' })
  assert.equal(cross.status, 403, '跨站写请求应 403')
})

test('P1-4/P3-1: 兼容门精确匹配——补丁漂移/旧策略/缺 registrySchema 一律 409 且不触发写命令', async () => {
  const GOOD = _GOOD_COMPAT
  const cases = [
    { label: '补丁漂移 0.1.9', compat: { ...GOOD, runtimeVersion: '0.1.9' }, needle: /0\.1\.9/ },
    { label: '旧 admissionPolicy', compat: { ...GOOD, admissionPolicy: 'admission-20261216.1' }, needle: /admission-20261216\.1/ },
    { label: '缺 registrySchema', compat: (({ registrySchema, ...rest }) => rest)(GOOD), needle: /registrySchema/ },
    { label: 'storeSchema 不一致', compat: { ...GOOD, storeSchema: 2 }, needle: /storeSchema/ },
  ]
  for (const tc of cases) {
    const written = []
    const bridge = async (command) => {
      written.push(command)
      if (command === 'version') return { ok: true, compat: tc.compat }
      throw new Error('兼容门拦截前不应调用 ' + command)
    }
    mod.writeConfig({ python: 'py-audit5-marker' })
    const before = mod.readConfig()
    const box = await call(tuner.createTunerHandler('apply', { bridge }), 'POST', { key: 'MEM_TOKEN_TRIGGER', value: 15000 })
    assert.equal(box.status, 409, tc.label + '：应 409，实际 ' + box.status + ' ' + box.raw.slice(0, 160))
    assert.match(box.raw, /版本不兼容/, tc.label + ' 错误信息应说明版本不兼容')
    assert.match(box.raw, tc.needle, tc.label + ' 错误信息应含实际/期望值')
    assert.equal(written.filter((c) => c === 'apply').length, 0, tc.label + '：不应触发写命令')
    assert.equal(mod.readConfig().python, before.python, tc.label + '：配置不应被改')
  }
})

test('P1-4/P3-1: 前缀/子串匹配已移除——版本常量为完整字符串且 checkRuntimeCompat 用全等', () => {
  const src = fs.readFileSync(path.join(PLUGIN_ROOT, 'lib', 'index.js'), 'utf8')
  const clientSrc = fs.readFileSync(path.join(PLUGIN_ROOT, 'lib', 'client.js'), 'utf8')
  // 版本字段不应出现 startsWith/includes/prefix 式匹配
  for (const [name, srcText] of [['index.js', src], ['client.js', clientSrc]]) {
    const gateRegion = srcText.match(/EXPECTED_RUNTIME[\s\S]{0,2000}/) || srcText
    assert.ok(!/\bstartsWith\(/.test(gateRegion), name + ' 兼容门区域不应有 startsWith 前缀匹配')
    assert.ok(!/\.includes\(.*[Vv]ersion/.test(gateRegion), name + ' 兼容门区域不应有 includes 子串版本匹配')
  }
  assert.equal(mod.EXPECTED_RUNTIME.runtimeVersion, _COMPAT_JSON.runtimeVersion, '期望版本应为精确字符串')
})
