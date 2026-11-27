# agent-kit

[English](README.md)

让你的 agent **说一次就记住，犯一次就不再犯**。一次安装，Claude Code、Codex、Antigravity 都能用。

- **规范**（以后都要这样做或不这样做）只写一份，写进各家自己的规范文件。能用代码检查的做成拦截，只有靠判断的才留成文字。
- **记忆**分两层：每个会话（窗口）有自己的记忆；治理会话整理全局记忆，对所有窗口生效，规则也在其中。一事一文件，每次写入都检查：格式、大小、有没有密钥、写没写明"它会因为什么变错"。检查完自动建索引、提交到 git。
- **待办**写清怎样算做完：一条只读命令、一个日期，或者"等用户"。每天自动核对。回复里说了"之后我会……"却没记下来，这一轮就结束不了。
- **犯过的错会回流。** 纠正、拦截、收回说过的话、回滚、反复返工都会被记下来。治理会话找根因，落成带测试的规则；同一种错再犯，就往上升一层（文字 → 提醒 → 拦截）。
- **一个治理会话管其余会话。** 只在同时开多个会话或项目时出现：它只做治理，工作会话只能提议规则。只开一个会话时，这些你都感知不到。

纯 Python 标准库（3.9 起），支持 macOS 和 Linux。数据全部留在本机的 `~/.agent-kit`（一个 git 仓库）。

![架构](docs/architecture.png)

## 安装

```sh
git clone https://github.com/zwboss/agent-kit ~/.agent-kit-src
~/.agent-kit-src/bin/agent-kit init
```

`init` 会找出你装了 Claude Code、Codex、Antigravity 中的哪几家，给每家都装上插件。最多问三件事：

1. **要不要接管已有的规范和记忆？**（只在你已经有的时候才问）会先打快照，随时能撤回。
2. **每天什么时候自动核对？** 会装一个定时任务（launchd、systemd 用户计时器或 cron），也可以不装。
3. **哪些事 agent 必须先问你？** 默认是：不可恢复的删除、对外发布、动钱或交易账户、改生产环境。

装完之后：
- **Codex** 需要你手动信任一次插件的 hook：弹出"Hooks need review"时选信任，或者输入 `/hooks`。
- 运行 `agent-kit doctor`，可以看每条规则在各家是怎么生效的，以及各项大小上限用了多少。

也可以直接让 agent 帮你装：插件自带的技能会先运行 `agent-kit init --plan`，用各家自己的提问方式问你这三件事，再按你的回答安装。

不用 `init`，按家手动安装：

| 哪家 | 命令 |
|---|---|
| Claude Code | `claude plugin marketplace add ~/.agent-kit-src && claude plugin install agent-kit@agent-kit` |
| Codex | `codex plugin marketplace add ~/.agent-kit-src && codex plugin add agent-kit@agent-kit`，再信任一次 hook |
| Antigravity | 把仓库链接成插件：`ln -s ~/.agent-kit-src ~/.gemini/config/plugins/agent-kit` |

## 怎么工作

分三层，上一层地位更高。冲突时以上一层为准，下一层交给治理会话修正。

| | 规范 | 全局记忆 | 窗口记忆 |
|---|---|---|---|
| 放哪 | `~/.agent-kit/norms.md`（写进 CLAUDE.md、AGENTS.md、GEMINI.md 的标记段）、项目的 `AGENTS.md` | `~/.agent-kit/global/memory/` | `~/.agent-kit/seats/<窗口>/memory/` |
| 谁写 | 治理会话 | 治理会话 | 这个窗口自己 |
| 对谁生效 | 所有窗口 | 所有窗口 | 这个窗口 |
| 怎么出现 | 每个会话都全文读 | 没写触发条件的进开头索引；写了的到点出现，提醒或拦截 | 进这个窗口的开头索引 |
| 怎么保持正确 | 每日巡检：每条规范靠什么执行，哪些只有文字 | 每日巡检：过期、核对失败、长期没命中、等你确认的规则 | 每日巡检：过期、像规则的句子、几个窗口都有的事实（提为全局） |

