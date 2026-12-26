# project-convergence

[English](README_EN.md) | [原版 README 归档](docs/README.md)

一个面向对话 Agent 的分层长期记忆系统与参考运行时实现，仓库内包含两部分代码：

1. **`core/` + `spec/`**：独立记忆内核与规范。仅使用 Python 3.8+ 标准库，不绑定消息通道，也不直接调用模型接口。
2. **`coc_pc_napcat.py` + `runtime/`**：实际使用的对话 Agent 运行时。集成 QQ（NapCat / OneBot v11 反向 WebSocket）与飞书（`lark-oapi` 长连接），包含分层记忆整理、私人笔记、Function Calling 工具循环、事实/引用守卫、网页检索、视觉与收件箱、飞书办公工具、CoC 7 版跑团模式及本地 HTTP 管理接口。

---

## 目录结构

| 路径 | 说明 |
|---|---|
| `core/` | 独立记忆内核：L0 哈希链事件日志（`EventLog`）、L1 预算摘要（`SummaryStore`）、L3 只重写槽位（`CoreSlot`）、salience 计算、提案账与约束层（`ProposalStore` / `ConstraintLayer`）、词块自治（`LexiconTable` / `LexiconAutonomy`）及五个对外接点（`Ports`） |
| `spec/` | 内核规范文档（`01`–`06`），定义数据结构、不变量与 `AC-xx` 验收条件 |
| `tests/` | 单元测试（126 条用例），覆盖 `core/`、`runtime/persona.py` 及 `runtime/persona` 与部分运行时模块的接线检查 |
| `coc_pc_napcat.py` | 运行时主入口：启动反向 WebSocket 服务、飞书长连接、HTTP 命令服务（`127.0.0.1:8081`）及后台定时任务 |
| `runtime/` | 运行时各子模块（模型路由与降级、工具循环、分层记忆整理、笔记与索引、人格配置、飞书网关与办公工具、收件箱、文档文本抽取、网页安全抓取、私人空间、TTS 等） |
| `init_data.py` | 首次部署的数据目录初始化脚本（只补建缺失项，不覆盖已有文件） |
| `source_ledger.py` | 外部接口调用账本（`source_ledger.jsonl`），记录视觉识别与文字游戏等调用成败，供提示词注入与统计查询 |
| `backup_store.py` / `restore_store.py` | 本地加密备份与手动回滚脚本（面向 Windows 环境，调用本机 `7z.exe` 与固定备份路径） |
| `docs/` | 归档文档与代码审计记录 |

---

## 1. 记忆内核（`core/`）

### 设计概览

- **L0（`core/l0.py`）**：只追加事件日志（JSONL），每条记录生成稳定 ID 并计算 `prev_hash` / `hash` 哈希链，支持按字段、标签与时间范围过滤，以及断链校验。
- **L1（`core/l1.py`）**：以 `(date, slot)` 为键的滚动摘要存储，强制正文字数限制，校验 `quotes` 逐字回指与 `open_items` 的 L0 引用锚点，超预算时按条目优先级裁剪，被替换的旧摘要写入历史文件保留。
- **L3（`core/core_slot.py`）**：受字符/条目上限约束的整篇重写槽位（`rewrite-only`），写入前归档旧版本并检查 `base_version` 冲突。
- **约束与词块自治（`core/proposals.py`、`core/constraints.py`、`core/lexicon.py`）**：提案提交后经机械校验再由约束层批准执行；词块表限定最多 8 块，支持创建、改名与合并映射。
- **接点（`core/ports.py`）**：提供 `EventsPort`、`StatePort`、`ProposalsPort`、`ConstraintPort`、`MetricsPort` 五组只读/受控写接口，顶层输出带 `schema_version`。

### 运行内核测试

在仓库根目录执行：

```bash
python -m unittest discover -s tests -v
```

无第三方依赖即可运行，预期输出 `Ran 126 tests ... OK`（其中少量检查参考运行时接线的用例在缺少运行时依赖时会自动跳过）。

### 内核最小调用示例

```python
from core import EventLog

log = EventLog("persona.jsonl", "persona")
rec = log.append("message", "记录一条事件", actor="user")
print(rec["id"])
print(log.verify())  # None 表示哈希链完整
```

规则细节见 [spec/README.md](spec/README.md)。

---

## 2. 运行时（`coc_pc_napcat.py` + `runtime/`）

### 主要功能模块

