// 覆盖：真实 bridge.py 的 version/status 输出，以及不兼容运行时下的写拒绝（fail closed）。
// 不兼容模拟：registry schema 999 与损坏 registry 都必须拒绝写入，且不改写原文件。
// 覆盖：全部 HTTP 路由匿名 GET/HEAD 返回 403，带 token 可用，响应不泄漏 tokenFile 与绝对路径。
// 隔离：所有写入落在 mkdtempSync 创建的独立临时目录，不使用真实 DSH_HOME。
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { register } from 'node:module'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const PLUGIN_ROOT = path.resolve(HERE, '..')
const WORKSPACE = path.resolve(PLUGIN_ROOT, '..')
const REPO = [
  process.env.CONVERGENCE_REPO,
  WORKSPACE,
  path.resolve(WORKSPACE, 'project-convergence'),
].filter(Boolean).find((dir) => fs.existsSync(path.join(dir, 'runtime', 'memory_stores.py')))
assert.ok(REPO, '找不到 runtime 仓库目录')
const BRIDGE = path.join(PLUGIN_ROOT, 'python', 'bridge.py')

// 每次运行独立的系统临时目录（唯一前缀），测试结束只清理自己创建的目录
const TMP = fs.mkdtempSync(path.join(os.tmpdir(), 'audit5-mem-'))
process.env.DSH_HOME = path.join(TMP, 'dsh-home')
fs.mkdirSync(process.env.DSH_HOME, { recursive: true })
test.after(() => { try { fs.rmSync(TMP, { recursive: true, force: true }) } catch {} })

function runBridge(command, root, payload) {
  const out = spawnSync('python', [BRIDGE, '--repo', REPO, '--root', root, command], {
    input: payload === undefined ? '' : JSON.stringify(payload),
    encoding: 'utf8',
    env: { ...process.env, PYTHONIOENCODING: 'utf-8' },
  })
  // bridge 把 runtime 日志走 stderr，stdout 只出 JSON
  const lines = String(out.stdout || '').trim().split('\n').filter(Boolean)
  const last = lines[lines.length - 1] || ''
  let json = null
  try { json = JSON.parse(last) } catch {}
  return { json, stdout: String(out.stdout || ''), stderr: String(out.stderr || ''), status: out.status }
}

test('P1-4: 真实 bridge.py version/status 暴露五元组兼容字段（全新安装 registrySchema 为 null）', () => {
  const root = path.join(TMP, 'fresh-stores')
  const v = runBridge('version', root)
  assert.equal(v.status, 0, v.stderr.slice(-400))
  assert.equal(v.json.ok, true, v.stdout.slice(-400))
  for (const key of ['serviceVersion', 'runtimeVersion', 'storeSchema', 'registrySchema', 'admissionPolicy']) {
    assert.ok(key in v.json, 'version 缺字段 ' + key)
  }
  assert.equal(v.json.registrySchema, null, '全新安装 registry 不存在 → registrySchema 应为 null')
  assert.equal(v.json.storeSchema, v.json.expectedStoreSchema ?? v.json.storeSchema)
  assert.equal(typeof v.json.serviceVersion, 'string')
  assert.ok(v.json.serviceVersion.length > 0, 'serviceVersion 不应为空')

  const s = runBridge('status', root)
  assert.equal(s.json.ok, true, s.stdout.slice(-400))
})

test('P1-4: 不兼容模拟——registry schema 999 → 真实 remember 写命令被兼容门拒绝', () => {
  const root = path.join(TMP, 'schema999-stores')
  fs.mkdirSync(root, { recursive: true })
  fs.writeFileSync(path.join(root, 'registry.json'), JSON.stringify({ schema: 999, stores: {} }), 'utf8')
  const out = runBridge('remember', root, { text: '不该写进去的内容', author: 'user', scope: 'project' })
  assert.equal(out.json.ok, false, 'schema 999 必须写拒绝：' + out.stdout.slice(-400))
  assert.match(out.json.error, /兼容门|schema/i, '错误要说明被兼容门拦截：' + out.json.error)
  // 写拒绝后 registry 保持 999，未被改写
  const reg = JSON.parse(fs.readFileSync(path.join(root, 'registry.json'), 'utf8'))
  assert.equal(reg.schema, 999)
})

test('P1-4: 损坏 registry → 写命令 fail closed，不伪装成全新安装', () => {
  const root = path.join(TMP, 'corrupt-stores')
  fs.mkdirSync(root, { recursive: true })
  fs.writeFileSync(path.join(root, 'registry.json'), '{corrupt', 'utf8')
  const out = runBridge('remember', root, { text: 'x', author: 'user', scope: 'project' })
  assert.equal(out.json.ok, false, '损坏 registry 必须写拒绝：' + out.stdout.slice(-400))
  assert.match(out.json.error, /损坏|fail closed|兼容门/i, out.json.error)
})