**规则就是带触发条件的全局记忆。**
- 一条一个 markdown 文件，写法参考 Hookify：`when` 写触发条件（事件加正则、多条件或路径），`action` 写力度（`remind` 提醒或 `block` 拦截），再加三项登记字段和"该拦、不该拦"的例子，正文是给模型看的话。
- 规范里注明由哪些规则执行，例如 `（规则：no-force-push）`。这样 `agent-kit norms list` 能列出每条规范的实际力度。
- 内置的通用规则：不跳过提交钩子、不强推、不输出私钥、测试退出码不被管道吞掉、不当场改正在运行的脚本、承诺必须进待办、长期要求必须落地。
- 复杂的检查写成 `~/.agent-kit/rules/` 里的 Python 脚本。
- 每天自动跑一遍所有规则的例子。
- 打开 `"confirm_new_rules": true` 后，新规则先试运行，你确认了才生效。

**可选的场景包**带着现成的规则：
- `"packs": ["coding"]`：不提交密钥、不 `curl | sh`、推送要等 CI 通过才算完成；
- `"research"`：原始数据只读，结论要指明结果文件；
- `"ops"`：生产环境的命令只能由持有运维权限的窗口执行。

**待办**每个窗口一份（`~/.agent-kit/seats/<窗口>/todo.md`），每条写清怎样算做完，每天核对。

**用到哪一档才展开哪一档：**
- **0 档**：只开一个会话，一切在后台进行。
- **1 档**：出现第二个会话或项目，新会话自动纳入，治理会话事后补审。
- **2 档**：你在策略里打开（`"strict": true`）。新会话纳入前只读，还可以指定某个权限只属于哪个会话。

**治理收件箱和巡检。** 所有需要判断的事，都由代码写进收件箱：
- 新窗口、规则提议、纠正、自检失败、疑似误拦、请别的窗口做的事；
- 等你确认的规则、窗口发回的回答；
- 每日巡检（规范、全局记忆、每个窗口的记忆，加上对昨天纠正的回看）和每周简报。

关闭一件收件时，必须写明它留下了什么。

巡检只由治理会话做，但它和各窗口是配合着来的：
- 它改了哪个窗口的记忆或待办，那个窗口下一条消息时就会收到通知；
- 它可以直接问某个窗口（`agent-kit ask <窗口> "……"`），对方用 `agent-kit reply` 回答；
- 窗口提交的提议处理完，提议的窗口会被告知落在了哪里。

治理会话要放松对它自己的约束，必须有你的原话（`agent-kit grant "<你说的话>"`）。

详见 [DESIGN.md](DESIGN.md)、[治理图](docs/governance.png)、[三个闭环](docs/loops.png)。

## 各家支持情况

三家都实机测过：拦截、启动注入、写坏文件后的反馈、回复结束时的检查。

| | Claude Code | Codex | Antigravity |
|---|---|---|---|
| 拦截工具调用 | ✓ | ✓ | ✓ |
| 写入后反馈 | ✓ | ✓（用 shell 写的文件也查） | 下一步反馈（它的 PostToolUse 传不到模型） |
| 回复结束时检查，同一规则一轮最多拦一次 | ✓ | ✓ | ✓（回复文字从它的会话记录里取） |
| 压缩后提醒 | ✓ | ✓ | 没有压缩事件 |

## 命令

Claude Code 里有四个斜杠命令：
- `/agent-kit:memory`：查看和管理记忆；
- `/agent-kit:learn`：回看这段对话，你勾选后把值得留下的东西写好；
- `/agent-kit:todo`：查看和清理待办；
- `/agent-kit:review`：治理会话手动跑一次巡检。

Codex 和 Antigravity 里直接说要做哪件事即可，插件自带的技能里有步骤。

```
agent-kit doctor                      安装情况、各家规则生效方式、每条规范的实际力度、大小用量
agent-kit memory list [--all|--json]  记忆及状态：到期、最近使用、等确认的规则
agent-kit memory promote <文件>       把某个窗口的记忆提为全局（治理会话）
agent-kit memory confirm <名字>       让试运行的规则生效，要带用户原话（--quote）
agent-kit norms list                  每条规范及其实际力度
agent-kit propose "<要做什么、为什么>" 窗口把事情交给治理会话（--kind crossseat：请别的窗口做事）
agent-kit ask|tell <窗口> "<内容>"    治理会话问或通知某个窗口；窗口用 agent-kit reply <编号> 回答
agent-kit inbox [show|close]          治理收件箱
agent-kit todo [list|check]           待办
agent-kit rules [list|test]           规则（含命中次数）和自测
agent-kit daily                       定时任务每天跑的内容
agent-kit off / on                    暂停或恢复本项目（agent 代为执行时要带上用户原话）
agent-kit uninstall                   卸载插件和定时任务；数据保留
```

## 开发

```sh
python3 -m unittest discover -s tests
```

## 许可

MIT
