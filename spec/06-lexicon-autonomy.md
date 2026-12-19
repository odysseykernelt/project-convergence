# 06 词块自治（lexicon autonomy）：LLM 提案 → 机械校验 → 约束批准 → 执行 → 记账

版本：`lexicon schema 1`。对应 §4.10「词块自治」——pc 侧替代
「分类名映射表」：LLM 按实际内容分布自主创建/改名/合并词块，硬约束
≤8，目标是不论用户怎么用都自组织自维持。

## §1 骨架与分工

内核**不调 LLM**。宿主在 tidy 路径调 LLM 产出提案（算子+载荷+理由），
内核做机械半边：

```
宿主 LLM 提案 → autonomy.submit()   [机械校验把门，不过也留账 rejected]
      → 约束通道批准（用户确认：聊天前端与驾驶舱前端同一接点）
      → autonomy.execute()          [执行前复验 → 表变更 → 落账 → 提案闭环]
```

算子三种：`block_create / block_rename / block_merge`。

## §2 机械校验（MUST，违反即实现错误）

1. **注册表闭世界**：提案里出现的每个词块名必须能 `resolve()` 到注册表
  （现名直查；旧名经别名/合并链折到现名）。编造的名字一律拒绝并计数
  `lexicon_proposal_rejected`——防幻觉编名。
2. **≤8 硬约束**：现役词块满 8 时 `block_create` **必须**附
   `merge_target`（解析得到现役词块），执行时新块进位、受害者并入新块，
   净块数不涨。未满员时 `merge_target` 必须留空（语义唯一，好审计）。
3. **名字形状**：非空、去首尾空白后 ≤16 字、不得与闭世界内任何名字
  （现名/别名/合并史）撞车——查重一律在**去首尾空白之后**做（带空白的
  撞车名不许绕过校验）。
4. **rename 只认现名**：`old` 必须存在且解析为自身（缺 `old` 直接拒，
  不许静默放过）；`merge` 源目标同规且不得相同。
5. 校验是纯函数：不写任何状态。

## §3 旧条目零改写（与运行时同一设计约定）

- 条目身上的旧标签**一个字不动**。改名/合并全部落在表的
  `alias` / `merged` 映射上，按名字解析时才折到现名（链深护栏 8，防环）。
- 表是带版本的分类表（`version` 每笔变更 +1，JSON 原子写）；**每一笔
  变更同时追加一条事件**进 `lexicon` 哈希链账本（`refs` 挂提案 id）——
  改名事件落账，账是第二重真相，`verify()` 可核对。
- 冷启动种子 = 缺省的 8 类（认识的人与称呼/约定与边界/身体与作息/项目与代码/
  分歧与和解/玩笑与逗趣/暖心的话/自己的判断），与参考运行时的缺省话题词表同名
  （`runtime/persona.py`，词表可随人格整套替换）；种子不落变更账（是基线不是变更）。

## §4 冷却期（保宿主注入前缀的缓存不吃抖动）

`should_propose(prev_dist, cur_dist)` 两道机械闸：

1. **最小间隔**：距上次表变更不足 `COOLDOWN_MIN_INTERVAL_S`（默认 6h）→ 拒。
2. **漂移阈值**：分布全变差距离 `TV = 0.5·Σ|p−q|` 不足
   `DRIFT_THRESHOLD`（默认 0.15）→ 拒。

第三道是调用方纪律：**只在宿主 tidy 路径调用提案**——本方法无从验证
调用时机，宿主必须把调用点钉死在 tidy 路径里（与 P10 同源的缓存考量）。

## §5 退化守卫（结构化告警出口）

`degradation_guard(counts, recall_hits)` 机械判据，产出结构化告警
`[{code, block, detail}]`，内核不发通道——宿主拿去接 P24 式告警：

| code | 判据 | 默认阈值 |
|---|---|---|
| block_starved | 空块且过宽限期 | 宽限 7 天（防新块误报） |
| block_monopoly | 单块占比超线且总量够 | >60%，总量 ≥10 |
| recall_cold | 有量但零召回命中 | 条目 ≥5 且 recall_hits=0 |
| entropy_low | 归一化熵贴地 | <0.35 且非零块 ≥3 |

计数器：`lexicon_guard_runs` / `lexicon_alert`。

## §6 验收（宿主侧读数，内核只备钩子）

看 ref_used 召回率 / verify 通过率 / cache_hit 对照——分别由
`recall_hits` 喂入守卫、账本 `verify()`、宿主 cache 统计承接。
演化目标：不设天花板也不设地板，≤8 是唯一硬形状约束。

## §7 验收用例

| 编号 | 用例 | 期望 |
|---|---|---|
| AC-LX-1 | `validate("block_rename", {"new": ...})`（缺 `old`） | 拒绝，不许静默通过 |
| AC-LX-2 | `block_create` 带首尾空白的撞车名 | strip 后查重，拒绝 |
| AC-LX-3 | 满员 `block_create` 带 `merge_target` | submit→批准→execute 全链走通，净块数不涨，双账留痕 |
| AC-LX-4 | 校验不过的提案 submit | 留账 rejected 且计数 `lexicon_proposal_rejected` |
| AC-LX-5 | 未经约束批准直接 `execute()` | 抛错拒绝 |
| AC-LX-6 | 批准后世界变了再执行 | 执行前复验拦下，响亮失败 |
| AC-LX-7 | rename 骨架走完后数旧标签 | 条目零改写；count_blocks 按映射折现名 |
| AC-LX-8 | 守卫四判据各构造一次 | 结构化告警 code 正确；宽限期内新块不误报；未归档桶不进熵统计 |
| AC-LX-9 | Metrics 注入后走 submit/execute/guard | `lexicon_proposed/_proposal_rejected/_executed/_guard_runs/_alert` 计数齐全 |
