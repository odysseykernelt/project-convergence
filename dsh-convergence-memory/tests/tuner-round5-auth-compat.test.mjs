// 覆盖：全路由鉴权与响应脱敏；写入口的兼容门在 Node 侧与 Python 桥服务端各检查一次。
// 隔离：Node 侧使用 mock bridge，Python 侧使用临时 fake repo（版本常量故意不兼容）与临时数据目录，
// 不读写真实数据目录。
import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { spawnSync } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const PLUGIN_ROOT = path.resolve(HERE, '..')
const WORKSPACE = path.resolve(PLUGIN_ROOT, '..')
const REPO = [
  process.env.CONVERGENCE_REPO,
  WORKSPACE,
  path.resolve(WORKSPACE, 'project-convergence'),
].filter(Boolean).find((dir) => fs.existsSync(path.join(dir, 'runtime', 'tuning.py')))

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

// 与 runtime 公开常量的当前值一致的版本契约（供 mock bridge 返回；精确匹配）。
// 期望值取自仓库根 compat.json，契约升级时测试自动跟随。
const _COMPAT_JSON = JSON.parse(fs.readFileSync(path.join(REPO, 'compat.json'), 'utf8'))
const GOOD_COMPAT = {
  runtimeVersion: _COMPAT_JSON.runtimeVersion,
  serviceVersion: _COMPAT_JSON.serviceVersion,
  storeSchema: _COMPAT_JSON.schema,
  expectedStoreSchema: _COMPAT_JSON.schema,
  registrySchema: null, // 全新安装还没读到 registry.json：显式 null 放行
  admissionPolicy: _COMPAT_JSON.admissionPolicy,
  portsSchema: 1,
  pluginVersion: '0.1.0',
}

function mockBridge(commands) {
  const calls = []
  const bridge = async (command, payload) => {
    calls.push({ command, payload })
    const handler = commands[command]
    if (!handler) throw new Error('mock bridge: 未注册命令 ' + command)
    return typeof handler === 'function' ? handler(payload) : handler
  }
  return { calls, bridge }
}

test('P1-4 兼容门：版本不匹配时 apply/reset/config 全部拒绝，且不调用写命令、不改配置', async () => {
  // 精确匹配：0.1.9（同主版本补丁不同）和 admission-20261216.1（旧策略）都必须拒
  const cases = [
    { label: 'runtimeVersion 0.1.9', compat: { ...GOOD_COMPAT, runtimeVersion: '0.1.9' }, error: /0\.1\.9/ },
    { label: 'admissionPolicy 旧版', compat: { ...GOOD_COMPAT, admissionPolicy: 'admission-20261216.1' }, error: /admission-20261216\.1/ },
    { label: 'runtimeVersion 9.9.9', compat: { ...GOOD_COMPAT, runtimeVersion: '9.9.9' }, error: /9\.9\.9/ },
    { label: 'expectedStoreSchema 缺失', compat: (({ expectedStoreSchema, ...rest }) => rest)(GOOD_COMPAT), error: /expectedStoreSchema/ },
    { label: 'registrySchema 缺字段', compat: (({ registrySchema, ...rest }) => ({ ...rest, registrySchema: undefined }))(GOOD_COMPAT), error: /registrySchema/ },
    { label: 'registrySchema 与 storeSchema 不一致', compat: { ...GOOD_COMPAT, registrySchema: 2 }, error: /registrySchema/ },
  ]
  for (const tc of cases) {
    const calls = []
    const bridge = async (command) => {
      calls.push(command)
      if (command === 'version') return { ok: true, compat: tc.compat }
      throw new Error('不应调用 ' + command)
    }
    mod.writeConfig({ python: 'py-marker' })
    const before = mod.readConfig()

    const a = await call(tuner.createTunerHandler('apply', { bridge }), 'POST', { key: 'MEM_TOKEN_TRIGGER', value: 15000 })
    assert.equal(a.status, 409, tc.label + '：' + a.raw)
    assert.equal(a.body.ok, false)
    assert.match(a.body.error, /版本不兼容/, tc.label)
    assert.match(a.body.error, tc.error, tc.label)
    assert.match(a.body.error, /期望|实际|缺少/, tc.label + '：错误要写清实际/期望值或缺哪个字段')

    const r = await call(tuner.createTunerHandler('reset', { bridge }), 'POST', {})
    assert.equal(r.status, 409, tc.label)

    const c = await call(tuner.createTunerHandler('config', { bridge }), 'POST', { python: 'python-new' })
    assert.equal(c.status, 409, tc.label)
    const after = mod.readConfig()
    assert.equal(after.python, before.python, tc.label + '：配置文件不应被改')

    assert.equal(calls.filter((x) => x === 'apply').length, 0, tc.label)
    assert.equal(calls.filter((x) => x === 'reset').length, 0, tc.label)
  }
})

