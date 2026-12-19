# CoreSlot（L3）规范

> 状态：草案 v0.1（M0 只实现 `rewrite-only`）
> 对应硬约束：「L3 只接受完整版本，增量写入被拒」「旧版本有归档，可回看」

## 1. 职责

CoreSlot 是**容量受限、写入严格、读取永远全量**的核心槽位。人格锚、任务目标、世界状态快照都是它的实例，差别只在写入策略。

三条性质：

1. **全量读**：`read()` 永远返回完整内容，**不支持**局部读、分页读、按行读
2. **容量受限**：有明确的字数或条目上限，超限写入被拒（不是静默截断）
3. **可追溯**：每次成功写入都归档旧版本

> 为什么禁止局部编辑：人格锚一旦允许「改一行」，就会退化成可被碎片追加的日志，最终自我漂移且无法察觉。**整篇重写是强制反思**。

## 2. 接口

```
CoreSlot {
  name: string                 // 如 "persona.preface"
  capacity: {chars?: int, items?: int}
  policy: "rewrite-only" | "update-in-place" | "commit"

  read()            -> {version: int, content: string, updated_at: ISO8601, sha256: string}
  write(content, opts) -> {version: int, archived: string|null}
  history(limit=10)  -> [{version, archived, created_at, actor, reason}]
}
```

`opts` 字段：

| 字段 | 必须 | 说明 |
|---|---|---|
| `actor` | 是 | 谁发起的写入 |
| `reason` | 否 | 一句话说明为何重写（进 history） |
| `base_version` | 视策略 | `update-in-place` 必填，乐观锁 |
| `lease_ttl` | 视策略 | `commit` 必填 |

## 3. 三种写入策略

### 3.1 `rewrite-only`（M0 唯一实现）

语义：**整篇替换**。

| 规则 | 行为 |
|---|---|
| 新内容长度 > `capacity.chars` | **拒绝**，返回明确错误（不截断） |
| 新内容 == 当前内容 | **拒绝**（无变化不写） |
| 新内容以当前内容为前缀且更长 | **拒绝**——判定为「碎片追加」 |
| 其他 | 接受：归档旧版 → 版本号 +1 → 原子写入 |

「前缀追加」检测：

```
if new.startswith(old) and len(new) > len(old):
    reject("rewrite-only 槽位禁止碎片追加，请整篇重写")
```

**可以**在 `reason` 为 `initial` 时对首个版本放宽（`old` 为空）。

### 3.2 `update-in-place`

- **必须**带 `base_version`；与当前版本不一致 → 冲突错误（乐观锁）
- 归档旧版本，版本号 +1
- M0 不实现

### 3.3 `commit`

- 事件化：每次写入是一条 L0 事件，状态由投影得到
- **必须**带 `lease_ttl`；租约过期视为未提交
- M0 不实现

## 4. 存储布局

```
<slot_dir>/
  current.txt          # 当前版本正文（纯文本）
  meta.json            # {version, created_at, updated_at, sha256, actor, reason, capacity, policy}
  meta_history.jsonl   # 版本元信息流水（每归档一版追加一行；history() 只读它，不读正文）
  archive/
    0001_20261110_231500.txt
    0002_20261112_090100.txt
```

- 写入顺序：**先归档旧版 → 再写新 current → 最后更新 meta**
- 任一步失败都不得留下「meta 说 v3 但 current 是 v2」的状态
- 写入用 tmp + `os.replace` 原子替换

## 5. 容量

| 槽位类型 | 建议上限 | 理由 |
|---|---|---|
| 人格锚（前言） | 800 字 | 超过后注入性价比下降 |
| 人设锚（事实层） | 1500 字 | 需容纳外貌、称呼、喜好 |
| 守则 | 600 字 | 可执行规则，越短越会被遵守 |
| 任务目标 | 500 字 | 随任务变化 |

**必须**超限即拒，返回「当前 X 字，上限 Y 字，请先删减」——不得静默截断，否则作者不知道内容丢了。

## 6. 归档

- 每次成功写入**必须**归档旧版本，文件名含递增版本号与时间戳
- **必须**保留最近 N 份（缺省 20），更早的可压缩或删除
- `history(limit)` 返回元信息，**不需要**读正文即可列出

## 7. 与装配器的关系

- 装配器**必须**整篇读入 L3，**不参与**其写入
- 装配器对 L3 只做预算分配（固定区，不可淘汰）
- 任务实例**可以**只读引用人格 L3（携带胶囊），但**禁止**写回——这是硬约束第 2 条

## 8. 与 AGENT 的对应

| 本规范 | AGENT 现状 | 差距 |
|---|---|---|
| `rewrite-only` | `rewrite_preface` / `rewrite_profile` 已是整篇重写 + 归档 | 基本一致 |
| 前缀追加检测 | 无 | 需补 |
| 容量硬拒绝 | 无（只提示） | 需补 |
| 版本号 + meta | 用 mtime 缓存 | 需补 |

## 9. 验收用例

| 编号 | 用例 | 期望 |
|---|---|---|
| AC-L3-1 | 提交超过上限的内容 | 被拒绝，返回当前字数与上限 |
| AC-L3-2 | 提交「原文 + 一句新话」 | 被拒绝（判定为碎片追加） |
| AC-L3-3 | 提交与当前完全相同的内容 | 被拒绝（无变化） |
| AC-L3-4 | 正常整篇重写 | 版本号 +1，archive 出现旧版 |
| AC-L3-5 | `read()` | 返回完整正文，无截断 |
| AC-L3-6 | 写入过程中进程被 kill | 要么旧版完整，要么新版完整，meta 与 current 一致 |
| AC-L3-7 | `history(5)` | 列出最近 5 版元信息，无需读正文 |
| AC-L3-8 | `capacity={"items": n}` 的槽位写入超量行数 | 被拒绝（条目上限口径） |
| AC-L3-9 | 记录 `_atomic_write` 调用顺序 | 必须 归档 → current → meta（meta 最后写） |
| AC-L3-10 | 删除 `current.txt` 后调 `history()` | 历史元信息仍完整列出（含 actor/reason/archived） |
