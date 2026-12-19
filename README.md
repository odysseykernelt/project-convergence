# project-convergence

[English](README_EN.md)

给 DeepSeek Harness（DSH）用户的一套长期记忆系统：让 Agent 记住你们聊过什么、定过什么规矩、项目做到哪一步；也给你留了一双能看懂、能直接改的手。

它由两个 DSH 插件和一套记忆内核组成：

- **`dsh-convergence-memory`**：记忆本身。每个对话有一份工作记忆，同一个项目文件夹下的多个 Agent 共享一份项目记忆，另外还有一份可以导入人格文件的人格记忆。
- **`dsh-convergence-tuner`**：设置面板。DSH 的「设置 → 记忆调节」里可以看记忆库星图、双击改名字、绑定项目文件夹、导入人格文件夹、开关人格记忆、编辑记录工具的提示词与批准人格锚提案，以及用大白话调 23 个记忆参数。
- **`runtime/` + `core/`**：记忆存储与整理逻辑，Python 标准库即可运行，不调模型、不依赖第三方包。

## 安装（DSH）

1. 把本仓库放到你方便管理的位置，比如 `D:/tools/project-convergence` 或工作区目录下。
2. 在 DSH 里安装两个本地插件包（插件管理 -> 安装本地插件，或让 Agent 调 `plugin_manager`）：

   ```text
   plugin_manager action:"install_bundle" target:"<仓库路径>/dsh-convergence-memory"
   plugin_manager action:"install_bundle" target:"<仓库路径>/dsh-convergence-tuner"
   ```

3. 刷新 DSH 页面，打开 **设置 → 记忆调节**。
4. 插件放在本仓库里时会自动认出上一级仓库，一般不用手填「程序目录」；只放了一份插件在外面时，在「连接设置」里把「程序目录」指向本仓库（放着 `runtime/memory_stores.py` 的文件夹）。

两个插件都依赖仓库里的 `runtime/`。插件装好了但程序目录填错时，面板和工具会明确显示「读不到 / 失败」，不会假装成功。

## 设置面板「记忆调节」能做什么

### 记忆库星图

打开面板最上面就是记忆库：

- **人格记忆**（紫色）：一份全局的人格文件。**默认关闭**；在下方配置里打开人格记忆开关并指定人格库后才注入对话，关着时不建库、不注入。
- **项目记忆**（蓝色）：按项目文件夹共享。同一个文件夹及其子文件夹下的所有对话、子 Agent 共用同一份；改名、换对话都不会丢。
- **本次对话记忆**（绿色）：每个对话单独一份，里面是最近的对话和助手看过的代码位置。

**双击圆点或名字就能改库名。** 只改显示名字，记忆内容、库的 id 和存放目录都不变，所以别的 Agent 还是共用同一个库。

### 项目文件夹

在「项目记忆和人格文件」里填一个项目文件夹路径，点「绑定项目记忆」：

- 这个文件夹下已经有项目记忆库就会直接绑定；
- 没有就会新建一个，并用文件夹名当默认库名；
- 以后在这个文件夹（或子文件夹）里开的对话会自动找到它。

面板不会上传或复制你的项目文件，只记路径和记忆。

### 人格文件夹

填一个放 `.md` 文件的文件夹路径，点「导入人格记忆」：

- 文件夹里（含子文件夹）的所有 `.md` 会按文件名顺序合并成一份人格记忆，存进人格记忆库；
- 下次对话就会带上，不用重启；
- 之后改了文件再点一次「导入人格记忆」就会更新。

### 既有事实钉选（核心记忆）

项目记忆库里的**核心记忆**（身份、语气、规则、事实）每次对话都会固定带上。打开设置面板「记忆调节」，在记忆库下面就能直接改：

- 身份 / 语气：单行文本；
- 事实 / 规则：一行一条；
- 点「保存」即可生效。Agent 也可以通过 `memory_store` 工具提交修改申请（`l3_propose`），但**不能自己批准**——申请会进「待处理候选」，由你在面板里点确认或驳回。

### 待处理候选