test('P1-4 兼容门：缺字段 / 桥失败也拒绝写', async () => {
  const missing = mockBridge({ version: { ok: true, compat: { runtimeVersion: _COMPAT_JSON.runtimeVersion, serviceVersion: _COMPAT_JSON.serviceVersion } } })
  const m = await call(tuner.createTunerHandler('apply', { bridge: missing.bridge }), 'POST', { key: 'MEM_TOKEN_TRIGGER', value: 15000 })
  assert.equal(m.status, 409)
  assert.match(m.body.error, /storeSchema/)
  assert.match(m.body.error, /admissionPolicy/)

  const broken = mockBridge({ version: { ok: false, error: '桥起不来' } })
  const b = await call(tuner.createTunerHandler('reset', { bridge: broken.bridge }), 'POST', {})
  assert.equal(b.status, 409)
  assert.match(b.body.error, /桥起不来/)
})

test('P1-4 兼容门：版本兼容时放行写命令（registrySchema 显式 null 也放行）', async () => {
  const good = mockBridge({
    version: { ok: true, compat: GOOD_COMPAT },
    apply: () => ({ ok: true, event: { key: 'MEM_TOKEN_TRIGGER', value: 15000 } }),
  })
  assert.equal(GOOD_COMPAT.registrySchema, null, '放行用例要覆盖「显式 null = 还没读到登记表」')
  const a = await call(tuner.createTunerHandler('apply', { bridge: good.bridge }), 'POST', { key: 'MEM_TOKEN_TRIGGER', value: 15000 })
  assert.equal(a.status, 200, a.raw)
  assert.equal(a.body.event.value, 15000)
  assert.equal(good.calls.filter((x) => x.command === 'apply').length, 1)
})

test('P2-1 + 脱敏：匿名 GET/HEAD state 403（无 tokenFile 字段），带 token 200 且响应无任何绝对路径', async () => {
  const leakyState = {
    ok: true,
    repoDir: 'C:\\Users\\someone\\project-convergence',
    dataRoot: 'C:\\Users\\someone\\data',
    constraintsPath: 'C:\\Users\\someone\\data\\constraints.jsonl',
    fileExists: false,
    schemaVersion: 1,
    engine: { name: 'project-convergence' },
    chain: { ok: true, brokenAt: null },
    groups: [{ id: 'tidy', label: '组' }],
    knobs: [{ key: 'K', group: 'tidy', type: 'int', min: 0, max: 2, step: 1, default: 1, label: 'L', desc: 'D', value: 1, source: 'default' }],
    events: [],
    now: '2026-12-16T00:00:00+08:00',
    versions: GOOD_COMPAT,
  }
  const { bridge } = mockBridge({ state: leakyState, version: { ok: true, compat: GOOD_COMPAT } })
  const handler = tuner.createTunerHandler('state', { bridge })

  const anon = await call(handler, 'GET', undefined, null)
  assert.equal(anon.status, 403)
  assert.match(anon.body.error, /令牌/)
  assert.equal('tokenFile' in anon.body, false)
  assert.equal(/:\\/.test(anon.raw), false, '403 响应不应含路径')

  const anonHead = await call(handler, 'HEAD', undefined, null)
  assert.equal(anonHead.status, 403)

  const ok = await call(handler, 'GET')
  assert.equal(ok.status, 200, ok.raw)
  assert.equal(ok.body.ok, true)
  assert.equal(ok.body.knobs.length, 1)
  assert.equal('repoDir' in ok.body, false)
  assert.equal('dataRoot' in ok.body, false)
  assert.equal('constraintsPath' in ok.body, false)
  assert.equal(/:\\/.test(ok.raw), false, 'state 响应不应含 Windows 绝对路径')
  assert.equal(ok.raw.includes(os.homedir()), false, 'state 响应不应含用户主目录')
  assert.equal(ok.body.versions.runtimeVersion, GOOD_COMPAT.runtimeVersion)
  assert.equal(ok.body.compat.ok, true)
})