// ---------- HTTP 匿名 GET/HEAD 返回 403 ----------
const STUB_HOOK = `export async function resolve(specifier, context, next) {
  if (specifier === '@deepseek-ai/dsh-tools') {
    return { url: 'data:text/javascript,' + encodeURIComponent('export const defineTool = (def) => def'), shortCircuit: true }
  }
  return next(specifier, context)
}`
register('data:text/javascript,' + encodeURIComponent(STUB_HOOK))
const util = await import('../lib/util.js')
const plugin = await import('../lib/index.js')

// 期望值取自仓库根 compat.json，避免与实现漂移
const _COMPAT_JSON = JSON.parse(fs.readFileSync(path.join(REPO, 'compat.json'), 'utf8'))
const OK_VERSION = {
  ok: true, runtimeVersion: _COMPAT_JSON.runtimeVersion, serviceVersion: _COMPAT_JSON.serviceVersion,
  storeSchema: _COMPAT_JSON.schema, expectedStoreSchema: _COMPAT_JSON.schema,
  registrySchema: _COMPAT_JSON.schema, admissionPolicy: _COMPAT_JSON.admissionPolicy,
}

function makeServer(handler) {
  return new Promise((resolve) => {
    const server = http.createServer(handler)
    server.listen(0, '127.0.0.1', () => resolve(server))
  })
}
async function request(server, method, routePath, headers = {}) {
  const port = server.address().port
  const res = await fetch(`http://127.0.0.1:${port}${routePath}`, { method, headers })
  const text = await res.text()
  return { status: res.status, text }
}

test('P2-1: 全部路由匿名 GET/HEAD 都 403；带 token GET 可用；响应无 tokenFile/绝对路径', async () => {
  const bridge = async (command) => {
    if (command === 'version') return OK_VERSION
    if (command === 'status') return { ok: true, root: TMP, stores: [], ...OK_VERSION }
    return { ok: true }
  }
  const token = util.ensureHttpToken()
  const servers = {}
  // /auth 是面板取 token 的引导路由（有意豁免鉴权，但要求同源）；其余数据路由匿名必须 403
  const dataKinds = Object.keys(plugin.ROUTES).filter((k) => k !== 'auth')
  for (const kind of Object.keys(plugin.ROUTES)) {
    servers[kind] = await makeServer(plugin.createHandler(kind, { bridge }))
  }
  const PRIVACY = ['convergence-http-token', PLUGIN_ROOT, TMP, 'dsh-home']
  try {
    for (const kind of dataKinds) {
      const server = servers[kind]
      const routePath = plugin.ROUTES[kind]
      for (const method of ['GET', 'HEAD']) {
        const anon = await request(server, method, routePath, { 'sec-fetch-site': 'same-origin' })
        assert.equal(anon.status, 403, `${kind} ${method} 匿名应 403`)
        for (const needle of PRIVACY) {
          assert.ok(!anon.text.includes(needle), `${kind} ${method} 403 响应不应包含 ${needle}`)
        }
      }
      const authed = await request(server, 'GET', routePath, {
        'sec-fetch-site': 'same-origin', 'x-convergence-token': token,
      })
      // 读路由应 200；只支持 POST 的路由（如 approve）带 token GET 应 405，两者都不得泄漏路径
      assert.ok([200, 400, 405].includes(authed.status),
        `${kind} 带 token GET 应 200/400/405，实际 ${authed.status}：` + authed.text.slice(0, 200))
      for (const needle of PRIVACY) {
        assert.ok(!authed.text.includes(needle), `${kind} 200 响应不应包含 ${needle}`)
      }
    }
    // /auth 引导路由：同源匿名可取 token，跨站拒绝；响应同样不泄漏 tokenFile/绝对路径
    if (servers.auth) {
      const anonAuth = await request(servers.auth, 'GET', plugin.ROUTES.auth, { 'sec-fetch-site': 'same-origin' })
      assert.equal(anonAuth.status, 200, '/auth 同源匿名 GET 应 200（引导通道）')
      assert.ok(anonAuth.text.includes('"token"'), '/auth 应返回 token 本体')
      for (const needle of PRIVACY) {
        assert.ok(!anonAuth.text.includes(needle), '/auth 响应不应包含 ' + needle)
      }
      const crossAuth = await request(servers.auth, 'GET', plugin.ROUTES.auth, { 'sec-fetch-site': 'cross-site' })
      assert.equal(crossAuth.status, 403, '/auth 跨站 GET 应 403')
    }
  } finally {
    for (const s of Object.values(servers)) s.close()
  }
})
