/**
 * dsh-convergence-memory — 每个 DSH 会话一个工作记忆库；
 * 按工作目录绑定可重命名、多 Agent 共享的项目记忆库。
 */
import fs from 'node:fs'
import path from 'node:path'
import crypto from 'node:crypto'
import { defineTool } from '@deepseek-ai/dsh-tools'
import {
  configFile, defaultMemoryRoot, dshHome, configLoadStatus,
  readConfig, validateConfigPatch, writeConfig, runBridge, runBridgeSync,
  extractEvents, ensureHttpToken, guardHttp, checkSameOrigin, checkRuntimeCompat,
} from './util.js'
import { TUNER_ROUTES, createTunerHandler } from './tuner.js'

export const name = 'dsh-convergence-memory'
export const inject = ['webServer']
export * from './util.js'

const CTX_NAME = 'dsh-convergence-memory'
// 宿主契约（已核对本机 DSH app.asar 内核代码，依据见 installAgent / disposeAgent 注释）：
// Agent 与 Session 是 1:1 —— 宿主用 ctx.agents.create({ sessionId, ... }) 按 sessionId 建 Agent，
// 内部 agents 表以 sessionId 为键，且同一 sessionId 已有存活 Agent 时会被拒绝
//（"An Agent already live under the requested id in this process is refused"）；
// 子 Agent 也有自己的 session（meta.parentSession / origin: 'subagent'）。
// 因此下面三张 sessionId 键表与 ACTIVE_AGENTS 一一对应是安全的；
// 若未来宿主放宽为多 Agent 共用 Session，必须先拆 AgentState/SessionState 再启用。
const ACTIVE_AGENTS = new Map() // agent -> state
const SESSIONS = new Map() // sessionId -> state（1:1 约束下与 ACTIVE_AGENTS 一一对应）
const SEEN = new Map() // sessionId -> Set(去重键)，只记录已持久写入成功的
const PENDING = new Map() // sessionId -> 捕获队列状态，见 getPending

// ---------- 结构化诊断通道 ----------
// 捕获/写入各阶段的结构化日志：只记安全标识（sessionId 哈希、event 元数据），
// 不写消息正文或原始事件内容（诊断通道约束；dispose 的可恢复记录文件是数据文件，不受此限）。
const DIAG_LIMIT = 500
const DIAGNOSTICS = []

function sidLabel(sessionId) {
  const s = String(sessionId || '')
  return s ? crypto.createHash('sha256').update(s).digest('hex').slice(0, 10) + ':' + s.length : ''
}

function evLabel(ev) {
  if (!ev || typeof ev !== 'object') return ''
  const seq = ev.source_seq !== undefined ? ev.source_seq : ev.seq
  return `${seq ?? ''}/${ev.type || ''}`
}

function diag(stage, st, ev, extra = {}) {
  try {
    const entry = { t: Date.now(), stage, sid: sidLabel(st && st.sessionId), ev: evLabel(ev) }
    if (extra.reason) entry.reason = String(extra.reason).slice(0, 80)
    if (extra.error) entry.error = String(extra.error).slice(0, 120)
    if (extra.retry !== undefined) entry.retry = extra.retry === true
    if (extra.count !== undefined) entry.count = extra.count
    DIAGNOSTICS.push(entry)
    if (DIAGNOSTICS.length > DIAG_LIMIT) DIAGNOSTICS.splice(0, DIAGNOSTICS.length - DIAG_LIMIT)
  } catch {}
}

/** 诊断通道只读视图（测试/诊断可查）：返回最近条目的副本。 */
export function diagEntries() {
  return DIAGNOSTICS.slice()
}

/** 清空诊断通道（测试隔离用）。 */
export function resetDiagnostics() {
  DIAGNOSTICS.length = 0
}

/**
 * 测试/诊断入口：暴露内部表、不变量检查与 dispose 常量。
 * 只增导出，不破坏既有导出；表引用是只读约定，测试可删表项模拟「SESSIONS/SEEN 不存在」。
 */
export function queueInternals() {
  return {
    ACTIVE_AGENTS, SESSIONS, SEEN, PENDING,
    checkQueueInvariants,
    DISPOSE_DRAIN_TIMEOUT_MS,
    DIAGNOSTICS,
  }
}

const KIND_LABELS = { project: '项目记忆', session: '本次对话记忆', persona: '人格记忆' }

function kindLabel(kind) {
  return KIND_LABELS[kind] || kind || '记忆'
}

function toolText(value) {
  if (!value || value.ok === false) return '失败：' + ((value && value.error) || '未知错误')
  if (value.stores) {
    const lines = value.stores.map((s) => `- ${kindLabel(s.kind)}「${s.name}」${s.kind === 'project' && s.cwd_bindings && s.cwd_bindings.length ? '（绑定 ' + s.cwd_bindings.join('、') + '）' : ''}${s.previous_names && s.previous_names.length ? '（旧名：' + s.previous_names.join('/') + '）' : ''}`)
    return lines.join('\n') || '（还没有记忆库）'
  }
  if (value.renamed) {
    return `已把「${value.previous_name}」改名为「${value.name}」。名字变了，内容不变，同目录的 Agent 还是共用同一个库。`
  }
  if (value.hits) {
    const lines = value.hits.map((h, i) => `${i + 1}. ${h.content}`)
    return lines.join('\n') || '（没有找到相关记忆）'
  }
  if (Array.isArray(value.notes)) {
    const lines = value.notes.map((n, i) => `${i + 1}. ${typeof n === 'string' ? n : (n.line || n.text || n.summary || JSON.stringify(n))}`)
    return lines.join('\n') || '（没有匹配的长期笔记）'
  }
  if (Array.isArray(value.derived)) {
    const lines = value.derived.map((d, i) => {
      const c = typeof d === 'string' ? d : String(d.content || d.summary || d.text || '')
      const st = typeof d === 'object' && (d.status || d.origin) ? `（${d.status || d.origin}，不进默认召回）` : ''
      return `${i + 1}. ${c}${st}`
    })
    return '以下是派生/待审记忆（低信任，不进入默认召回，可在设置页批准）：\n' + (lines.join('\n') || '（没有派生记忆）')
  }
  if (typeof value.text === 'string' && value.text.trim()) return value.text
  if (value.proposal) {
    const p = value.proposal
    return `已提交核心记忆修改申请（${p.id || ''}，等待用户在设置面板确认后生效）${p.reason ? '：' + p.reason : ''}`
  }
  if (value.L3) {
    const l3 = value.L3
    const lines = []
    if (l3.identity) lines.push('- 身份: ' + l3.identity)
    if (l3.tone) lines.push('- 语气: ' + l3.tone)
    for (const f of (l3.facts || [])) lines.push('- 事实: ' + f)
    for (const r of (l3.rules || [])) lines.push('- 规则: ' + r)
    return lines.join('\n') || '（核心记忆还是空的）'
  }
  if (Array.isArray(value.proposals)) {
    const lines = value.proposals.map((p) => `- [${p.id}] ${p.status} ${p.reason || ''}`)
    return lines.join('\n') || '（还没有核心记忆修改申请）'
  }
  if (value.entry) {
    const e = value.entry
    if (e.status === 'candidate') {
      return `已记为候选记忆（等待确认后才进入默认召回）：「${String(e.content || '').slice(0, 200)}」`
    }
    if (e.status === 'rejected') return `已驳回这条项目记忆（${e.id || ''}）`
    return `已记到项目记忆：「${String(e.content || '').slice(0, 200)}」`
  }
  if (Array.isArray(value.entries)) {
    const lines = value.entries.map((e) => `- [${e.id}] ${String(e.content || '').slice(0, 200)}`)
    return lines.join('\n') || '（没有候选记忆）'
  }
  if (value.imported || value.files) {
    return `已导入人格记忆：合并了 ${(value.files || []).length} 个文件，共 ${value.chars || 0} 字。`
  }
  return JSON.stringify(value, null, 2).slice(0, 6000)
}

function makeMemoryTool(getState, opts = {}) {
  const bridge = opts.bridge || runBridge
  return defineTool({
    name: 'memory_store',
    description: '管理记忆库。status 看当前对话和项目记忆；list 列出所有记忆库；rename 给项目记忆库改名（只改名字不改内容）；remember 往项目记忆里记一条（Agent 写入先成为候选，用户确认后才进入默认召回，之后可用 recall 召回）；recall 从项目记忆里按关键词召回长期记忆；read 读项目记忆的核心内容与长期笔记（可带 query 过滤），笔记还能用 notes 按条目检索、用 memory_annotate 批注；notes 检索长期笔记条目；derived 看派生/待审记忆（低信任，不进默认召回，需用户在设置页批准）；candidates 看候选记忆；l3_get 看核心记忆（每次固定注入的既有事实）；l3_propose 申请修改核心记忆（只提交提案，用户在设置面板确认后生效）；l3_proposals 看自己提过的核心记忆申请；timeline 用 memory_timeline 工具按月/关键词浏览。候选与提案的批准/驳回由用户在设置面板里操作，Agent 不能直接改。人格文件在设置面板「记忆调节」里导入。',
    parameters: {
      action: { type: 'string', enum: ['status', 'list', 'rename', 'remember', 'recall', 'read', 'notes', 'derived', 'candidates', 'l3_get', 'l3_propose', 'l3_proposals'], required: true, description: '要做的操作' },
      name: { type: 'string', description: 'rename 时的新名字' },
      content: { type: 'string', description: 'remember 时的内容' },
      keywords: { type: 'string', description: 'remember 时的关键词，空格或逗号分隔' },
      topic: { type: 'string', description: 'remember 时的话题/线程名' },
      evidence_text: { type: 'string', description: 'remember 时的用户原话摘录（逐字来自本会话用户消息）。服务端会核对 L0 里的真实用户消息，核对通过才会把这条自动记为可信来源；编造或改写的会留在候选里等用户确认。' },
      request_id: { type: 'string', description: 'remember / l3_propose 时的幂等请求 id（重试同一请求不会重复写入）' },
      id: { type: 'string', description: '（保留，不再用于 approve/reject）' },
      query: { type: 'string', description: 'recall / read / notes 的查询词' },
      part: { type: 'string', description: 'notes 时的笔记部分（如 note / importante）' },
      limit: { type: 'integer', description: 'recall / notes 返回条数，默认 5' },
      fields: { type: 'object', description: 'l3_propose 时申请的完整新值：可用键 identity(字符串) / tone(字符串) / rules(字符串数组) / facts(字符串数组)，只传要改的键' },
      reason: { type: 'string', description: 'l3_propose 时的申请理由' },
    },
    output: {
      schema: { type: 'object', additionalProperties: false, properties: {
        ok: { type: 'boolean', required: true },
        text: { type: 'string', required: true },
      } },
      render: (_args, value) => [{ type: 'text', text: value.text }],
    },
    async execute(args, exec) {
      const st = getState(exec.agent)
      const action = args && args.action
      let out
      if (action === 'status') out = await bridge('status', { session_id: st.sessionId })
      else if (action === 'list') out = await bridge('status', {})
      else if (action === 'rename') {
        const gate = await checkCompatGate(opts)
        if (!gate.ok) return { ok: false, text: gate.error }
        if (missingProjectStore(st)) return { ok: false, text: NO_STORE_ERROR }
        out = await bridge('rename', { session_id: st.sessionId, store_id: st.projectId, name: args.name || '' })
      } else if (action === 'remember') {
        const gate = await checkCompatGate(opts)
        if (!gate.ok) return { ok: false, text: gate.error }
        if (missingProjectStore(st)) return { ok: false, text: NO_STORE_ERROR }
        out = await bridge('remember', {
          session_id: st.sessionId, store_id: st.projectId, content: args.content || '',
          keywords: args.keywords || '', topic: args.topic || '', author: 'agent',
          evidence_text: args.evidence_text || '',
          request_id: args.request_id || '',
        })
        if (out && out.ok !== false) scheduleRefresh(st)
      } else if (action === 'candidates') {
        out = await bridge('candidates', { session_id: st.sessionId })
      } else if (action === 'l3_get') {
        out = await bridge('l3_get', { session_id: st.sessionId })
      } else if (action === 'l3_propose') {
        const gate = await checkCompatGate(opts)
        if (!gate.ok) return { ok: false, text: gate.error }
        const fields = (args.fields && typeof args.fields === 'object' && !Array.isArray(args.fields)) ? args.fields : {}
        out = await bridge('l3_propose', {
          session_id: st.sessionId, fields, reason: args.reason || '', author: 'agent',
          request_id: args.request_id || '',
        })
      } else if (action === 'l3_proposals') {
        out = await bridge('l3_proposals', { session_id: st.sessionId })
      } else if (action === 'recall') {
        out = await bridge('recall', { session_id: st.sessionId, query: args.query || '', limit: args.limit || 5 })
      } else if (action === 'read') {
        out = await bridge('read', { session_id: st.sessionId, query: args.query || '' })
      } else if (action === 'notes') {
        const { payload } = scopePayload(st)
        out = await bridge('notes', { ...payload, query: args.query || '', part: args.part || '', limit: args.limit || 5 })
      } else if (action === 'derived') {
        const { payload } = scopePayload(st)
        out = await bridge('derived_list', { ...payload })
      } else {
        out = { ok: false, error: '未知 action：' + String(action) }
      }
      return { ok: !(out && out.ok === false), text: toolText(out) }
    },
  })
}