test('脱敏：GET/POST config 只回「是否已设置」，不回 repoDir/dataDir/绝对路径', async () => {
  mod.writeConfig({
    repoDir: path.join(tmpRoot, 'some-repo'),
    dataDir: path.join(tmpRoot, 'some-data'),
    python: 'py-x',
  })
  const { bridge } = mockBridge({ version: { ok: true, compat: GOOD_COMPAT } })
  const handler = tuner.createTunerHandler('config', { bridge })

  const g = await call(handler, 'GET')
  assert.equal(g.status, 200)
  assert.deepEqual(g.body.config, { repoDirSet: true, dataDirSet: true, python: 'py-x', memoryRootSet: false })
  assert.equal('configFile' in g.body, false)
  assert.equal('repoDirResolved' in g.body, false)
  assert.equal('bridgePath' in g.body, false)
  assert.equal(g.raw.includes(tmpRoot), false, 'config 响应不应含绝对路径')

  const p = await call(handler, 'POST', { python: 'py-y' })
  assert.equal(p.status, 200)
  assert.equal(p.body.config.python, 'py-y')
  assert.equal(p.raw.includes(tmpRoot), false)
  assert.equal(mod.readConfig().python, 'py-y')
  assert.equal(mod.readConfig().repoDirSet, undefined, '配置文件本体不受影响（仍存真实路径供本机使用）')
})

test('匿名 HEAD/GET 未知路由也先过鉴权（404 只在带令牌时可见）', async () => {
  const anon = await call(tuner.createTunerHandler('nope'), 'GET', undefined, null)
  assert.equal(anon.status, 403)
  const authed = await call(tuner.createTunerHandler('nope'), 'GET')
  assert.equal(authed.status, 404)
})

// ---------- Python 桥服务端二次检查（无 python 命令时跳过并写明原因）----------
let canSpawn = true
try { const r = spawnSync('python', ['--version']); canSpawn = !r.error } catch { canSpawn = false }

