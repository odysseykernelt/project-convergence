/**
 * 记忆调节（dsh-convergence-tuner 客户端部分，零构建）：
 * 在 DSH 宿主「设置」里注册一个 settings.section。
 *
 * 面板包含三部分：
 *   1. 记忆库星图：双击节点改库名（只改显示名，内容和共享关系不变）。
 *   2. 项目目录 / 人格文件夹：绑定共享项目记忆库、导入人格 Markdown 文件夹。
 *   3. 23 根滑杆：调整 project-convergence 的记忆行为。
 *
 * 依赖只有宿主提供的 react，不读 DOM 全局，不需要构建。
 */
window.__ModuleLoader__.load({
  id: 'dsh-convergence-tuner',
  factory: (require) => {
    var module = { exports: {} }
    var exports = module.exports
    const React = require('react')
    const h = React.createElement
    const { useState, useEffect, useCallback } = React

    const ROUTE_BASE = '/api/convergence-tuner'
    const STATE_URL = ROUTE_BASE + '/state'
    const APPLY_URL = ROUTE_BASE + '/apply'
    const RESET_URL = ROUTE_BASE + '/reset'
    const CONFIG_URL = ROUTE_BASE + '/config'
    const MEM_BASE = '/api/convergence-memory'
    const MEM_STATE_URL = MEM_BASE + '/state'
    const MEM_CONFIG_URL = MEM_BASE + '/config'
    const MEM_RENAME_URL = MEM_BASE + '/rename'
    const MEM_CANDIDATES_URL = MEM_BASE + '/candidates'
    const MEM_APPROVE_URL = MEM_BASE + '/approve'
    const MEM_REJECT_URL = MEM_BASE + '/reject'
    const MEM_L3_URL = MEM_BASE + '/l3'
    const MEM_TOOL_PROMPTS_URL = MEM_BASE + '/tool-prompts'
    const MEM_ANCHOR_PROPOSALS_URL = MEM_BASE + '/anchor-proposals'
    const LOCALE_NS = 'convergence-tuner'

    // ---------- 请求载荷构造（与 lib/payload.js 同步：宿主 require 拿不到相对模块，只能内联同逻辑） ----------
    function buildPersonaSwitchPayload(opts) {
      const body = { personaEnabled: opts.personaEnabled === true }
      const id = String(opts.personaId || '').trim()
      if (id) body.personaId = id // 留空不下发，避免把已绑定的人格库静默清空
      return body
    }
    function buildMemoryPathPayload(field, value) {
      const body = {}
      const v = String(value || '').trim()
      if (v) body[field] = v // 留空 = 保持现状
      return body
    }
    function buildTunerConfigPayload(opts) {
      const body = { python: String(opts.python || '').trim() || 'python' }
      const p = String(opts.memoryRoot || '').trim()
      if (opts.memoryRootChecked) {
        if (p) body.memoryRoot = p
        else if (!opts.memoryRootSet) return { error: '请填写自定义记忆库根的绝对路径，或取消勾选' }
      } else if (opts.memoryRootSet) {
        body.memoryRoot = '' // 唯一清除入口
      }
      return { body }
    }

    const DICTS = {
      zh: { sectionLabel: '记忆调节' },
      en: { sectionLabel: 'Memory Tuning' },
    }

    // ---------- 视觉常量（只用宿主主题变量，变量缺失时用中性色回退） ----------
    const COLOR_PRIMARY = 'var(--dsw-alias-label-primary, inherit)'
    const COLOR_SECONDARY = 'var(--dsw-alias-label-secondary, #8a8f98)'
    const COLOR_BORDER = 'var(--dsw-alias-border-l1, rgba(128,128,128,.22))'
    const COLOR_BG_1 = 'var(--dsw-alias-bg-layer-1, transparent)'
    const COLOR_BG_2 = 'var(--dsw-alias-bg-layer-2, rgba(128,128,128,.08))'
    const COLOR_BRAND = 'var(--dsw-alias-brand-primary, #4d6bfe)'
    const COLOR_OK = 'var(--dsw-alias-state-success-primary, #2f9e63)'
    const COLOR_WARN = 'var(--dsw-alias-state-warning-primary, #d28a1f)'
    const COLOR_ERR = 'var(--dsw-alias-state-error-primary, #d64545)'

    const CARD = {
      border: '1px solid ' + COLOR_BORDER,
      borderRadius: 10,
      padding: '12px 14px',
      background: COLOR_BG_1,
    }
    const INPUT = {
      background: COLOR_BG_2,
      color: COLOR_PRIMARY,
      border: '1px solid ' + COLOR_BORDER,
      borderRadius: 6,
      padding: '5px 8px',
      fontSize: 12.5,
      outline: 'none',
      minWidth: 0,
      boxSizing: 'border-box',
      fontFamily: 'inherit',
    }
    const BTN = {
      background: COLOR_BG_2,
      color: COLOR_PRIMARY,
      border: '1px solid ' + COLOR_BORDER,
      borderRadius: 6,
      padding: '5px 10px',
      fontSize: 12.5,
      cursor: 'pointer',
      fontFamily: 'inherit',
      whiteSpace: 'nowrap',
    }
    const BTN_PRIMARY = {
      ...BTN,
      background: COLOR_BRAND,
      borderColor: COLOR_BRAND,
      color: '#fff',
    }
    const BTN_DISABLED = { ...BTN_PRIMARY, opacity: 0.45, cursor: 'default' }
    const MUTED = { color: COLOR_SECONDARY, fontSize: 12 }

    const KIND_TEXT = { persona: '人格记忆', project: '项目记忆', session: '本次对话记忆' }
    const KIND_COLOR = { persona: '#8b5cf6', project: '#4d6bfe', session: '#2f9e63' }

    const ANCHOR_KIND_TEXT = { preface: '前言', profile: '画像', rules: '行为规则' }
    const ANCHOR_STATUS_TEXT = { pending: '待处理', approved: '已批准', rejected: '已驳回' }
    const ANCHOR_STATUS_COLOR = { pending: COLOR_WARN, approved: COLOR_OK, rejected: COLOR_SECONDARY }
    const PERSONA_SCOPE_HINT = '人格记忆未开启：先在下面的配置里打开人格记忆开关并指定人格库'
    const MONO_FONT = 'Consolas, "Courier New", monospace'

    let HTTP_TOKEN = ''
    async function ensureHttpToken() {
      if (HTTP_TOKEN) return HTTP_TOKEN
      try {
        const res = await fetch(ROUTE_BASE + '/auth')
        const data = await res.json()
        if (res.ok && data && data.ok && data.token) HTTP_TOKEN = data.token
      } catch {}
      return HTTP_TOKEN
    }

    async function getJson(url, opts) {
      const options = { ...(opts || {}) }
      const method = String(options.method || 'GET').toUpperCase()
      if (method !== 'GET' && method !== 'HEAD') {
        const token = await ensureHttpToken()
        if (token) options.headers = { ...(options.headers || {}), 'x-convergence-token': token }
      }
      let res
      try {
        res = await fetch(url, options)
      } catch (err) {
        throw new Error('连不上插件：' + (err && err.message ? err.message : String(err)))
      }
      let data = null
      try {
        data = await res.json()
      } catch {
        throw new Error('插件没有正常返回（HTTP ' + res.status + '）')
      }
      if (!res.ok || (data && data.ok === false)) {
        throw new Error((data && data.error) || ('HTTP ' + res.status))
      }
      return data
    }

    function valuesFromState(st) {
      const out = {}
      for (const knob of (st && st.knobs) || []) out[knob.key] = String(knob.value)
      return out
    }

    function shortTime(ts) {
      if (typeof ts !== 'string') return ''
      return ts.slice(0, 19).replace('T', ' ')
    }

    function clip(text, n) {
      const s = String(text || '')
      return s.length > n ? s.slice(0, n - 1) + '…' : s
    }

    function launchRename(store) {
      return { id: store.id, oldName: store.name, value: store.name }
    }

    // ---------- 纯逻辑（__test 中可单测） ----------
    function promptScopeUsable(scope, personaEnabled) {
      if (scope === 'persona') return personaEnabled === true
      return true
    }

    function buildToolPromptsBody(action, scope, extra) {
      return { action, scope, ...(extra || {}) }
    }

    function buildAnchorProposalsBody(action, scope, extra) {
      return { action, scope, ...(extra || {}) }
    }

    function initPromptDrafts(tools) {
      const out = {}
      for (const t of (tools || [])) {
        out[t.id] = { md: String(t.md || ''), title: String(t.title || ''), enabled: t.enabled !== false }
      }
      return out
    }

    function TunerSection() {
      const [state, setState] = useState(null)
      const [loading, setLoading] = useState(true)
      const [loadError, setLoadError] = useState('')
      const [local, setLocal] = useState({})
      const [reason, setReason] = useState('在设置面板改了记忆相关的数值')
      const [busy, setBusy] = useState('')
      const [notice, setNotice] = useState(null)
      const [cfg, setCfg] = useState(null)
      const [cfgDraft, setCfgDraft] = useState({ repoDir: '', dataDir: '', python: 'python', memoryRoot: '', memoryRootChecked: false })
      const [cfgSaving, setCfgSaving] = useState(false)
      const [cfgNotice, setCfgNotice] = useState('')

      const [memData, setMemData] = useState(null)
      const [memCfg, setMemCfg] = useState(null)
      const [memDraft, setMemDraft] = useState({ projectDir: '', personaDir: '', personaEnabled: false, personaId: '', notesInjectionEnabled: true })
      const [memLoading, setMemLoading] = useState(true)
      const [memError, setMemError] = useState('')
      const [memBusy, setMemBusy] = useState('')
      const [memNotice, setMemNotice] = useState(null)
      const [rename, setRename] = useState(null)
      const [renameBusy, setRenameBusy] = useState(false)
      const [l3StoreId, setL3StoreId] = useState('')
      const [l3Data, setL3Data] = useState(null)
      const [l3Draft, setL3Draft] = useState({ identity: '', tone: '', facts: '', rules: '' })
      const [l3Busy, setL3Busy] = useState(false)
      const [l3Notice, setL3Notice] = useState('')
      const [candList, setCandList] = useState([])
      const [candError, setCandError] = useState('')
      const [candBusy, setCandBusy] = useState('')
      const [candConfirm, setCandConfirm] = useState(null)
      const [candNotice, setCandNotice] = useState('')
      const [promptScope, setPromptScope] = useState('project')
      const [promptData, setPromptData] = useState(null)
      const [promptLoading, setPromptLoading] = useState(false)
      const [promptError, setPromptError] = useState('')
      const [promptNotice, setPromptNotice] = useState('')
      const [promptBusy, setPromptBusy] = useState('')
      const [promptDrafts, setPromptDrafts] = useState({})
      const [promptHistory, setPromptHistory] = useState({})
      const [proposalList, setProposalList] = useState([])
      const [proposalLoading, setProposalLoading] = useState(false)
      const [proposalError, setProposalError] = useState('')
      const [proposalNotice, setProposalNotice] = useState('')
      const [proposalBusy, setProposalBusy] = useState('')

      const loadConfig = useCallback(async () => {
        try {
          const data = await getJson(CONFIG_URL)
          const c = data.config || { repoDirSet: false, dataDirSet: false, python: 'python', memoryRootSet: false }
          setCfg({ ...data, config: c })
          // 后端脱敏：不返回路径，只返回是否已设置；输入框留空 = 保持不变
          setCfgDraft({
            repoDir: '', dataDir: '', python: c.python || 'python',
            memoryRoot: '', memoryRootChecked: c.memoryRootSet === true,
          })
        } catch (err) {
          setCfgNotice('读设置失败：' + (err && err.message ? err.message : String(err)))
        }
      }, [])

      const loadState = useCallback(async () => {
        setLoading(true)
        setLoadError('')
        try {
          const data = await getJson(STATE_URL)
          setState(data)
          setLocal(valuesFromState(data))
        } catch (err) {
          setLoadError(err && err.message ? err.message : String(err))
        } finally {
          setLoading(false)
        }
      }, [])

      const loadL3 = useCallback(async (storeId) => {
        if (!storeId) {
          setL3Data(null)
          return
        }
        setL3Busy(true)
        setL3Notice('')
        try {
          const data = await getJson(MEM_L3_URL, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ action: 'get', store_id: storeId }),
          })
          setL3Data(data)
          const core = data.L3 || {}
          setL3Draft({
            identity: core.identity || '',
            tone: core.tone || '',
            facts: (Array.isArray(core.facts) ? core.facts : []).join('\n'),
            rules: (Array.isArray(core.rules) ? core.rules : []).join('\n'),
          })
        } catch (err) {
          setL3Notice('读取核心记忆失败：' + (err && err.message ? err.message : String(err)))
        } finally {
          setL3Busy(false)
        }
      }, [])

      const loadCandidates = useCallback(async (storeId) => {
        if (!storeId) {
          setCandList([])
          return
        }
        setCandError('')
        try {
          const data = await getJson(MEM_CANDIDATES_URL, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ store_id: storeId }),
          })
          setCandList(Array.isArray(data.candidates) ? data.candidates : (Array.isArray(data.entries) ? data.entries : []))
        } catch (err) {
          setCandError(err && err.message ? err.message : String(err))
        }
      }, [])

      const loadMemory = useCallback(async () => {
        setMemLoading(true)
        setMemError('')
        try {
          const [st, cf] = await Promise.all([getJson(MEM_STATE_URL), getJson(MEM_CONFIG_URL)])
          setMemData(st)
          const c = cf.config || {}
          setMemCfg({ ...cf, config: c })
          // config 已脱敏（只回 projectDirSet/personaDirSet/personaIdSet 等布尔）：
          // 路径与 personaId 输入框一律留空 = 保持现有绑定
          setMemDraft({
            projectDir: '',
            personaDir: '',
            personaEnabled: c.personaEnabled === true,
            personaId: '',
            notesInjectionEnabled: c.notesInjectionEnabled !== false,
            userLabel: c.userLabel || '',
            assistantLabel: c.assistantLabel || '',
          })
          const all = (st && st.status && st.status.stores) || []
          const projs = all.filter((x) => x.kind === 'project')
          const proj = projs.find((x) => x.id === l3StoreId) || projs[0] || null
          if (proj) {
            setL3StoreId(proj.id)
            await loadL3(proj.id)
            await loadCandidates(proj.id)
          }
          setMemCfg({
            ...cf, config: c,
            allStores: all,
          })
        } catch (err) {
          setMemError(err && err.message ? err.message : String(err))
        } finally {
          setMemLoading(false)
        }
      }, [l3StoreId, loadL3, loadCandidates])

      useEffect(() => {
        loadConfig()
        loadState()
        loadMemory()
      }, [loadConfig, loadState, loadMemory])

      const saveConfig = useCallback(async () => {
        setCfgSaving(true)
        setCfgNotice('')
        try {
          const body = { python: cfgDraft.python.trim() || 'python' }
          const repo = cfgDraft.repoDir.trim()
          const dataDir = cfgDraft.dataDir.trim()
          if (repo) body.repoDir = repo
          if (dataDir) body.dataDir = dataDir
          const memoryRootSet = !!(cfg && cfg.config && cfg.config.memoryRootSet)
          const built = buildTunerConfigPayload({
            python: cfgDraft.python,
            memoryRootChecked: cfgDraft.memoryRootChecked === true,
            memoryRoot: cfgDraft.memoryRoot,
            memoryRootSet,
          })
          if (built.error) {
            setCfgNotice(built.error)
            setCfgSaving(false)
            return
          }
          const fullBody = { ...body, ...built.body }
          const data = await getJson(CONFIG_URL, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify(fullBody),
          })
          const c = data.config || {}
          setCfg({ ...data, config: c })
          setCfgDraft({
            repoDir: '', dataDir: '', python: c.python || 'python',
            memoryRoot: '', memoryRootChecked: c.memoryRootSet === true,
          })
          // 数据目录要与记忆插件共用：调参桥按它读 constraints.jsonl，记忆桥按它读严格模式记录
          if (dataDir) {
            try {
              await getJson(MEM_CONFIG_URL, {
                method: 'POST',
                headers: { 'content-type': 'application/json' },
                body: JSON.stringify({ dataDir }),
              })
            } catch (syncErr) { /* 记忆插件未安装或未启用时不阻断调参保存 */ }
          }
          setCfgNotice('已保存')
          await loadState()
          await loadMemory()
        } catch (err) {
          setCfgNotice('保存失败：' + (err && err.message ? err.message : String(err)))
        } finally {
          setCfgSaving(false)
        }
      }, [cfgDraft, cfg, loadState, loadMemory])

      const applyMemoryPath = useCallback(async (field) => {
        const value = String(memDraft[field] || '').trim()
        if (!value) {
          setMemNotice({ kind: 'err', text: field === 'projectDir' ? '先填项目文件夹的路径' : '先填放人格文件的文件夹路径' })
          return
        }
        setMemBusy(field)
        setMemNotice(null)
        try {
          const body = buildMemoryPathPayload(field, value)
          const data = await getJson(MEM_CONFIG_URL, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify(body),
          })
          const c = data.config || {}
          setMemCfg({ ...memCfg, config: c })
          if (field === 'projectDir' && data.project) {
            setMemNotice({ kind: 'ok', text: '已绑定项目记忆库「' + data.project.name + '」。这个目录下的对话会自动共用它。' })
          } else if (field === 'personaDir' && data.persona) {
            setMemNotice({
              kind: 'ok',
              text: '已导入人格记忆：' + (data.persona.files || []).length + ' 个文件，共 ' + (data.persona.chars || 0) + ' 字。下一轮对话生效。',
            })
          } else {
            setMemNotice({ kind: 'ok', text: '已保存' })
          }
          await loadMemory()
        } catch (err) {
          setMemNotice({ kind: 'err', text: '没成功：' + (err && err.message ? err.message : String(err)) })
        } finally {
          setMemBusy('')
        }
      }, [memDraft, memCfg, loadMemory])

      const applyPersonaSwitch = useCallback(async () => {
        setMemBusy('personaSwitch')
        setMemNotice(null)
        try {
          // personaId 留空 = 保持现有绑定，不下发；只有明确填了才提交
          const body = buildPersonaSwitchPayload({
            personaEnabled: memDraft.personaEnabled === true,
            personaId: memDraft.personaId,
          })
          const data = await getJson(MEM_CONFIG_URL, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify(body),
          })
          setMemCfg({ ...memCfg, config: data.config || {} })
          setMemNotice({ kind: 'ok', text: data.config && data.config.personaEnabled ? '人格记忆已打开，下一轮对话生效。' : '人格记忆已关闭（不注入人格库）。' })
          await loadMemory()
        } catch (err) {
          setMemNotice({ kind: 'err', text: '没成功：' + (err && err.message ? err.message : String(err)) })
        } finally {
          setMemBusy('')
        }
      }, [memDraft, memCfg, loadMemory])

      const applyInjectionLabels = useCallback(async () => {
        setMemBusy('injectionLabels')
        setMemNotice(null)
        try {
          const data = await getJson(MEM_CONFIG_URL, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({
              userLabel: String(memDraft.userLabel || '').trim(),
              assistantLabel: String(memDraft.assistantLabel || '').trim(),
            }),
          })
          setMemCfg({ ...memCfg, config: data.config || {} })
          setMemNotice({ kind: 'ok', text: '称呼已保存，下一轮对话生效。' })
          await loadMemory()
        } catch (err) {
          setMemNotice({ kind: 'err', text: '没成功：' + (err && err.message ? err.message : String(err)) })
        } finally {
          setMemBusy('')
        }
      }, [memDraft, memCfg, loadMemory])

      // 只下发这一个开关字段，不和其他设置一起回写
      const applyNotesInjection = useCallback(async () => {
        setMemBusy('notesInjection')
        setMemNotice(null)
        try {
          const value = memDraft.notesInjectionEnabled !== false
          const data = await getJson(MEM_CONFIG_URL, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ notesInjectionEnabled: value }),
          })
          setMemCfg({ ...memCfg, config: data.config || {} })
          setMemNotice({
            kind: 'ok',
            text: data.config && data.config.notesInjectionEnabled !== false
              ? '长期笔记摘要已打开，下一轮对话生效。'
              : '长期笔记摘要已关闭，不再注入 diary/notes。'
          })
          await loadMemory()
        } catch (err) {
          setMemNotice({ kind: 'err', text: '没成功：' + (err && err.message ? err.message : String(err)) })
        } finally {
          setMemBusy('')
        }
      }, [memDraft, memCfg, loadMemory])

      const saveRename = useCallback(async () => {
        if (!rename) return
        const name = String(rename.value || '').trim()
        if (!name) {
          setMemNotice({ kind: 'err', text: '名字不能为空' })
          return
        }
        setRenameBusy(true)
        setMemNotice(null)
        try {
          await getJson(MEM_RENAME_URL, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ store_id: rename.id, name }),
          })
          setMemNotice({ kind: 'ok', text: '已改名为「' + name + '」。只改了名字，内容和共用关系没变。' })
          setRename(null)
          await loadMemory()
        } catch (err) {
          setMemNotice({ kind: 'err', text: '改名失败：' + (err && err.message ? err.message : String(err)) })
        } finally {
          setRenameBusy(false)
        }
      }, [rename, loadMemory])

      const saveL3 = useCallback(async () => {
        if (!l3StoreId) return
        setL3Busy(true)
        setL3Notice('')
        try {
          const body = {
            action: 'update',
            store_id: l3StoreId,
            identity: l3Draft.identity.trim(),
            tone: l3Draft.tone.trim(),
            facts: l3Draft.facts.split(/\r?\n/).map((x) => x.trim()).filter(Boolean),
            rules: l3Draft.rules.split(/\r?\n/).map((x) => x.trim()).filter(Boolean),
            reason: '在设置面板手改了既有事实',
          }
          const data = await getJson(MEM_L3_URL, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify(body),
          })
          setL3Data((prev) => ({ ...(prev || {}), ...data }))
          setL3Notice('已保存。下一次对话的固定注入就会用新的既有事实。')
          await loadL3(l3StoreId)
        } catch (err) {
          setL3Notice('保存失败：' + (err && err.message ? err.message : String(err)))
        } finally {
          setL3Busy(false)
        }
      }, [l3StoreId, l3Draft, loadL3])

      const decideL3 = useCallback(async (id, decision) => {
        setL3Busy(true)
        setL3Notice('')
        try {
          await getJson(MEM_L3_URL, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ action: 'decide', store_id: l3StoreId, id, decision }),
          })
          setL3Notice(decision === 'approve' ? '已批准，改动已写入既有事实。' : '已驳回这次申请。')
          await loadL3(l3StoreId)
        } catch (err) {
          setL3Notice('处理失败：' + (err && err.message ? err.message : String(err)))
        } finally {
          setL3Busy(false)
        }
      }, [l3StoreId, loadL3])

      const decideCandidate = useCallback(async (id, kind) => {
        setCandBusy(id + ':' + kind)
        setCandNotice('')
        try {
          const url = kind === 'approve' ? MEM_APPROVE_URL : MEM_REJECT_URL
          await getJson(url, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ store_id: l3StoreId, id }),
          })
          setCandNotice(kind === 'approve' ? '已批准，这条会进入项目库的默认召回。' : '已驳回。')
          setCandConfirm(null)
          await loadCandidates(l3StoreId)
        } catch (err) {
          setCandNotice('操作失败：' + (err && err.message ? err.message : String(err)))
        } finally {
          setCandBusy('')
        }
      }, [l3StoreId, loadCandidates])

      // ---------- 记录工具提示词（/tool-prompts，全部 POST JSON） ----------
      const loadToolPrompts = useCallback(async (scope) => {
        setPromptLoading(true)
        setPromptError('')
        setPromptNotice('')
        setPromptData(null)
        try {
          const data = await getJson(MEM_TOOL_PROMPTS_URL, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify(buildToolPromptsBody('get', scope, (scope === 'project' && l3StoreId) ? { store_id: l3StoreId } : {})),
          })
          const tools = Array.isArray(data.tools) ? data.tools : []
          setPromptData({ scope, store: data.store || null, tools })
          setPromptDrafts(initPromptDrafts(tools))
          setPromptHistory({})
        } catch (err) {
          setPromptError(err && err.message ? err.message : String(err))
        } finally {
          setPromptLoading(false)
        }
      }, [l3StoreId])

      const saveToolPrompt = useCallback(async (toolId) => {
        const draft = promptDrafts[toolId]
        if (!draft) return
        if (!String(draft.md || '').trim()) {
          setPromptNotice('')
          setPromptError('模板不能为空')
          return
        }
        setPromptBusy(toolId + ':save')
        setPromptError('')
        setPromptNotice('')
        try {
          const data = await getJson(MEM_TOOL_PROMPTS_URL, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify(buildToolPromptsBody('save', promptScope, {
              tool: toolId,
              md: draft.md,
              title: draft.title,
              enabled: draft.enabled === true,
              ...(promptScope === 'project' && l3StoreId ? { store_id: l3StoreId } : {}),
            })),
          })
          if (data.tool) {
            const tool = data.tool
            setPromptData((prev) => (prev ? { ...prev, tools: prev.tools.map((t) => (t.id === toolId ? tool : t)) } : prev))
            setPromptDrafts((prev) => ({ ...prev, [toolId]: { md: String(tool.md || ''), title: String(tool.title || ''), enabled: tool.enabled !== false } }))
          }
          setPromptNotice('已保存「' + ((data.tool && data.tool.title) || toolId) + '」' + (data.warning ? ('（注意：' + data.warning + '）') : ''))
        } catch (err) {
          setPromptError('保存失败：' + (err && err.message ? err.message : String(err)))
        } finally {
          setPromptBusy('')
        }
      }, [promptDrafts, promptScope, l3StoreId])

      const restoreToolPrompt = useCallback(async (toolId) => {
        setPromptBusy(toolId + ':restore')
        setPromptError('')
        setPromptNotice('')
        try {
          const data = await getJson(MEM_TOOL_PROMPTS_URL, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify(buildToolPromptsBody('restore', promptScope, { tool: toolId, ...(promptScope === 'project' && l3StoreId ? { store_id: l3StoreId } : {}) })),
          })
          if (data.tool) {
            const tool = data.tool
            setPromptData((prev) => (prev ? { ...prev, tools: prev.tools.map((t) => (t.id === toolId ? tool : t)) } : prev))
            setPromptDrafts((prev) => ({ ...prev, [toolId]: { md: String(tool.md || ''), title: String(tool.title || ''), enabled: tool.enabled !== false } }))
          }
          setPromptNotice('已恢复默认：' + ((data.tool && data.tool.title) || toolId))
        } catch (err) {
          setPromptError('恢复失败：' + (err && err.message ? err.message : String(err)))
        } finally {
          setPromptBusy('')
        }
      }, [promptScope, l3StoreId])

      const toggleToolHistory = useCallback(async (toolId) => {
        const cur = promptHistory[toolId]
        if (cur && cur.open) {
          setPromptHistory({ ...promptHistory, [toolId]: { ...cur, open: false } })
          return
        }
        setPromptHistory({ ...promptHistory, [toolId]: { open: true, loading: true, error: '', versions: [] } })
        try {
          const data = await getJson(MEM_TOOL_PROMPTS_URL, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify(buildToolPromptsBody('history', promptScope, { tool: toolId, ...(promptScope === 'project' && l3StoreId ? { store_id: l3StoreId } : {}) })),
          })
          setPromptHistory((prev) => ({ ...prev, [toolId]: { open: true, loading: false, error: '', versions: Array.isArray(data.versions) ? data.versions : [] } }))
        } catch (err) {
          setPromptHistory((prev) => ({ ...prev, [toolId]: { open: true, loading: false, error: err && err.message ? err.message : String(err), versions: [] } }))
        }
      }, [promptHistory, promptScope, l3StoreId])

      // ---------- 锚修改提案（/anchor-proposals，全部 POST JSON） ----------
      const loadProposals = useCallback(async (scope) => {
        setProposalLoading(true)
        setProposalError('')
        try {
          const data = await getJson(MEM_ANCHOR_PROPOSALS_URL, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify(buildAnchorProposalsBody('list', scope, (scope === 'project' && l3StoreId) ? { store_id: l3StoreId } : {})),
          })
          setProposalList(Array.isArray(data.proposals) ? data.proposals : [])
        } catch (err) {
          setProposalList([])
          setProposalError(err && err.message ? err.message : String(err))
        } finally {
          setProposalLoading(false)
        }
      }, [l3StoreId])

      const decideProposal = useCallback(async (id, decision) => {
        setProposalBusy(id + ':' + decision)
        setProposalError('')
        setProposalNotice('')
        try {
          await getJson(MEM_ANCHOR_PROPOSALS_URL, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify(buildAnchorProposalsBody('decide', promptScope, { id, decision, ...(promptScope === 'project' && l3StoreId ? { store_id: l3StoreId } : {}) })),
          })
          setProposalNotice(decision === 'approve' ? '已批准，改动已写入锚文件，旧版本已归档。' : '已驳回该提案。')
          await loadProposals(promptScope)
        } catch (err) {
          setProposalError('处理失败：' + (err && err.message ? err.message : String(err)))
        } finally {
          setProposalBusy('')
        }
      }, [promptScope, loadProposals, l3StoreId])

      // persona 开关打开后（或 scope 切换时）才发 persona scope 的请求；project scope 始终可读
      const personaReady = !!(memCfg && memCfg.config && memCfg.config.personaEnabled === true)
      const personaGate = promptScope === 'persona' ? personaReady : 'skip'
      useEffect(() => {
        if (promptScope === 'persona' && personaGate !== true) return
        loadToolPrompts(promptScope)
        loadProposals(promptScope)
      }, [promptScope, personaGate, loadToolPrompts, loadProposals])

      const applyKnob = useCallback(async (knob) => {
        const raw = local[knob.key]
        const num = Number(raw)
        if (raw === '' || raw === undefined || !Number.isFinite(num)) {
          setNotice({ kind: 'err', text: knob.label + '：请输入数字' })
          return
        }
        setBusy(knob.key)
        setNotice(null)
        try {
          const data = await getJson(APPLY_URL, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({ key: knob.key, value: num, reason: reason.trim() || '在设置面板改了记忆相关的数值' }),
          })
          if (data.state) {
            setState(data.state)
            setLocal(valuesFromState(data.state))
          }
          setNotice({ kind: 'ok', text: '已改好：' + knob.label + ' = ' + num + '。下一次用到这个设置时自动生效，不用重启。' })
        } catch (err) {
          setNotice({ kind: 'err', text: '没保存上：' + (err && err.message ? err.message : String(err)) })
        } finally {
          setBusy('')
        }
      }, [local, reason])

      const resetAll = useCallback(async () => {
        const ok = typeof window !== 'undefined' && typeof window.confirm === 'function'
          ? window.confirm('把所有数字恢复成默认值？会多记几条修改记录，旧记录不会丢。')
          : true
        if (!ok) return
        setBusy('__reset__')
        setNotice(null)
        try {
          const data = await getJson(RESET_URL, {
            method: 'POST',
            headers: { 'content-type': 'application/json' },
            body: JSON.stringify({}),
          })
          if (data.state) {
            setState(data.state)
            setLocal(valuesFromState(data.state))
          }
          setNotice({ kind: 'ok', text: '已全部恢复默认值' })
        } catch (err) {
          setNotice({ kind: 'err', text: '恢复失败：' + (err && err.message ? err.message : String(err)) })
        } finally {
          setBusy('')
        }
      }, [])

      // ---------- 星图 ----------
      const stores = (memData && memData.status && memData.status.stores) || []
      const personaStore = stores.find((s) => s.kind === 'persona') || null
      const projectStores = stores.filter((s) => s.kind === 'project')
      const sessionStores = stores.filter((s) => s.kind === 'session')

      const nodePos = {}
      const edges = []
      const personaNode = personaStore ? { store: personaStore, x: 380, y: 58 } : null
      projectStores.forEach((p, i) => {
        const x = 90 + ((i + 1) * 580) / (projectStores.length + 1)
        nodePos[p.id] = { x, y: 184 }
      })
      const byProject = {}
      for (const s of sessionStores) {
        const pid = s.project_store_id
        if (!byProject[pid]) byProject[pid] = []
        byProject[pid].push(s)
      }
      for (const pid of Object.keys(byProject)) {
        const list = byProject[pid]
        const parent = nodePos[pid] || { x: 380, y: 184 }
        list.forEach((s, j) => {
          const offset = (j - (list.length - 1) / 2) * 105
          const x = Math.max(46, Math.min(714, parent.x + offset))
          const y = 302
          nodePos[s.id] = { x, y }
          if (nodePos[pid]) edges.push({ from: pid, to: s.id })
        })
      }
      // 没有父项目的会话也一并绘制
      sessionStores.filter((s) => !nodePos[s.id]).forEach((s, i) => {
        nodePos[s.id] = { x: 90 + ((i + 1) * 580) / (sessionStores.length + 1), y: 302 }
      })

      const graphNodes = []
      if (personaNode) graphNodes.push({ store: personaNode.store, ...personaNode })
      for (const s of projectStores) graphNodes.push({ store: s, ...nodePos[s.id] })
      for (const s of sessionStores) graphNodes.push({ store: s, ...nodePos[s.id] })

      const graphChildren = []
      for (const e of edges) {
        const a = nodePos[e.from]
        const b = nodePos[e.to]
        if (!a || !b) continue
        graphChildren.push(h('line', {
          key: 'edge-' + e.from + '-' + e.to,
          x1: a.x, y1: a.y, x2: b.x, y2: b.y,
          stroke: COLOR_BORDER, strokeWidth: 1.2,
        }))
      }
      for (const n of graphNodes) {
        const r = n.store.kind === 'session' ? 19 : 26
        const color = KIND_COLOR[n.store.kind] || COLOR_BRAND
        const isEditing = rename && rename.id === n.store.id
        const label = clip(n.store.name, 13)
        const extra = n.store.kind === 'session'
          ? ((n.store.message_count || 0) + ' 句对话')
          : n.store.kind === 'persona'
            ? ((n.store.content_chars || 0) + ' 字')
            : ((n.store.entry_count || 0) + ' 条记忆')
        graphChildren.push(h('g', {
          key: n.store.id,
          style: { cursor: 'pointer' },
          onDoubleClick: (ev) => {
            if (ev && ev.preventDefault) ev.preventDefault()
            setRename(launchRename(n.store))
          },
        },
          h('title', null, KIND_TEXT[n.store.kind] + ' · 双击改名'),
          h('circle', {
            cx: n.x, cy: n.y, r,
            fill: color, fillOpacity: isEditing ? 0.22 : 0.16,
            stroke: color, strokeWidth: isEditing ? 2.6 : 1.6,
          }),
          h('text', {
            x: n.x, y: n.y + 4, textAnchor: 'middle',
            fontSize: 12.5, fontWeight: 600, fill: COLOR_PRIMARY,
            style: { pointerEvents: 'none' },
          }, label),
          h('text', {
            x: n.x, y: n.y + r + 15, textAnchor: 'middle',
            fontSize: 10.5, fill: COLOR_SECONDARY,
            style: { pointerEvents: 'none' },
          }, extra)
        ))
      }

      const legend = h('div', { style: { display: 'flex', gap: 14, flexWrap: 'wrap', marginTop: 6, fontSize: 11.5, color: COLOR_SECONDARY } },
        ...['persona', 'project', 'session'].map((kind) => h('span', { key: kind, style: { display: 'inline-flex', alignItems: 'center', gap: 5 } },
          h('span', { style: { width: 9, height: 9, borderRadius: 9, background: KIND_COLOR[kind], display: 'inline-block' } }),
          KIND_TEXT[kind]
        ))
      )

      // 对话绑定状态：memory state 返回 sessions: [{sessionId, ready, bound}]
      const sessions = (memData && Array.isArray(memData.sessions)) ? memData.sessions : []
      const sessionsList = h('div', { style: { marginTop: 10 } },
        h('div', { style: { ...MUTED, fontSize: 11.5, marginBottom: 4 } }, '对话绑定（' + sessions.length + '）'),
        sessions.length
          ? h('div', { style: { display: 'flex', flexDirection: 'column', gap: 3 } },
              ...sessions.map((s) => h('div', {
                key: String(s.sessionId),
                style: { display: 'flex', alignItems: 'center', gap: 8, fontSize: 11.5 },
              },
                h('span', { style: { fontFamily: 'monospace' } }, clip(String(s.sessionId), 14)),
                h('span', { style: { color: s.bound ? COLOR_OK : COLOR_SECONDARY } }, s.bound ? '已绑定项目记忆库' : '未绑定'),
                s.ready ? null : h('span', { style: MUTED }, '初始化中')
              ))
            )
          : h('div', { style: { ...MUTED, fontSize: 11.5 } }, '当前没有活跃对话。')
      )

      const memoryCard = h('div', { style: CARD },
        h('div', { style: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10, marginBottom: 6 } },
          h('div', { style: { fontSize: 13.5, fontWeight: 600 } }, '记忆库'),
          h('button', { style: BTN, onClick: loadMemory, disabled: memLoading }, memLoading ? '读取中…' : '刷新')
        ),
        h('div', { style: { ...MUTED, lineHeight: 1.6, marginBottom: 6 } },
          '每个对话有自己的小本子，同一个项目目录下的对话共用一个项目记忆库，还有一份人格记忆。双击圆点或名字就能改库名，只改名字，内容和其他 Agent 共用的关系不变。'),
        memError
          ? h('div', { style: { color: COLOR_ERR, fontSize: 12.5 } }, '读不到记忆库：' + memError + '（确认 dsh-convergence-memory 插件已安装启用）')
          : h('div', null,
            h('svg', {
              viewBox: '0 0 760 340',
              role: 'img',
              style: { width: '100%', height: 'auto', display: 'block', minHeight: 180, maxHeight: 360 },
            }, graphChildren),
            legend,
            sessionsList,
            rename
              ? h('div', { style: { display: 'flex', alignItems: 'center', gap: 8, marginTop: 10, flexWrap: 'wrap' } },
                  h('span', { style: MUTED }, '把「' + rename.oldName + '」改成'),
                  h('input', {
                    style: { ...INPUT, width: 200 },
                    value: rename.value,
                    autoFocus: true,
                    onChange: (e) => setRename({ ...rename, value: e.target.value }),
                    onKeyDown: (e) => {
                      if (e && e.key === 'Enter') saveRename()
                      if (e && e.key === 'Escape') setRename(null)
                    },
                  }),
                  h('button', { style: renameBusy ? BTN_DISABLED : BTN_PRIMARY, disabled: renameBusy, onClick: saveRename }, renameBusy ? '保存中…' : '保存名字'),
                  h('button', { style: BTN, onClick: () => setRename(null) }, '算了')
                )
              : h('div', { style: { ...MUTED, fontSize: 11.5, marginTop: 4 } },
                  '一共 ' + stores.length + ' 个记忆库。双击上面的圆点或名字可以改名。')
          )
      )

      const l3Proposals = (l3Data && Array.isArray(l3Data.proposals)) ? l3Data.proposals : []
      const l3Card = h('div', { style: CARD },
        h('div', { style: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10, marginBottom: 6, flexWrap: 'wrap' } },
          h('div', { style: { fontSize: 13.5, fontWeight: 600 } }, '既有事实（每次对话固定带上的核心记忆）'),
          h('div', { style: { display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' } },
            projectStores.length > 1
              ? h('select', {
                  style: INPUT,
                  value: l3StoreId,
                  onChange: (e) => {
                    const id = e.target.value
                    setL3StoreId(id)
                    setL3Notice('')
                    loadL3(id)
                    loadCandidates(id)
                  },
                }, ...projectStores.map((s) => h('option', { key: s.id, value: s.id }, s.name)))
              : null,
            h('button', { style: BTN, onClick: () => loadL3(l3StoreId), disabled: l3Busy || !l3StoreId }, l3Busy ? '读取中…' : '刷新')
          )
        ),
        h('div', { style: { ...MUTED, lineHeight: 1.6, marginBottom: 8 } },
          '这里写的东西每一轮都会原样带上（身份、语气、规则、事实）。你可以直接改；Agent 只能提交修改申请，要你在这里点「批准」才生效。JSON 里一条一行。'),
        !l3StoreId
          ? h('div', { style: MUTED }, '还没有项目记忆库，先在下面绑定项目文件夹。')
          : h('div', null,
              h('div', { style: { display: 'grid', gridTemplateColumns: '76px 1fr', rowGap: 8, columnGap: 10, alignItems: 'start' } },
                h('span', { style: { ...MUTED, paddingTop: 6 } }, '身份'),
                h('input', {
                  style: INPUT,
                  value: l3Draft.identity,
                  placeholder: '例如：我是……',
                  onChange: (e) => setL3Draft({ ...l3Draft, identity: e.target.value }),
                }),
                h('span', { style: { ...MUTED, paddingTop: 6 } }, '语气'),
                h('input', {
                  style: INPUT,
                  value: l3Draft.tone,
                  placeholder: '例如：口语、简短、直说',
                  onChange: (e) => setL3Draft({ ...l3Draft, tone: e.target.value }),
                }),
                h('span', { style: { ...MUTED, paddingTop: 6 } }, '事实'),
                h('textarea', {
                  style: { ...INPUT, minHeight: 92, resize: 'vertical', fontFamily: 'inherit', lineHeight: 1.5 },
                  value: l3Draft.facts,
                  placeholder: '一条一行。固定的长期事实放这里，比如：用户偏好简洁的回复',
                  onChange: (e) => setL3Draft({ ...l3Draft, facts: e.target.value }),
                }),
                h('span', { style: { ...MUTED, paddingTop: 6 } }, '规则'),
                h('textarea', {
                  style: { ...INPUT, minHeight: 62, resize: 'vertical', fontFamily: 'inherit', lineHeight: 1.5 },
                  value: l3Draft.rules,
                  placeholder: '一条一行。例如：不主动发广告',
                  onChange: (e) => setL3Draft({ ...l3Draft, rules: e.target.value }),
                })
              ),
              h('div', { style: { display: 'flex', alignItems: 'center', gap: 10, marginTop: 10 } },
                h('button', { style: l3Busy ? BTN_DISABLED : BTN_PRIMARY, disabled: l3Busy, onClick: saveL3 }, l3Busy ? '保存中…' : '保存改动'),
                h('span', { style: { ...MUTED, fontSize: 11.5 } },
                  '现在生效的严格模式：' + ((l3Data && l3Data.strictMode) ? '开' : '关') +
                  (l3Data && l3Data.dataRoot ? (' · 数据目录 ' + l3Data.dataRoot) : ''))
              ),
              l3Notice ? h('div', { style: { marginTop: 8, fontSize: 12.5, color: l3Notice.indexOf('失败') >= 0 ? COLOR_ERR : COLOR_OK } }, l3Notice) : null,
              l3Proposals.filter((p) => p.status === 'pending').length
                ? h('div', { style: { marginTop: 12, paddingTop: 10, borderTop: '1px solid ' + COLOR_BORDER } },
                    h('div', { style: { fontSize: 12.5, fontWeight: 600, marginBottom: 6 } }, 'Agent 提交的修改申请'),
                    ...l3Proposals.filter((p) => p.status === 'pending').map((p) => h('div', {
                      key: p.id,
                      style: { padding: '8px 0', borderBottom: '1px solid ' + COLOR_BORDER },
                    },
                      h('div', { style: { fontSize: 12.5 } }, (p.reason || '（没写理由）') + ' · ' + (p.created_at || p.ts || '')),
                      h('div', { style: { ...MUTED, fontSize: 12, marginTop: 4, whiteSpace: 'pre-wrap' } },
                        JSON.stringify(p.fields || p.patch || {}, null, 0)),
                      h('div', { style: { display: 'flex', gap: 8, marginTop: 6 } },
                        h('button', { style: BTN_PRIMARY, disabled: l3Busy, onClick: () => decideL3(p.id, 'approve') }, '批准'),
                        h('button', { style: BTN, disabled: l3Busy, onClick: () => decideL3(p.id, 'reject') }, '驳回')
                      )
                    ))
                  )
                : null
            )
      )

      const candidatesCard = h('div', { style: CARD },
        h('div', { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10, marginBottom: 6 } },
          h('div', { style: { fontSize: 13.5, fontWeight: 600 } }, '待处理候选' + (candList.length ? ('（' + candList.length + ' 条）') : '')),
          h('button', { style: BTN, onClick: () => loadCandidates(l3StoreId), disabled: !l3StoreId }, '刷新')
        ),
        h('div', { style: { ...MUTED, lineHeight: 1.6, marginBottom: 6 } },
          '来源不够硬、没进默认召回的条目会先放这里。批准后才会进入项目库的默认召回；驳回是终态，不会复活。'),
        candError ? h('div', { style: { color: COLOR_ERR, fontSize: 12.5 } }, '读取候选失败：' + candError) : null,
        candNotice ? h('div', { style: { marginBottom: 6, fontSize: 12.5, color: candNotice.indexOf('失败') >= 0 ? COLOR_ERR : COLOR_OK } }, candNotice) : null,
        !candList.length
          ? h('div', { style: MUTED }, '没有待处理的候选。')
          : h('div', { style: { display: 'flex', flexDirection: 'column', gap: 8 } },
              ...candList.map((c) => h('div', { key: c.id, style: { ...CARD, padding: '8px 10px' } },
                h('div', { style: { fontSize: 12.5, whiteSpace: 'pre-wrap' } }, c.content || ''),
                h('div', { style: { ...MUTED, fontSize: 11.5, marginTop: 4 } },
                  (c.topic ? ('话题 ' + c.topic + ' · ') : '') + '创建 ' + (c.created_at || c.date || '') +
                  (c.admission_reason ? (' · 原因 ' + c.admission_reason) : '') +
                  (Array.isArray(c.evidence_refs) && c.evidence_refs.length ? (' · 证据 ' + c.evidence_refs.join(', ')) : ' · 无证据引用')),
                candConfirm && candConfirm.id === c.id && candConfirm.kind === 'approve'
                  ? h('div', { style: { marginTop: 6, fontSize: 12, color: COLOR_WARN } },
                      '批准后这条会进入项目库的默认召回，每一轮都可能被注入。确定批准？',
                      h('div', { style: { display: 'flex', gap: 8, marginTop: 6 } },
                        h('button', { style: BTN_PRIMARY, disabled: candBusy === c.id + ':approve', onClick: () => decideCandidate(c.id, 'approve') }, '确认批准'),
                        h('button', { style: BTN, onClick: () => setCandConfirm(null) }, '取消')
                      )
                    )
                  : h('div', { style: { display: 'flex', gap: 8, marginTop: 6 } },
                      h('button', { style: BTN, disabled: !!candBusy, onClick: () => { setCandConfirm({ id: c.id, kind: 'approve' }); setCandNotice('') } }, '批准…'),
                      h('button', { style: BTN, disabled: !!candBusy, onClick: () => decideCandidate(c.id, 'reject') }, candBusy === c.id + ':reject' ? '处理中…' : '驳回')
                    )
              ))
            )
      )

      // ---------- 记录工具提示词卡片 ----------
      const promptUsable = promptScopeUsable(promptScope, personaReady)
      const scopeSelect = () => h('select', {
        style: INPUT,
        value: promptScope,
        onChange: (e) => {
          setPromptScope(e.target.value)
          setPromptError('')
          setPromptNotice('')
          setProposalError('')
          setProposalNotice('')
        },
      },
        h('option', { value: 'project' }, '项目记忆'),
        h('option', { value: 'persona' }, '人格记忆')
      )

      const toolPromptsCard = h('div', { style: CARD },
        h('div', { style: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10, marginBottom: 6, flexWrap: 'wrap' } },
          h('div', { style: { fontSize: 13.5, fontWeight: 600 } }, '记录工具提示词'),
          h('div', { style: { display: 'flex', alignItems: 'center', gap: 8 } },
            scopeSelect(),
            h('button', {
              style: BTN,
              disabled: promptLoading || !promptUsable,
              onClick: () => loadToolPrompts(promptScope),
            }, promptLoading ? '读取中…' : '刷新')
          )
        ),
        h('div', { style: { ...MUTED, lineHeight: 1.6, marginBottom: 6 } },
          '改的是记录工具的提示词模板（随手记 / 小结 / 长期笔记 / 前言 / 画像 / 行为规则）。保存后，新会话或刷新后注入的模板就会用新的；空内容会被拒绝。'),
        !promptUsable
          ? h('div', { style: { color: COLOR_WARN, fontSize: 12.5 } }, PERSONA_SCOPE_HINT)
          : h('div', null,
              promptError ? h('div', { style: { color: COLOR_ERR, fontSize: 12.5, marginBottom: 6 } }, promptError) : null,
              promptNotice ? h('div', { style: { color: COLOR_OK, fontSize: 12.5, marginBottom: 6 } }, promptNotice) : null,
              promptLoading && !promptData ? h('div', { style: MUTED }, '正在读取…') : null,
              promptData
                ? h('div', null,
                    h('div', { style: { ...MUTED, fontSize: 11.5, marginBottom: 4 } },
                      promptData.store
                        ? ('正在编辑：' + (promptData.store.name || promptData.store.id || '') + (promptData.store.id ? ('（' + promptData.store.id + '）') : ''))
                        : ''),
                    ...promptData.tools.map((tool) => {
                      const draft = promptDrafts[tool.id] || { md: tool.md || '', title: tool.title || '', enabled: tool.enabled !== false }
                      const hist = promptHistory[tool.id]
                      const isSaving = promptBusy === tool.id + ':save'
                      const isRestoring = promptBusy === tool.id + ':restore'
                      return h('div', { key: tool.id, style: { ...CARD, padding: '10px 12px', marginTop: 8 } },
                        h('div', { style: { display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' } },
                          h('input', {
                            style: { ...INPUT, width: 190, fontWeight: 600 },
                            value: draft.title,
                            maxLength: 30,
                            onChange: (e) => setPromptDrafts({ ...promptDrafts, [tool.id]: { ...draft, title: e.target.value } }),
                          }),
                          h('span', { style: { ...MUTED, fontSize: 11 } }, draft.title.length + '/30'),
                          h('label', { style: { display: 'flex', alignItems: 'center', gap: 5, fontSize: 12.5, cursor: 'pointer' } },
                            h('input', {
                              type: 'checkbox',
                              checked: draft.enabled === true,
                              onChange: (e) => setPromptDrafts({ ...promptDrafts, [tool.id]: { ...draft, enabled: e.target.checked } }),
                            }),
                            '启用'
                          ),
                          h('span', { style: { ...MUTED, fontSize: 11 } }, '归档 ' + (tool.archiveCount || 0) + ' 版'),
                          h('span', {
                            style: {
                              fontSize: 11,
                              color: tool.isDefault ? COLOR_SECONDARY : COLOR_WARN,
                              border: '1px solid ' + (tool.isDefault ? COLOR_SECONDARY : COLOR_WARN),
                              borderRadius: 999,
                              padding: '1px 7px',
                            },
                          }, tool.isDefault ? '默认' : '已改')
                        ),
                        h('textarea', {
                          style: { ...INPUT, width: '100%', minHeight: 170, marginTop: 8, resize: 'vertical', fontFamily: MONO_FONT, lineHeight: 1.55, whiteSpace: 'pre' },
                          rows: 10,
                          value: draft.md,
                          onChange: (e) => setPromptDrafts({ ...promptDrafts, [tool.id]: { ...draft, md: e.target.value } }),
                        }),
                        h('details', { style: { marginTop: 6 } },
                          h('summary', { style: { ...MUTED, cursor: 'pointer', fontSize: 12 } }, '看渲染效果（注入到对话里的样子）'),
                          h('div', {
                            style: { ...CARD, padding: '8px 10px', marginTop: 6, whiteSpace: 'pre-wrap', fontSize: 12, lineHeight: 1.55, maxHeight: 260, overflow: 'auto' },
                          }, tool.rendered || '（空）')
                        ),
                        h('div', { style: { display: 'flex', alignItems: 'center', gap: 8, marginTop: 8, flexWrap: 'wrap' } },
                          h('button', {
                            style: isSaving ? BTN_DISABLED : BTN_PRIMARY,
                            disabled: !!promptBusy,
                            onClick: () => saveToolPrompt(tool.id),
                          }, isSaving ? '保存中…' : '保存'),
                          h('button', {
                            style: isRestoring ? BTN_DISABLED : BTN,
                            disabled: !!promptBusy || tool.isDefault === true,
                            onClick: () => restoreToolPrompt(tool.id),
                          }, isRestoring ? '恢复中…' : '恢复默认'),
                          h('button', {
                            style: BTN,
                            disabled: !!promptBusy,
                            onClick: () => toggleToolHistory(tool.id),
                          }, hist && hist.open ? '收起历史' : '历史版本')
                        ),
                        hist && hist.open
                          ? h('div', { style: { marginTop: 8, paddingTop: 8, borderTop: '1px solid ' + COLOR_BORDER } },
                              hist.loading
                                ? h('div', { style: MUTED }, '正在读取历史…')
                                : hist.error
                                  ? h('div', { style: { color: COLOR_ERR, fontSize: 12.5 } }, '读取历史失败：' + hist.error)
                                  : !hist.versions.length
                                    ? h('div', { style: MUTED }, '还没有历史版本（保存或恢复默认后会产生）。')
                                    : h('div', { style: { display: 'flex', flexDirection: 'column', gap: 6 } },
                                        ...hist.versions.map((v) => h('details', { key: v.id },
                                          h('summary', { style: { ...MUTED, cursor: 'pointer', fontSize: 12 } },
                                            (shortTime(v.savedAt) || '时间未知') + ' · ' + (v.chars || 0) + ' 字'),
                                          h('div', {
                                            style: { ...CARD, padding: '8px 10px', marginTop: 4, whiteSpace: 'pre-wrap', fontSize: 12, lineHeight: 1.55, maxHeight: 240, overflow: 'auto' },
                                          }, v.md || '')
                                        ))
                                      )
                            )
                          : null
                      )
                    })
                  )
                : (!promptLoading && !promptError ? h('div', { style: MUTED }, '还没有加载到提示词模板。') : null)
            )
      )

      // ---------- 锚修改提案卡片 ----------
      const anchorCard = h('div', { style: CARD },
        h('div', { style: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10, marginBottom: 6, flexWrap: 'wrap' } },
          h('div', { style: { fontSize: 13.5, fontWeight: 600 } },
            '锚修改提案' + (proposalList.length ? ('（' + proposalList.length + ' 条）') : '')),
          h('div', { style: { display: 'flex', alignItems: 'center', gap: 8 } },
            scopeSelect(),
            h('button', {
              style: BTN,
              disabled: proposalLoading || !promptUsable,
              onClick: () => loadProposals(promptScope),
            }, proposalLoading ? '读取中…' : '刷新')
          )
        ),
        h('div', { style: { ...MUTED, lineHeight: 1.6, marginBottom: 6 } },
          'Agent 只能提交修改「前言 / 画像 / 行为规则」的提案，要在这里批准才会生效。批准会写入锚文件，并把旧版本归档留档；驳回是终态。'),
        !promptUsable
          ? h('div', { style: { color: COLOR_WARN, fontSize: 12.5 } }, PERSONA_SCOPE_HINT)
          : h('div', null,
              proposalError ? h('div', { style: { color: COLOR_ERR, fontSize: 12.5, marginBottom: 6 } }, proposalError) : null,
              proposalNotice ? h('div', { style: { color: COLOR_OK, fontSize: 12.5, marginBottom: 6 } }, proposalNotice) : null,
              proposalLoading && !proposalList.length ? h('div', { style: MUTED }, '正在读取…') : null,
              !proposalLoading && !proposalList.length && !proposalError
                ? h('div', { style: MUTED }, '还没有修改提案。')
                : null,
              proposalList.length
                ? h('div', { style: { display: 'flex', flexDirection: 'column', gap: 8 } },
                    ...proposalList.map((p) => {
                      const statusColor = ANCHOR_STATUS_COLOR[p.status] || COLOR_SECONDARY
                      return h('div', { key: p.id, style: { ...CARD, padding: '10px 12px' } },
                        h('div', { style: { display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' } },
                          h('span', { style: { fontSize: 12.5, fontWeight: 600 } }, ANCHOR_KIND_TEXT[p.kind] || p.kind),
                          h('span', {
                            style: { fontSize: 11, color: statusColor, border: '1px solid ' + statusColor, borderRadius: 999, padding: '1px 7px' },
                          }, ANCHOR_STATUS_TEXT[p.status] || p.status),
                          h('span', { style: { ...MUTED, fontSize: 11 } },
                            (shortTime(p.createdAt) || '时间未知') + (p.createdBy ? (' · ' + p.createdBy) : ''))
                        ),
                        h('div', { style: { ...MUTED, fontSize: 12, marginTop: 4 } }, '理由：' + (p.reason || '（没写理由）')),
                        h('details', { style: { marginTop: 4 } },
                          h('summary', { style: { ...MUTED, cursor: 'pointer', fontSize: 12 } }, '提案内容：' + clip(p.content, 60)),
                          h('div', {
                            style: { ...CARD, padding: '8px 10px', marginTop: 4, whiteSpace: 'pre-wrap', fontSize: 12, lineHeight: 1.55, maxHeight: 240, overflow: 'auto' },
                          }, p.content || '（空）')
                        ),
                        p.decidedAt
                          ? h('div', { style: { ...MUTED, fontSize: 11, marginTop: 4 } },
                              (ANCHOR_STATUS_TEXT[p.status] || p.status) + '于 ' + (shortTime(p.decidedAt) || '时间未知') + (p.decidedBy ? (' · ' + p.decidedBy) : ''))
                          : null,
                        p.status === 'pending'
                          ? h('div', { style: { display: 'flex', gap: 8, marginTop: 6 } },
                              h('button', {
                                style: proposalBusy === p.id + ':approve' ? BTN_DISABLED : BTN_PRIMARY,
                                disabled: !!proposalBusy,
                                onClick: () => decideProposal(p.id, 'approve'),
                              }, proposalBusy === p.id + ':approve' ? '处理中…' : '批准'),
                              h('button', {
                                style: BTN,
                                disabled: !!proposalBusy,
                                onClick: () => decideProposal(p.id, 'reject'),
                              }, proposalBusy === p.id + ':reject' ? '处理中…' : '驳回')
                            )
                          : null
                      )
                    })
                  )
                : null
            )
      )

      const memoryPathCard = h('div', { style: CARD },
        h('div', { style: { fontSize: 13.5, fontWeight: 600, marginBottom: 8 } }, '项目记忆和人格文件'),
        h('div', { style: { display: 'grid', gridTemplateColumns: '92px 1fr auto', rowGap: 8, columnGap: 10, alignItems: 'center' } },
          h('span', { style: MUTED }, '项目文件夹'),
          h('input', {
            style: INPUT,
            value: memDraft.projectDir,
            placeholder: (memCfg && memCfg.config && memCfg.config.projectDirSet)
              ? '已绑定，留空 = 保持不变（填新路径换绑）'
              : '填你的项目文件夹路径，例如 D:\\my-project',
            onChange: (e) => setMemDraft({ ...memDraft, projectDir: e.target.value }),
          }),
          h('button', {
            style: memBusy === 'projectDir' ? BTN_DISABLED : BTN,
            disabled: memBusy === 'projectDir',
            onClick: () => applyMemoryPath('projectDir'),
          }, memBusy === 'projectDir' ? '处理中…' : '绑定项目记忆'),
          h('span', { style: { ...MUTED, fontSize: 11.5, gridColumn: '2 / 4' } },
            '同一个文件夹下的对话会自动找到或新建同一个项目记忆库，多个 Agent 共用它。只记目录，不上传文件。'),
          h('span', { style: MUTED }, '人格文件夹'),
          h('input', {
            style: INPUT,
            value: memDraft.personaDir,
            placeholder: (memCfg && memCfg.config && memCfg.config.personaDirSet)
              ? '已导入过，留空 = 保持不变（填新路径重新导入）'
              : '填一个文件夹路径，里面放 .md 人格文件',
            onChange: (e) => setMemDraft({ ...memDraft, personaDir: e.target.value }),
          }),
          h('button', {
            style: memBusy === 'personaDir' ? BTN_DISABLED : BTN,
            disabled: memBusy === 'personaDir',
            onClick: () => applyMemoryPath('personaDir'),
          }, memBusy === 'personaDir' ? '导入中…' : '导入人格记忆'),
          h('span', { style: { ...MUTED, fontSize: 11.5, gridColumn: '2 / 4' } },
            '会把文件夹里的所有 .md 文件合并存进人格记忆库；导入本身不注入，要在下面明确打开人格记忆并指定库。'),
          h('span', { style: MUTED }, '人格记忆'),
          h('label', { style: { ...MUTED, display: 'flex', alignItems: 'center', gap: 6 } },
            h('input', {
              type: 'checkbox',
              checked: memDraft.personaEnabled === true,
              onChange: (e) => setMemDraft({ ...memDraft, personaEnabled: e.target.checked }),
            }),
            '默认关闭；打开后只注入指定人格库'
          ),
          h('button', {
            style: memBusy === 'personaSwitch' ? BTN_DISABLED : BTN,
            disabled: memBusy === 'personaSwitch',
            onClick: applyPersonaSwitch,
          }, memBusy === 'personaSwitch' ? '处理中…' : '保存开关'),
          h('span', { style: MUTED }, '人格库 ID'),
          h('input', {
            style: INPUT,
            value: memDraft.personaId,
            placeholder: '留空 = 保持现有绑定，没有则用默认人格库',
            onChange: (e) => setMemDraft({ ...memDraft, personaId: e.target.value }),
          }),
          h('span', { style: { ...MUTED, fontSize: 11.5, gridColumn: '2 / 4' } },
            ((memCfg && memCfg.config && memCfg.config.personaIdSet)
              ? '当前已绑定指定人格库；'
              : '当前未绑定（用默认人格库）；')
            + '输入框留空保存不会改动绑定，填了 ID 才会换绑。人格库和项目记忆库分开存；不打开则完全不创建、不读取、不注入人格库。'),
          h('span', { style: MUTED }, '长期笔记'),
          h('label', { style: { ...MUTED, display: 'flex', alignItems: 'center', gap: 6 } },
            h('input', {
              type: 'checkbox',
              checked: memDraft.notesInjectionEnabled !== false,
              onChange: (e) => setMemDraft({ ...memDraft, notesInjectionEnabled: e.target.checked }),
            }),
            '注入长期笔记（diary/notes）摘要'
          ),
          h('button', {
            style: memBusy === 'notesInjection' ? BTN_DISABLED : BTN,
            disabled: memBusy === 'notesInjection',
            onClick: applyNotesInjection,
          }, memBusy === 'notesInjection' ? '处理中…' : '保存开关'),
          h('span', { style: { ...MUTED, fontSize: 11.5, gridColumn: '2 / 4' } },
            '打开后每次对话会带上长期笔记的摘要；关闭只是不注入，笔记本身还在。'),
          h('span', { style: MUTED }, '对方称呼'),
          h('input', {
            style: INPUT,
            value: memDraft.userLabel,
            placeholder: '注入对话里对方的标签（默认：用户）',
            onChange: (e) => setMemDraft({ ...memDraft, userLabel: e.target.value }),
          }),
          h('button', {
            style: memBusy === 'injectionLabels' ? BTN_DISABLED : BTN,
            disabled: memBusy === 'injectionLabels',
            onClick: applyInjectionLabels,
          }, memBusy === 'injectionLabels' ? '处理中…' : '保存称呼'),
          h('span', { style: { ...MUTED, fontSize: 11.5, gridColumn: '2 / 4' } },
            '对话记录里对方的标签，留空恢复默认「用户」。'),
          h('span', { style: MUTED }, '我的称呼'),
          h('input', {
            style: INPUT,
            value: memDraft.assistantLabel,
            placeholder: '注入对话里自己的标签（默认：助手）',
            onChange: (e) => setMemDraft({ ...memDraft, assistantLabel: e.target.value }),
          }),
          h('span', { style: { ...MUTED, fontSize: 11.5, gridColumn: '2 / 4' } },
            '自己的标签，留空恢复默认「助手」；最多 16 个字。')
        ),
        memNotice
          ? h('div', { style: { marginTop: 9, fontSize: 12.5, color: memNotice.kind === 'ok' ? COLOR_OK : COLOR_ERR } }, memNotice.text)
          : null
      )

      // ---------- 调参部分 ----------
      const statusCard = h('div', { style: CARD },
        h('div', { style: { display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10, marginBottom: 8 } },
          h('div', { style: { fontSize: 13.5, fontWeight: 600 } }, '运行状态'),
          h('div', { style: { display: 'flex', gap: 8 } },
            h('button', { style: BTN, onClick: loadState, disabled: loading }, loading ? '读取中…' : '刷新'),
            h('button', { style: BTN, onClick: resetAll, disabled: busy === '__reset__' }, '全部恢复默认')
          )
        ),
        state
          ? h('div', { style: { display: 'grid', gridTemplateColumns: 'auto 1fr', columnGap: 12, rowGap: 4, fontSize: 12 } },
              h('span', { style: MUTED }, '程序目录'),
              h('span', { style: { fontSize: 11.5 } },
                (cfg && cfg.config && cfg.config.repoDirSet) ? '已配置' : '未配置（去下面连接设置填）'),
              h('span', { style: MUTED }, '记录检查'),
              h('span', { style: { color: state.chain && state.chain.ok ? COLOR_OK : COLOR_ERR } },
                state.chain && state.chain.ok
                  ? (state.fileExists ? '完整，没被改动' : '正常（还没改过，第一次改的时候会建记录）')
                  : ('第 ' + (state.chain && state.chain.brokenAt ? state.chain.brokenAt : '?') + ' 条之后对不上')),
              (state.compat && !state.compat.ok)
                ? [
                    h('span', { key: 'vk', style: MUTED }, '版本'),
                    h('span', { key: 'vv', style: { fontSize: 11.5, color: COLOR_ERR, wordBreak: 'break-all' } },
                      '运行时版本不兼容，改动会被拒绝：' + (state.compat.errors || []).join('；')),
                  ]
                : null,
              h('span', { style: MUTED }, '生效方式'),
              h('span', { style: { fontSize: 11.5 } }, '改完下一次用到时就生效，不用重启')
            )
          : h('div', { style: { ...MUTED, color: loadError ? COLOR_ERR : COLOR_SECONDARY } },
              loading ? '正在读取…' : ('读不到记忆程序的状态：' + (loadError || '未知错误')))
      )

      const configCard = h('div', { style: CARD },
        h('div', { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 8 } },
          h('div', { style: { fontSize: 13.5, fontWeight: 600 } }, '连接设置'),
          h('span', { style: { ...MUTED, fontSize: 11.5 } },
            (cfg && cfg.config && cfg.config.repoDirSet) ? '程序目录已配置（留空 = 保持不变）' : '')
        ),
        h('div', { style: { display: 'grid', gridTemplateColumns: '92px 1fr', rowGap: 8, columnGap: 10, alignItems: 'center' } },
          h('span', { style: MUTED }, '程序目录'),
          h('input', {
            style: INPUT,
            value: cfgDraft.repoDir,
            placeholder: (cfg && cfg.config && cfg.config.repoDirSet)
              ? '已设置，留空 = 保持不变'
              : '放着 project-convergence 的文件夹',
            onChange: (e) => setCfgDraft({ ...cfgDraft, repoDir: e.target.value }),
          }),
          h('span', { style: MUTED }, '数据目录'),
          h('input', {
            style: INPUT,
            value: cfgDraft.dataDir,
            placeholder: (cfg && cfg.config && cfg.config.dataDirSet)
              ? '已设置，留空 = 保持不变'
              : '留空 = 用默认位置（一般不用填）',
            onChange: (e) => setCfgDraft({ ...cfgDraft, dataDir: e.target.value }),
          }),
          h('span', { style: MUTED }, 'Python 程序'),
          h('input', {
            style: INPUT,
            value: cfgDraft.python,
            placeholder: 'python（或填完整路径）',
            onChange: (e) => setCfgDraft({ ...cfgDraft, python: e.target.value }),
          }),
          h('span', { style: MUTED }, '自定义记忆库根'),
          h('label', { style: { ...MUTED, display: 'flex', alignItems: 'center', gap: 6, fontSize: 12 } },
            h('input', {
              type: 'checkbox',
              checked: cfgDraft.memoryRootChecked === true,
              onChange: (e) => setCfgDraft({ ...cfgDraft, memoryRootChecked: e.target.checked }),
            }),
            '使用自定义记忆库根（默认关闭，一般不用开）'
          ),
          h('span'),
          h('input', {
            style: INPUT,
            value: cfgDraft.memoryRoot,
            placeholder: (cfg && cfg.config && cfg.config.memoryRootSet)
              ? '已设置，勾选时留空 = 保持；取消勾选并保存 = 关闭'
              : '勾选后填一个已存在的文件夹绝对路径',
            onChange: (e) => setCfgDraft({ ...cfgDraft, memoryRoot: e.target.value }),
          }),
          h('span', { style: { ...MUTED, fontSize: 11.5, gridColumn: '1 / 3' } },
            '开启后记忆插件和调参桥都会改用这个文件夹当记忆根（版本兼容门也检查这里的登记表）；默认关闭时用系统默认位置。')
        ),
        h('div', { style: { display: 'flex', alignItems: 'center', gap: 10, marginTop: 10 } },
          h('button', { style: cfgSaving ? BTN_DISABLED : BTN, onClick: saveConfig, disabled: cfgSaving }, cfgSaving ? '保存中…' : '保存设置'),
          cfgNotice ? h('span', { style: { ...MUTED, fontSize: 11.5, color: cfgNotice === '已保存' ? COLOR_OK : COLOR_ERR } }, cfgNotice) : null
        )
      )

      const noticeBar = notice
        ? h('div', {
            style: {
              ...CARD,
              padding: '8px 12px',
              fontSize: 12.5,
              color: notice.kind === 'ok' ? COLOR_OK : COLOR_ERR,
              borderColor: notice.kind === 'ok' ? COLOR_OK : COLOR_ERR,
            },
          }, notice.text)
        : null

      const reasonRow = h('div', { style: { display: 'flex', alignItems: 'center', gap: 10 } },
        h('span', { style: { ...MUTED, fontSize: 12.5, whiteSpace: 'nowrap' } }, '为什么改'),
        h('input', {
          style: { ...INPUT, flex: 1 },
          value: reason,
          placeholder: '写一句原因，以后能看出是谁为什么改的',
          onChange: (e) => setReason(e.target.value),
        })
      )

      const groups = (state && state.groups) || []
      const knobs = (state && state.knobs) || []
      const knobLabel = {}
      for (const k of knobs) knobLabel[k.key] = k.label
      const groupCards = groups.map((group) => {
        const items = knobs.filter((k) => k.group === group.id)
        if (!items.length) return null
        return h('div', { key: group.id, style: { display: 'flex', flexDirection: 'column', gap: 8 } },
          h('div', { style: { fontSize: 13.5, fontWeight: 600, marginTop: 2 } }, group.label),
          ...items.map((knob) => {
            const raw = local[knob.key] !== undefined ? local[knob.key] : String(knob.value)
            const num = Number(raw)
            const valid = raw !== '' && Number.isFinite(num)
            const dirty = valid && num !== knob.value
            const isBusy = busy === knob.key
            const isFlag = knob.key === 'MEMORY_CANDIDATE_MODE' || (knob.min === 0 && knob.max === 1 && knob.step === 1)
            if (isFlag) {
              const checked = valid ? num === 1 : knob.value === 1
              return h('div', { key: knob.key, style: { ...CARD, padding: '10px 12px' } },
                h('div', { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10 } },
                  h('label', { style: { display: 'flex', alignItems: 'center', gap: 8, fontSize: 13, fontWeight: 500, cursor: 'pointer' } },
                    h('input', {
                      type: 'checkbox',
                      checked,
                      onChange: (e) => setLocal({ ...local, [knob.key]: e.target.checked ? '1' : '0' }),
                    }),
                    knob.label
                  ),
                  h('div', { style: { display: 'flex', alignItems: 'center', gap: 8, flexShrink: 0 } },
                    h('span', { style: { fontSize: 11, color: knob.source === 'ledger' ? COLOR_WARN : COLOR_SECONDARY, border: '1px solid ' + (knob.source === 'ledger' ? COLOR_WARN : COLOR_SECONDARY), borderRadius: 999, padding: '1px 7px' } }, knob.source === 'ledger' ? '改过' : '默认值'),
                    h('button', { style: dirty && !isBusy ? BTN_PRIMARY : BTN_DISABLED, disabled: !dirty || isBusy, onClick: () => applyKnob(knob) }, isBusy ? '保存中…' : '应用')
                  )
                ),
                h('div', { style: { ...MUTED, fontSize: 11.5, marginTop: 4, lineHeight: 1.5 } },
                  knob.desc + ' 开启后：候选会增多，自动召回可能减少；只影响之后的新写入，旧条目不变。'),
                h('div', { style: { ...MUTED, fontSize: 11, marginTop: 6 } },
                  '现在生效 ' + (knob.value === 1 ? '开' : '关') + ' · 默认 ' + (knob.default === 1 ? '开' : '关') +
                  (knob.source === 'ledger' && knob.ts ? (' · ' + shortTime(knob.ts) + ' ' + (knob.actor || '')) : ''))
              )
            }
            const sourceChip = knob.source === 'ledger'
              ? { text: '改过', color: COLOR_WARN }
              : { text: '默认值', color: COLOR_SECONDARY }
            return h('div', { key: knob.key, style: { ...CARD, padding: '10px 12px' } },
              h('div', { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', gap: 10 } },
                h('div', { style: { fontSize: 13, fontWeight: 500 } }, knob.label),
                h('div', { style: { display: 'flex', alignItems: 'center', gap: 8, flexShrink: 0 } },
                  h('span', { style: { fontSize: 11, color: sourceChip.color, border: '1px solid ' + sourceChip.color, borderRadius: 999, padding: '1px 7px' } }, sourceChip.text),
                  h('span', { style: { ...MUTED, fontSize: 11 } }, '范围 ' + knob.min + ' – ' + knob.max)
                )
              ),
              h('div', { style: { ...MUTED, fontSize: 11.5, marginTop: 4, lineHeight: 1.5 } }, knob.desc),
              h('div', { style: { display: 'flex', alignItems: 'center', gap: 10, marginTop: 8 } },
                h('input', {
                  type: 'range',
                  min: knob.min,
                  max: knob.max,
                  step: knob.step,
                  value: valid ? num : knob.value,
                  style: { flex: 1, accentColor: COLOR_BRAND, minWidth: 60 },
                  onChange: (e) => setLocal({ ...local, [knob.key]: e.target.value }),
                }),
                h('input', {
                  type: 'number',
                  min: knob.min,
                  max: knob.max,
                  step: knob.step,
                  value: raw,
                  style: { ...INPUT, width: 92 },
                  onChange: (e) => setLocal({ ...local, [knob.key]: e.target.value }),
                }),
                h('button', {
                  style: dirty && !isBusy ? BTN_PRIMARY : BTN_DISABLED,
                  disabled: !dirty || isBusy,
                  onClick: () => applyKnob(knob),
                }, isBusy ? '保存中…' : '应用')
              ),
              h('div', { style: { display: 'flex', justifyContent: 'space-between', gap: 10, marginTop: 6, fontSize: 11, color: COLOR_SECONDARY } },
                h('span', null, '现在生效 ' + knob.value + ' · 默认 ' + knob.default +
                  (knob.source === 'ledger' && knob.ts ? (' · ' + shortTime(knob.ts) + ' ' + (knob.actor || '')) : '')),
                h('span', { style: { color: valid && (num < knob.min || num > knob.max) ? COLOR_ERR : COLOR_SECONDARY } },
                  valid && (num < knob.min || num > knob.max) ? '超出范围' : (dirty ? '有改动，还没保存' : ''))
              )
            )
          })
        )
      })

      const events = (state && state.events) || []
      const eventsCard = h('div', { style: CARD },
        h('div', { style: { fontSize: 13.5, fontWeight: 600, marginBottom: 8 } }, '最近改了什么'),
        events.length
          ? h('div', { style: { display: 'flex', flexDirection: 'column', gap: 6 } },
              ...events.slice(0, 8).map((ev) => h('div', {
                key: ev.id,
                style: { display: 'flex', alignItems: 'baseline', gap: 8, fontSize: 12, paddingBottom: 5, borderBottom: '1px solid ' + COLOR_BORDER, flexWrap: 'wrap' },
              },
                h('span', { style: { ...MUTED, fontSize: 11 } }, shortTime(ev.ts)),
                h('span', { style: { fontSize: 11.5 } }, knobLabel[ev.key] || '某个设置'),
                h('span', { style: { fontSize: 11.5 } },
                  '从 ' + (ev.oldValue === null || ev.oldValue === undefined ? '默认' : String(ev.oldValue)) + ' 改成 ' + String(ev.value)),
                h('span', { style: { ...MUTED, fontSize: 11.5 } }, (ev.actor || '') + (ev.reason ? ' · ' + ev.reason : ''))
              ))
            )
          : h('div', { style: { ...MUTED, fontSize: 12 } }, '还没有改动记录。')
      )

      return h('div', { style: { display: 'flex', flexDirection: 'column', gap: 14, maxWidth: 860, color: COLOR_PRIMARY, fontSize: 13 } },
        h('div', null,
          h('div', { style: { fontSize: 17, fontWeight: 600 } }, '记忆调节'),
          h('div', { style: { ...MUTED, fontSize: 12, marginTop: 3, lineHeight: 1.6 } },
            '在这里管理记忆库、调记忆系统的数字。改完下一次用到就生效，不用重启。看不懂哪一项就问你的 AI 助手。')
        ),
        memoryCard,
        l3Card,
        candidatesCard,
        toolPromptsCard,
        anchorCard,
        memoryPathCard,
        noticeBar,
        statusCard,
        configCard,
        loadError && !state
          ? h('div', { style: { ...CARD, color: COLOR_ERR, fontSize: 12.5 } }, '读不到数字设置：' + loadError + '（先确认上面的程序目录、数据目录和 Python 设置）')
          : null,
        state ? h('div', { style: { fontSize: 13.5, fontWeight: 600, marginTop: 4 } }, '数字设置') : null,
        state ? reasonRow : null,
        ...groupCards,
        eventsCard
      )
    }

    function apply(ctx) {
      ctx.effect(() => ctx.locale.register(LOCALE_NS, DICTS), 'convergence-tuner: dictionaries')
      const labelOf = () => {
        let active = 'zh'
        try {
          active = ctx.locale.getSnapshot().active === 'en' ? 'en' : 'zh'
        } catch {
          active = 'zh'
        }
        return DICTS[active].sectionLabel
      }
      try {
        ctx.slots.inject('settings.section', () => ctx.slots.register({
          name: 'settings.section',
          id: 'convergence-tuner',
          order: 110,
          locale: LOCALE_NS,
          label: labelOf,
        }, TunerSection))
      } catch (err) {
        // 旧宿主没有 settings.section 时，设置入口缺席但不影响其他功能
      }
    }

    exports.apply = apply
    exports.inject = ['slots', 'locale']
    exports.__test = {
      TunerSection, DICTS, valuesFromState, shortTime,
      MEM_TOOL_PROMPTS_URL, MEM_ANCHOR_PROPOSALS_URL,
      ANCHOR_KIND_TEXT, ANCHOR_STATUS_TEXT, PERSONA_SCOPE_HINT,
      promptScopeUsable, buildToolPromptsBody, buildAnchorProposalsBody, initPromptDrafts, getJson,
      // 请求载荷构造（测试用来与 lib/payload.js 的导出逐字段比对一致性）
      buildPersonaSwitchPayload, buildMemoryPathPayload, buildTunerConfigPayload,
    }
    return module.exports
  },
})