// ---------- L1.5 活动线索 + 跨库关键词搜索工具 ----------

function makeActivityTool(getState, opts = {}) {
  const bridge = opts.bridge || runBridge
  return defineTool({
    name: 'memory_activity',
    description: '读或更新「近期活动线索」(L1.5)——这是折叠后仍持续可见的进行中话题/事项，写进注入的【近期活动线索】段。不传更新字段就是读；写可以传：summary（新的进行中摘要，非空覆盖）、key_quotes（新增原话，逐字保留，只留最近 3 条）、open_items（新增未完成事项，去重留 8 条）、closed（已做完的事项，从 open_items 移除）。summary 和 open_items 里的「今天/昨天/明天」等相对时间会按 date（默认今天）换成绝对日期；key_quotes 保持原话不动。所有字段过密钥脱敏。长期记忆用 memory_store 的 remember，不要拿它当长期记忆。',
    parameters: {
      summary: { type: 'string', description: '进行中话题的一句话摘要；非空时覆盖旧的 summary' },
      key_quotes: { type: 'array', items: { type: 'string' }, description: '要保留的原话（逐字），去重后只留最近 3 条' },
      open_items: { type: 'array', items: { type: 'string' }, description: '还没做完的事项，去重后最多留 8 条' },
      closed: { type: 'array', items: { type: 'string' }, description: '已经做完/不再需要的事项，从 open_items 里移除' },
      date: { type: 'string', description: '相对时间换算的基准日期 YYYY-MM-DD（默认今天，北京时间）' },
    },
    output: {
      schema: { type: 'object', additionalProperties: false, properties: {
        ok: { type: 'boolean', required: true },
        text: { type: 'string', required: true },
      } },
      render: (_args, value) => [{ type: 'text', text: value.text }],
    },
    async execute(args, exec) {
      const st = getState(exec.agent)
      const a = args && typeof args === 'object' ? args : {}
      const payload = { session_id: st.sessionId, project_store_id: st.projectId || '' }
      for (const k of ['summary', 'key_quotes', 'open_items', 'closed', 'date']) {
        if (a[k] !== undefined) payload[k] = a[k]
      }
      const out = await bridge('activity', payload)
      if (out && out.ok !== false && out.saved) scheduleRefresh(st)
      return { ok: !(out && out.ok === false), text: activityToolText(out) }
    },
  })
}

function activityToolText(out) {
  if (!out || out.ok === false) return '活动线索读取失败：' + String((out && out.error) || '未知错误')
  const act = (out && out.activity) || {}
  const lines = ['活动线索（' + (out.scope === 'project' ? '项目' : '会话') + '：' + String(out.store || '') + '）：']
  lines.push('- 进行中：' + (act.summary || '（空）'))
  const quotes = Array.isArray(act.key_quotes) ? act.key_quotes : []
  const items = Array.isArray(act.open_items) ? act.open_items : []
  for (const q of quotes.slice(0, 3)) lines.push('- 原话：' + String(q))
  for (const t of items.slice(0, 8)) lines.push('- 未完成：' + String(t))
  if (out.saved) lines.push('已保存，下一次注入生效。')
  return lines.join('\n')
}

function searchToolText(out) {
  if (!out || out.ok === false) return '搜索失败：' + String((out && out.error) || '未知错误')
  const hits = Array.isArray(out.hits) ? out.hits : []
  if (!hits.length) {
    const near = Array.isArray(out.nearby) ? out.nearby : []
    let text = (out.hint || '没有命中。') + '\n'
    for (const n of near) text += '- ' + String(n) + '\n'
    return text.trim()
  }
  const lines = [`搜索「${out.query}」命中 ${out.total} 条（显示 ${hits.length} 条）：`]
  for (const h of hits) {
    const sid = h.session_id ? ' 会话 ' + h.session_id : ''
    lines.push(`- [${h.date || '无日期'} ${h.time || ''}] ${h.store || ''}${sid} · ${h.role || ''} · ${h.field || ''}\n  ${String(h.snippet || '').replace(/\n/g, ' ')}`)
  }
  return lines.join('\n')
}

function makeSearchTool(getState, opts = {}) {
  const bridge = opts.bridge || runBridge
  return defineTool({
    name: 'memory_search',
    description: '跨库搜索记忆（只读）：在当前项目记忆库和绑定到本项目的会话工作记忆（包括别的会话）里按关键词找原文。search scope：all（默认，项目库+绑定会话）/ project（只项目库）/ session（只当前会话）；query 按空格拆成多个词，全部命中才算（大小写不敏感的子串）。可带 start/end（YYYY-MM 或 YYYY-MM-DD，按北京时间）过滤时间。结果返回库名、会话、日期、角色、字段（L1 原文 / L2 长期 / L3 核心 / L1.5 活动线索）和上下文片段，按时间倒序。没命中时会给出内容最接近的几条联想线索，那是线索不是原文。',
    parameters: {
      query: { type: 'string', required: true, description: '要搜的关键词，空格分隔多个词（全部命中）' },
      scope: { type: 'string', enum: ['all', 'project', 'session'], description: '搜索范围：all 项目库+绑定会话（默认），project 只项目库，session 只当前会话' },
      limit: { type: 'integer', description: '返回条数，默认 10，最大 30' },
      start: { type: 'string', description: '起始时间：YYYY-MM 或 YYYY-MM-DD' },
      end: { type: 'string', description: '结束时间：YYYY-MM 或 YYYY-MM-DD' },
    },
    output: {
      schema: { type: 'object', additionalProperties: false, properties: {
        ok: { type: 'boolean', required: true },
        text: { type: 'string', required: true },
      } },
      render: (_args, value) => [{ type: 'text', text: value.text }],
    },
    async execute(args, exec) {
      const st = getState(exec.agent)
      const a = args && typeof args === 'object' ? args : {}
      const out = await bridge('search', {
        session_id: st.sessionId, project_store_id: st.projectId || '',
        query: a.query || '', scope: a.scope || 'all', limit: a.limit || 10,
        start: a.start || '', end: a.end || '',
      })
      return { ok: !(out && out.ok === false), text: searchToolText(out) }
    },
  })
}

// ---------- 六个记录工具（memory_note / memory_summary / memory_notebook / 三个锚提案）----------

const ANCHOR_LABELS = { preface: '前言', profile: '画像', rules: '行为规则' }

const RECORD_TOOL_DEFS = [
  { id: 'note', name: 'memory_note', argKeys: ['text', 'date', 'slot'], fallback: (s) => `往${s}记忆的时间线里追加一条一句话随手记录（按日期+时段归档；是追加一条新记录，不会覆盖同一时段的旧记录）。之后可用 memory_timeline 按时间浏览。` },
  { id: 'summary', name: 'memory_summary', argKeys: ['content', 'keywords', 'topic'], fallback: (s) => `把一段对话或工作内容记成带关键词的小结，存进${s}记忆（可用 memory_store 的 recall 按关键词召回）。` },
  { id: 'notebook', name: 'memory_notebook', argKeys: ['content', 'summary', 'keywords', 'type', 'source', 'citation', 'pinned'], fallback: (s) => `把值得长期保留的知识记入${s}记忆的长期笔记本（append-only，带摘要/关键词/类型/来源/引用；可用 memory_store 的 notes 检索、memory_annotate 批注）。` },
  { id: 'preface', name: 'memory_anchor_preface', argKeys: ['content', 'reason'], fallback: (s) => `提议修改${s}人格锚的「前言」部分，只提交提案，等用户在设置面板批准后生效。` },
  { id: 'profile', name: 'memory_anchor_profile', argKeys: ['content', 'reason'], fallback: (s) => `提议修改${s}人格锚的「画像」部分，只提交提案，等用户在设置面板批准后生效。` },
  { id: 'rules', name: 'memory_anchor_rules', argKeys: ['content', 'reason'], fallback: (s) => `提议修改${s}人格锚的「行为规则」，只提交提案，等用户在设置面板批准后生效。` },
]

const RECORD_TOOL_PARAMS = {
  note: {
    text: { type: 'string', required: true, description: '要记下的那句话' },
  },
  summary: {
    content: { type: 'string', required: true, description: '要记成小结的内容' },
    keywords: { type: 'string', description: '关键词，空格或逗号分隔' },
    topic: { type: 'string', description: '话题/线程名' },
  },
  notebook: {
    content: { type: 'string', required: true, description: '要长期保留的知识正文' },
    summary: { type: 'string', description: '一句话摘要' },
    keywords: { type: 'string', description: '关键词，空格或逗号分隔' },
    type: { type: 'string', description: '笔记类型（如 fact / howto / reference）' },
    source: { type: 'string', description: '来源说明（文档/网址/对话）' },
    citation: { type: 'string', description: '精确引用出处' },
    pinned: { type: 'boolean', description: '置顶这条笔记（true 时常驻目录头部）' },
  },
  preface: {
    content: { type: 'string', required: true, description: '提议的新「前言」内容' },
    reason: { type: 'string', description: '为什么要改' },
  },
  profile: {
    content: { type: 'string', required: true, description: '提议的新「画像」内容' },
    reason: { type: 'string', description: '为什么要改' },
  },
  rules: {
    content: { type: 'string', required: true, description: '提议的新「行为规则」' },
    reason: { type: 'string', description: '为什么要改' },
  },
}

