# dsh-convergence-tuner

在 DSH 的 **设置** 里加一页「**记忆调节**」，用一个面板管记忆库和记忆系统的参数。

## 面板里有什么

### 1. 记忆库星图

人格记忆、项目记忆、每个对话自己的记忆画在一张图里：

- 紫色是人格记忆，蓝色是项目记忆，绿色是本次对话记忆；
- 蓝色和绿色之间的连线表示「这个对话属于这个项目库」；
- **双击圆点或名字就能改库名**。只改显示名，内容和共用关系不变。

### 2. 项目记忆和人格文件

- **项目文件夹**：填你项目的文件夹，点「绑定项目记忆」，自动找或新建这个项目共用的记忆库。这个文件夹下的新对话都会自动绑定。
- **人格文件夹**：填一个放 `.md` 的文件夹，点「导入人格记忆」，把里面的 `.md` 按文件名合并导入人格记忆库，下一轮对话生效。
- **人格记忆开关**：默认关闭；打开并指定人格库后才会注入人格记忆。关着时面板会提示，记录工具写项目库。
- **记录工具提示词**：六个记录工具（随手记 / 小结 / 长期笔记 / 前言 / 画像 / 行为规则）各有一份模板，可编辑、保存、恢复默认、看历史；改完对已注册工具的说明文字立即生效。
- **人格锚提案**：Agent 提交的前言/画像/行为规则修改提案在这里列出，点「批准」才写入锚文件，「驳回」是终态。

### 3. 数字设置

23 个参数，三组大白话：

| 组 | 管什么 |
|---|---|
| 把聊天变成记忆 | 聊到多长开始整理、整理后留多长、一次最多记几条 |
| 能记住多少、放在哪 | 核心记忆、长期记忆的容量和提醒线，多久收进冷层 |
| 用久了会忘 | 复习频率、降级分数、时间/被用到/被确认的权重 |

每根滑杆可以拖也可以填数字，点「应用」保存。改动会记进修改记录（带时间和原因），下一次用到这个设置时自动生效，不用重启。

## 它接的是哪个接点

- 写入：`core.ports.ConstraintPort.slider(...)` → `core.constraints.ConstraintLayer` → 追加写入 `<DATA_ROOT>/constraints.jsonl`（不删不改历史）。
- 读取：`runtime/tuning.py` 读同一份记录，`tiered.py` 的每个入口调 `tuning.refresh(globals())`，下一次用到时自动生效。
- 滑杆清单、范围和说明直接读仓库的 `runtime/tuning.py::KNOBS`，面板和服务端用同一份。

## 结构

| 文件 | 作用 |
|---|---|
| `lib/index.js` | DSH 宿主侧：注册 `/api/convergence-tuner/{auth,state,apply,reset,config}` 和 Python 桥；配置存 `<DSH_HOME>/convergence-tuner.json`。**所有路由（含 GET/HEAD）都要求 `x-convergence-token`**（与记忆插件共用 `<DSH_HOME>/convergence-http-token`），跨站/缺令牌/错令牌一律 403；`apply`/`reset`/`config`(POST) 写入口先过运行时版本兼容门。响应脱敏：state/config 不含任何绝对路径，config 只回「是否已设置」。 |
| `lib/client.js` | 零构建客户端：注册 `settings.section`（id `convergence-tuner`，order 110），记忆库星图 + 对话绑定状态 + 路径选项 + 人格开关（personaId 留空 = 保持现有绑定，不会静默清空）+ 长期笔记注入开关 + 自定义记忆库根（默认关闭）+ 记录工具提示词编辑 + 人格锚提案 + 滑杆面板。 |
| `lib/payload.js` | 面板请求载荷的纯函数构造（personaId/路径留空不下发、memoryRoot 分支），供单测；client.js 内有同逻辑内联副本，两处需同步。 |
| `python/bridge.py` | 一次性 Python 桥：version / state / apply / reset；可选 `--memory-root <目录>` 覆盖记忆根；`apply`/`reset` 写文件前在服务端再查一次版本兼容。 |
| `tests/` | Node 测试（用临时数据目录，不碰真实记录）。 |

面板里的「记忆库星图 / 项目文件夹 / 人格文件夹」调用 `dsh-convergence-memory` 插件的路由，所以这两个插件要一起装。

## 鉴权

- 除同源取令牌的 `GET /auth` 外，**所有路由（含只读的 GET/HEAD `/state`、`/config`）都要带 `x-convergence-token`**；匿名/跨站/错令牌返回 403，失败响应不透露令牌文件位置。
- 令牌每实例随机生成，存 `<DSH_HOME>/convergence-http-token`（0600）；设置面板经同源 `/auth` 取一次后所有请求带上。

## 版本兼容门（写入前强制）

`apply` / `reset` / `config`(POST) 在写入前核对 runtime 版本契约，**全部精确相等**才算兼容，缺字段或不等一律拒绝写（HTTP 409）。

期望值唯一来源是仓库根的 `compat.json`（D-7 单源：Node 插件、memory 插件、两个 Python 桥都从它读，代码里不再硬编码版本字面量；compat.json 缺失/损坏时 fail closed 拒绝写）：

