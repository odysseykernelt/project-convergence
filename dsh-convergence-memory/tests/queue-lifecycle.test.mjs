import test from 'node:test'
import assert from 'node:assert/strict'
import fs from 'node:fs'
import http from 'node:http'
import crypto from 'node:crypto'
import path from 'node:path'
import { register } from 'node:module'
import { pathToFileURL } from 'node:url'
import { fileURLToPath } from 'node:url'

const HERE = path.dirname(fileURLToPath(import.meta.url))
const PLUGIN_ROOT = path.resolve(HERE, '..')
const WORKSPACE = path.resolve(PLUGIN_ROOT, '..')
const TMP = path.join(WORKSPACE, '.conv-mem-queue-tests')
const UTIL_FILE_URL = pathToFileURL(path.join(PLUGIN_ROOT, 'lib', 'util.js')).href

process.env.DSH_HOME = path.join(TMP, 'dsh-home')
fs.rmSync(TMP, { recursive: true, force: true })
fs.mkdirSync(process.env.DSH_HOME, { recursive: true })

// extractEvents 注入桩：需要注入抛异常与空提取两种情形，因此走文件 shim；
// resolve 钩子只对 index.js 的 './util.js' 生效，测试进程直接 import util.js 时仍是真实实现。
const SHIM_PATH = path.join(TMP, 'util-shim.mjs')
fs.writeFileSync(SHIM_PATH, `import * as real from '${UTIL_FILE_URL}'
export * from '${UTIL_FILE_URL}'
export function extractEvents(event, message, cwd) {
  const g = globalThis.__CONV_TEST__
  if (g && g.throwExtract) throw new Error('extractEvents 测试注入异常')
  if (g && g.extractEmpty) return []
  return real.extractEvents(event, message, cwd)
}
`, 'utf8')

const STUB_HOOK = `export async function resolve(specifier, context, next) {
  if (specifier === '@deepseek-ai/dsh-tools') {
    return { url: 'data:text/javascript,' + encodeURIComponent('export const defineTool = (def) => def'), shortCircuit: true }
  }
  if (specifier === './util.js' && context.parentURL && context.parentURL.endsWith('/lib/index.js')) {
    return { url: ${JSON.stringify(pathToFileURL(SHIM_PATH).href)}, shortCircuit: true }
  }
  return next(specifier, context)
}`
register('data:text/javascript,' + encodeURIComponent(STUB_HOOK))

globalThis.__CONV_TEST__ = { throwExtract: false, extractEmpty: false }

const plugin = await import('../lib/index.js')
const util = await import('../lib/util.js')

test.after(() => {
  globalThis.__CONV_TEST__ = undefined
  try { fs.rmSync(TMP, { recursive: true, force: true }) } catch {}
})

// ---------- 测试工具 ----------

function makeBridge() {
  const calls = []
  const deferreds = []
  const mode = { type: 'ok', error: '' }
  const fn = async (command, payload) => {
    calls.push({ command, payload })
    if (command !== 'append') return { ok: true }
    if (fn.failNextAppends > 0) { fn.failNextAppends -= 1; return { ok: false, error: 'append 失败（测试桩）' } }
    if (mode.type === 'fail') return { ok: false, error: mode.error || 'append 失败（测试桩）' }
    if (mode.type === 'defer') {
      let resolve
      const promise = new Promise((r) => { resolve = r })
      deferreds.push({ resolve })
      return promise
    }
    return { ok: true }
  }
  fn.calls = calls
  fn.deferreds = deferreds
  fn.mode = mode
  fn.failNextAppends = 0
  fn.setMode = (m) => Object.assign(mode, m)
  fn.flushDeferreds = () => { const ds = deferreds.splice(0); for (const d of ds) d.resolve({ ok: true }) }
  fn.appendSeqs = () => calls.filter((c) => c.command === 'append').map((c) => c.payload.event.source_seq)
  return fn
}