function currentScope() {
  const cfg = readConfig()
  return { cfg, scope: (cfg.personaEnabled === true && cfg.personaId) ? 'persona' : 'project' }
}

/** 按 scope 组装 store_id / persona_id 载荷（两个键都带，另一侧为空串）；不给服务端"默认选第一个"的机会。 */
function scopePayload(st, cfg) {
  const c = cfg || readConfig()
  const scope = (c.personaEnabled === true && c.personaId) ? 'persona' : 'project'
  const payload = {
    scope,
    persona_id: scope === 'persona' ? (c.personaId || '') : '',
    store_id: scope === 'project' ? (st.projectId || '') : '',
  }
  return { scope, payload }
}

/** 项目 scope 下缺 store_id：明确报错，不落盘。 */
const NO_STORE_ERROR = '当前会话还没绑定项目记忆库；请在设置面板「记忆调节」里保存项目文件夹后再试。'
function missingProjectStore(st) {
  return !st || !st.projectId
}

/** 写入结果若是派生/候选/待审（低信任），文案必须说清"不进默认召回、需设置页批准"。 */
function trustNotice(out) {
  const entry = (out && out.entry) || {}
  const status = String(out?.status || entry.status || '').toLowerCase()
  const origin = String(entry.origin || '').toLowerCase()
  if (status === 'candidate') return '已保存为候选记忆（低信任，不进入默认召回，需在设置页批准后才会被召回）'
  if (status === 'derived' || origin === 'derived') return '已保存为低信任派生记忆（不进入默认召回，需在设置页批准）'
  if (status === 'pending') return '已保存为待审记录（不进入默认召回，需在设置页批准）'
  return ''
}

function recordText(tool, out, args) {
  if (!out || out.ok === false) return '失败：' + ((out && out.error) || '未知错误')
  const notice = trustNotice(out)
  if (tool === 'note') {
    const e = out.entry || {}
    if (e.line) return `已记下这一条：${e.line}`
    return `已记下这一条（${e.date || ''} ${e.slot || ''}）：${String((args && args.text) || '').slice(0, 60)}`
  }
  if (tool === 'summary') {
    const e = out.entry || {}
    if (notice) return `${notice}：「${String(e.content || '').slice(0, 200)}」`
    return `已记作小结（${e.id || ''}），可用 memory_store 的 recall 召回`
  }
  if (tool === 'notebook') {
    const e = out.entry || {}
    if (notice) return `${notice}：「${String(e.summary || '').slice(0, 200)}」`
    return `已记到长期笔记（${e.summary || ''}），可用 memory_store 的 notes 检索${e.pinned ? '，已置顶' : ''}`
  }
  const label = ANCHOR_LABELS[tool] || tool
  return `已提交〈${label}〉修改提案（${(out.proposal || {}).id || ''}），等用户在设置面板批准后生效`
}

function makeRecordTools(state, opts = {}) {
  const bridge = opts.bridge || runBridge
  const bridgeSync = opts.bridgeSync || runBridgeSync
  const { cfg, scope } = currentScope()
  // 安装时同步取一次当前 scope 的提示词渲染结果（短超时；失败用内置默认文案）
  let byId = {}
  try {
    const payload = { scope }
    if (scope === 'persona') payload.persona_id = cfg.personaId || ''
    else payload.store_id = state.projectId || ''
    const res = bridgeSync('tool_prompts', payload, { timeoutMs: 2000 })
    if (res && res.ok !== false && Array.isArray(res.tools)) {
      for (const t of res.tools) byId[t.id] = t
    }
  } catch {}
  state.toolPrompts = { scope, byId }
  state.toolScope = scope
  const scopeLabel = scope === 'persona' ? '人格' : '项目'
  const tools = []
  for (const def of RECORD_TOOL_DEFS) {
    const tpl = byId[def.id]
    // 用户在设置面板关掉的工具不注册
    if (tpl && tpl.enabled === false) continue
    const description = (tpl && typeof tpl.rendered === 'string' && tpl.rendered.trim())
      ? tpl.rendered
      : def.fallback(scopeLabel)
    const tool = defineTool({
      name: def.name,
      description,
      parameters: RECORD_TOOL_PARAMS[def.id],
      output: {
        schema: { type: 'object', additionalProperties: false, properties: {
          ok: { type: 'boolean', required: true },
          text: { type: 'string', required: true },
        } },
        render: (_args, value) => [{ type: 'text', text: value.text }],
      },
      async execute(args, exec) {
        const gate = await checkCompatGate(opts)
        if (!gate.ok) return { ok: false, text: gate.error }
        const st = ACTIVE_AGENTS.get(exec && exec.agent) || state
        const { scope: scope2, payload } = scopePayload(st)
        if (scope2 === 'project' && missingProjectStore(st)) return { ok: false, text: NO_STORE_ERROR }
        // 运行期在设置面板关掉的工具不执行（已注册的旧工具要等新会话才从工具列表消失，这里至少挡住执行）
        const promptNow = (state.toolPrompts && state.toolPrompts.scope === scope2) ? (state.toolPrompts.byId || {})[def.id] : null
        if (promptNow && promptNow.enabled === false) {
          return { ok: false, text: `工具 ${def.name} 已在设置面板关闭；重新打开并开一个新会话后再用。` }
        }
        payload.tool = def.id
        payload.session_id = st.sessionId
        for (const key of def.argKeys) {
          if (args && args[key] !== undefined && args[key] !== null) payload[key] = args[key]
        }
        const out = await bridge('record', payload, opts)
        if (out && out.ok !== false) scheduleRefresh(st)
        return { ok: !(out && out.ok === false), text: recordText(def.id, out, args) }
      },
    })
    tools.push(tool)
  }
  state.recordTools = tools
  return tools
}

// ---------- 只读时间线 + 笔记批注 ----------

function makeTimelineTool(opts = {}) {
  const bridge = opts.bridge || runBridge
  return defineTool({
    name: 'memory_timeline',
    description: '只读时间线：skeleton 看整卷的月份骨架（哪个月有哪些日行）；month 看某个月的逐日明细；search 按关键词/日期范围搜时间线条目。只读，不写任何记忆。',
    parameters: {
      action: { type: 'string', enum: ['skeleton', 'month', 'search'], required: true, description: '要做的操作' },
      month: { type: 'string', description: 'month 时的月份，格式 YYYY-MM（留空看最近）' },
      query: { type: 'string', description: 'search 时的关键词' },
      start: { type: 'string', description: 'search 的开始日期 YYYY-MM-DD' },
      end: { type: 'string', description: 'search 的结束日期 YYYY-MM-DD' },
      limit: { type: 'integer', description: 'search 返回条数，默认 20' },
    },
    output: {
      schema: { type: 'object', additionalProperties: false, properties: {
        ok: { type: 'boolean', required: true },
        text: { type: 'string', required: true },
      } },
      render: (_args, value) => [{ type: 'text', text: value.text }],
    },
    async execute(args, exec) {
      const st = ACTIVE_AGENTS.get(exec && exec.agent)
      if (!st) return { ok: false, text: '这个 agent 还没登记记忆库' }
      const { payload } = scopePayload(st)
      const action = args && args.action
      let out
      if (action === 'skeleton') out = await bridge('timeline_skeleton', payload)
      else if (action === 'month') out = await bridge('timeline_month', { ...payload, month: args.month || '' })
      else if (action === 'search') out = await bridge('timeline_search', {
        ...payload, query: args.query || '', start: args.start || '', end: args.end || '', limit: args.limit || 20,
      })
      else out = { ok: false, error: '未知 action：' + String(action) }
      return { ok: !(out && out.ok === false), text: toolText(out) }
    },
  })
}

function makeAnnotateTool(opts = {}) {
  const bridge = opts.bridge || runBridge
  return defineTool({
    name: 'memory_annotate',
    description: '给长期笔记的某一条加批注（不改动原文）：用 notes/read 拿到行号或引用后，把补充说明写成批注。',
    parameters: {
      line_no: { type: 'integer', description: '要批注的笔记行号（来自 notes/read 返回）' },
      ref: { type: 'string', description: '或用条目引用（id/锚点）定位要批注的条目' },
      text: { type: 'string', required: true, description: '批注内容' },
    },
    output: {
      schema: { type: 'object', additionalProperties: false, properties: {
        ok: { type: 'boolean', required: true },
        text: { type: 'string', required: true },
      } },
      render: (_args, value) => [{ type: 'text', text: value.text }],
    },
    async execute(args, exec) {
      const gate = await checkCompatGate(opts)
      if (!gate.ok) return { ok: false, text: gate.error }
      const st = ACTIVE_AGENTS.get(exec && exec.agent)
      if (!st) return { ok: false, text: '这个 agent 还没登记记忆库' }
      const { scope, payload } = scopePayload(st)
      if (scope === 'project' && missingProjectStore(st)) return { ok: false, text: NO_STORE_ERROR }
      if (!args || (!args.line_no && !args.ref)) return { ok: false, text: '需要 line_no（笔记行号）或 ref（条目引用）之一来定位要批注的条目' }
      const payload2 = { ...payload }
      if (args.line_no !== undefined && args.line_no !== null) payload2.line_no = args.line_no
      if (args.ref) payload2.ref = args.ref
      payload2.text = args.text || ''
      const out = await bridge('annotate', payload2, opts)
      return { ok: !(out && out.ok === false), text: (out && out.ok !== false) ? `已把批注加到这条笔记上：${String(args.text || '').slice(0, 120)}` : '失败：' + ((out && out.error) || '未知错误') }
    },
  })
}

/** 面板保存/恢复提示词后刷新缓存，并尽量同步已注册工具的 description。 */
async function refreshPrompts(state, opts = {}) {
  const bridge = opts.bridge || runBridge
  const { cfg, scope } = currentScope()
  try {
    const payload = { scope }
    if (scope === 'persona') payload.persona_id = cfg.personaId || ''
    else payload.store_id = state.projectId || ''
    const res = await bridge('tool_prompts', payload, opts)
    if (!(res && res.ok !== false && Array.isArray(res.tools))) return
    const byId = {}
    for (const t of res.tools) byId[t.id] = t
    state.toolPrompts = { scope, byId }
    state.toolScope = scope
    const scopeLabel = scope === 'persona' ? '人格' : '项目'
    for (const tool of (state.recordTools || [])) {
      const def = RECORD_TOOL_DEFS.find((d) => d.name === tool.name)
      if (!def) continue
      const tpl = byId[def.id]
      const next = (tpl && typeof tpl.rendered === 'string' && tpl.rendered.trim())
        ? tpl.rendered
        : def.fallback(scopeLabel)
      try {
        if (next && typeof tool.description === 'string') tool.description = next
      } catch {}
    }
  } catch {}
}

export function personaInjectOpts(cfg) {
  return {
    include_persona: cfg.personaEnabled === true && cfg.personaId !== '',
    persona_id: cfg.personaEnabled === true ? (cfg.personaId || '') : '',
    // 长期笔记摘要是注入的一部分；设置里显式关掉才不带
    include_notes: cfg.notesInjectionEnabled !== false,
    // 注入里对话双方的称呼；空字符串交给运行时回退到「用户/助手」
    user_label: cfg.userLabel || '',
    assistant_label: cfg.assistantLabel || '',
  }
}

