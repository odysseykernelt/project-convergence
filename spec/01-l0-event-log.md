# L0 事件记录规范

> 状态：草案 v0.1（M0）
> 对应硬约束：「原文永久留档」「索引不许用行号」「每条 L0 天生带溯源字段」

## 1. 职责

L0 是**唯一真相源**。所有其他层都可以重建，L0 不行——它一旦丢失或改写，整条记忆链就断了。

三条不可违反的性质：

1. **只追加**：永远不修改、不删除、不重排已有记录
2. **稳定 ID**：记录的身份与存储位置无关，不允许用行号、偏移、数组下标引用
3. **可验证**：每条记录能证明「它接在前一条之后」，且能证明「没被改过」

## 2. 记录 schema

一行一条 JSON（JSON Lines），UTF-8 编码，字段名固定为英文。

```json
{
  "schema_version": 1,
  "id": "l0_20261110_231500_7f3a2c",
  "ts": "2026-11-10T23:15:00+08:00",
  "instance": "persona",
  "actor": "user",
  "kind": "message",
  "content": "原始内容，不做摘要",
  "salience": 0.2,
  "visibility": "private",
  "portability": "full",
  "tags": ["外貌"],
  "refs": ["l0_20261109_101200_11ab90"],
  "meta": {},
  "prev_hash": "sha256:9f2c...",
  "hash": "sha256:41d7..."
}
```

### 字段定义

| 字段 | 类型 | 必须 | 说明 |
|---|---|---|---|
| `schema_version` | int | 是 | 当前为 1 |
| `id` | string | 是 | 稳定 ID，格式见 §3 |
| `ts` | string | 是 | ISO 8601，必须带时区偏移 |
| `instance` | string | 是 | 所属实例：`persona` / `task` / `world` 或自定义 |
| `actor` | string | 是 | `user` / `agent` / 子 agent 的实例名 / `system` |
| `kind` | string | 是 | 缺省白名单：`message` / `event` / `tool_result` / `note` / `state_change`；专用账本（如约束账）可在构造时传入自己的白名单收窄或扩展 |
| `content` | string | 是 | 原文，不得为摘要；允许为空串（如纯状态变更） |
| `salience` | number | 是 | 0.0–1.0，规则见 `04-salience.md` |
| `visibility` | string | 是 | `private` / `team` / `global` |
| `portability` | string | 是 | `core` / `summary` / `full` |
| `tags` | string[] | 否 | 自由标签，缺省 `[]` |
| `refs` | anchor[] | 否 | 引用其他记录/原文，形态见 §4.5 |
| `meta` | object | 否 | 宿主扩展，缺省 `{}`；内核不得依赖其内容 |
| `prev_hash` | string | 是 | 同实例内上一条的 `hash`；首条为 `sha256:` + 64 个 `0` |
| `hash` | string | 是 | 本条自身哈希，算法见 §4 |

**必须**：`content` 存原文。摘要是 L1 的职责，L0 里出现「压缩后文本」视为实现错误。

## 3. 稳定 ID

格式：

```
l0_<YYYYMMDD>_<HHMMSS>_<6位随机小写十六进制>
```

- 日期时间取记录创建时的**本地时间**（时区无关，仅用于人眼可读与粗排序）
- 随机段用 `secrets.token_hex(3)` 或等价物，避免同一秒并发碰撞
- **ID 一经分配，永不改变**；移动文件、重建索引、重新排序都不影响 ID
- 引用其他记录**只能用 ID**，禁止写行号、行偏移、数组下标

> 这条来自 AGENT 的三个真实 bug：用行号做锚点，文件一旦重排，目录计数与展开条数静默不一致、钉选改不到目标、月份解析产出畸形分组。行号是**缓存**，不是身份。

### 4.5 锚的四种形态

`refs` 的每一项可以是**纯 ID 字符串**（旧写法，等价于 `ref` 锚），也可以是对象：

```json
{"kind": "quote",   "value": "先问范围，不要猜", "target": "l0_20261110_..."}
{"kind": "numeric", "value": "112 次被拒"}
{"kind": "path",    "value": "runtime/config.py:12"}
{"kind": "ref",     "target": "l0_20261110_..."}
```