| 字段 | 来源 | 判定 |
|---|---|---|
| `runtimeVersion` | 实际值 `runtime/memory_stores.py::RUNTIME_VERSION`；期望值 `compat.json::runtimeVersion` | 精确相等 |
| `serviceVersion` | 实际值 `runtime/memory_service.py::SERVICE_VERSION`；期望值 `compat.json::serviceVersion` | 精确相等 |
| `storeSchema` | 实际值 `runtime/memory_stores.py::SCHEMA_VERSION`；期望值 `compat.json::schema` | 精确相等 |
| `expectedStoreSchema` | 同上（期望同样取 `compat.json::schema`） | 精确相等 |
| `admissionPolicy` | 实际值 `runtime/memory_admission.py::POLICY_VERSION`；期望值 `compat.json::admissionPolicy` | 精确相等 |
| `registrySchema` | **实读** `registry.json`（`memory_stores.read_registry_schema(root)`，root 取自定义记忆库根或默认 `~/.dsh/convergence-memory`） | 文件不存在（全新安装）放行；文件存在时：接口缺失、读取异常、读不出 schema（损坏/缺 schema 键）、与 `storeSchema` 不一致 → 一律拒绝，具体原因进 `compatErrors` |

- Node 侧门在 `lib/index.js`（`loadCompat()` 读 compat.json + `checkRuntimeCompat` + `checkCompatGate`，成功结果带 10 秒 TTL 缓存），并采纳桥自己判定的失败（`compatible:false` / 非空 `compatErrors` / `compat.error`）；Python 桥在 `python/bridge.py`（`load_compat_json()` + `compat_errors`，写命令里二次检查，不兼容不写文件）。`version` 命令返回这组字段（含 `expectedStoreSchema`），不兼容时 `compatible:false` 且 `compatErrors` 非空。
- **同一套判定逻辑在 `dsh-convergence-memory/lib/util.js` 也有一份**（同样从 compat.json 读期望值），改判定语义需两处同步；期望值本体只改 `compat.json` 一处即可，不做静默降级、不做前缀宽松匹配。

## 健壮性（Round6/D-10）

- **请求体上限**：面板 API 的 POST body 超过 1MB 直接回 413，不整段缓冲后再报坏请求。
- **超时杀子进程树**：Python 桥调用超时（默认 20s）时，Windows 上先 `taskkill /T /F` 杀整棵进程树再 `child.kill()`，避免只杀主进程漏掉孙进程。
- **版本核对缓存**：`checkCompatGate` 的成功结果带 10 秒 TTL 缓存，连续写操作不再每次 spawn 一次 python；失败/不兼容不缓存，下次重查。memory 插件的兼容门同样有 10 秒缓存。
- 请求载荷（persona 开关 / 路径 / 记忆库根）在 `lib/payload.js` 与面板 `lib/client.js` 各有一份同逻辑副本，测试（round5-payload-config）会逐字段比对两份输出一致，改动需同步。

## 自定义记忆库根（默认关闭）

- 配置项 `memoryRoot`（可选绝对路径目录）：**不填 = 不启用**，版本兼容门和记忆根都用默认位置（`DSH_HOME` 或 `~/.dsh` 下的 `convergence-memory`）；填写并保存后，bridge 以 `--memory-root <目录>` 启动，兼容门检查**该根**的 `registry.json`。
- 校验：非空必须是已存在的绝对路径目录，否则拒绝；空串表示关闭并清除。
- 脱敏：`config`/`state` 响应只回 `memoryRootSet` 布尔，不回路径；错误文本里的该路径会被替换为 `<memoryRoot>`。
- 面板入口在「连接设置」：复选框默认不勾选；取消勾选并保存是唯一的清除入口。

## 配置

面板里的「连接设置」或 `<DSH_HOME>/convergence-tuner.json`：

```json
{
  "repoDir": "D:/tools/project-convergence",
  "dataDir": "",
  "python": "python"
}
```

- `repoDir` 留空时先看插件自己的位置（插件放在仓库的 `dsh-convergence-tuner/` 里时，上一级就是仓库根），再从当前工作目录向上找 `project-convergence`；也认环境变量 `DSH_CONVERGENCE_REPO`。
- `dataDir` 留空沿用仓库自己的数据目录（`AGENT_DATA_DIR` / `.env` / 仓库根）。你的机器人实际用的数据目录不是仓库根时，这里要指到同一个，不然面板写的记录机器人读不到。
- `python` 默认 `python`，找不到就填绝对路径或 `py`。

## 安装

```text
plugin_manager action:"install_bundle" target:"<仓库路径>/dsh-convergence-tuner"
```

装完刷新页面，打开 **设置 → 记忆调节**。记忆库部分还需要同仓库的 `dsh-convergence-memory` 插件一起启用。

测试（Node ≥ 22，在仓库根目录）：

```powershell
node --test dsh-convergence-tuner/tests/*.test.mjs
python -m unittest discover -s dsh-convergence-tuner/tests -p "test_tuning_wiring.py"
```

Python 桥的服务端兼容检查用例需要真实 `python` 命令（构造一个版本号故意不兼容的临时 fake repo，断言 `apply` 被拒且不写约束账）；没有 python 时该用例自动跳过，其余用例不受影响。发布包已带 `LICENSE`、声明 `engines.node >= 22`，还没发布到 npm。

## 已知边界

- 修改记录的哈希链锁只在进程内；本插件在 Node 侧把 apply/reset 串行化，但别的进程同时写同一份记录时不保证互斥。
- 版本兼容门按上表精确匹配（与 memory 插件同一套值）；runtime 升版本或换准入策略后，写入口会拒绝并提示升级，不会静默写坏账本。
- 跨参数关系（比如「整理后留多长」应小于「聊到多长开始整理」）面板不会硬拦，改的时候自己留意。
- 面板只接入了滑杆这一类设置；`core` 里的提案、状态、事件、指标等接点不在这个面板里。