- **消息通道**：
  - **QQ（OneBot v11）**：`coc_pc_napcat.py` 与 `runtime/router.py`、`runtime/onebot.py` 负责反向 WebSocket 通信、离线消息恢复、发送失败补发队列与账号白名单拦截（`WHITELIST_QQS`）。支持 QA 对话与 CoC 7 版跑团（RP）两种模式。
  - **飞书**：`runtime/lark_gateway.py`、`runtime/lark_bridge.py`、`runtime/feishu_work.py` 提供飞书长连接收发、文本/图片/文件/卡片消息处理，以及云文档、云盘、电子表格、多维表格和日历接口。
- **模型路由（`runtime/llm.py`）**：按 `Gemini → DeepSeek → 备用接口（GLM / Kimi）→ 本地 Ollama` 顺序降级，同一主链提供商支持多 Key 轮换与冷却。
- **分层记忆与笔记（`runtime/tiered.py`、`runtime/diary.py`、`runtime/notes.py`、`runtime/ledger_anchor.py`）**：
  - 对话写入 `L0_ledger.jsonl`（同时经 `runtime/conv_core.py` 镜像至带哈希链的 `L0_events.jsonl`）与内存工作区 `qa_memory`；后台整理生成 L2 长期记忆、L3 核心事实、滚动日行（`qa_rolling.txt`）与原文留档（`sessions.jsonl`）。
  - 私人笔记与重要事件落盘在 `agent_notes.md`，由 `agent_notes.index.json` 维护行号与锚点索引。
- **人格配置（`runtime/persona.py`）**：名称、称呼、笔记名、话题词表及回复模板通过 `<DATA_ROOT>/personas/<name>/persona.json` 配置，代码中使用 `{{TOKEN}}` 占位符，支持通过 HTTP `POST /persona` 运行中切换。
- **工具分发与防护（`runtime/ops.py`、`runtime/chatloop.py`、`runtime/guards.py`）**：常驻核心工具 + 按域（`memory` / `game` / `media` / `bili` / `feishu` / `admin`）按需装载；出口附带画作编号核对与引语/日期出处核对。
- **辅助能力**：`runtime/webfetch.py`（Tavily 搜索与带 SSRF 校验的网页抓取）、`runtime/vision.py`（多模态识图）、`runtime/inbox.py`（收图留档与检索）、`runtime/docs.py`（`.docx`/`.xlsx`/`.pdf`/纯文本抽取）、`runtime/space.py`（私人空间窗/纸/门/画）、`runtime/text_game.py`（文字游戏推演）、`runtime/tts.py`（`edge-tts` 语音合成）、`runtime/http_cmd.py`（`127.0.0.1:8081` 管理端点）。

### 部署步骤

1. 安装依赖：核心依赖为 `requests`、`websockets`、`Pillow`；按需安装可选依赖 `lark-oapi`（飞书）、`python-docx` / `openpyxl` / `pypdf`（文档解析）、`trafilatura`（网页正文提取）、`edge-tts`（语音）、`yt-dlp` / `faster-whisper`（视频解析）。
2. 复制 `.env.example` 为 `.env`，填写模型 API Key（如 `DEEPSEEK_KEY` / `GEMINI_API_KEYS`）、`AGENT_WHITELIST_QQ`、`AGENT_BOT_QQ`、`AGENT_DATA_DIR` 等配置。如需启用飞书通道，在项目根目录放置 `lark_config.json`（含 `app_id`、`app_secret`、`allowed_open_ids` 等字段）。
3. 初始化数据目录：

```bash
python init_data.py
```

4. 启动主程序：

```bash
python coc_pc_napcat.py
```

---

## 已知边界与现状说明

- `core/` 的 L2（按需检索层）尚未在内核中实现，且 `core` 包名为临时命名；内核不提供并发控制、性能保证或多实例租约。
- 运行时（`runtime/`）仍在持续迭代中，已由 `runtime/conv_core.py` 接入 L0 镜像，但尚未切换到 `core/` 的 `SummaryStore` / `CoreSlot` / `Ports`。
- `tests/` 当前未覆盖 `coc_pc_napcat.py`、飞书通道及 `runtime/chatloop.py` 等运行时模块；近期合入的部分模块存在待修复问题，详见 [docs/code-audit-2026-12-26.md](docs/code-audit-2026-12-26.md)。
- 部分能力依赖仓库外文件或平台环境：`draw_art` 渲染依赖根目录外置脚本 `space_render.py`（仓库未附带）；B 站功能依赖可选的外部 `bili` 包；`backup_store.py` / `restore_store.py` 默认针对 Windows 路径与 `7z.exe`。

## License

MPL-2.0，见 [LICENSE](LICENSE)。
