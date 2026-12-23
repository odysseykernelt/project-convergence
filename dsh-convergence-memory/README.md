# dsh-convergence-memory

给 DSH 每个对话开一份**本次对话记忆**，按项目文件夹共用一份**项目记忆**，另有一份全局的**人格记忆**。

- 每个 DSH 会话单独建库，记录最近的对话和助手读文件留下的代码位置。
- 同一个项目文件夹（含子文件夹）下的对话和子 Agent 共用一个项目记忆库；库名可以改，id 和共用关系不变。
- 人格记忆从设置面板填入一个放 `.md` 文件的文件夹导入；**默认关闭**，在配置里把 `personaEnabled` 设为 `true` 并填 `personaId` 后才注入对话，关着时不建人格库。

## 会注入给模型什么

每个 Agent 的提示词里会加一段 `dsh-convergence-memory`：

1. 人格记忆（仅当 `personaEnabled=true` 且 `personaId` 指定了人格库时注入）；
2. 当前项目记忆库的名字、核心内容、最近几条长期记忆；
3. 本对话工作记忆：最近对话 + 最近看过的代码位置；
4. 近期活动线索（L1.5）：Agent 用 `memory_activity` 记下的「进行中」摘要、原话、未完成事项，折叠后仍可见。

都有长度上限，不会把整个库塞进提示词。

## 怎么用

在 DSH 的 **设置 → 记忆调节** 里：

- 填项目文件夹 -> 绑定项目记忆（自动找或新建共享库）；
- 填放 `.md` 的文件夹 -> 导入人格记忆（还要打开人格记忆开关并选人格库）；
- 在星图里双击库名 -> 改名；
- 编辑六个记录工具的提示词模板、查看/批准人格锚提案。

给 Agent 的工具：

- `memory_store`：`status` / `list` / `rename` / `remember` / `recall` / `read`（可带 `query` 过滤，返回长期笔记摘要）/ `notes`（按 `query`/`part`/`limit` 检索长期笔记条目）/ `derived`（列派生/待审记忆，低信任）/ `candidates` / `l3_get` / `l3_propose` / `l3_proposals`
- `memory_search`（只读）：跨会话检索项目记忆、当前会话工作记忆、L1.5 活动线索、人格/核心记忆，按原文子串（多个词是 AND，大小写不敏感）匹配；返回命中库/会话/时间/角色/字段/片段/命中词；查不到时附近邻线索；`scope` 可选 `all`（默认）/`project`/`session`，`limit` 默认 10、最大 30，可用 `start`/`end`（`YYYY-MM` 或 `YYYY-MM-DD`）限定时间。
- `memory_activity`：读写当前会话的近期活动线索（`L1.5_activity_trace.json`）。读：不传任何写入字段；写：传 `summary` / `key_quotes` / `open_items` / `closed`（`closed` 从待办移除已完成项），摘要里「今天/明天/昨天」等相对时间按 `date`（默认当天）换成具体日期；`key_quotes` 留最近 3 条、`open_items` 留最多 8 条，旧+新去重合并；摘要或原话里像密钥的串会被打码。写入先过兼容门。
- `memory_timeline`（只读）：`skeleton` 看整卷月份骨架、`month` 看某月逐日明细（YYYY-MM）、`search` 按关键词/日期范围搜时间线；不写任何记忆
- `memory_annotate`：给长期笔记的某一行（`line_no` 或条目引用 `ref`）加批注，不改原文
- 记录工具（按人格开关决定写进项目库还是人格库）：`memory_note` 一句话随手记录（追加一条，按日期+时段存进时间线的滚动日行，不覆盖同日旧记录）、`memory_summary` 带关键词的小结（进 L2 长期记忆，可被 `recall` 召回）、`memory_notebook` 长期笔记（append-only，带摘要/关键词/类型/来源/引用/`pinned` 置顶）、`memory_anchor_preface` / `memory_anchor_profile` / `memory_anchor_rules` 提交人格锚修改提案（只提案，面板批准后才生效）。每个工具的说明文字是可在设置面板里编辑的模板（占位符 `{{OWNER_NAME}}`、`{{NOTEBOOK_NAME}}`），保存/恢复/历史都留档；关掉的工具在新会话里不再注册，旧会话里也会在 execute 时被拒。派生/候选写入的结果文案会明确说明「不进入默认召回，需在设置页批准」。
- 斜杠命令：`/memory-store list | rename <新名字> | remember <内容> | recall <关键词>`
- **HTTP 鉴权（全部路由）**：所有 HTTP 路由（含 GET 读取）都需要 `x-convergence-token` 请求头；令牌每实例随机生成存于 `<DSH_HOME>/convergence-http-token`（0600），设置面板经同源 `GET /auth` 取一次后带上；跨站/缺令牌/错令牌返回 403，失败响应不携带令牌文件路径。
- **响应脱敏**：`/state`、`/config` 等读取响应不含 `repoDir`/`memoryRoot`/`dataDir`/bridge 绝对路径、`personaDir`、`personaId` 明文或 store 的源路径；只给布尔开关、数量、版本号、库的 id/名称/类型等必要信息。
- **兼容门（写拒绝）**：所有写入口（六个记录工具、`rename`/`remember`、批注、全部 HTTP 写路由）先核对 runtime 版本五元组与 schema：期望值唯一来源是仓库根 `compat.json`（`schema`、`runtimeVersion`、`serviceVersion`、`admissionPolicy` 四个字段，D-7 单源——Node 插件与两个 Python 桥都从它读，不再多处硬编码），要求 `storeSchema=expectedStoreSchema=compat.schema`、`runtimeVersion`/`serviceVersion`/`admissionPolicy` 与 compat.json 精确相等，且 `registrySchema` 与存储 schema 一致；任一不符（含缺字段）拒绝写入并给出实际/期望值，读操作不受限。compat.json 缺失/损坏时 fail closed 拒写。项目 scope 的写工具在会话未绑定项目库时直接报「还没绑定项目记忆库」，不会把空 `store_id` 甩给服务端兜底选库。
- **配置损坏保护（A-05/D-8）**：配置文件区分「文件不存在（首次安装，正常给默认）」与「存在但损坏/字段类型非法/无读取权限」；后者绝不静默回退到默认路径——`runBridge` 拒绝执行并写明原因，配置写入前先原子备份损坏原件为 `*.corrupt-<timestamp>`（原件保留，可显式恢复），权限错误保留原文件不覆盖。最近一次读取状态可通过 `configLoadStatus()` 暴露给状态接口（`/state` 的 `configStatus` 由宿主侧接线，错误文本不含敏感绝对路径）。
- **注入过滤（A-13）**：session 事件里由宿主注入的 `<system-reminder>…</system-reminder>` 段不再被录成用户消息——完整段剥掉保留真人正文；剥完只剩提醒则整条丢弃（`st.query` 也不会被更新）；无闭合标签的截断提醒同样丢弃。
- **桥调用健壮性（D-10）**：Python 桥调用超时（默认 20s）时先 `taskkill /T /F` 杀整棵子进程树（Windows 上 `child.kill()` 只杀主进程），再回退 `child.kill()`；写入口的版本核对结果带 10 秒 TTL 缓存，只有成功核对进缓存。
- **笔记注入开关**：配置新增 `notesInjectionEnabled`（默认 `true`），设为 `false` 时人格注入不再携带长期笔记摘要（注入参数 `include_notes=false`）。
- **项目改绑立即生效**：在面板改绑项目文件夹后，所有活跃会话的注入与记录工具提示词立即切到新库；绑定/导入失败时自动回滚本次配置改动。