function makeCtx() {
  const handlers = {}
  const warns = []
  return {
    handlers, warns,
    logger: { info() {}, warn: (...a) => warns.push(a.join(' ')) },
    on: (name, fn) => { handlers[name] = fn; return () => {} },
    inject() {},
  }
}

function makeAgent(id, sessionId) {
  return { id, session: { id: sessionId, header: { cwd: WORKSPACE } }, ctx: { inject() {} } }
}

function install(sessionId, bridge, extra = {}) {
  const ctx = makeCtx()
  plugin.resetDiagnostics()
  plugin.apply(ctx, { bridge, disposeTimeoutMs: extra.disposeTimeoutMs })
  const agent = makeAgent('agent-' + sessionId, sessionId)
  ctx.handlers['agent/created']({ agent })
  return { ctx, agent, handlers: ctx.handlers, warns: ctx.warns }
}

function userEvent(seq, text) {
  return { seq, type: 'user/message', data: { role: 'user', content: [{ type: 'text', text }], source: { kind: 'user' } } }
}

async function waitFor(cond, timeoutMs = 10000, step = 10) {
  // 默认 10s：全套件并行运行时 Windows 定时器延迟明显，留足余量以避免误报
  const start = Date.now()
  while (Date.now() - start < timeoutMs) {
    try { if (cond()) return true } catch {}
    await new Promise((r) => setTimeout(r, step))
  }
  return false
}

function recordFile(sessionId) {
  const h = crypto.createHash('sha256').update(String(sessionId)).digest('hex').slice(0, 16)
  return path.join(process.env.DSH_HOME, 'convergence-pending', h + '.json')
}

const sidLabelOf = (s) => crypto.createHash('sha256').update(s).digest('hex').slice(0, 10) + ':' + s.length
const settled = (sid) => {
  const p = plugin.queueInternals().PENDING.get(sid)
  return !!p && p.queue.length === 0 && !p.inflightItem && !p.timer
}

// ---------- 队列写入与淘汰 ----------

test('A-01: inflight 写入期间队列淘汰不波及 inflight，成功按 id 确认、dropped 计数准确', async () => {
  const sid = 'sess-a01'
  const bridge = makeBridge()
  bridge.setMode({ type: 'defer' })
  const { agent, handlers } = install(sid, bridge)
  const I = plugin.queueInternals()
  const send = (ev) => handlers['session/event'](agent.session, ev)

  send(userEvent(1, '第一条消息 A'))
  assert.equal(await waitFor(() => bridge.appendSeqs().length === 1), true, 'A 已开始写入')
  const p = I.PENDING.get(sid)
  assert.ok(p.inflightItem, 'A 已进入 inflight')
  assert.equal(p.inflightItem.ev.source_seq, 1)
  assert.equal(p.queue.length, 0)

  // A 未完成时连续 enqueue 501 条（source_seq 2..502）：队列只保留 500 条待写
  for (let i = 2; i <= 502; i++) send(userEvent(i, '第' + i + '条'))
  assert.equal(p.queue.length, 500)
  assert.equal(p.dropped, 1, '淘汰计数 = 1（队首 source_seq 2 被挤掉）')
  assert.equal(p.inflightItem.ev.source_seq, 1, '正在写的 A 不被淘汰')
  assert.deepEqual(I.checkQueueInvariants(), [], '不变量：queued 与 queue∪inflight 一致')
  assert.equal(p.queued.size, 501, 'queued = 500 待写 + 1 inflight')

  // 淘汰记入结构化诊断通道，只记 event 元数据不写正文；先断言以免环形缓冲被后续写入覆盖
  const droppedDiags = plugin.diagEntries().filter((d) => d.stage === 'append_dropped')
  assert.equal(droppedDiags.length, 1)
  assert.equal(droppedDiags[0].reason, 'queue_full')
  assert.equal(droppedDiags[0].count, 1)
  assert.equal(droppedDiags[0].ev, '2/message', '只记 event 元数据，不写正文')
  assert.ok(!JSON.stringify(plugin.diagEntries()).includes('第一条消息 A'), '诊断日志不含消息正文')

  // A 成功：只删 A，按 id 认领；B（seq 3，队首）不被误删
  const aItem = p.inflightItem
  bridge.deferreds[0].resolve({ ok: true })
  assert.equal(await waitFor(() => p.inflightItem && p.inflightItem !== aItem), true, '下一个 inflight 已开始')
  assert.equal(p.inflightItem.ev.source_seq, 3, 'A 成功后从队首取 B（seq 3），B 未被误删')
  assert.equal(I.SEEN.get(sid).has(aItem.key), true, 'A 的 key 进 SEEN')
  assert.equal(p.queued.has(aItem.key), false, 'A 的 key 从 queued 移除')
  assert.deepEqual(I.checkQueueInvariants(), [])

  // 放行剩余写入（先放行已在飞的 seq3，再让后续全部立即成功）
  bridge.setMode({ type: 'ok' })
  bridge.flushDeferreds()
  // Windows 定时器粒度 ~15ms，逐条 scheduleDrain(0) 排空 500 条需要数秒，放宽等待上限
  assert.equal(await waitFor(() => settled(sid), 20000), true, '队列全部排空')
  assert.equal(p.dropped, 1, 'dropped 计数不再变化')
  assert.equal(I.SEEN.get(sid).size, 501, 'SEEN = A + 500 条成功写入')
  assert.equal([...I.SEEN.get(sid)].some((k) => k.startsWith('2:message:user')), false, '被淘汰的 seq2 不在 SEEN')
  assert.deepEqual(I.checkQueueInvariants(), [])
})