let COMPAT = { ok: true, errors: [], runtimeVersion: '', serviceVersion: '', storeSchema: null, expectedStoreSchema: null, registrySchema: null, admissionPolicy: '', checkedAt: '' }
// 短 TTL 的成功结果缓存，按 bridge 函数分开（避免测试用的 mock bridge 互相干扰）；失败结果不缓存。
const COMPAT_TTL_MS = 10_000
const COMPAT_CACHE = new Map() // bridge fn -> { result, at }

/** 写入口统一兼容性检查：核对 runtime / schema / 准入策略版本，不匹配则拒绝写。opts.force 跳过缓存。 */
async function checkCompatGate(opts = {}) {
  const bridge = opts.bridge || runBridge
  const now = Date.now()
  const cached = COMPAT_CACHE.get(bridge)
  if (!opts.force && cached && cached.ok && now - cached.at < COMPAT_TTL_MS) return { ok: true, compat: cached.result }
  let info
  try {
    info = await bridge('version', {}, opts)
  } catch (err) {
    info = { ok: false, error: err && err.message ? err.message : String(err) }
  }
  const c = checkRuntimeCompat(info)
  COMPAT = c
  if (!c.ok) {
    COMPAT_CACHE.set(bridge, { ok: false, result: c, at: now })
    return { ok: false, error: '记忆运行时版本不兼容，已拒绝写入：' + c.errors.join('；') + '。请升级 dsh-convergence-memory 插件或 project-convergence runtime 后重试。' }
  }
  COMPAT_CACHE.set(bridge, { ok: true, result: c, at: now })
  return { ok: true, compat: c }
}

function refreshInjection(state) {
  if (state.refreshing) return
  state.refreshing = true
  const cfg = readConfig()
  const payload = { session_id: state.sessionId, query: state.query || '', ...personaInjectOpts(cfg) }
  // 已绑定项目库时显式带上：项目改绑后无需等桥端会话状态更新，注入立即切到新库
  if (state.projectId) payload.project_store_id = state.projectId
  const injectBridge = state.bridge || runBridge
  injectBridge('inject', payload)
    .then((res) => {
      if (res && res.ok && typeof (res.text ?? res.result) === 'string') state.injection = res.text ?? res.result
    })
    .catch(() => {})
    .finally(() => { state.refreshing = false })
}

function scheduleRefresh(state) {
  if (state.lifecycle && state.lifecycle !== 'ACTIVE') return // dispose 已开始，不再刷新注入
  if (state.refreshTimer) return
  state.refreshTimer = setTimeout(() => {
    state.refreshTimer = null
    refreshInjection(state)
  }, 250)
  if (state.refreshTimer.unref) state.refreshTimer.unref()
}

export function installAgent(agent, ctx, opts = {}) {
  try {
    if (ACTIVE_AGENTS.has(agent)) return
    const bridge = opts.bridge || runBridge
    const head = agent.session && agent.session.header ? agent.session.header : {}
    const cwd = head.cwd || process.cwd()
    const sessionId = agent.session && agent.session.id ? agent.session.id : String(agent.id || '')
    // 宿主 1:1 契约下同一 sessionId 不应有第二个存活 Agent；若出现则让冲突可见
    //（报错 + 诊断，由 installAgent 外层 catch 记录 warn），不静默覆盖第一个 Agent 的状态。
    const existing = SESSIONS.get(sessionId)
    if (existing && existing.agent !== agent && existing.lifecycle !== 'CLOSED') {
      diag('install_conflict', { sessionId }, null, { reason: 'session_already_owned' })
      throw new Error(`sessionId 已被另一个 Agent 注册（A-03 宿主 1:1 契约冲突），拒绝覆盖安装：${String(sessionId).slice(0, 8)}…`)
    }
    const state = {
      agent, sessionId, cwd, projectId: '', ready: false, injection: '', refreshing: false, refreshTimer: null,
      query: '',
      lifecycle: 'ACTIVE', // 生命周期：ACTIVE → DISPOSING → DRAINING → CLOSED
      bridge, // 队列写入统一走 st.bridge（opts.bridge 可注入测试桩；未传则用全局 runBridge）
      disposeTimeoutMs: opts.disposeTimeoutMs, // 排空等待上限；不传用默认常量（测试可注入缩短等待）
    }
    ACTIVE_AGENTS.set(agent, state)
    SESSIONS.set(sessionId, state)
    SEEN.set(sessionId, new Set())
    recoverPendingRecord(state) // 找回上次 dispose 没写完的事件（先于 ensure，恢复不入新事件流）

    // 1) 确保会话库 + 项目库存在；准备第一次注入。
    const cfg0 = readConfig()
    bridge('ensure', {
      session_id: sessionId, agent_id: String(agent.id || ''), cwd, title: '',
      // 人格库默认不自动创建；只有显式打开开关且未指定已有 personaId 时才建默认人格库
      create_persona: cfg0.personaEnabled === true && !cfg0.personaId,
    })
      .then((res) => {
        if (res && res.ok) {
          state.projectId = res.project && res.project.id ? res.project.id : ''
          state.ready = true
          refreshInjection(state)
          // 记录工具的描述可能在 ensure 前以空 projectId 生成；拿到真实 store 后刷新一遍
          refreshPrompts(state, opts).catch(() => {})
        }
      })
      .catch(() => {})

    // 2) prompt context：会话工作记忆 + 共享项目库摘要（同步取缓存，首次未就绪时用短超时同步桥回退）。
    agent.ctx.inject(['systemPrompt'], (promptCtx) => {
      promptCtx.systemPrompt.context({
        name: CTX_NAME,
        order: 650,
        interpolate: false,
        text: () => {
          try {
            if (state.injection) return state.injection
            const cfg = readConfig()
            const payload = { session_id: sessionId, query: state.query || '', ...personaInjectOpts(cfg) }
            if (state.projectId) payload.project_store_id = state.projectId
            const res = runBridgeSync('inject', payload, { timeoutMs: 2000 })
            const text = res && (res.text ?? res.result)
            if (res && res.ok && typeof text === 'string') {
              state.injection = text
              return text
            }
            return ''
          } catch {
            return ''
          }
        },
      })
    })

    // 3) 记忆工具：查看/重命名/检索/记项目记忆；再加六个记录工具（面板关掉的不注册）、时间线与批注。
    agent.ctx.inject(['tools'], (toolCtx) => {
      toolCtx.tools.register(makeMemoryTool((a) => ACTIVE_AGENTS.get(a) || state, opts))
      toolCtx.tools.register(makeSearchTool((a) => ACTIVE_AGENTS.get(a) || state, opts))
      toolCtx.tools.register(makeActivityTool((a) => ACTIVE_AGENTS.get(a) || state, opts))
      for (const tool of makeRecordTools(state, opts)) toolCtx.tools.register(tool)
      toolCtx.tools.register(makeTimelineTool(opts))
      toolCtx.tools.register(makeAnnotateTool(opts))
    })
  } catch (err) {
    try { ctx.logger && ctx.logger.warn && ctx.logger.warn('[dsh-convergence-memory] 安装 agent 失败：' + (err && err.message ? err.message : err)) } catch {}
  }
}

function eventKey(ev) {
  const off = ev.offset !== undefined ? `:${ev.offset}:${ev.limit !== undefined ? ev.limit : ''}` : ''
  return `${ev.source_seq}:${ev.type}:${ev.role || ev.path || ''}${off}:${ev.tool || ''}`
}

function getPending(sessionId) {
  let p = PENDING.get(sessionId)
  if (!p) {
    // inflightItem：已从队列取出、正在写的那条（与待写队列分开，淘汰只碰 queue）；
    // closed：dispose 已收尾，迟到的写回调/定时器不再驱动任何状态。
    p = { queue: [], queued: new Set(), inflightItem: null, lastOkSeq: 0, lastError: '', attempts: 0, timer: null, dropped: 0, droppedAfterDispose: 0, closed: false }
    PENDING.set(sessionId, p)
  }
  return p
}

let APPEND_ITEM_SEQ = 0 // 每个入队条目的唯一 id：成功/失败回调按 id 精确匹配，不做无条件 shift

function enqueueAppend(st, ev) {
  const seen = SEEN.get(st.sessionId)
  const p = getPending(st.sessionId)
  const key = ev.source_seq !== undefined ? eventKey(ev) : null
  if (key && (seen.has(key) || p.queued.has(key))) return
  if (key) p.queued.add(key)
  const item = { id: ++APPEND_ITEM_SEQ, key, ev }
  p.queue.push(item)
  const MAX_QUEUE = 500
  while (p.queue.length > MAX_QUEUE) {
    // inflight 已移出 queue，淘汰只会丢弃还没开始写的事件，不影响正在写的那条
    const dropped = p.queue.shift()
    if (dropped.key) p.queued.delete(dropped.key)
    p.dropped += 1
    diag('append_dropped', st, dropped.ev, { reason: 'queue_full', count: p.dropped })
  }
  drainAppend(st)
}

/** 内部不变量：queued 必须恰好等于 queue ∪ inflight 的非空 key 集合；返回问题列表（空 = 无问题）。 */
function checkQueueInvariants() {
  const problems = []
  for (const [sid, p] of PENDING.entries()) {
    const live = new Set()
    for (const it of p.queue) if (it.key) live.add(it.key)
    if (p.inflightItem && p.inflightItem.key) live.add(p.inflightItem.key)
    if (live.size !== p.queued.size || [...live].some((k) => !p.queued.has(k))) {
      problems.push({ sessionId: sid, kind: 'queued_mismatch', live: live.size, queued: p.queued.size })
    }
    if (p.inflightItem && p.queue.some((it) => it.id === p.inflightItem.id)) {
      problems.push({ sessionId: sid, kind: 'inflight_duplicated_in_queue', id: p.inflightItem.id })
    }
  }
  return problems
}

