# project-convergence

分级长期记忆的**内核**（M0，spec v0.1）。只依赖 Python 标准库，不依赖宿主、模型或网络。

> 状态：雏形内核 + 产品化接点。82 个验收用例全绿。**还不是产品**——没有 L2、没有可视化前端，不承诺性能、规模与并发。

一句话：给「要长期记住一个人 / 一件事」的 agent 定义一套与宿主无关的数据和读写规则——事件流（L0）、预算封顶的摘要（L1）、整篇读写的核心槽（L3）、salience 的最小规则。

## 为什么是「内核」而不是「一个记忆插件」

记忆插件通常把自己焊在某个宿主上：注入顺序、定时任务、模型调用都写在主循环里，换一个宿主就得重做。这个仓库只放**不依赖宿主的层**：

- 数据长什么样（字段、ID、哈希链、版本）
- 什么时候能写、写失败长什么样（整篇替换、旧版归档）
- 哪些条目值得留下（salience 规则）
- 摘要从哪来（回指 L0 的 ID，不丢来源）

注入、定时整理、模型判断留在宿主侧，由「租户」实现。AGENT 是第一个租户，本仓库里带一份脱敏快照供对照，但它不属于内核。

## 目录

| 路径 | 内容 |
|---|---|
| `core/ids.py` | 稳定 ID、时间解析 |
| `core/l0.py` | `EventLog`：只追加、哈希链、篡改可检 |
| `core/l1.py` | `SummaryStore`：预算封顶的滚动摘要，回指 L0 |
| `core/core_slot.py` | `CoreSlot`：容量上限，整篇读写，rewrite-only |
| `core/salience.py` | salience 常量规则、回流判定 |
| `core/anchors.py` | 锚规范化 |
| `core/proposals.py` | `ProposalStore`：提案账，提议/执行分离，只追加迁移 |
| `core/constraints.py` | `ConstraintLayer`：唯一写通道（pin/否决/批准/滑杆），哈希链背书 |
| `core/ports.py` | 五接点：事件流/状态视图/待决提案/约束写入/指标快照（契约带版本） |
| `core/lexicon.py` | 词块自治：注册表闭世界 + 提案→校验→批准→执行→记账骨架 |
| `tests/test_core.py` | 内核 37 个用例，逐条对应 spec 的 AC 编号 |
| `tests/test_ports.py` | 五接点 26 个用例（对应 spec/05） |
| `tests/test_lexicon.py` | 词块自治 19 个用例（对应 spec/06） |
| `spec/` | 内核规范（与实现冲突时以规范为准） |
| `memory-framework-vision.md` | 为什么这样设计 |
| `memory-framework-prototype-scope.md` | 「什么时候算雏形」的三条硬条件 |
| `runtime/`、`coc_pc_napcat.py`、`source_ledger.py` | AGENT（第一个租户）的脱敏参考快照，不是内核，不能直接跑：需要 `.env`（模型 API、NapCat/QQ 通道等，见 `.env.example` 模板）、NapCat 运行时与状态数据 |

## 快速开始

```bash
cd project-convergence   # clone 或解压后进入目录
python -m unittest discover -s tests -v
```

预期最后一行：

```
Ran 108 tests in 0.xxs

OK
```

只需要标准库：Python 3.8+，不需要 `pip install` 任何东西（检查参考运行时接线的少数用例在缺第三方依赖时自动跳过）。

（可选）作为包安装：

```bash
pip install -e .
python -c "from core import EventLog, SummaryStore, CoreSlot; print('ok')"
```

## 人格层与数据目录（参考运行时）

参考运行时里，「这个 Agent 是谁、怎么称呼用户、笔记叫什么、说话什么态度」都不写死在代码里。