test('A-01: append 失败按 id 放回队首重试，不改变其他事件位置/状态', async () => {
  const sid = 'sess-a01b'
  const bridge = makeBridge()
  bridge.failNextAppends = 1 // 第一次 append 失败
  const { agent, handlers } = install(sid, bridge)
  const I = plugin.queueInternals()
  for (let i = 1; i <= 3; i++) handlers['session/event'](agent.session, userEvent(i, '失败重试' + i))
  assert.equal(await waitFor(() => settled(sid)), true, '失败重试后全部写入')
  const seqs = bridge.appendSeqs()
  assert.deepEqual(seqs, [1, 1, 2, 3], 'seq1 失败后原样放回队首重试，seq2/seq3 位置不变')
  const failure = plugin.diagEntries().filter((d) => d.stage === 'append_failure')
  assert.equal(failure.length, 1)
  assert.equal(failure[0].retry, true, '失败可重试')
  assert.equal(plugin.queueInternals().SEEN.get(sid).size, 3)
  assert.deepEqual(I.checkQueueInvariants(), [])
})

// ---------- dispose 与恢复记录 ----------

test('A-02: dispose 走 DRAINING 排空 inflight+队列，写完才 CLOSED，DISPOSING 后拒新事件', async () => {
  const sid = 'sess-a02'
  const bridge = makeBridge()
  bridge.setMode({ type: 'defer' })
  const { agent, handlers } = install(sid, bridge)
  const I = plugin.queueInternals()
  for (let i = 1; i <= 10; i++) handlers['session/event'](agent.session, userEvent(i, '销毁测试' + i))
  assert.equal(await waitFor(() => bridge.appendSeqs().length === 1), true)
  const p = I.PENDING.get(sid)
  assert.equal(p.inflightItem.ev.source_seq, 1)
  assert.equal(p.queue.length, 9)

  const disposeRet = handlers['agent/disposed']({ agent })
  assert.ok(disposeRet && typeof disposeRet.then === 'function', 'agent/disposed 回调返回 Promise 供宿主等待')
  assert.equal(p.inflightItem.ev.source_seq, 1, 'dispose 保留 inflight')
  assert.equal(p.queue.length, 9, 'dispose 保留队列')

  // DISPOSING/DRAINING 后拒绝新事件：计数 + 可审计诊断，不入队
  handlers['session/event'](agent.session, userEvent(99, 'dispose 后的新事件'))
  assert.equal(await waitFor(() => plugin.diagEntries().some((d) => d.stage === 'capture_rejected' && d.reason === 'lifecycle_DRAINING')), true)
  assert.equal(p.droppedAfterDispose, 1, '新事件丢弃有计数')
  assert.equal(p.queue.length, 9, '新事件没有入队')

  // 排空：放行正在写的那条，剩余 9 条继续写完
  bridge.setMode({ type: 'ok' })
  bridge.flushDeferreds()
  await disposeRet
  assert.equal(I.PENDING.get(sid), undefined, '最后才删 PENDING')
  assert.equal(I.SESSIONS.get(sid), undefined, '最后才删 SESSIONS')
  assert.equal(I.SEEN.get(sid), undefined, '最后才删 SEEN')
  assert.equal(I.ACTIVE_AGENTS.get(agent), undefined, '最后才删 ACTIVE_AGENTS')
  assert.deepEqual(bridge.appendSeqs(), [1, 2, 3, 4, 5, 6, 7, 8, 9, 10], '10 条全部写入，无重复、无丢失')
  assert.ok(!fs.existsSync(recordFile(sid)), '全部写完不留可恢复记录')

  // CLOSED 之后事件处理不恢复：SESSIONS 已删除 → 拒绝并记录
  handlers['session/event'](agent.session, userEvent(100, 'dispose 完成后的事件'))
  assert.ok(plugin.diagEntries().some((d) => d.stage === 'capture_rejected' && d.reason === 'no_session_state'))
})

