# project-convergence

[English](README_EN.md)

给 Agent 做的一套长期记忆系统：让它能长期记住一个人、一件事——说过什么、定了什么规矩、哪些事还没做完。

两部分：

- **`runtime/` + `coc_pc_napcat.py`**：成熟能跑的完整 Agent，日常在实际使用。记忆系统加对话链路：事件留档、分层记忆、笔记、召回、定期整理、人格锚，都在这套里。
- **`core/`**：从上面这套里抽出来的**独立记忆内核**。不绑宿主、不调模型、只用 Python 标准库，配 6 篇规范（`spec/`）和 126 个测试用例。想给自己的 Agent 配一套这样的记忆，可以直接复用这一层。

## 目录

| 路径 | 是什么 | 状态 |
|---|---|---|
| `coc_pc_napcat.py` + `runtime/` | 完整 Agent：记忆系统 + 对话链路 | **成熟，日常在跑** |
| `core/` | 记忆内核：事件账（L0）、摘要（L1）、核心槽（L3）、salience、提案/约束账、词块自治 | 可独立复用；产品化接点已备好，尚未接宿主 |
| `spec/` | 内核规范 6 篇 | 与代码冲突时以规范为准 |
| `tests/` | 126 个验收用例 | 全绿 |
| `init_data.py` | 首次部署建数据目录（只补缺、不覆盖） | |
| `backup_store.py` / `restore_store.py` | 加密备份 / 恢复 | |
| `source_ledger.py` | 记忆外发账本（上传前的来源记账） | |

## 跑内核测试

```
python -m unittest discover -s tests -v
```

预期 `Ran 126 tests ... OK`。只依赖标准库，Python 3.8+，不用装任何包（少数接参考实现的用例缺第三方依赖时自动跳过）。

## 内核怎么用（core）

```python
from core import EventLog

log = EventLog("persona.jsonl", "persona")
rec = log.append("message", "今天聊了记忆分层", actor="user")
print(rec["id"])       # 稳定 ID，重启后不变
print(log.verify())    # None = 哈希链完整，没人改过
```

规则细节看 [`spec/README.md`](spec/README.md)。

## 部署参考实现（runtime）

1. 准备一个消息通道：协议端加 WebSocket，模板见 `.env.example`。
2. 复制 `.env.example` 为 `.env`，填模型 API key 和通道配置。
3. `python init_data.py` 建数据目录。
4. `python coc_pc_napcat.py` 启动。

人格不写死在代码里：名字、称呼、笔记名、话题词表、说话态度都在 `personas/<名字>/persona.json`，缺的字段用 `runtime/persona.py` 里的中性缺省值补，支持运行中切换（`POST /persona`）。仓库里不放真实姓名、账号、密钥——这些只在你本地的 `.env` 和人格目录里。

## 已知边界

- `core` 的 L2（按需检索层）还没做。
- 不承诺性能、规模、并发、多实例租约。
- 包名 `core` 是临时占位，正式发布前会改名。
- 直接跑 `coc_pc_napcat.py` 需要先配 `.env` 和消息通道，缺了起不来是正常的。

## License

MPL-2.0，见 [LICENSE](LICENSE)。