| 形态 | 稳定性 | 说明 |
|---|---|---|
| `quote` 原话 | **最硬** | 逐字引用，不依赖文件、路径、环境；仓库没了也成立 |
| `numeric` 数值/指纹 | 硬 | `423 star`、`commit aa737d8`，可独立核对 |
| `ref` L0 ID | 硬 | 本框架默认；前提是 L0 文件还在 |
| `path` 路径+行号 | 软 | 仅作辅助定位，环境一变就死链 |

**必须**：

- `kind` 只能取这四个值
- `ref` 锚必须带 `target`；其余三种必须带 `value`
- L0 写入时**只校验形态**，不校验目标是否存在（跨实例引用合法）
- 「原话」类锚的**逐字性**由 L1 写入时校验，见 `02-l1-summary.md` §3.1

## 4. 哈希链

### 计算方式

```
canonical = json.dumps(record_without_hash, sort_keys=True,
                       separators=(",", ":"), ensure_ascii=False)
hash = "sha256:" + sha256(canonical.encode("utf-8")).hexdigest()
```

- **必须**先移除 `hash` 字段再计算（否则自引用）
- **必须**固定 `sort_keys=True` 与 `separators=(",", ":")`，否则不同实现算出不同值
- **必须**用 UTF-8 编码，`ensure_ascii=False`（中文按原字符编码）

### 链规则

- `prev_hash` 指向**同一 `instance`** 内上一条记录的 `hash`
- 不同实例各自成链，互不交叉
- 校验方式：从最新记录往回，逐条重算 `hash` 并比对 `prev_hash`

### 篡改检测

任何对历史记录的修改都会让**后续所有** `hash` 失配。实现**应当**提供 `verify(instance)` 返回首个断链位置。

代价说明：这是全链校验，O(n)。雏形期数据量小可以直接全链跑；规模化后可以只校验最近 N 条 + 定期全量。

## 5. 写入流程

```
1. 分配 id、ts
2. 取同实例最新记录的 hash 作为 prev_hash（无记录则用全 0）
3. 计算 hash
4. 追加一行到 <instance>.jsonl，flush + fsync
5. 返回 {id, hash}
```

**必须**：
- 追加后 `flush()` 并 `fsync()`——崩溃丢记录比性能重要
- 并发写入同一实例时串行化（文件锁或单写者队列）
- 写失败不得返回成功；不得写「半个记录」（整行一次写入）

## 6. 读取

- 支持按 `id` 精确取
- 支持按时间范围、`tags`、`actor`、`kind` 过滤
- **必须**容忍未知字段（向前兼容）
- 返回时**必须**带原始 `id`，便于上层建立回指

## 7. 与 AGENT 的对应

| 本规范 | AGENT 现状 | 差距 |
|---|---|---|
| 稳定 ID | 笔记用 `行号` 做锚点 | 需改为 ID 锚点 |
| 哈希链 | 无 | 新增 |
| `actor` / `portability` | 无 | 新增 |
| 锚的四种形态 | 只有行号与关键词 | 需改为 ID + 原话锚 |
| JSON Lines | 笔记是 txt + 独立索引 JSON | 需迁移 |

## 8. 验收用例

| 编号 | 用例 | 期望 |
|---|---|---|
| AC-L0-1 | 写入 3 条记录后重启进程再读 | 3 条 ID、hash 全部不变 |
| AC-L0-2 | 手工修改第 2 条的 `content` | `verify()` 报第 2 条起断链 |
| AC-L0-3 | 在两台机器上用同一份数据算 hash | 结果逐字节相同 |
| AC-L0-4 | 向文件中间插入一条伪造记录（模拟重排/篡改） | `verify()` 必须报断链，不许静默通过 |
| AC-L0-5 | 引用一条记录 | 只出现 ID，不出现行号 |
| AC-L0-6 | 写入过程中进程被 kill | 重启后要么完整一条，要么没有；残缺半行必须被响亮发现（读取向） |
| AC-L0-7 | 用四种形态各写一个锚（含旧式纯 ID） | 原样保存；非法锚 `kind` 被拒；哈希链仍可通过校验 |
| AC-L0-8 | 写入 `kind`/`visibility`/`portability` 枚举外的值 | 写入侧校验拒绝（§2 三个枚举） |
| AC-L0-9 | 按 `ts_from`/`ts_to` 时间范围过滤 | 只返回范围内记录，边界含入 |
| AC-L0-10 | 混入一条其他实例的记录后 `verify(instance)` | 只核本实例链，不串实例 |