test('A-02: append 持续失败时 dispose 超时落盘可恢复记录，重启安装后找回且不重复', async () => {
  const sid = 'sess-a02b'
  const bridge = makeBridge()
  bridge.setMode({ type: 'fail', error: 'python append 不可用' })
  const { agent, handlers } = install(sid, bridge, { disposeTimeoutMs: 300 })
  for (let i = 1; i <= 10; i++) handlers['session/event'](agent.session, userEvent(i, '恢复测试' + i))
  assert.equal(await waitFor(() => bridge.appendSeqs().length >= 1), true, '至少尝试过一次写入')

  const I = plugin.queueInternals()
  const disposeRet = handlers['agent/disposed']({ agent })
  await disposeRet
  assert.equal(I.PENDING.get(sid), undefined, '超时后状态已拆干净')
  const file = recordFile(sid)
  assert.ok(fs.existsSync(file), '未写入事件已落盘为可恢复记录，不静默丢失')
  const rec = JSON.parse(fs.readFileSync(file, 'utf8'))
  assert.equal(rec.items.length, 10, '10 条全部在记录里')
  assert.deepEqual(rec.items.map((it) => it.ev.source_seq).sort((a, b) => a - b), [1, 2, 3, 4, 5, 6, 7, 8, 9, 10])
  assert.ok(plugin.diagEntries().some((d) => d.stage === 'pending_saved' && d.count === 10), '落盘有诊断记录')

  // 「重启」：同 sessionId 重新安装、桥可用 → 事件找回、数量正确、无重复、文件清理
  const bridge2 = makeBridge()
  const installed = install(sid, bridge2)
  assert.equal(await waitFor(() => settled(sid)), true, '恢复的事件全部写入')
  assert.deepEqual(bridge2.appendSeqs().sort((a, b) => a - b), [1, 2, 3, 4, 5, 6, 7, 8, 9, 10], '恢复写入 10 条，无重复')
  assert.ok(!fs.existsSync(file), '恢复后记录文件已删除')
  assert.ok(plugin.diagEntries().some((d) => d.stage === 'pending_recovered' && d.count === 10))
  assert.equal(plugin.queueInternals().SESSIONS.get(sid).agent, installed.agent, '重启后归属正确')
})

// ---------- 同 sessionId 重复注册 ----------

