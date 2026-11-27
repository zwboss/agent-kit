# agent-kit

[English](README.md)

让你的 agent **说一次就记住，犯一次就不再犯**。一次安装，Claude Code、Codex、Antigravity 都能用。

- **规范**（以后都要这样做或不这样做）只写一份，写进各家自己的规范文件。能用代码检查的做成拦截，只有靠判断的才留成文字。
- **记忆**一事一文件，分全局和项目两级。每次写入都检查：格式、大小、有没有密钥、有没有把规则藏进记忆、写没写明"它会因为什么变错"。检查完自动建索引、提交到 git。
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

| | 规范 | 记忆 | 待办 |
|---|---|---|---|
| 放哪 | `~/.agent-kit/norms.md`、项目的 `AGENTS.md` | `~/.agent-kit/global/memory/`、`~/.agent-kit/projects/<项目>/memory/` | `global/todo.md`、`projects/<项目>/todo.md` |
| 怎么读 | 每个会话都全文读，有大小上限 | 只注入索引，需要时读全文；要动某个路径前，会提示提到它的那条记忆 | 会话开始时给出本工位未完成的条目 |
| 谁来写 | 只有治理会话 | 任何会话，写入时检查 | 任何会话，写在自己的小节下 |
| 怎么保持正确 | 机器看得出的做成 hook，其余靠纠错 | 每天把过期、矛盾、重复的交给治理会话 | 每天核对：跑核对命令、看到期日、找出很久没人动的 |

**用到哪一档才展开哪一档：**
- **0 档**：只开一个会话，一切在后台进行。
- **1 档**：出现第二个会话或项目，新会话自动纳入，治理会话事后补审。
- **2 档**：你自己在策略里打开（`"strict": true`）。新会话在被纳入前只读，还可以指定某个权限只属于哪个会话，比如只有一个会话能碰生产环境。

**规则有三个来源：**
- **内置的通用规则**：不跳过提交钩子、不强推、不输出私钥、测试的退出码不能被管道吞掉、不当场改正在运行的脚本、承诺必须进待办、长期要求必须落地。
- **策略里的声明式规则**：写在 `policy.json` 里。
- **你自己的 Python 规则脚本**：放在 `~/.agent-kit/rules/`。

每条规则都要登记三项：错了能不能挽回、有什么证据说明会发生、怎么检测。每条还要带上"应该拦"和"不该拦"的例子，每天自动自测一遍。

**可选的场景包**带着现成的规则：
- `"packs": ["coding"]`：不提交密钥、不 `curl | sh`、推送要等 CI 通过才算完成；
- `"research"`：原始数据只读，结论要指明结果文件；
- `"ops"`：生产环境的命令只能由持有运维权限的工位执行。

**治理收件箱。** 所有需要判断的事，都由代码写进收件箱：新工位、规则提议、纠正、自检失败、疑似误拦、请别的工位做的事、每天的记忆治理、每周简报。关闭一件收件时，必须写明它留下了什么：登记好的工位、带测试的规则、改过的规范或记忆、一条待办，或者写明的理由。治理会话要放松对它自己的约束，必须有你的原话（`agent-kit grant "<你说的话>"`）。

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

```
agent-kit doctor                 安装情况、各家规则生效方式、大小用量
agent-kit propose "<规则>"       工作会话把规则交给治理会话（--kind crossseat：请别的工位做事）
agent-kit inbox [show|close]     治理收件箱
agent-kit seat [list|admit|...]  工位和职责
agent-kit rules [list|test]      规则和自测
agent-kit todo [lint|check]      待办
agent-kit memory [lint|index]    记忆
agent-kit daily                  定时任务每天跑的内容
agent-kit off / on               暂停或恢复本项目（agent 代为执行时要带上用户原话）
agent-kit uninstall              卸载插件和定时任务；数据保留
```

## 开发

```sh
python3 -m unittest discover -s tests
```

## 许可

MIT