function drainAppend(st) {
  const p = PENDING.get(st.sessionId)
  if (!p || p.closed || p.inflightItem || p.timer) return
  const item = p.queue.shift() // 从待写队列取出 → 成为 inflight；成功/失败都按 id 匹配这条，不影响其他事件
  if (!item) return
  p.inflightItem = item
  diag('append_pending', st, item.ev, {})
  const bridge = st.bridge || runBridge
  bridge('append', { session_id: st.sessionId, event: item.ev })
    .then((res) => {
      if (p.closed) {
        // dispose 已收尾：这条在可恢复记录里被标为 uncertain；若写入实际已成功，从记录里摘掉，避免恢复时重复
        p.inflightItem = null
        if (res && res.ok !== false) {
          diag('append_success', st, item.ev, { reason: 'after_dispose' })
          removePendingRecordItem(st.sessionId, item.id)
        }
        return
      }
      if (p.inflightItem !== item) return
      p.inflightItem = null
      if (res && res.ok !== false) {
        if (item.key) {
          p.queued.delete(item.key)
          const seen = SEEN.get(st.sessionId)
          if (seen) seen.add(item.key)
        }
        if (item.ev && item.ev.source_seq !== undefined && item.ev.source_seq > p.lastOkSeq) p.lastOkSeq = item.ev.source_seq
        p.lastError = ''
        p.attempts = 0
        diag('append_success', st, item.ev, {})
        scheduleRefresh(st)
        if (p.queue.length) scheduleDrain(st, 0)
      } else {
        p.lastError = (res && res.error) || 'append 未确认成功'
        p.attempts += 1
        diag('append_failure', st, item.ev, { error: p.lastError, retry: p.attempts < DRAIN_MAX_ATTEMPTS })
        // 失败放回队首按既有重试策略处理，不改变其他事件的位置/状态；不加入 SEEN，后续同一事件还能再进来。
        p.queue.unshift(item)
        if (p.attempts >= DRAIN_MAX_ATTEMPTS) {
          // 长期失败：移到队尾等待下次事件触发再试，记录错误可见。
          p.queue.push(p.queue.shift())
          p.attempts = 0
          scheduleDrain(st, 5000)
        } else {
          scheduleDrain(st, Math.min(DRAIN_RETRY_MAX_MS, DRAIN_RETRY_BASE_MS * Math.pow(2, p.attempts)))
        }
      }
    })
    .catch((err) => {
      if (p.closed) { p.inflightItem = null; return }
      if (p.inflightItem !== item) return
      p.inflightItem = null
      p.lastError = err && err.message ? err.message : String(err)
      p.attempts += 1
      diag('append_failure', st, item.ev, { error: p.lastError, retry: p.attempts < DRAIN_MAX_ATTEMPTS })
      p.queue.unshift(item)
      if (p.attempts >= DRAIN_MAX_ATTEMPTS) { p.queue.push(p.queue.shift()); p.attempts = 0; scheduleDrain(st, 5000) }
      else scheduleDrain(st, Math.min(DRAIN_RETRY_MAX_MS, DRAIN_RETRY_BASE_MS * Math.pow(2, p.attempts)))
    })
}

const DRAIN_MAX_ATTEMPTS = 8
const DRAIN_RETRY_BASE_MS = 250
const DRAIN_RETRY_MAX_MS = 30000

function scheduleDrain(st, delay) {
  const p = PENDING.get(st.sessionId)
  if (!p || p.closed || p.timer) return
  p.timer = setTimeout(() => {
    p.timer = null
    if (!p.closed) drainAppend(st) // p 是捕获的引用：dispose 删表后 closed 仍为真，不会复活写入
  }, delay)
  if (p.timer.unref) p.timer.unref()
}

// ---------- dispose 排空与可恢复记录 ----------
// dispose 排空等待上限：给 Python 桥把已入队事件写完留 8 秒；超过就把未写入事件落盘为可恢复
// 记录（installAgent 时找回），不静默丢失。可用 installAgent opts.disposeTimeoutMs 注入缩短（测试用）。
const DISPOSE_DRAIN_TIMEOUT_MS = 8000

function pendingRecordFile(sessionId) {
  // 文件名用 sessionId 哈希：目录可枚举但不暴露明文会话标识
  const h = crypto.createHash('sha256').update(String(sessionId || '')).digest('hex').slice(0, 16)
  return path.join(dshHome(), 'convergence-pending', h + '.json')
}

/** 把没写进去的事件落盘为可恢复记录（数据文件，事件内容必须完整才能恢复；与诊断通道不写正文的约束区分）。 */
function savePendingRecord(st, items) {
  try {
    const file = pendingRecordFile(st.sessionId)
    fs.mkdirSync(path.dirname(file), { recursive: true })
    fs.writeFileSync(file, JSON.stringify({
      session_id: st.sessionId,
      cwd: st.cwd,
      saved_at: new Date().toISOString(),
      // uncertain: true = dispose 收尾时这条还在写、结果未知；恢复可能重复写入，尽力在迟到成功回调里摘除
      items: items.map((it) => ({ id: it.id, key: it.key, ev: it.ev, uncertain: it.uncertain === true })),
    }), 'utf8')
    diag('pending_saved', st, null, { count: items.length })
  } catch (err) {
    diag('pending_save_error', st, null, { error: err && err.message ? err.message : String(err) })
  }
}

/** 迟到的写入在 dispose 收尾后实际已成功：从可恢复记录里摘掉这条，避免「重启恢复」时重复写入。 */
function removePendingRecordItem(sessionId, itemId) {
  try {
    const file = pendingRecordFile(sessionId)
    const rec = JSON.parse(fs.readFileSync(file, 'utf8'))
    const rest = (Array.isArray(rec.items) ? rec.items : []).filter((it) => it.id !== itemId)
    if (!rest.length) fs.rmSync(file, { force: true })
    else fs.writeFileSync(file, JSON.stringify({ ...rec, items: rest }), 'utf8')
  } catch {}
}

/** 安装时找回上次 dispose 没写完的事件：重新入队（走 SEEN/queued 去重防重复），找回后删记录文件。 */
function recoverPendingRecord(st) {
  let rec = null
  try {
    rec = JSON.parse(fs.readFileSync(pendingRecordFile(st.sessionId), 'utf8'))
  } catch { return }
  try {
    fs.rmSync(pendingRecordFile(st.sessionId), { force: true })
    const items = Array.isArray(rec.items) ? rec.items : []
    for (const it of items) {
      if (it && it.ev && typeof it.ev === 'object') enqueueAppend(st, it.ev)
    }
    if (items.length) diag('pending_recovered', st, null, { count: items.length })
  } catch (err) {
    diag('pending_recover_error', st, null, { error: err && err.message ? err.message : String(err) })
  }
}

/**
 * dispose 不直接删状态，显式走 ACTIVE → DISPOSING → DRAINING → CLOSED：
 * DISPOSING 起拒绝新事件（计数 + 诊断）；DRAINING 保留 inflight、继续排空队列，
 * 等待上限 DISPOSE_DRAIN_TIMEOUT_MS（可用 st.disposeTimeoutMs 注入）；超时把未写入事件
 * 落盘为可恢复记录并记入诊断；最后才删 Session/Agent 状态。
 * 宿主 1:1 契约（见文件头注释，已按本机 app.asar 核实）：同一 sessionId 没有别的存活 Agent，
 * 拆表安全；防御性断言——真发现同 sessionId 还有活跃 Agent 时只摘本 Agent，不动 Session 级状态。
 * 本函数不 reject（内部处理异常），可作为 agent/disposed 回调的返回值交给宿主等待。
 */
async function disposeAgent(st) {
  try {
    if (st.lifecycle !== 'ACTIVE') return // 幂等：重复 dispose 不再走一遍
    st.lifecycle = 'DISPOSING'
    if (st.refreshTimer) { clearTimeout(st.refreshTimer); st.refreshTimer = null }
    st.lifecycle = 'DRAINING'
    const p = PENDING.get(st.sessionId)
    if (p) {
      if (p.timer) { clearTimeout(p.timer); p.timer = null } // 重试退避不等到点了，立即继续排空
      drainAppend(st) // 没有 inflight 且队列非空时立即开写；否则让当前写入继续
      const timeout = st.disposeTimeoutMs > 0 ? st.disposeTimeoutMs : DISPOSE_DRAIN_TIMEOUT_MS
      const deadline = Date.now() + timeout
      while (!p.closed && (p.inflightItem || p.queue.length) && Date.now() < deadline) {
        await new Promise((resolve) => setTimeout(resolve, 25))
      }
      // 排空完成或超时：还没写进去的（含 inflight 这条结果未知的）落盘为可恢复记录
      if (p.inflightItem || p.queue.length) {
        const unwritten = []
        if (p.inflightItem) unwritten.push({ ...p.inflightItem, uncertain: true })
        for (const it of p.queue) unwritten.push(it)
        savePendingRecord(st, unwritten)
      }
    }
    // 防御性 1:1 断言：正常走不到；真有多 Agent 共用 Session 时保住 Session 级状态并留下诊断
    let sharer = false
    for (const [a, s2] of ACTIVE_AGENTS) {
      if (a !== st.agent && s2.sessionId === st.sessionId && s2.lifecycle !== 'CLOSED') sharer = true
    }
    st.lifecycle = 'CLOSED'
    if (p) p.closed = true // 迟到的写回调/定时器不再驱动排空、刷新或入队
    ACTIVE_AGENTS.delete(st.agent)
    if (!sharer) {
      SESSIONS.delete(st.sessionId)
      SEEN.delete(st.sessionId)
      PENDING.delete(st.sessionId)
    } else {
      diag('dispose_conflict', st, null, { reason: 'another_live_agent_on_session' })
    }
  } catch (err) {
    // dispose 自身不许抛：失败也要把状态拆干净，未写事件尽力落盘
    diag('dispose_error', st, null, { error: err && err.message ? err.message : String(err) })
    try {
      const p = PENDING.get(st.sessionId)
      if (p && (p.inflightItem || p.queue.length)) {
        const unwritten = []
        if (p.inflightItem) unwritten.push({ ...p.inflightItem, uncertain: true })
        for (const it of p.queue) unwritten.push(it)
        savePendingRecord(st, unwritten)
      }
    } catch {}
    st.lifecycle = 'CLOSED'
    const p2 = PENDING.get(st.sessionId)
    if (p2) p2.closed = true
    ACTIVE_AGENTS.delete(st.agent)
    SESSIONS.delete(st.sessionId)
    SEEN.delete(st.sessionId)
    PENDING.delete(st.sessionId)
  }
}

function journalSummary(sessionId) {
  const p = PENDING.get(sessionId)
  if (!p) return null
  return {
    pending: p.queue.length + (p.inflightItem ? 1 : 0), // 含正在写入的那条
    lastOkSeq: p.lastOkSeq, lastError: p.lastError, dropped: p.dropped,
    droppedAfterDispose: p.droppedAfterDispose,
    retrying: !!p.timer || !!p.inflightItem,
  }
}

function sendJson(res, status, body, extraHeaders = {}) {
  res.writeHead(status, { 'content-type': 'application/json; charset=utf-8', ...extraHeaders })
  res.end(JSON.stringify(body))
}

// ---------- 路由方法白名单 ----------
// 读取状态 GET（HEAD 与 GET 同义：Node 对 HEAD 自动不发送响应体）；一切修改（记忆/审批提案/
// 配置/改名/工具提示词）一律 POST，按路由语义分别声明，不做统一两法放行。
// 白名单外的方法 → 405 Method Not Allowed + Allow 头，且在读取请求体、调用任何 bridge 之前就拒绝。
const ROUTE_METHODS = {
  auth: ['GET', 'HEAD'],
  state: ['GET', 'HEAD'],
  candidates: ['GET', 'HEAD', 'POST'],
  approve: ['POST'],
  reject: ['POST'],
  l3: ['GET', 'HEAD', 'POST'],
  'tool-prompts': ['POST'],
  'anchor-proposals': ['POST'],
  rename: ['POST'],
  config: ['GET', 'HEAD', 'POST'],
}

function methodNotAllowed(res, method, allow) {
  sendJson(res, 405, {
    ok: false,
    error: '不支持的方法 ' + method + '；该路由只允许：' + allow.join(', '),
  }, { allow: allow.join(', ') })
}

// ---------- 响应脱敏：本机绝对路径等敏感元数据不出现在 HTTP 响应（设置页只需要布尔/名称/ID/版本）----------