test('A-03: 宿主 1:1 契约下同 sessionId 重复注册暴露冲突，不静默覆盖', () => {
  const bridge = makeBridge()
  const ctx = makeCtx()
  plugin.resetDiagnostics()
  plugin.apply(ctx, { bridge })
  const sid = 'sess-a03'
  const a1 = makeAgent('ag-1', sid)
  const a2 = makeAgent('ag-2', sid)
  ctx.handlers['agent/created']({ agent: a1 })
  ctx.handlers['agent/created']({ agent: a2 })

  const I = plugin.queueInternals()
  assert.equal(I.SESSIONS.get(sid).agent, a1, '第一个 Agent 的状态未被覆盖')
  assert.equal(I.ACTIVE_AGENTS.get(a1).sessionId, sid)
  assert.equal(I.ACTIVE_AGENTS.get(a2), undefined, '第二个 Agent 未注册（暴露错误而非覆盖）')
  assert.ok(ctx.warns.some((w) => w.includes('1:1 契约冲突')), '冲突经 logger.warn 暴露')
  assert.ok(plugin.diagEntries().some((d) => d.stage === 'install_conflict'), '冲突进诊断通道')
})

// ---------- 捕获诊断 ----------

test('A-04: 捕获异常按阶段记录（attempt/rejected/error），日志不含正文', async () => {
  const sid = 'sess-a04'
  const bridge = makeBridge()
  const { agent, handlers } = install(sid, bridge)
  const I = plugin.queueInternals()
  plugin.resetDiagnostics()
  const send = (ev) => handlers['session/event'](agent.session, ev)

  // 1) extractEvents 抛异常 → capture_attempt + capture_error
  globalThis.__CONV_TEST__.throwExtract = true
  send(userEvent(1, 'BODY-SENTINEL-A 异常场景正文'))
  globalThis.__CONV_TEST__.throwExtract = false
  let d = plugin.diagEntries()
  assert.ok(d.some((x) => x.stage === 'capture_attempt'))
  const cerr1 = d.filter((x) => x.stage === 'capture_error')
  assert.equal(cerr1.length, 1)
  assert.ok(cerr1[0].error.startsWith('Error:'), '错误类型可见：' + cerr1[0].error)
  assert.equal(cerr1[0].sid, sidLabelOf(sid), 'capture_error 带sessionId 安全标识')

  // 2) SESSIONS 不存在 → capture_rejected(no_session_state)
  const st = I.SESSIONS.get(sid)
  I.SESSIONS.delete(sid)
  send(userEvent(2, 'BODY-SENTINEL-B'))
  assert.ok(plugin.diagEntries().some((x) => x.stage === 'capture_rejected' && x.reason === 'no_session_state'))
  I.SESSIONS.set(sid, st)

  // 3) SEEN 不存在 → capture_rejected(no_seen_state)
  const seen = I.SEEN.get(sid)
  I.SEEN.delete(sid)
  send(userEvent(3, 'BODY-SENTINEL-C'))
  assert.ok(plugin.diagEntries().some((x) => x.stage === 'capture_rejected' && x.reason === 'no_seen_state'))
  I.SEEN.set(sid, seen)

  // 4) enqueueAppend 抛异常（SEEN 项无 has 方法）→ capture_error（TypeError）
  I.SEEN.set(sid, {})
  send(userEvent(4, 'BODY-SENTINEL-D'))
  I.SEEN.set(sid, new Set())
  const cerrs = plugin.diagEntries().filter((x) => x.stage === 'capture_error')
  assert.equal(cerrs.length, 2, 'extractEvents 异常与 enqueue 异常各记一条 capture_error')
  assert.ok(cerrs.some((x) => x.error.startsWith('TypeError:')))

  // 5) 空 extractEvents（纯 system-reminder 消息）→ 不更新 query、不 enqueue、不触发 append
  st.query = ''
  const pendingCount = () => {
    const p = I.PENDING.get(sid)
    return p ? p.queue.length + (p.inflightItem ? 1 : 0) : 0
  }
  const before = { pending: pendingCount(), appends: bridge.appendSeqs().length }
  globalThis.__CONV_TEST__.extractEmpty = true
  send(userEvent(5, 'QUERY-SENTINEL 纯提醒消息'))
  globalThis.__CONV_TEST__.extractEmpty = false
  assert.equal(st.query, '', '空提取不更新 query')
  assert.equal(pendingCount(), before.pending, '空提取不 enqueue')
  assert.equal(bridge.appendSeqs().length, before.appends, '空提取不触发 append')
  assert.equal(plugin.diagEntries().filter((x) => x.stage === 'capture_error').length, 2, '空提取是正常路径，不记 error')

  // 6) 诊断日志不含任何消息正文标记
  const dump = JSON.stringify(plugin.diagEntries())
  for (const s of ['BODY-SENTINEL-A', 'BODY-SENTINEL-B', 'BODY-SENTINEL-C', 'BODY-SENTINEL-D', 'QUERY-SENTINEL']) {
    assert.ok(!dump.includes(s), '诊断日志不含正文: ' + s)
  }
})