- **人格配置**：字段与中性缺省值集中在 `runtime/persona.py`。每个人格一个目录：`<数据根目录>/personas/<名字>/persona.json`。启动时用环境变量 `PERSONA` 选人格（缺省 `default`），或用 `PERSONA_DIR` 直接指向一个人格目录；配置里缺哪个字段就用缺省值补哪个，类型不对的字段也退回缺省值。可配置项：Agent 名字与一句话简介、部署者称呼与代词、笔记簿名称与别名、话题词表（短码 / 长名 / 种子词）、对部署者和对他人的态度、问候与戳一戳的兜底话术、核心认知缺省、认人的既定事实 `known_facts`。
- **占位符约定**：代码里的字符串只写占位符，如 `{{AGENT_NAME}}`（被 `.format()` 或 f-string 折成 `{AGENT_NAME}` 也认）；只替换已登记的名字，其余花括号原样保留。占位符在三个出口统一填值：发给模型的请求（`llm.llm_post`）、发给用户的消息（`onebot._send_checked`）、运行日志（`logging_sec.log_msg`）。落盘的数据值不留占位符。已登记的占位符：`AGENT_NAME`、`AGENT_BRIEF`、`OWNER_NAME`、`OWNER_HANDLE`、`OWNER_PRONOUN`、`NOTEBOOK_NAME`、`KNOWN_FACTS`、`ATTITUDE_TO_OWNER`、`ATTITUDE_TO_OTHERS`、`GREETING_FALLBACK`、`TOPIC_SLASH`、`TOPIC_SAMPLE`、`TOPIC_CHOICE`、`TOPIC_COUNT_CN`。
- **前端编辑接点**：人格配置的列出、读取、校验、保存、切换都收在 `runtime/persona.py`，不依赖传输层：`list_personas()`、`describe(name)`、`validate(data)`、`save(name, data, activate=None)`、`activate(name)`、`on_change(callback)`。导入时从人格取过词表快照的模块（话题目录、识别正则）在 `on_change` 里重新取值，所以切换不用重启。参考运行时把它接在 8081 命令接口上：`POST /persona`，请求体带 `op`（`list` / `get` / `save` / `activate`），鉴权与其余命令相同。`save` 里出现的字段整体替换，值为 `null` 表示删掉该字段、回到缺省值；保存的正是当前人格时立即生效。运行中切换只到本次进程结束，要固定下来在 `.env` 里设 `PERSONA`。切换只换配置层，不改写数据目录里已有的内容（按旧话题名归档的条目、核心认知文件里的身份句都保持原样）。
- **数据目录**：记忆、状态、日志、缓存都落在同一个数据根目录，用环境变量或 `.env` 的 `AGENT_DATA_DIR` 指到别处，代码目录即可保持只读。首次部署运行 `python init_data.py [目录]`：按代码实际读写的清单建好占位（目录、笔记 md、各 JSON、各 JSONL、缺省人格的 `personas/default/persona.json`），只补缺、不覆盖已有文件。
- **脱敏约定**：仓库里不放真实姓名、账号、号码、密钥和本机路径。部署者自己的内容只进两处——`.env`（账号与密钥，已被 `.gitignore` 排除）和人格目录里的 `persona.json`。

## 最小用法

```python
import tempfile, os
from core import EventLog, SummaryStore, CoreSlot

root = tempfile.mkdtemp()
log = EventLog(os.path.join(root, "persona.jsonl"), "persona")

rec = log.append("message", "今天聊了记忆分层", actor="user")
print(rec["id"])            # 稳定 ID，重启后不变
print(log.verify())         # None = 哈希链完整

log.append("message", "下一句")
print(log.read_all()[-1]["kind"])
```

## 规范与验收

- 规范入口：[`spec/README.md`](spec/README.md)，六篇：L0 / L1 / CoreSlot / salience / ports / lexicon-autonomy。
- 规范版本 `0.1`，记录 `schema_version: 1`；加字段兼容，改语义不兼容。接点契约版本 `PORTS_SCHEMA_VERSION`。
- 每个用例类对应一条 AC：`TestL0`、`TestL1`、`TestCoreSlot`、`TestSalience`、`TestAnchors`；接点与词块自治用例对应 spec/05、spec/06 各节。
- 当前覆盖 M0 的 L0 / L1 / L3 / salience / anchors + 产品化的五接点与词块自治（离线，未接宿主）；**L2 未实现**。

## 已知边界（别当成 bug 报）

- **没有 L2**：按需检索留给下一个里程碑。
- **不承诺**性能、规模、并发、多实例租约、可视化（见 `memory-framework-prototype-scope.md` §5）。
- **还没发布**：包名与导入名 `core` 是临时占位；正式发布前会改成 `convergence`，避免占用这么通用的顶层名。
- **仓库里的 AGENT 快照是脱敏参考**，缺依赖、缺状态文件，跑不起来是正常的。
- 多实例隔离靠记录的 `instance` 字段，没有租约或锁。

## 一个环境坑

在带权限限制的沙箱里（如 DSH 的文件沙箱），`tempfile.mkdtemp` 以 `0o700` 建目录会丢掉父目录继承来的写权限，测试会在 `setUp` 里报 `PermissionError` / `WinError 5`。这是环境问题，不是内核问题。绕法：把 `tempfile.mkdtemp` 换成默认权限的 `os.mkdir`（`tests/test_core.py` 只用它建临时目录）。

## License

MIT，见 [LICENSE](LICENSE)。