function buildFakeRepo(fakeRoot, opts = {}) {
  // fake repo：runtime/core 包通过 __path__ 扩展指向真仓库，版本常量被
  // shim（默认 9.9.9 故意不兼容；可传 opts 覆盖），且不提供 read_registry_schema 接口。
  const rt = path.join(fakeRoot, 'runtime')
  const core = path.join(fakeRoot, 'core')
  fs.mkdirSync(rt, { recursive: true })
  fs.mkdirSync(core, { recursive: true })
  fs.writeFileSync(path.join(rt, '__init__.py'),
    `import os\n__path__.append(os.path.join(os.environ["CONVERGENCE_REPO"], "runtime"))\n`)
  fs.writeFileSync(path.join(core, '__init__.py'),
    `import os\n__path__.append(os.path.join(os.environ["CONVERGENCE_REPO"], "core"))\n`)
  fs.writeFileSync(path.join(rt, 'tuning.py'),
    `import importlib.util, os\n` +
    `_p = os.path.join(os.environ["CONVERGENCE_REPO"], "runtime", "tuning.py")\n` +
    `_s = importlib.util.spec_from_file_location("_tuner_real_tuning", _p)\n` +
    `_m = importlib.util.module_from_spec(_s)\n_s.loader.exec_module(_m)\n` +
    `for _k, _v in vars(_m).items():\n    if not _k.startswith("__"):\n        globals()[_k] = _v\n`)
  fs.writeFileSync(path.join(rt, 'memory_stores.py'),
    `RUNTIME_VERSION = ${JSON.stringify(opts.runtimeVersion || '9.9.9')}\nSCHEMA_VERSION = 1\n`)
  fs.writeFileSync(path.join(rt, 'memory_service.py'),
    `SERVICE_VERSION = ${JSON.stringify(opts.serviceVersion || '9.9.9')}\n`)
  // compat.json：默认复制真仓库的，使版本核对读取同一份契约；
  // opts.compat 可注入篡改版（用于验证桥能报出不匹配）
  const compatPath = path.join(fakeRoot, 'compat.json')
  if (opts.compat) {
    fs.writeFileSync(compatPath, JSON.stringify(opts.compat, null, 2) + '\n')
  } else if (REPO && fs.existsSync(path.join(REPO, 'compat.json'))) {
    fs.copyFileSync(path.join(REPO, 'compat.json'), compatPath)
  } else {
    fs.writeFileSync(compatPath, JSON.stringify({
      schema: _COMPAT_JSON.schema,
      runtimeVersion: opts.runtimeVersion || '9.9.9',
      serviceVersion: opts.serviceVersion || '9.9.9',
      admissionPolicy: _COMPAT_JSON.admissionPolicy,
    }, null, 2) + '\n')
  }
}