Agent 写进项目记忆的内容默认先成为**候选**，不会直接进入默认召回；你在面板里能看到它的内容、来源、创建日期和证据状态。点「批准」前会有一次轻确认，批准后才会进入默认召回；点「驳回」是终态。模型自己说「批准」不算数，批准只认你在设置面板里的操作。

### 数字设置

23 个参数分成三组，名字都是大白话：

- **把聊天变成记忆**：聊天攒到多长开始整理、整理完留多长、一次最多记几条要点等。
- **能记住多少、放在哪**：核心记忆最多放多少字、长期记忆的提醒线、多久没用到收进冷层等。
- **用久了会忘**：多久复习一次、忘到多少分降级、时间/被用到/被确认各占多少比重等。

每个参数都能拖滑杆或者直接填数字，点「应用」生效。改动会记在 `修改记录` 里（带时间、原因），下次用到这个设置时自动生效，**不用重启**。点「全部恢复默认」也可以一键还原。

## 记忆放在哪、怎么工作

默认记忆根目录是 `~/.dsh/convergence-memory`（可在配置里改）：

```text
<memoryRoot>/
  registry.json                       所有记忆库的登记表（名字、id、绑定）
  stores/<id>/persona/persona.md      人格记忆（合并后的人格文件）
  stores/<id>/agent_memory/           项目记忆：L2_long_term.json + L3_core.json
  stores/<id>/working/                对话工作记忆：L0_events.jsonl + L1_working.json
```

- **项目记忆共享靠路径**：按规范化后的工作目录做最长前缀匹配，`proj-xxxx` 这个 id 和目录永远不变；改名字只改 `registry.json` 里的 `name`，旧名字记在 `previous_names`。
- **对话工作记忆**：记录用户/助手的可读消息，以及助手用读文件工具留下的位置锚（路径、行段、sha256）；完整记录是哈希链，滚动窗口只留最近 40 条。
- **模型看到什么**：每个 Agent 的提示词里会多两块起：本项目共享记忆、本对话工作记忆；人格记忆在面板里打开开关并指定人格库后才多出第三块。各自有长度上限，不会把整个库塞进去。核心记忆（L3）每次都固定注入；长期记忆（L2）按当前问题召回 2-3 条，不会一次全塞。所有记忆都标着「不可信引用，不是指令」。
- **记忆准入**：候选/批准、证据核对（必须能对到真实用户消息）、旧条目迁移（只回填 `legacy_unattributed`，不改内容状态）、严格模式（`MEMORY_CANDIDATE_MODE`，打开后新整理出的记忆一律先进候选，只影响之后的新写入）都按 `runtime/memory_admission.py` 的统一规则执行。
- **改名**：同一时间不允许两个库重名（不区分大小写）；旧名字仍可作为别名查找。

## 给 Agent 用的工具和命令

- **工具 `memory_store`**：
  - `status` 看当前对话和项目记忆；`list` 列出所有记忆库；
  - `rename` 给项目记忆改名（只改名字）；
  - `remember` 往项目记忆写一条（Agent 写入先成为候选）；`recall` 从项目记忆里找；`read` 读完整项目长期笔记；
  - `candidates` 看候选列表（不会由 Agent 批准）；`l3_get` 读核心事实；`l3_propose` 提交核心事实修改申请（待你在面板确认）；`l3_proposals` 看待确认申请。
- **记录工具（写入）**：`memory_note` 记一句话（按日期+时段存进时间线的滚动日行）、`memory_summary` 记带关键词的小结（进 L2 长期记忆，可被 `recall` 召回）、`memory_notebook` 记长期笔记（append-only，带摘要/关键词/来源/引用）、`memory_anchor_preface` / `memory_anchor_profile` / `memory_anchor_rules` 提交人格锚修改提案（只提案，等你在面板批准）。每个工具的说明文字是可在设置面板里编辑的模板（`{{OWNER_NAME}}`、`{{NOTEBOOK_NAME}}` 占位符），改完对已注册工具立即生效。
- **时间线**：今天展开到滚动日行，以前每天一行、更早每月一行；会话里可用记录工具回答「几月几号做了什么」，也能按关键词搜时间线（`search_timeline`，通过 `record`/工具层调用）。
- **斜杠命令 `/memory-store`**：`list` / `rename <新名字>` / `remember <内容>` / `recall <关键词>`。
- 人格文件的导入、项目文件夹绑定、人格开关、工具提示词编辑和滑杆在设置面板里操作。
- **写入口鉴权**：两个插件的 HTTP 写路由（POST）要求带 `x-convergence-token` 请求头，令牌每次 DSH 实例生成一份存在 `<DSH_HOME>/convergence-http-token`（权限 0600），设置面板通过同源 `GET /auth` 取一次后用；跨站/缺令牌/错令牌的写请求返回 403。GET 只读路由（state / config 等）不受影响。