// ---------- /state 返回 configStatus ----------

function makeServer(handler) {
  return new Promise((resolve) => {
    const server = http.createServer(handler)
    server.listen(0, '127.0.0.1', () => resolve(server))
  })
}

async function request(server, routePath, headers = {}) {
  const port = server.address().port
  const res = await fetch(`http://127.0.0.1:${port}${routePath}`, {
    method: 'GET',
    headers: { 'content-type': 'application/json', 'sec-fetch-site': 'same-origin', ...headers },
  })
  const text = await res.text()
  let json = null
  try { json = JSON.parse(text) } catch {}
  return { status: res.status, json, text }
}

test('A-05: /state 返回 configStatus；配置损坏时 ok=false 且响应不含绝对路径', async () => {
  const bridge = makeBridge()
  // status 桩使用与其他用例一致的响应形状，含故意放置的绝对路径以验证脱敏
  const origAppend = bridge
  bridge.setMode({ type: 'ok' })
  const stateBridge = async (command, payload) => {
    await origAppend(command, payload)
    if (command === 'status') {
      return {
        ok: true,
        root: path.join(TMP, 'stores'),
        repoDir: WORKSPACE,
        dataRoot: path.join(TMP, 'data'),
        strictMode: true,
        stores: [{ id: 'proj-1', kind: 'project', name: 'proj', cwd_bindings: [TMP], previous_names: ['old'] }],
      }
    }
    return { ok: true }
  }
  // 损坏配置：config 文件写入非法 JSON（readConfig 会标记 ok:false 且拒绝静默回退）
  fs.writeFileSync(util.configFile(), '{ this is not json', 'utf8')
  const token = util.ensureHttpToken()
  const server = await makeServer(plugin.createHandler('state', { bridge: stateBridge }))
  try {
    const anon = await request(server, plugin.ROUTES.state)
    assert.equal(anon.status, 403, '匿名 GET 仍应 403')

    const r = await request(server, plugin.ROUTES.state, { 'x-convergence-token': token })
    assert.equal(r.status, 200)
    assert.equal(r.json.ok, true)
    assert.ok(r.json.configStatus, '/state 响应带 configStatus 字段')
    assert.equal(r.json.configStatus.ok, false, '配置损坏 → configStatus.ok === false')
    assert.equal(r.json.configStatus.kind, 'corrupt')
    assert.ok(r.json.configStatus.error.includes('不是合法 JSON'), '损坏原因可见（不含路径）')

    // 响应不含绝对路径：已知敏感路径 + Windows 盘符样式通配
    for (const needle of [TMP, WORKSPACE, process.env.DSH_HOME, 'convergence-http-token']) {
      assert.ok(!r.text.includes(needle), '200 响应不应包含 ' + needle)
    }
    assert.ok(!/[A-Za-z]:\\/.test(r.text), '响应不含 Windows 绝对路径样式')
  } finally {
    await new Promise((resolve) => server.close(resolve))
    // 清掉损坏配置，避免影响后续测试对 config 的默认假设
    try { fs.rmSync(util.configFile(), { force: true }) } catch {}
  }
})