## 结构

```text
<memoryRoot>/
  registry.json                     所有记忆库的登记表（名字、类型、绑定）
  stores/<id>/persona/persona.md    人格记忆
  stores/<id>/agent_memory/         项目记忆：L2_long_term.json + L3_core.json
  stores/<id>/working/              对话工作记忆：L0_events.jsonl（哈希链）+ L1_working.json
```

默认 `<memoryRoot>` 是 `~/.dsh/convergence-memory`。

## 配置

`<DSH_HOME>/convergence-memory.json`：

```json
{
  "repoDir": "",
  "memoryRoot": "",
  "projectDir": "",
  "personaDir": "",
  "personaEnabled": false,
  "personaId": "",
  "notesInjectionEnabled": true,
  "userLabel": "",
  "assistantLabel": "",
  "dataDir": "",
  "python": "python"
}
```

- `repoDir` 留空时先看插件自己的位置（插件放在仓库的 `dsh-convergence-memory/` 里时，上一级就是仓库根），再从当前工作目录向上找 `runtime/memory_stores.py`；也认环境变量 `DSH_CONVERGENCE_REPO`。
- `memoryRoot` 留空用默认位置。
- `projectDir` / `personaDir` 是上次在面板里填的路径，可留空。
- `personaEnabled` 默认 `false`；设为 `true` 时 `personaId` 必填（人格库 id 或名字，须唯一）。
- `notesInjectionEnabled` 默认 `true`；设为 `false` 时注入不带长期笔记摘要。
- `userLabel` / `assistantLabel`：注入对话时给用户/助手呼替的称呼（各 ≤16 字，留空用默认「用户/助手」）；设置面板保存后立即生效。
- `dataDir`：记忆调节面板写入的约束/统计目录（`constraints.jsonl`）；原 `dsh-convergence-tuner` 插件的 `dataDir` 会自动回退读取，迁移到本插件后只写新配置。
- 原 `dsh-convergence-tuner` 插件的「记忆调节」面板已合并进本插件：路由统一挂在 `/api/convergence-memory/tuner/{auth,state,apply,reset,config}`，设置页里的入口不变；`repoDir` 未配时会从插件位置/工作目录向上找，也认同目录下的 `project-convergence` 子目录。
- 桥接或 Python 失败时，工具和命令会返回明确的「失败：...」，不静默吞错。

## 安装与测试

在 DSH 插件管理里安装本目录，然后刷新页面：

```text
plugin_manager action:"install_bundle" target:"<仓库路径>/dsh-convergence-memory"
```

测试（在仓库根目录）：

```text
python -m unittest discover -s tests -p "test_*.py"
cd dsh-convergence-memory && node --test
```

发布包已带 `LICENSE`、声明 `engines.node >= 22`，`npm test` 等价 `node --test`；还没发布到 npm。

## 边界

- 旧的 QQ / 飞书机器人记忆不迁移，这个插件只服务 DSH 对话。
- 对话工作记忆是滚动窗口；完整记录在 DSH 会话日志和本库 L0 哈希链里。
- 项目记忆只做简单写入和关键词查找，不替代 `tiered.py` 的自动整理与冲突裁决。
- 原 `dsh-convergence-tuner` 插件已并入本包，不再单独安装或启用。