function stripPaths(text, cfg) {
  let out = String(text || '')
  for (const p of [cfg.repoDir, cfg.memoryRoot, cfg.dataDir, cfg.projectDir, cfg.personaDir, defaultMemoryRoot()]) {
    if (p) out = out.split(p).join('…')
  }
  return out
}

// ---------- 配置事务脱敏 ----------
// stripPaths 只认"变更前配置"（prev）里的路径；一次请求新传入的路径（validateConfigPatch
// 错误里的原始串、bridge bind/import_persona 错误带出的新路径）与 refresh 异常文案同样可能进响应。
// 统一脱敏上下文：prev 与本次 body 的 repoDir/memoryRoot/dataDir/projectDir/personaDir
//（只取字符串，忽略非法类型），每个值连同 path.resolve 结果、反斜杠/正斜杠变体、
// memoryRoot 的父目录一起入表；按长度降序替换（长路径先换，避免前缀截断误伤）。
function configPathContext(cfg, body) {
  const seen = new Set()
  const add = (v) => {
    if (typeof v !== 'string' || !v || seen.has(v)) return
    seen.add(v)
  }
  for (const key of ['repoDir', 'memoryRoot', 'dataDir', 'projectDir', 'personaDir']) {
    if (cfg && typeof cfg[key] === 'string') add(cfg[key])
    if (body && typeof body[key] === 'string') add(body[key])
  }
  const base = [...seen]
  for (const p of base) {
    try { add(path.resolve(p)) } catch {}
    if (p.includes('\\')) add(p.split('\\').join('/'))
    else if (p.includes('/')) add(p.split('/').join('\\'))
  }
  // body.memoryRoot 常是"尚不存在的深层目录"，其父目录（已存在的挂载点）也会出现在错误文案里
  if (body && typeof body.memoryRoot === 'string' && body.memoryRoot.trim()) {
    try { add(path.dirname(path.resolve(body.memoryRoot))) } catch {}
  }
  return [...seen].sort((a, b) => b.length - a.length)
}

/** 配置事务响应统一脱敏：先按"prev + 本次 body"的路径上下文替换，再走 stripPaths 补充处理（含默认记忆根）。 */
function sanitizeConfigText(text, cfg, body) {
  let out = String(text || '')
  for (const p of configPathContext(cfg, body)) out = out.split(p).join('…')
  return stripPaths(out, cfg || {})
}

function publicStoreView(s) {
  if (!s || typeof s !== 'object') return s
  return {
    id: s.id, kind: s.kind, name: s.name,
    previous_names: Array.isArray(s.previous_names) ? s.previous_names : [],
  }
}

function sanitizeStatus(status, cfg) {
  if (!status || typeof status !== 'object') return status
  if (status.ok === false) return { ok: false, error: stripPaths(status.error || 'runtime 不可用', cfg) }
  return {
    ok: true,
    strictMode: status.strictMode === true,
    stores: (Array.isArray(status.stores) ? status.stores : []).map(publicStoreView),
    runtimeVersion: status.runtimeVersion || '',
    serviceVersion: status.serviceVersion || '',
    storeSchema: status.storeSchema ?? null,
    expectedStoreSchema: status.expectedStoreSchema ?? null,
    registrySchema: status.registrySchema ?? null,
    admissionPolicy: status.admissionPolicy || '',
  }
}

function configView(cfg) {
  return {
    personaEnabled: cfg.personaEnabled === true,
    personaIdSet: !!cfg.personaId,
    notesInjectionEnabled: cfg.notesInjectionEnabled !== false,
    userLabel: cfg.userLabel || '',
    assistantLabel: cfg.assistantLabel || '',
    repoConfigured: !!cfg.repoDir,
    memoryRootConfigured: !!cfg.memoryRoot,
    projectDirSet: !!cfg.projectDir,
    personaDirSet: !!cfg.personaDir,
    dataDirSet: !!cfg.dataDir,
    pythonCustom: !!(cfg.python && cfg.python !== 'python'),
  }
}

// ---------- 请求体大小上限 1MB：超限一律 413（Payload Too Large） ----------
// 超限时不继续解析、不触发任何 bridge 调用；content-length 超限直接拒绝（连流都不读），
// 无 content-length（chunked/伪造声明）时按累计字节数在流读取中断并拒绝。
const MAX_BODY_BYTES = 1048576

function payloadTooLarge() {
  const err = new Error('请求体超过 ' + MAX_BODY_BYTES + ' 字节上限，已拒绝处理')
  err.name = 'PayloadTooLargeError'
  err.statusCode = 413
  return err
}

async function readJsonBody(req) {
  const declared = Number(req.headers && req.headers['content-length'])
  if (Number.isFinite(declared) && declared > MAX_BODY_BYTES) throw payloadTooLarge()
  const chunks = []
  let total = 0
  let overLimit = false
  for await (const c of req) {
    const buf = Buffer.isBuffer(c) ? c : Buffer.from(String(c))
    if (!overLimit) {
      total += buf.length
      if (total > MAX_BODY_BYTES) {
        // 累计超限：中断解析（清空缓存、不再累积），把剩余流排空后拒绝——
        // 若在此直接 break 会销毁请求流，向仍在发送的客户端发 RST，导致 413 送达不了
        overLimit = true
        chunks.length = 0
        continue
      }
      chunks.push(buf)
    }
  }
  if (overLimit) throw payloadTooLarge()
  const raw = Buffer.concat(chunks).toString('utf8').trim()
  if (!raw) return {}
  return JSON.parse(raw)
}

