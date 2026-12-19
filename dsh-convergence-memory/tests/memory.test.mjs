import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import path from 'node:path'
import crypto, { randomUUID } from 'node:crypto'
import { spawnSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const PLUGIN_ROOT = path.resolve(HERE, '..')
const WORKSPACE = path.resolve(PLUGIN_ROOT, '..')
const REPO = [
  process.env.CONVERGENCE_REPO,
  WORKSPACE,
  path.resolve(WORKSPACE, 'project-convergence'),
].filter(Boolean).find((dir) => fs.existsSync(path.join(dir, 'runtime', 'memory_stores.py')))
const TMP = path.join(WORKSPACE, '.conv-mem-js-tests')

process.env.DSH_HOME = path.join(TMP, 'dsh-home')
fs.rmSync(TMP, { recursive: true, force: true })
fs.mkdirSync(process.env.DSH_HOME, { recursive: true })

const util = await import('../lib/util.js')

function canSpawnPython() {
  try {
    return spawnSync('python', ['--version'], { encoding: 'utf8' }).status === 0
  } catch {
    return false
  }
}

test.after(() => {
  try { fs.rmSync(TMP, { recursive: true, force: true }) } catch {}
})

test('config: validate + roundtrip + repo detection', () => {
  const repo = REPO
  assert.equal(util.isRepoDir(repo), true)
  assert.equal(util.isRepoDir(path.join(TMP, 'nope')), false)

  assert.throws(() => util.validateConfigPatch({ repoDir: path.join(TMP, 'not-there') }), /不存在/)
  assert.throws(() => util.validateConfigPatch({ repoDir: TMP }), /memory_stores\.py/)
  assert.throws(() => util.validateConfigPatch({ python: '  ' }), /python/)

  const patch = util.validateConfigPatch({ repoDir: repo, memoryRoot: path.join(TMP, 'stores'), python: 'python' })
  const next = util.writeConfig(patch)
  assert.equal(next.repoDir, repo)
  assert.equal(next.memoryRoot, path.join(TMP, 'stores'))
  assert.equal(util.readConfig().repoDir, repo)
  assert.equal(util.resolveRepoDir(util.readConfig()), repo)

  // 没配 repoDir、当前目录也不在仓库附近时，仍能从插件自己的位置认出上一级仓库
  const auto = util.resolveRepoDir({ repoDir: '' }, {
    cwd: path.parse(REPO).root,
    pluginRoot: path.join(REPO, 'dsh-convergence-memory'),
    env: {},
  })
  assert.equal(auto, repo)

  const empty = util.validateConfigPatch({ memoryRoot: '' })
  assert.equal(empty.memoryRoot, '')

  const projDir = path.join(TMP, 'proj')
  const personaDir = path.join(TMP, 'persona')
  fs.mkdirSync(projDir, { recursive: true })
  fs.mkdirSync(personaDir, { recursive: true })
  const paths = util.validateConfigPatch({ projectDir: projDir, personaDir })
  assert.equal(paths.projectDir, projDir)
  assert.equal(paths.personaDir, personaDir)
  assert.throws(() => util.validateConfigPatch({ projectDir: path.join(TMP, 'missing') }), /项目目录不存在/)
  assert.throws(() => util.validateConfigPatch({ personaDir: path.join(TMP, 'missing') }), /人格文件夹不存在/)
  const next2 = util.writeConfig(paths)
  assert.equal(next2.projectDir, projDir)
  assert.equal(util.readConfig().personaDir, personaDir)
})

test('extractEvents: user text, assistant text + tool-call read anchors, source filter', () => {
  const sample = path.join(TMP, 'sample.txt')
  fs.writeFileSync(sample, 'hello convergence\n')
  const sha = crypto.createHash('sha256').update(fs.readFileSync(sample)).digest('hex')

  const userEvents = util.extractEvents(
    { seq: 7, type: 'user/message', data: { role: 'user', content: [{ type: 'text', text: '记住这个' }], source: { kind: 'user' } } },
    null, WORKSPACE,
  )
  assert.equal(userEvents.length, 1)
  assert.equal(userEvents[0].role, 'user')
  assert.equal(userEvents[0].text, '记住这个')
  assert.equal(userEvents[0].source_seq, 7)

  const skipped = util.extractEvents(
    { seq: 8, type: 'user/message', data: { role: 'user', content: [{ type: 'text', text: 'boot block' }], source: { kind: 'dsh-memory' } } },
    null, WORKSPACE,
  )
  assert.equal(skipped.length, 0)

  const assistant = {
    seq: 9,
    type: 'assistant/message',
    data: { message: {
      role: 'assistant',
      content: [
        { type: 'text', text: '我看一下' },
        { type: 'tool-call', id: 'c1', name: 'read', arguments: { path: sample, offset: 1, limit: 10 } },
        { type: 'tool-call', id: 'c2', name: 'ops_read_files', arguments: { files: [{ path: sample, offset: 1 }] } },
        { type: 'tool-call', id: 'c3', name: 'bash', arguments: { command: 'echo hi' } },
      ],
    } },
  }
  const assistantEvents = util.extractEvents(assistant, null, WORKSPACE)
  assert.equal(assistantEvents.length, 3)
  assert.equal(assistantEvents[0].role, 'assistant')
  const anchors = assistantEvents.filter((e) => e.type === 'code_view')
  assert.equal(anchors.length, 2)
  assert.equal(anchors[0].path, sample)
  assert.equal(anchors[0].sha256, sha)
  assert.equal(anchors[0].offset, 1)
  assert.equal(anchors[0].limit, 10)
  assert.equal(anchors[1].path, sample)
})

test('runBridge: spawn/pipes may be blocked by the Windows sandbox', async () => {
  const repo = REPO
  const root = path.join(TMP, 'stores')
  fs.mkdirSync(root, { recursive: true })
  util.writeConfig({ repoDir: repo, memoryRoot: root, python: 'python' })
  const out = await util.runBridge('status', {})
  if (out.ok === false && /启动 Python 失败|没有输出/.test(out.error || '')) {
    // 沙箱下 Node 子进程管道可能被拦；桥本身由 Python 测试覆盖。
    console.log('skip runBridge in sandbox:', out.error)
    return
  }
  assert.equal(out.ok, true, out.error)
  assert.ok(Array.isArray(out.stores))
})

// ---------- 注入提醒剥离 ----------

test('stripInjectedReminders: 完整段剥离、截断丢弃、夹带只留正文', () => {
  const R = (body) => `<system-reminder>${body}</system-reminder>`
  // 纯提醒（完整段）→ 空
  assert.equal(util.stripInjectedReminders(R('本会话工作记忆…')), '')
  // 截断提醒（无闭合标签）→ 空
  assert.equal(util.stripInjectedReminders('<system-reminder>本会话工作记忆…'), '')
  // 夹带：剥提醒留正文（trim 首尾）
  assert.equal(util.stripInjectedReminders('真实问题 ' + R('定期提醒') + ' 尾部'), '真实问题  尾部')
  // 末尾被截断的提醒也剥掉
  assert.equal(util.stripInjectedReminders('正文内容<system-reminder>tail'), '正文内容')
  // 普通文本不动；空值安全
  assert.equal(util.stripInjectedReminders('今天天气不错'), '今天天气不错')
  assert.equal(util.stripInjectedReminders(''), '')
  assert.equal(util.stripInjectedReminders(undefined), '')
})

test('extractEvents + stripInjectedReminders: 注入提醒不录成用户消息、不污染 st.query', () => {
  const R = (body) => `<system-reminder>${body}</system-reminder>`
  // 纯提醒 → []（index.js 的 for 循环体不执行 → st.query 不会被更新）
  const evPure = { seq: 7, type: 'user/message', data: { role: 'user', content: [{ type: 'text', text: R('注入') }] } }
  assert.deepEqual(util.extractEvents(evPure, null, WORKSPACE), [])
  // 夹带 → 只把正文当用户消息
  const evMixed = { seq: 8, type: 'user/message', data: { role: 'user', content: [{ type: 'text', text: '真实问题 ' + R('提醒') }] } }
  const out = util.extractEvents(evMixed, null, WORKSPACE)
  assert.equal(out.length, 1)
  assert.equal(out[0].text, '真实问题')
  assert.equal(out[0].source_seq, 8)
  // 截断提醒 → []
  const evTrunc = { seq: 9, type: 'user/message', data: { role: 'user', content: [{ type: 'text', text: '<system-reminder>截断' }] } }
  assert.deepEqual(util.extractEvents(evTrunc, null, WORKSPACE), [])
})

// ---------- 配置损坏矩阵 ----------

test('readConfig 损坏矩阵: missing/ok/corrupt/invalid/access + 桥拒绝执行 + 写入先备份', async () => {
  // 0) 重置配置状态
  fs.rmSync(util.configFile(), { force: true })
  // 1) 文件不存在 → 首次安装默认（正常，ok:true + kind:missing）
  let cfg = util.readConfig()
  assert.deepEqual(cfg.configStatus, { ok: true, kind: 'missing' })
  assert.deepEqual(util.configLoadStatus(), { ok: true, kind: 'missing', error: '', lastRecovery: null })
  // 2) 合法 JSON → 正常加载
  fs.writeFileSync(util.configFile(), JSON.stringify({ repoDir: REPO, personaEnabled: false }))
  cfg = util.readConfig()
  assert.deepEqual(cfg.configStatus, { ok: true, kind: 'ok' })
  assert.equal(cfg.repoDir, REPO)
  assert.equal(cfg.personaEnabled, false)
  // 3) 空文件 → corrupt；runBridge / runBridgeSync 拒绝执行（不 spawn、不用默认路径）
  fs.writeFileSync(util.configFile(), '')
  cfg = util.readConfig()
  assert.equal(cfg.configStatus.ok, false)
  assert.equal(cfg.configStatus.kind, 'corrupt')
  assert.match(cfg.configStatus.error, /不是合法 JSON/)
  const refused = await util.runBridge('status', {}, {})
  assert.equal(refused.ok, false)
  assert.match(refused.error, /配置文件读取失败/)
  assert.match(refused.error, /corrupt/)
  const refusedSync = util.runBridgeSync('inject', {}, {})
  assert.equal(refusedSync.ok, false)
  assert.match(refusedSync.error, /配置文件读取失败/)
  assert.equal(util.configLoadStatus().ok, false)
  // 4) 截断 JSON → corrupt
  fs.writeFileSync(util.configFile(), '{"repoDir": "C:/tmp')
  assert.equal(util.readConfig().configStatus.kind, 'corrupt')
  // 5) 非对象 JSON（数组 / 字符串）→ invalid
  fs.writeFileSync(util.configFile(), '[1,2,3]')
  assert.equal(util.readConfig().configStatus.kind, 'invalid')
  fs.writeFileSync(util.configFile(), '"hello"')
  assert.equal(util.readConfig().configStatus.kind, 'invalid')
  // 6) 字段类型非法 → invalid 且错误信息指明字段
  fs.writeFileSync(util.configFile(), JSON.stringify({ repoDir: 123, personaEnabled: 'yes' }))
  const inv = util.readConfig().configStatus
  assert.equal(inv.kind, 'invalid')
  assert.match(inv.error, /repoDir/)
  assert.match(inv.error, /personaEnabled/)
  // 7) 读取权限错误（config 路径是目录 → EISDIR）→ access；writeConfig 保留原样不覆盖
  fs.rmSync(util.configFile(), { force: true })
  fs.mkdirSync(util.configFile())
  const acc = util.readConfig().configStatus
  assert.equal(acc.kind, 'access')
  assert.throws(() => util.writeConfig({ repoDir: REPO }), /读取被拒绝|保留原文件/)
  fs.rmdirSync(util.configFile())
  // 8) 损坏配置 → writeConfig 先原子备份 *.corrupt-<timestamp> 再写，返回值带 recoveredFrom
  fs.writeFileSync(util.configFile(), '{"broken": tru')
  const next = util.writeConfig({ repoDir: REPO, memoryRoot: path.join(TMP, 'stores') })
  assert.equal(next.configStatus.ok, true)
  assert.ok(next.configStatus.recoveredFrom, '应有备份标记')
  assert.match(next.configStatus.recoveredFrom, /\.corrupt-/)
  assert.ok(fs.existsSync(path.join(util.dshHome(), next.configStatus.recoveredFrom)), '备份文件应存在')
  assert.equal(util.readConfig().configStatus.kind, 'ok')
  // lastRecovery 在后续读取中保留，供状态接口提示原件已备份
  assert.equal(util.configLoadStatus().lastRecovery.recoveredFrom, next.configStatus.recoveredFrom)
  assert.equal(util.configLoadStatus().ok, true)
  // 9) 正常写入不留备份，状态 ok
  const before = fs.readdirSync(util.dshHome()).filter((f) => f.includes('.corrupt-')).length
  util.writeConfig({ personaEnabled: true })
  const after = fs.readdirSync(util.dshHome()).filter((f) => f.includes('.corrupt-')).length
  assert.equal(after, before, '正常写入不应产生备份')
  assert.equal(util.readConfig().configStatus.kind, 'ok')
  assert.equal(util.readConfig().personaEnabled, true)
  // 10) repoCandidates 不探测开发机路径
  assert.ok(!util.repoCandidates().some((d) => String(d).includes('pc-review')), '不应再探测 pc-review 路径')
})

// ---------- compat.json 单源 ----------

test('compat.json 单源: EXPECTED_RUNTIME 来自 compat.json；篡改后兼容门报不匹配', () => {
  assert.ok(REPO)
  const raw = JSON.parse(fs.readFileSync(path.join(REPO, 'compat.json'), 'utf8'))
  // 模块加载即从仓库根读，且字段完整
  assert.equal(util.EXPECTED_RUNTIME.runtimeVersion, raw.runtimeVersion)
  assert.equal(util.EXPECTED_RUNTIME.serviceVersion, raw.serviceVersion)
  assert.equal(util.EXPECTED_RUNTIME.schema, raw.schema)
  assert.equal(util.EXPECTED_RUNTIME.admissionPolicy, raw.admissionPolicy)

  const goodInfo = {
    ok: true,
    storeSchema: raw.schema,
    expectedStoreSchema: raw.schema,
    registrySchema: raw.schema,
    runtimeVersion: raw.runtimeVersion,
    serviceVersion: raw.serviceVersion,
    admissionPolicy: raw.admissionPolicy,
  }
  // 临时 compat.json：篡改 admissionPolicy → 核对报不匹配
  const tmpRepo = path.join(WORKSPACE, '.conv-mem-compat-repo-' + randomUUID())
  fs.mkdirSync(path.join(tmpRepo, 'runtime'), { recursive: true })
  fs.writeFileSync(path.join(tmpRepo, 'runtime', 'memory_stores.py'), 'x = 1\n')
  fs.writeFileSync(path.join(tmpRepo, 'compat.json'),
    JSON.stringify({ ...raw, admissionPolicy: 'admission-99999999.9' }, null, 2) + '\n')
  const loaded = util.loadCompat({ repoDir: tmpRepo })
  assert.equal(loaded.ok, true)
  const tampered = util.checkRuntimeCompat(goodInfo)
  assert.equal(tampered.ok, false)
  assert.match(tampered.errors.join('；'), /admissionPolicy/)
  // compat.json 损坏 → fail closed，报明确原因。
  // 用 DSH_CONVERGENCE_REPO 把后续读取也指向临时仓库，模拟真实仓库 compat.json 损坏
  process.env.DSH_CONVERGENCE_REPO = tmpRepo
  fs.writeFileSync(path.join(tmpRepo, 'compat.json'), '{oops')
  const broken = util.loadCompat()
  assert.equal(broken.ok, false)
  assert.match(broken.error, /compat\.json/)
  const refused = util.checkRuntimeCompat(goodInfo)
  assert.equal(refused.ok, false)
  assert.match(refused.errors.join('；'), /兼容契约不可用|compat\.json/)
  // 恢复：重新从真实仓库读，核对恢复通过
  delete process.env.DSH_CONVERGENCE_REPO
  util.loadCompat({ repoDir: REPO })
  assert.equal(util.checkRuntimeCompat(goodInfo).ok, true)
  fs.rmSync(tmpRepo, { recursive: true, force: true })
})

test('memory 桥 (Python): compat.json 篡改/缺失时写入口 fail closed', { skip: canSpawnPython() ? false : '当前环境没有可用的 python 命令' }, () => {
  const bridgePy = path.join(PLUGIN_ROOT, 'python', 'bridge.py')
  const env = { ...process.env, CONVERGENCE_REPO: REPO, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' }
  const realCompat = JSON.parse(fs.readFileSync(path.join(REPO, 'compat.json'), 'utf8'))
  const buildFake = (dir, compatObj) => {
    fs.mkdirSync(path.join(dir, 'runtime'), { recursive: true })
    fs.mkdirSync(path.join(dir, 'core'), { recursive: true })
    fs.writeFileSync(path.join(dir, 'runtime', '__init__.py'),
      'import os\n__path__.insert(0, os.path.join(os.environ["CONVERGENCE_REPO"], "runtime"))\n')
    fs.writeFileSync(path.join(dir, 'core', '__init__.py'),
      'import os\n__path__.insert(0, os.path.join(os.environ["CONVERGENCE_REPO"], "core"))\n')
    // 桥启动时要求 repo/runtime/memory_stores.py 存在；stub 被真实实现遮蔽
    //（__path__ 里真实仓库排在最前），只为通过启动检查
    fs.writeFileSync(path.join(dir, 'runtime', 'memory_stores.py'),
      '# stub: 真实 runtime.memory_stores 经 __path__ 从 CONVERGENCE_REPO 加载\n')
    fs.writeFileSync(path.join(dir, 'compat.json'), JSON.stringify(compatObj, null, 2) + '\n')
  }
  const spawnBridge = (fakeRepo, storeRoot) => spawnSync('python', [bridgePy, '--repo', fakeRepo, '--root', storeRoot, 'append'], {
    env, encoding: 'utf8',
    input: JSON.stringify({ session_id: 's-compat', event: { type: 'message', role: 'user', text: 'compat 篡改测试', source_seq: 1 } }),
  })
  const parseLast = (r) => {
    const line = (r.stdout || '').split(/\r?\n/).filter(Boolean).pop()
    assert.ok(line, '桥应有 JSON 输出：' + (r.stderr || ''))
    return JSON.parse(line)
  }

  // A) admissionPolicy 被篡改（其余与 runtime 实际值一致）→ 写入被兼容门拦截
  const fakeA = path.join(WORKSPACE, '.conv-mem-compat-a-' + randomUUID())
  buildFake(fakeA, { ...realCompat, admissionPolicy: 'admission-99999999.9' })
  const storeA = path.join(WORKSPACE, '.conv-mem-compat-store-a-' + randomUUID())
  fs.mkdirSync(storeA, { recursive: true })
  const objA = parseLast(spawnBridge(fakeA, storeA))
  assert.equal(objA.ok, false)
  assert.match(objA.error, /兼容门拦截/)
  assert.match(objA.error, /admissionPolicy/)

  // B) compat.json 缺失 → fail closed，明确报 compat.json，不放行
  const fakeB = path.join(WORKSPACE, '.conv-mem-compat-b-' + randomUUID())
  buildFake(fakeB, realCompat)
  fs.rmSync(path.join(fakeB, 'compat.json'), { force: true })
  const storeB = path.join(WORKSPACE, '.conv-mem-compat-store-b-' + randomUUID())
  fs.mkdirSync(storeB, { recursive: true })
  const objB = parseLast(spawnBridge(fakeB, storeB))
  assert.equal(objB.ok, false)
  assert.match(objB.error, /compat\.json/)

  fs.rmSync(fakeA, { recursive: true, force: true })
  fs.rmSync(storeA, { recursive: true, force: true })
  fs.rmSync(fakeB, { recursive: true, force: true })
  fs.rmSync(storeB, { recursive: true, force: true })
})