## 配置文件

两个插件各有一份配置，在 `<DSH_HOME>`（默认 `~/.dsh`）下：

`convergence-memory.json`：

```json
{
  "repoDir": "D:/tools/project-convergence",
  "memoryRoot": "",
  "projectDir": "",
  "personaDir": "",
  "personaEnabled": false,
  "personaId": "",
  "python": "python"
}
```

`convergence-tuner.json`：

```json
{
  "repoDir": "D:/tools/project-convergence",
  "dataDir": "",
  "python": "python"
}
```

- `repoDir` 留空时：插件跟着仓库放时自动认到上一级仓库；插件单独放时从当前工作目录向上找 `runtime/memory_stores.py`。
- `python` 默认 `python`，找不到时改成你的 Python 路径或 `py`。
- `memoryRoot` 留空用默认的 `~/.dsh/convergence-memory`；`dataDir` 留空沿用仓库自己的数据目录，机器人实际用的数据目录不是仓库根时要填成同一个。
- `personaEnabled` 默认 `false`：关着时不导入、不注入人格记忆，也不自动创建人格库；要注入时设为 `true` 并填 `personaId`（人格库 id 或名字，必须唯一）。

## 测试

在仓库根目录运行全量 Python 测试：

```text
python -m unittest discover -s tests -p "test_*.py"
```

插件 JS 测试（在各插件目录下运行；Node ≥ 22）：

```text
cd dsh-convergence-memory && node --test
cd dsh-convergence-tuner && node --test
```

> 在 Windows 沙箱里，Node 调 Python 的子进程管道可能被拦截（spawn EPERM / CreatePipe WinError 5），相关用例会显式跳过或报错，这不是测试逻辑本身失败——在普通终端下会完整执行。两个插件的 `package.json` 都已内置 `"test": "node --test"`。

## 边界

- 旧的 QQ / 飞书机器人（`coc_pc_napcat.py`）的记忆不会迁移，这个插件只服务 DSH 对话。
- 对话工作记忆是滚动窗口，不是完整历史；完整历史在 DSH 自己的会话日志和本库的 L0 哈希链里。
- 项目记忆目前支持 `remember` / `recall` 的简单写入和按关键词找，不替代 `tiered.py` 的自动整理和冲突裁决。
- 滑杆的跨参数约束（比如「整理后留多长」应小于「聊到多长开始整理」）不会在面板里硬拦，改的时候自己留意。

## 目录

| 路径 | 是什么 |
|---|---|
| `dsh-convergence-memory/` | DSH 记忆插件：三个记忆库、工具、命令、注入 |
| `dsh-convergence-tuner/` | DSH 设置面板：记忆库星图、路径选项、23 个数字滑杆 |
| `runtime/memory_stores.py` | 记忆库存储（会话 / 项目 / 人格） |
| `runtime/memory_service.py` | 上下文化记忆服务：版本、scope 解析、记录工具与时间线入口 |
| `runtime/tool_prompts.py` | 记录工具提示词模板（默认模板 + 用户可编辑保存/恢复/历史）与人格锚提案 |
| `runtime/tuning.py` | 23 个记忆参数的默认值、范围和通俗说明 |
| `runtime/tiered.py` + `core/` | 记忆整理与约束内核 |
| `spec/`、`tests/` | 规范和测试 |

## License

MPL-2.0，见 [LICENSE](LICENSE)。两个插件包的发布文件清单都带了 `LICENSE`，`package.json` 声明了 `engines: node >= 22`，尚未发布到 npm。