export function createHandler(kind, opts = {}) {
  const bridge = opts.bridge || runBridge
  return async (req, res) => {
    try {
      const method = String(req.method || 'GET').toUpperCase()
      if (kind === 'auth') {
        const allow = ROUTE_METHODS.auth
        if (!allow.includes(method)) { methodNotAllowed(res, method, allow); return }
        const same = checkSameOrigin(req)
        if (!same.ok) {
          sendJson(res, same.status || 403, { ok: false, error: same.error })
          return
        }
        sendJson(res, 200, { ok: true, token: ensureHttpToken() })
        return
      }
      // 所有路由（含 GET/HEAD 读取）都先鉴权；失败 403，不返回 store/路径信息
      if (!guardHttp(req, res, opts)) return
      // 方法白名单：先于读取请求体、先于任何 bridge 调用
      const allow = ROUTE_METHODS[kind]
      if (allow && !allow.includes(method)) { methodNotAllowed(res, method, allow); return }
      if (kind === 'state') {
        const cfg = readConfig()
        const status = await bridge('status', {
          create_persona: cfg.personaEnabled === true && !cfg.personaId,
        }, { config: cfg, ...opts })
        if (status && status.ok) COMPAT = checkRuntimeCompat(status)
        const journals = {}
        for (const [sid, p] of PENDING.entries()) { const j = journalSummary(sid); if (j) journals[sid] = j }
        // 脱敏：不回 repoDir/memoryRoot/dataDir/bridge 等本机路径；store 只留 id/kind/name
        sendJson(res, 200, {
          ok: true,
          status: sanitizeStatus(status, cfg),
          compat: COMPAT,
          // 配置文件加载状态（损坏/非法时 ok:false，error 只含文件名不含路径）
          configStatus: configLoadStatus(),
          capture: journals,
          sessions: [...SESSIONS.values()].map((st) => ({ sessionId: st.sessionId, ready: !!st.ready, bound: !!st.projectId })),
        })
        return
      }
      if (kind === 'candidates' || kind === 'approve' || kind === 'reject') {
        let action = kind
        let body = {}
        if (method === 'GET' || method === 'HEAD') {
          // 白名单已限定：只有 candidates 允许 GET/HEAD（只读列表）；approve/reject 只支持 POST
        } else {
          body = await readJsonBody(req)
          if (kind === 'candidates' && (body.action === 'approve' || body.action === 'reject')) action = body.action
        }
        if (action === 'approve' || action === 'reject') {
          const gate = await checkCompatGate(opts)
          if (!gate.ok) { sendJson(res, 400, { ok: false, error: gate.error }); return }
        }
        const payload = { store_id: body.store_id || body.storeId || '', id: body.id || '' }
        if (!payload.store_id && body.session_id) payload.session_id = body.session_id
        const out = await bridge(action, payload, opts)
        if ((action === 'approve' || action === 'reject') && out && out.ok !== false) {
          for (const st of ACTIVE_AGENTS.values()) scheduleRefresh(st)
        }
        sendJson(res, 200, out)
        return
      }
      if (kind === 'l3') {
        let body = {}
        if (method !== 'GET' && method !== 'HEAD') body = await readJsonBody(req)
        // HEAD 兼容：GET 与 HEAD 都是读取语义（默认动作 get），只有 POST 才进入写入动作
        const action = (method === 'GET' || method === 'HEAD') ? 'get' : (body.action || 'update')
        const storeId = body.store_id || body.storeId || ''
        if (action === 'update' || action === 'decide') {
          const gate = await checkCompatGate(opts)
          if (!gate.ok) { sendJson(res, 400, { ok: false, error: gate.error }); return }
        }
        let out
        if (action === 'get') out = await bridge('l3_get', { store_id: storeId }, opts)
        else if (action === 'update') {
          const patch = {}
          for (const key of ['identity', 'tone', 'rules', 'facts']) if (key in body) patch[key] = body[key]
          out = await bridge('l3_update', { store_id: storeId, ...patch, by: 'user', reason: body.reason || '' }, opts)
          if (out && out.ok !== false) for (const st of ACTIVE_AGENTS.values()) scheduleRefresh(st)
        } else if (action === 'decide') {
          out = await bridge('l3_decide', {
            store_id: storeId, id: body.id || '', decision: body.decision || '', by: 'user',
          }, opts)
          if (out && out.ok !== false) for (const st of ACTIVE_AGENTS.values()) scheduleRefresh(st)
        } else out = { ok: false, error: '未知 l3 操作：' + String(action) }
        sendJson(res, 200, out)
        return
      }
      if (kind === 'tool-prompts') {
        // 白名单限定 POST（GET/HEAD/PUT/PATCH/DELETE 已在上面 405 + Allow 拒绝）
        const body = await readJsonBody(req)
        const action = body.action
        const cmd = { get: 'tool_prompts', save: 'tool_prompts_save', restore: 'tool_prompts_restore', history: 'tool_prompts_history' }[action]
        if (!cmd) {
          sendJson(res, 200, { ok: false, error: '未知 tool-prompts 操作：' + String(action) })
          return
        }
        if (body.scope !== 'persona' && body.scope !== 'project') {
          sendJson(res, 200, { ok: false, error: 'scope 只能是 persona 或 project' })
          return
        }
        const cfg = readConfig()
        if (body.scope === 'persona' && cfg.personaEnabled !== true) {
          sendJson(res, 200, { ok: false, error: '人格记忆未开启' })
          return
        }
        if (action === 'save' || action === 'restore') {
          const gate = await checkCompatGate(opts)
          if (!gate.ok) { sendJson(res, 400, { ok: false, error: gate.error }); return }
        }
        const payload = { scope: body.scope, store_id: body.store_id || body.storeId || '' }
        if (body.scope === 'persona') payload.persona_id = cfg.personaId || ''
        if (action === 'save') {
          payload.tool = body.tool || ''
          if (body.md !== undefined) payload.md = body.md
          if (body.title !== undefined) payload.title = body.title
          if (body.enabled !== undefined) payload.enabled = body.enabled
        } else if (action === 'restore' || action === 'history') {
          payload.tool = body.tool || ''
        }
        const out = await bridge(cmd, payload, opts)
        if ((action === 'save' || action === 'restore') && out && out.ok !== false) {
          const refresh = opts.refresh || scheduleRefresh
          for (const st of ACTIVE_AGENTS.values()) {
            refresh(st)
            refreshPrompts(st, opts)
          }
        }
        sendJson(res, 200, out)
        return
      }
      if (kind === 'anchor-proposals') {
        // 白名单限定 POST（GET/HEAD/PUT/PATCH/DELETE 已在上面 405 + Allow 拒绝）
        const body = await readJsonBody(req)
        const action = body.action
        if (action !== 'list' && action !== 'decide') {
          sendJson(res, 200, { ok: false, error: '未知 anchor-proposals 操作：' + String(action) })
          return
        }
        if (body.scope !== 'persona' && body.scope !== 'project') {
          sendJson(res, 200, { ok: false, error: 'scope 只能是 persona 或 project' })
          return
        }
        const cfg = readConfig()
        if (body.scope === 'persona' && cfg.personaEnabled !== true) {
          sendJson(res, 200, { ok: false, error: '人格记忆未开启' })
          return
        }
        const payload = { scope: body.scope, store_id: body.store_id || body.storeId || '' }
        if (body.scope === 'persona') payload.persona_id = cfg.personaId || ''
        if (action === 'list') {
          if (body.status) payload.status = body.status
        } else {
          if (body.decision !== 'approve' && body.decision !== 'reject') {
            sendJson(res, 200, { ok: false, error: 'decision 只能是 approve 或 reject' })
            return
          }
          const gate = await checkCompatGate(opts)
          if (!gate.ok) { sendJson(res, 400, { ok: false, error: gate.error }); return }
          payload.id = body.id || ''
          payload.decision = body.decision
        }
        const out = await bridge(action === 'list' ? 'anchor_proposals' : 'anchor_proposals_decide', payload, opts)
        if (action === 'decide' && out && out.ok !== false) {
          const refresh = opts.refresh || scheduleRefresh
          for (const st of ACTIVE_AGENTS.values()) refresh(st)
        }
        sendJson(res, 200, out)
        return
      }
      if (kind === 'rename') {
        const body = await readJsonBody(req)
        const gate = await checkCompatGate(opts)
        if (!gate.ok) { sendJson(res, 400, { ok: false, error: gate.error }); return }
        const out = await bridge('rename', { store_id: body.store_id || body.id || '', name: body.name || '' }, opts)
        sendJson(res, 200, out)
        return
      }
      if (kind === 'config') {
        if (method === 'GET' || method === 'HEAD') {
          const cfg = readConfig()
          // 脱敏：只给布尔/开关状态，不给本机路径与 personaId 明文
          const view = configView(cfg)
          if (!(COMPAT && COMPAT.ok)) view.compatWarning = (COMPAT && COMPAT.errors) || []
          sendJson(res, 200, { ok: true, config: view })
          return
        }
        const body = await readJsonBody(req)
        // ---------- 补偿式配置事务 ----------
        // 顺序：PREPARE → VALIDATE → APPLY_REGISTRY → APPLY_IMPORT → COMMIT_CONFIG → REFRESH_AGENTS。
        // config 文件在 Registry 绑定与人格导入都成功后才提交（COMMIT_CONFIG）；提交前不刷新任何 Agent。
        // 失败按 ROLLBACK_REGISTRY → ROLLBACK_CONFIG → RESTORE_AGENT_STATE → RELOAD_PROMPTS 逆序补偿；
        // 全程记录 transaction id，回滚异常单独上报，catch 路径里不自动刷新 Agent。
        let prev = null
        let agentSnapshots = null // PREPARE 快照：agent -> { projectId }（事务只碰 projectId）
        let rollbackRegistry = null // 注册表绑定补偿（APPLY_REGISTRY 成功后才有）
        const tx = {
          id: 'cfgtx-' + Date.now().toString(36) + '-' + crypto.randomBytes(4).toString('hex'),
          stage: 'PREPARE', stages: ['PREPARE'], warnings: [],
          importApplied: false, importReversible: false,
          configCommitted: false, agentStateTouched: false,
          rollback: { attempted: false, ok: true, failedStages: [], notes: [] },
        }
        try {
          // ---------- PREPARE：变更前快照（config / Registry 绑定 / AgentState.projectId）----------
          prev = readConfig()
          const registryBefore = { bound: !!prev.projectDir, projectDir: prev.projectDir || '' }
          agentSnapshots = new Map()
          for (const [agent, st] of ACTIVE_AGENTS) agentSnapshots.set(agent, { projectId: st.projectId || '' })

          // ---------- VALIDATE：全部校验通过前不碰任何状态 ----------
          tx.stage = 'VALIDATE'; tx.stages.push('VALIDATE')
          const patch = validateConfigPatch(body)
          const importingPersona = Object.prototype.hasOwnProperty.call(patch, 'personaDir') && !!patch.personaDir
          const bindTouched = Object.prototype.hasOwnProperty.call(patch, 'projectDir')
          // 保存后的新配置（提前到导入检查之前声明——导入检查与 bind 检查一样用 next 跑 version，
          // "改 repoDir 修复旧运行时 + 导入人格"才能在同一次请求里一步生效）
          const next = { ...prev, ...patch }
          delete next.configStatus
          // 契约：personaEnabled=false 时不得导入人格目录；只有显式开启且给了 personaDir 才导入
          if (importingPersona) {
            if (next.personaEnabled !== true) {
              throw new Error('人格记忆未开启（personaEnabled=false）时不能导入人格文件夹；先打开开关并选择人格库，再导入。')
            }
            const gate = await checkCompatGate({ ...opts, config: next, force: true })
            if (!gate.ok) throw new Error(gate.error)
          }
          if (patch.personaEnabled === true && patch.personaId) {
            // 显式指定 personaId 时核对它确实是人格库；不存在就拒绝保存，避免配置指空
            const status = await bridge('status', {}, { ...opts, config: next })
            if (status && status.ok) {
              const hit = (status.stores || []).find((s) => s.kind === 'persona' && (s.id === patch.personaId || s.name === patch.personaId))
              if (!hit) throw new Error('人格库里找不到 personaId：' + patch.personaId)
            }
          }

          // ---------- APPLY_REGISTRY：项目绑定先于 config 落盘 ----------
          tx.stage = 'APPLY_REGISTRY'; tx.stages.push('APPLY_REGISTRY')
          let project = null
          if (bindTouched) {
            if (patch.projectDir) {
              // 绑定是注册表写操作，先过兼容性检查（用保存后的新配置核对，改 repoDir 修复的场景一步生效）
              const gate = await checkCompatGate({ ...opts, config: next, force: true })
              if (!gate.ok) throw new Error(gate.error)
              const out = await bridge('bind', { cwd: patch.projectDir }, { config: next })
              if (!out || out.ok === false) throw new Error((out && out.error) || '项目记忆库绑定失败')
              project = out.project || out.store || null
              // 立即作用于快照内的活跃 Agent：state.projectId 跟上已绑定的库（注入/提示词刷新统一推迟到提交之后）
              const pid = project && project.id ? project.id : ''
              for (const agent of agentSnapshots.keys()) {
                const st = ACTIVE_AGENTS.get(agent)
                if (st) st.projectId = pid
              }
              tx.agentStateTouched = agentSnapshots.size > 0
              // ROLLBACK_REGISTRY：桥端无 unbind，用既有 bind 接口绑回变更前的项目目录
              rollbackRegistry = async () => {
                if (registryBefore.bound) {
                  const rb = await bridge('bind', { cwd: registryBefore.projectDir }, { config: prev })
                  if (!rb || rb.ok === false) throw new Error((rb && rb.error) || '恢复旧项目绑定失败')
                  return '注册表绑定已恢复到变更前项目'
                }
                return '变更前无项目绑定，桥端无 unbind 接口：新绑定不再被任何配置引用（不影响按 store_id 的注入/召回）'
              }
            } else {
              // 显式清空项目绑定：活跃 Agent 立即脱离项目库（注册表本身不动，与既有行为一致）
              for (const agent of agentSnapshots.keys()) {
                const st = ACTIVE_AGENTS.get(agent)
                if (st) st.projectId = ''
              }
              tx.agentStateTouched = agentSnapshots.size > 0
            }
          }

          // ---------- APPLY_IMPORT：人格导入（落库不可逆，事务记录里显式标注）----------
          let persona = null
          if (importingPersona) {
            tx.stage = 'APPLY_IMPORT'; tx.stages.push('APPLY_IMPORT')
            const out = await bridge('import_persona', { path: patch.personaDir }, { config: next })
            if (!out || out.ok === false) throw new Error((out && out.error) || '人格记忆导入失败')
            persona = { files: (out.files || []).length, chars: out.chars || 0 }
            tx.importApplied = true
            tx.importReversible = false // 桥端没有删除人格导入的接口：不做静默回滚，恢复策略见失败响应
          }

          // ---------- COMMIT_CONFIG ----------
          tx.stage = 'COMMIT_CONFIG'; tx.stages.push('COMMIT_CONFIG')
          const committed = writeConfig(patch)
          tx.configCommitted = true

          // ---------- REFRESH_AGENTS：提交成功后才刷新（只改 projectId 与触发时机，不动队列/生命周期代码）----------
          tx.stage = 'REFRESH_AGENTS'; tx.stages.push('REFRESH_AGENTS')
          const refresh = opts.refresh || scheduleRefresh
          for (const st of ACTIVE_AGENTS.values()) {
            try {
              // 配置可能改了称呼等注入内容：先丢掉缓存的旧注入文本，
              // 让下一轮取 context 时立刻用新配置（同步回退也读新配置），再触发用新配置刷新
              st.injection = ''
              refresh(st)
              refreshPrompts(st, opts).catch(() => {})
            } catch (refreshErr) {
              // 状态不确定（可能有 Agent 没刷新到）：停止继续自动刷新，改报一致性警告
              tx.warnings.push('配置已提交，但 Agent 注入刷新中断（'
                + (refreshErr && refreshErr.message ? refreshErr.message : '未知原因') + '），已停止继续自动刷新。')
              break
            }
          }
          sendJson(res, 200, {
            ok: true,
            config: configView(committed),
            project: project ? { id: project.id, name: project.name } : null,
            persona,
            transaction: { id: tx.id },
            ...(tx.warnings.length ? { configConsistencyWarning: tx.warnings.map((w) => sanitizeConfigText(w, prev, body)) } : {}),
          })
        } catch (err) {
          // ---------- 补偿式回滚：按声明逆序执行，不忽略异常；回滚失败时返回可观测的错误状态 ----------
          const rb = tx.rollback
          rb.attempted = true
          const fail = (stage, e) => {
            rb.ok = false
            rb.failedStages.push(stage)
            rb.notes.push(stage + ' 失败（' + (e && e.name ? e.name : 'Error') + '）：' + (e && e.message ? e.message : String(e)))
            diag('config_rollback_failed', null, null, { reason: stage + ':' + tx.stage, error: sanitizeConfigText((e && e.message ? e.message : String(e)), prev, body) })
          }
          // 1) ROLLBACK_REGISTRY：用既有 bind 接口恢复旧绑定
          if (typeof rollbackRegistry === 'function') {
            try { rb.notes.push(await rollbackRegistry()) }
            catch (e) { fail('ROLLBACK_REGISTRY', e) }
          }
          // 2) ROLLBACK_CONFIG
          if (tx.configCommitted) {
            try { writeConfig(prev); rb.notes.push('配置文件已恢复到变更前内容') }
            catch (e) { fail('ROLLBACK_CONFIG', e) }
          }
          // 3) RESTORE_AGENT_STATE（按 PREPARE 快照恢复 projectId；只碰 projectId，不碰队列/生命周期字段）
          if (tx.agentStateTouched && agentSnapshots) {
            let restored = 0
            for (const [agent, snap] of agentSnapshots) {
              const st = ACTIVE_AGENTS.get(agent)
              if (st && st.projectId !== snap.projectId) { st.projectId = snap.projectId; restored++ }
            }
            rb.notes.push('AgentState 已按变更前快照恢复（' + restored + ' 个 Agent 有变化）')
          }
          // 4) RELOAD_PROMPTS（已注册的记录工具提示词按恢复后的 scope/store 重载）
          if (tx.agentStateTouched) {
            for (const st of ACTIVE_AGENTS.values()) refreshPrompts(st, opts).catch(() => {})
            rb.notes.push('工具提示词已按恢复后的绑定重载')
          }
          // 不自动刷新注入：回滚后状态以快照为准（状态不确定时不继续自动刷新 Agent）
          const msg = err && err.message ? err.message : String(err)
          const warnings = [...tx.warnings]
          if (tx.importApplied && !tx.configCommitted) {
            warnings.push('人格记忆导入已落库但配置提交失败：导入不可逆（桥端无删除接口），不会静默回滚；重试保存同一配置即可完成绑定。')
          }
          if (!rb.ok) warnings.push('配置事务回滚未全部成功，配置/绑定状态不确定；已停止自动刷新 Agent，请在设置页核对后再试。')
          sendJson(res, 400, {
            ok: false,
            error: sanitizeConfigText(msg, prev, body),
            rolledBack: rb.ok,
            rollback_failed: !rb.ok,
            transaction: { id: tx.id, stage: tx.stage, stages: tx.stages },
            rollback: {
              attempted: rb.attempted, ok: rb.ok, failedStages: rb.failedStages,
              notes: rb.notes.map((n) => sanitizeConfigText(n, prev, body)),
              importApplied: tx.importApplied, importReversible: tx.importReversible,
            },
            ...(warnings.length ? { configConsistencyWarning: warnings.map((w) => sanitizeConfigText(w, prev, body)) } : {}),
          })
        }
        return
      }
      sendJson(res, 200, { ok: false, error: '未知路由' })
    } catch (err) {
      // 请求体超限（413）要带正确的 HTTP 状态码返回，且此路径不会触发任何 bridge 调用。
      // 超限请求的连接状态不可信（声明长度可能与实际不符、体可能未读完），
      // 响应后必须关闭连接：否则 keep-alive 连接会被复用，残留字节会被当成下一个请求解析（HPE_INVALID_METHOD）。
      if (err && err.statusCode === 413) {
        sendJson(res, 413, { ok: false, error: err && err.message ? err.message : String(err) }, { connection: 'close' })
        return
      }
      sendJson(res, 200, { ok: false, error: err && err.message ? err.message : String(err) })
    }
  }
}