test('P1-4 服务端门：真实 Python 桥在版本不匹配的 repo 上拒绝 apply，不写文件', { skip: canSpawn ? false : '当前环境没有可用的 python 命令，服务端兼容检查由 lib/index.js 的 mock 测试覆盖' }, () => {
  assert.ok(REPO, '找不到 project-convergence 仓库（runtime/tuning.py）')
  const fakeRepo = path.join(tmpRoot, 'fake-repo')
  const fakeData = path.join(tmpRoot, 'fake-data')
  fs.mkdirSync(fakeData, { recursive: true })
  fs.rmSync(fakeRepo, { recursive: true, force: true })
  buildFakeRepo(fakeRepo)
  const env = { ...process.env, CONVERGENCE_REPO: REPO, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' }
  const bridgePy = path.join(PLUGIN_ROOT, 'python', 'tuner_bridge.py')

  const ver = spawnSync('python', [bridgePy, '--repo', fakeRepo, 'version'], { env, encoding: 'utf8' })
  assert.equal(ver.status, 0, ver.stderr)
  const verLine = ver.stdout.split(/\r?\n/).filter(Boolean).pop()
  const verObj = JSON.parse(verLine)
  assert.equal(verObj.ok, true)
  assert.equal(verObj.compat.runtimeVersion, '9.9.9')
  assert.equal(verObj.compatible, false)
  assert.ok(verObj.compatErrors.length >= 1)

  const app = spawnSync('python', [bridgePy, '--repo', fakeRepo, '--data', fakeData, 'apply'], {
    env,
    encoding: 'utf8',
    input: JSON.stringify({ key: 'MEM_TOKEN_TRIGGER', value: 15000, actor: 'round5-test' }),
  })
  const appLine = (app.stdout || '').split(/\r?\n/).filter(Boolean).pop()
  assert.ok(appLine, 'apply 应有 JSON 输出：' + (app.stderr || ''))
  const appObj = JSON.parse(appLine)
  assert.equal(appObj.ok, false)
  assert.match(appObj.error, /版本不兼容/)
  const ledger = path.join(fakeData, 'constraints.jsonl')
  assert.equal(fs.existsSync(ledger) && fs.statSync(ledger).size > 0, false, '不兼容时不应写约束账')
})

test('P1-4 服务端门：真实 repo 上 version 命令返回兼容信息（供 Node 门读取）', { skip: canSpawn ? false : '当前环境没有可用的 python 命令' }, () => {
  assert.ok(REPO)
  const realData = path.join(tmpRoot, 'real-data')
  fs.mkdirSync(realData, { recursive: true })
  const env = { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' }
  const ver = spawnSync('python', [path.join(PLUGIN_ROOT, 'python', 'tuner_bridge.py'), '--repo', REPO, '--data', realData, 'version'], { env, encoding: 'utf8' })
  assert.equal(ver.status, 0, ver.stderr)
  const obj = JSON.parse(ver.stdout.split(/\r?\n/).filter(Boolean).pop())
  assert.equal(obj.ok, true)
  assert.equal(obj.compatible, true, JSON.stringify(obj))
  // 精确相等断言（期望值从仓库根 compat.json 读，实际值来自 runtime 常量）
  const REAL_COMPAT = JSON.parse(fs.readFileSync(path.join(REPO, 'compat.json'), 'utf8'))
  assert.equal(obj.compat.runtimeVersion, REAL_COMPAT.runtimeVersion)
  assert.equal(obj.compat.serviceVersion, REAL_COMPAT.serviceVersion)
  assert.equal(obj.compat.storeSchema, REAL_COMPAT.schema)
  assert.equal(obj.compat.expectedStoreSchema, REAL_COMPAT.schema)
  assert.equal(obj.compat.admissionPolicy, REAL_COMPAT.admissionPolicy)
  assert.equal(obj.compat.pluginVersion, '0.1.0')
  // registrySchema 实读 registry.json：不传 --memory-root 时走默认根（本测试 DSH_HOME 指向临时目录，
  // 里面没有 registry.json）→ None（全新安装放行），不会碰真实 home
  assert.equal(obj.compat.registrySchema, null)
})

// 篡改或缺失 compat.json 时桥应报出不匹配（fail closed），不猜默认值
test('P1-4 compat.json 单源：篡改 admissionPolicy 报不匹配；compat.json 缺失 fail closed', { skip: canSpawn ? false : '当前环境没有可用的 python 命令' }, () => {
  assert.ok(REPO)
  const env = { ...process.env, CONVERGENCE_REPO: REPO, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' }
  const bridgePy = path.join(PLUGIN_ROOT, 'python', 'tuner_bridge.py')
  const REAL_COMPAT = JSON.parse(fs.readFileSync(path.join(REPO, 'compat.json'), 'utf8'))

  // A) 版本常量与 compat.json 一致，但 compat.json 的 admissionPolicy 被篡改 → 拒绝
  const tampered = path.join(tmpRoot, 'fake-repo-tampered-compat')
  fs.rmSync(tampered, { recursive: true, force: true })
  buildFakeRepo(tampered, {
    runtimeVersion: REAL_COMPAT.runtimeVersion,
    serviceVersion: REAL_COMPAT.serviceVersion,
    compat: { ...REAL_COMPAT, admissionPolicy: 'admission-99999999.9' },
  })
  const rootA = path.join(tmpRoot, 'root-tampered')
  fs.mkdirSync(rootA, { recursive: true })
  const dataA = path.join(tmpRoot, 'data-tampered')
  fs.mkdirSync(dataA, { recursive: true })

  const ver = spawnSync('python', [bridgePy, '--repo', tampered, '--memory-root', rootA, 'version'], { env, encoding: 'utf8' })
  const verObj = JSON.parse((ver.stdout || '').split(/\r?\n/).filter(Boolean).pop())
  assert.equal(verObj.compatible, false, JSON.stringify(verObj))
  assert.match(verObj.compatErrors.join('；'), /admissionPolicy/)

  const app = spawnSync('python', [bridgePy, '--repo', tampered, '--data', dataA, '--memory-root', rootA, 'apply'], {
    env, encoding: 'utf8',
    input: JSON.stringify({ key: 'MEM_TOKEN_TRIGGER', value: 15000, actor: 'round5-test' }),
  })
  const appLine = (app.stdout || '').split(/\r?\n/).filter(Boolean).pop()
  assert.ok(appLine, 'apply 应有 JSON 输出：' + (app.stderr || ''))
  const appObj = JSON.parse(appLine)
  assert.equal(appObj.ok, false)
  assert.match(appObj.error, /admissionPolicy|版本不兼容/)
  const ledgerA = path.join(dataA, 'constraints.jsonl')
  assert.equal(fs.existsSync(ledgerA) && fs.statSync(ledgerA).size > 0, false, '不兼容时不应写约束账')

  // B) compat.json 缺失 → fail closed，明确报错，不放行
  const nocompat = path.join(tmpRoot, 'fake-repo-nocompat')
  fs.rmSync(nocompat, { recursive: true, force: true })
  buildFakeRepo(nocompat, {
    runtimeVersion: REAL_COMPAT.runtimeVersion,
    serviceVersion: REAL_COMPAT.serviceVersion,
    compat: { ...REAL_COMPAT },
  })
  fs.rmSync(path.join(nocompat, 'compat.json'), { force: true })
  const rootB = path.join(tmpRoot, 'root-nocompat')
  fs.mkdirSync(rootB, { recursive: true })
  const verB = spawnSync('python', [bridgePy, '--repo', nocompat, '--memory-root', rootB, 'version'], { env, encoding: 'utf8' })
  const verBObj = JSON.parse((verB.stdout || '').split(/\r?\n/).filter(Boolean).pop())
  assert.equal(verBObj.compatible, false, JSON.stringify(verBObj))
  assert.match(verBObj.compatErrors.join('；'), /compat\.json/)
})

// --memory-root：version 与写门读该根的 registry.json；文件不存在放行，损坏/缺键/schema 不符拒绝
test('P1-4 --memory-root：registry 实读四种情况（不存在放行 / schema 2 拒 / 缺键拒 / 损坏拒），拒时约束账零写入', { skip: canSpawn ? false : '当前环境没有可用的 python 命令' }, () => {
  assert.ok(REPO)
  const env = { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' }
  const bridgePy = path.join(PLUGIN_ROOT, 'python', 'tuner_bridge.py')
  const runVersion = (root) => {
    const r = spawnSync('python', [bridgePy, '--repo', REPO, '--memory-root', root, 'version'], { env, encoding: 'utf8' })
    assert.equal(r.status, 0, r.stderr)
    return JSON.parse(r.stdout.split(/\r?\n/).filter(Boolean).pop())
  }
  const runApply = (root, tag) => {
    const dataDir = path.join(tmpRoot, 'apply-data-' + tag)
    fs.mkdirSync(dataDir, { recursive: true })
    const r = spawnSync('python', [bridgePy, '--repo', REPO, '--data', dataDir, '--memory-root', root, 'apply'], {
      env, encoding: 'utf8',
      input: JSON.stringify({ key: 'MEM_TOKEN_TRIGGER', value: 15000, actor: 'round5-test' }),
    })
    const line = (r.stdout || '').split(/\r?\n/).filter(Boolean).pop()
    assert.ok(line, 'apply 应有 JSON 输出：' + (r.stderr || ''))
    const ledger = path.join(dataDir, 'constraints.jsonl')
    const wrote = fs.existsSync(ledger) && fs.statSync(ledger).size > 0
    return { obj: JSON.parse(line), wrote }
  }

  // 1) 文件不存在 = 全新安装，放行
  const emptyRoot = path.join(tmpRoot, 'root-empty')
  fs.mkdirSync(emptyRoot, { recursive: true })
  const okObj = runVersion(emptyRoot)
  assert.equal(okObj.compatible, true, JSON.stringify(okObj))
  assert.equal(okObj.compat.registrySchema, null)
  assert.deepEqual(okObj.compatErrors, [])

  const cases = [
    { tag: 'schema2', content: JSON.stringify({ schema: 2, stores: {} }), err: /registry schema/ },
    { tag: 'noschema', content: JSON.stringify({ stores: {} }), err: /读不出 schema/ },
    { tag: 'broken', content: '{"schema": 1, "stores": ', err: /registry/i },
  ]
  for (const tc of cases) {
    const root = path.join(tmpRoot, 'root-' + tc.tag)
    fs.mkdirSync(root, { recursive: true })
    fs.writeFileSync(path.join(root, 'registry.json'), tc.content)
    const obj = runVersion(root)
    assert.equal(obj.ok, true, tc.tag)
    assert.equal(obj.compatible, false, tc.tag + '：' + JSON.stringify(obj))
    assert.ok(obj.compatErrors.length >= 1, tc.tag + '：compatErrors 应非空')
    assert.match(obj.compatErrors.join('；'), tc.err, tc.tag)

    const { obj: appObj, wrote } = runApply(root, tc.tag)
    assert.equal(appObj.ok, false, tc.tag + '：apply 应被服务端拒绝')
    assert.match(appObj.error, /版本不兼容|registry/i, tc.tag)
    assert.equal(wrote, false, tc.tag + '：拒绝时约束账零写入')
  }
})

test('P1-4 --memory-root：runtime 缺 read_registry_schema 接口且登记表存在时拒绝（版本正常也不放行）', { skip: canSpawn ? false : '当前环境没有可用的 python 命令' }, () => {
  assert.ok(REPO)
  // fake repo：版本常量与契约一致，但 memory_stores 不提供 read_registry_schema
  const fake2 = path.join(tmpRoot, 'fake-repo-noiface')
  fs.rmSync(fake2, { recursive: true, force: true })
  buildFakeRepo(fake2, { runtimeVersion: _COMPAT_JSON.runtimeVersion, serviceVersion: _COMPAT_JSON.serviceVersion })
  const root = path.join(tmpRoot, 'root-noiface')
  fs.mkdirSync(root, { recursive: true })
  fs.writeFileSync(path.join(root, 'registry.json'), JSON.stringify({ schema: 1, stores: {} }))
  const dataDir = path.join(tmpRoot, 'noiface-data')
  fs.mkdirSync(dataDir, { recursive: true })
  const env = { ...process.env, CONVERGENCE_REPO: REPO, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' }
  const bridgePy = path.join(PLUGIN_ROOT, 'python', 'tuner_bridge.py')

  const ver = spawnSync('python', [bridgePy, '--repo', fake2, '--memory-root', root, 'version'], { env, encoding: 'utf8' })
  const verObj = JSON.parse((ver.stdout || '').split(/\r?\n/).filter(Boolean).pop())
  assert.equal(verObj.compatible, false, JSON.stringify(verObj))
  assert.match(verObj.compatErrors.join('；'), /read_registry_schema/)

  const app = spawnSync('python', [bridgePy, '--repo', fake2, '--data', dataDir, '--memory-root', root, 'apply'], {
    env, encoding: 'utf8',
    input: JSON.stringify({ key: 'MEM_TOKEN_TRIGGER', value: 15000, actor: 'round5-test' }),
  })
  const appObj = JSON.parse((app.stdout || '').split(/\r?\n/).filter(Boolean).pop())
  assert.equal(appObj.ok, false)
  const ledger = path.join(dataDir, 'constraints.jsonl')
  assert.equal(fs.existsSync(ledger) && fs.statSync(ledger).size > 0, false, '拒绝时约束账零写入')
})
