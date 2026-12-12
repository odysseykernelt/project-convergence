# 核心规范 v0.1（M0）

本目录是 project-convergence 的**内核规范**——不依赖任何宿主、语言、框架。

`memory-framework-vision.md` 回答「为什么这样设计」，本目录回答「具体长什么样」。两者冲突时以本目录为准，并回改 vision。

## 文件索引

| 文件 | 内容 | 对应 M0 条目 |
|---|---|---|
| [01-l0-event-log.md](01-l0-event-log.md) | L0 事件记录：字段、稳定 ID、哈希链 | L0 写入 + 稳定 ID + 溯源字段 |
| [02-l1-summary.md](02-l1-summary.md) | L1 摘要条目与压缩触发 | L1 压缩 + 回指 + 三种触发 |
| [03-core-slot.md](03-core-slot.md) | CoreSlot 接口与三种写入策略 | L3 整篇读写 + rewrite-only |
| [04-salience.md](04-salience.md) | salience 最小规则 | salience 常量规则 |
| [05-ports.md](05-ports.md) | 五接点：事件流/状态视图/待决提案/约束写入/指标快照 | 产品化接点契约（带版本） |
| [06-lexicon-autonomy.md](06-lexicon-autonomy.md) | 词块自治：提案→校验→批准→执行→记账 | 词块注册表 + 自治骨架 |

## 规范用语

- **必须（MUST）**：违反即为实现错误，验收不通过
- **应当（SHOULD）**：默认遵守，偏离需在实现里写明理由
- **可以（MAY）**：可选

## 版本与兼容

- 规范版本：`0.1`（对应雏形 M0）
- 记录 schema 版本：`schema_version: 1`
- **加字段是兼容的**（读者忽略未知字段）；**改字段语义是不兼容的**（需升 schema_version 并写迁移说明）
- 删除字段视为破坏性变更，必须同时提供迁移方案

## 术语

| 术语 | 含义 |
|---|---|
| 实例（instance） | 同一套分级框架下的一组独立数据，如 `persona` / `task` / `world` |
| L0 | 事件流，只追加的原始记录 |
| L1 | 摘要层，预算封顶的滚动条目 |
| L2 | 索引层（M0 可先不实现） |
| L3 | CoreSlot，容量受限、整篇读写的核心槽位 |
| actor | 这条记录的来源主体：用户、本 agent、某个子 agent |
| portability | 这条记录以什么粒度可以被带出本实例 |

## 不承诺（雏形期）

性能、规模、并发、多实例租约、可视化、完整三层分离。见 `memory-framework-prototype-scope.md` §5。

## 验收用例编号

各规范用 `AC-xx` 编号，汇总在 `memory-framework-prototype-scope.md` §4 的十五条清单里。实现方应能逐条指出「哪个测试覆盖了哪条 AC」。