export const ROUTES = {
  auth: '/api/convergence-memory/auth',
  state: '/api/convergence-memory/state',
  config: '/api/convergence-memory/config',
  rename: '/api/convergence-memory/rename',
  candidates: '/api/convergence-memory/candidates',
  approve: '/api/convergence-memory/approve',
  reject: '/api/convergence-memory/reject',
  l3: '/api/convergence-memory/l3',
  toolPrompts: '/api/convergence-memory/tool-prompts',
  anchorProposals: '/api/convergence-memory/anchor-proposals',
}

export function apply(ctx, opts = {}) {
  // 启动时记一次版本核对结果（写操作还会逐次再核；不匹配时拒绝写入并给出原因）
  checkCompatGate(opts).catch(() => {})
  // agent/created 的事件载荷是 { agent }，不是 agent 本身。
  ctx.on('agent/created', ({ agent } = {}) => {
    if (agent) installAgent(agent, ctx, opts)
  })

  ctx.on('agent/disposed', ({ agent } = {}) => {
    const st = agent ? ACTIVE_AGENTS.get(agent) : null
    if (!st) return
    // disposeAgent 返回 Promise —— 宿主若等待回调返回值就等到排空/CLOSED 结束；
    // 宿主若不等待，排空也在内部继续跑到结束（disposeAgent 内部处理异常，不会 reject）。
    return disposeAgent(st)
  })

  // 只监听：把用户/助手消息和读文件留下的代码锚写进会话 L0 / 滚动 L1。
  ctx.on('session/event', (session, event) => {
    // 捕获全程走结构化诊断（diag 只记元数据，不写正文）；异常不静默吞掉。
    let st = null
    try {
      if (!session || !event) {
        diag('capture_rejected', null, null, { reason: 'no_session_or_event' })
        return
      }
      st = SESSIONS.get(session.id)
      if (!st) {
        diag('capture_rejected', { sessionId: session.id }, event, { reason: 'no_session_state' })
        return
      }
      const seen = SEEN.get(session.id)
      if (!seen) {
        diag('capture_rejected', st, event, { reason: 'no_seen_state' })
        return
      }
      if (st.lifecycle !== 'ACTIVE') {
        // dispose 已开始，拒绝新事件；计数并留下可审计状态（不写正文）。
        const p = getPending(st.sessionId)
        p.droppedAfterDispose += 1
        diag('capture_rejected', st, event, { reason: 'lifecycle_' + st.lifecycle, count: p.droppedAfterDispose })
        return
      }
      diag('capture_attempt', st, event, {})
      const events = extractEvents(event, session, st.cwd)
      // 边界守卫：纯 <system-reminder> 消息会被 extractEvents 过滤成空数组。空提取 = 本事件没有
      // 可记忆内容：不更新 st.query、不 enqueue（下面循环自然不执行，这里显式提前返回）。
      if (!events.length) return
      for (const ev of events) {
        if (ev && ev.type === 'message' && ev.role === 'user' && ev.text) {
          st.query = String(ev.text).slice(0, 2000)
          scheduleRefresh(st)
        }
        enqueueAppend(st, ev)
      }
      diag('capture_success', st, event, { count: events.length })
    } catch (err) {
      diag('capture_error', st, event, { error: (err && err.name ? err.name + ': ' : '') + String((err && err.message) || err) })
    }
  })

  // 斜杠命令：/memory-store list|rename <新名字>|remember <内容>|recall <关键词>
  ctx.inject(['commands'], (cmdCtx) => {
    cmdCtx.effect(() => {
      const dispose = cmdCtx.commands.register({
        name: 'memory-store',
        description: '管理记忆库：list（看所有库）| rename <新名字> | remember <内容> | recall <关键词>',
        handler: async ({ agent, rawInput }) => {
          const st = ACTIVE_AGENTS.get(agent)
          if (!st) return { kind: 'error', text: '这个 agent 还没登记记忆库' }
          const input = String(rawInput || '').trim()
          const sp = input.indexOf(' ')
          const sub = (sp < 0 ? input : input.slice(0, sp)).toLowerCase()
          const rest = sp < 0 ? '' : input.slice(sp + 1).trim()
          if (sub === 'list' || sub === '') {
            const out = await runBridge('status', {})
            if (out.ok === false) return { kind: 'error', text: out.error || '读不到记忆库' }
            const lines = (out.stores || []).map((s) => `- ${kindLabel(s.kind)}「${s.name}」${s.kind === 'project' && s.cwd_bindings && s.cwd_bindings.length ? '（绑定 ' + s.cwd_bindings.join('、') + '）' : ''}`)
            return { kind: 'success', text: lines.join('\n') || '（还没有记忆库）' }
          }
          if (sub === 'rename') {
            if (!rest) return { kind: 'error', text: '用法：/memory-store rename <新名字>' }
            if (missingProjectStore(st)) return { kind: 'error', text: NO_STORE_ERROR }
            const gate = await checkCompatGate()
            if (!gate.ok) return { kind: 'error', text: gate.error }
            const out = await runBridge('rename', { session_id: st.sessionId, store_id: st.projectId, name: rest })
            return out.ok ? { kind: 'success', text: `已改名：「${out.previous_name}」→「${out.name}」。内容不变，其他 Agent 还是共用这个库。` } : { kind: 'error', text: out.error || '改名失败' }
          }
          if (sub === 'remember') {
            if (!rest) return { kind: 'error', text: '用法：/memory-store remember <内容>' }
            if (missingProjectStore(st)) return { kind: 'error', text: NO_STORE_ERROR }
            const gate = await checkCompatGate()
            if (!gate.ok) return { kind: 'error', text: gate.error }
            const out = await runBridge('remember', { session_id: st.sessionId, store_id: st.projectId, content: rest, author: 'user' })
            scheduleRefresh(st)
            return out.ok ? { kind: 'success', text: `已记入项目库（${out.id || ''}）` } : { kind: 'error', text: out.error || '写入失败' }
          }
          if (sub === 'recall') {
            if (!rest) return { kind: 'error', text: '用法：/memory-store recall <关键词>' }
            const out = await runBridge('recall', { session_id: st.sessionId, query: rest })
            if (out.ok === false) return { kind: 'error', text: out.error || '检索失败' }
            const lines = (out.hits || []).map((h, i) => `${i + 1}. [${h.id}] ${h.content}`)
            return { kind: 'success', text: lines.join('\n') || '（没有命中）' }
          }
          return { kind: 'error', text: '未知子命令：' + sub }
        },
      })
      return () => { if (dispose) try { dispose() } catch {} }
    }, 'dsh-convergence-memory commands')
  })

  // HTTP 路由：状态、配置、改名（给脚本/未来设置页用）。
  ctx.inject(['webServer'], (webCtx) => {
    for (const [kind, routePath] of Object.entries(ROUTES)) {
      try {
        const dispose = webCtx.webServer.register({
          kind: 'exact',
          path: routePath,
          handler: createHandler(kind),
        })
        webCtx.effect(() => dispose, `convergence-memory: route ${routePath}`)
      } catch (err) {
        ctx.logger?.warn?.(`convergence-memory: route ${routePath} 注册失败: ${err && err.message}`)
      }
    }
    // 原 dsh-convergence-tuner 的路由：/api/convergence-memory/tuner/{auth,state,apply,reset,config}
    for (const [route, routePath] of Object.entries(TUNER_ROUTES)) {
      try {
        const dispose = webCtx.webServer.register({
          kind: 'exact',
          path: routePath,
          handler: createTunerHandler(route, opts),
        })
        webCtx.effect(() => dispose, `convergence-memory: tuner route ${routePath}`)
      } catch (err) {
        ctx.logger?.warn?.(`convergence-memory: tuner route ${routePath} 注册失败: ${err && err.message}`)
      }
    }
  })

  try {
    ctx.logger && ctx.logger.info && ctx.logger.info('[dsh-convergence-memory] 已加载：config=' + configFile())
  } catch {}
}
