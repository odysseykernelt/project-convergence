# 05 五接点（ports）：内核不发前端，发接点

版本：`ports schema 1`（`PORTS_SCHEMA_VERSION = 1`）。
对应 §4.10 产品化工作流。前端按宿主各自装配：QQ 宿主只用到约束写入与
待决提案；驾驶舱宿主五接点全用。**本规范只约束接点出参契约，模块内部
实现随便改**——改字段语义必须升 `PORTS_SCHEMA_VERSION` 并写迁移说明。

## 通用纪律

- 所有出参顶层带 `schema_version`；前端据此判契约，不猜字段。
- **写只走约束通道**（接点四）。视图类接点没有任何写方法。
- 内核零依赖：不发网络、不起前台线程；订阅是可选的后台轮询，随宿主开关。

## §1 事件流 EventsPort（读）

游标 = 已读记录条数（L0 只追加，条数单调不减）。

- `since(cursor=0, kinds=None, actor=None, tags=None, limit=200,
  ts_from=None, ts_to=None)` →
  `{schema_version, events[], cursor, total, head}`（时间范围 ISO 8601、含边界）
  - **过滤不影响游标推进**：被滤掉的事件同样计入 cursor，不积压不重推。
  - `head` = 账本末条哈希（空账为 None），前端可据此展示链健康。
- `subscribe(callback, poll_seconds=2.0)` → `Subscription`（`start()/stop()`）。
  回调签名 `callback(events, cursor)`；回调抛异常不杀订阅线程（计数
  `ports_subscription_error`）。内核不发推送——宿主要长轮询/WebSocket
  是宿主自己的事。

## §2 状态视图 StatePort（读，分层只读）

- `view()` → `{schema_version, l0:{total,kinds{}}, l1?:{total,history_total},
  l3:{name:{version,length,capacity}}}`（l1 段在未接 SummaryStore 时缺省）。
- `l0_get(id)` / `core(name)` / `l1_window(max_chars, days)`——注入投影：
  展示「此刻会注入什么」，只读不改任何存储。`core()` 顶层带 `schema_version`，
  槽不存在返回 None；`l1_window()` → `{schema_version, items[], max_chars, days}`。
- **视图永不自存状态**（驾驶舱面板腐烂的解法就是这条的镜像）。

## §3 待决提案 ProposalsPort（读）

- `pending()` / `all()`，出参 `{schema_version, pending[]/proposals[]}`；
  `get(id)` 闭世界：查无此 id 响亮报错（可选查找用账本层 `find()`）。
- 提案账本身见 `core/proposals.py`（JSONL 只追加迁移账：submitted →
  decided → executed，当前态折叠得出；闭世界：查无此 id 响亮报错）。

## §4 约束写入 ConstraintPort（写，唯一写通道）

「角色点头」（QQ 宿主）与「用户点按钮」（驾驶舱宿主）是同一审批接点的
两个前端，收敛到同一约束层（`core/constraints.py`，EventLog 背书哈希链）。

- `pin(target, actor, reason)` / `veto(target, actor, reason)`：
  钉住/否决一个目标（词块、条目、提案主题……消费者按 target 自取）。
- `slider(key, value, actor, reason, old_value=None)`：策略调参。value 必须
  可 `float()`；同 key 取最后一次为现值，`policy_snapshot()` →
  `{schema_version, policies{key:{value,ts,actor}}}` 供消费者启动取参。
- `decide(proposal_id, approved, actor, reason)`：裁定提案。顺序固定——
  先落约束账（哈希链），再回写提案账状态机；提案账失败时约束账里仍留
  裁定记录可对账。
- kind 白名单：`pin / veto / approve / reject / slider`，白名单外拒绝。

## §5 指标快照 MetricsPort（读）

- `snapshot(check_integrity=True)` → `{schema_version, ts, counters{},
  integrity?{name:{ok,broken_at}}, layers?}`。
- `Metrics`：线程安全计数器注册表，宿主把 cache_hit 等喂进来。
- `integrity` 对每个登记的账本跑 `verify()`（哈希链全量核对，离线尺度够用）。

## §6 验收用例

| 编号 | 用例 | 期望 |
|---|---|---|
| AC-P-1 | 过滤读事件页 | 被滤掉的事件同样推进 cursor，不积压 |
| AC-P-2 | 订阅回调持续抛异常 | 线程存活且计数 `ports_subscription_error` |
| AC-P-3 | `StatePort.core()` / `l1_window()` / `ConstraintPort.policy_snapshot()` | 顶层均带 `schema_version` |
| AC-P-4 | `ProposalStore.get()` 查无此 id | 抛 `ProposalError`；`find()` 返回 None |
| AC-P-5 | 约束账写 pin/slider | 哈希链完整；滑杆快照取最后一次 |
| AC-P-6 | 篡改约束账任一行 | `verify()` 报断链 |
