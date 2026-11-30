# agent-kit

[English](README.md)

让你的 agent **说一次就记住，犯一次就不再犯**。Claude Code、Codex、Antigravity 都能用，共用一份记忆。

- **从一条规范长出来。** 我说过一次的要求，你犯过一次的错，都要变成以后不用我再提的东西。能交给程序把关的就交给程序，只有靠判断的才写成文字。其余的规范、规则、记忆，都从你的要求和纠正里长出来。
- **规范**（以后都要这样做或不这样做）只写一份，写进各家自己的规范文件，压缩后由各家自己重新加载。
- **记忆**分两层：每个窗口有自己的记忆；治理窗口整理全局记忆，对所有窗口生效，规则也在其中。一事一文件，每次写入都检查：格式、大小、有没有密钥、写没写明出处和"它会因为什么变错"。检查完自动建索引、提交到 git。agent-kit 的记忆替代各家自带的记忆：经你同意后关掉 Claude Code 自带的自动记忆，卸载时恢复，所以只有一套记忆，不会两套并存。
- **待办**写清怎样算做完：一条你批准过的核对命令、一个日期，或者"等用户"。每天自动核对。回复里说了"之后我会……"却没记下来，这一轮就不算完。
- **犯过的错会回流。** 纠正、拦截、收回说过的话、回滚、反复返工都会被记下来。治理窗口找根因，落成带测试的规则；同一种错再犯，就往上升一层（文字 → 提醒 → 拦截）。
- **治理不打扰你干活。** 不往工作窗口的输入框里打字；通知在你下一条消息前悄悄进入 agent 的上下文；治理窗口想了解某个窗口的事，直接读那个窗口的对话，不去问它。想看的时候再看：`agent-kit activity`、`agent-kit watch`、Claude Code 里的 `/agent-kit-pane`。
- **工作日志不用谁来写。** 每一轮结束时由钩子记下：你交办了什么、改了哪些文件、提交、推送、测试和 CI、被拦了什么、你在选项里的选择、记忆和待办的变化、回复的开头。`agent-kit journal` 把一天放在一页上（先列待关注的事，再按窗口列一段段的工作）；每日任务写好昨天那一页，回看从日志里读，窗口新开会话时能看到自己最近几轮。只存本机，密钥先遮掉，留 30 天（每天那一页留 180 天）。

纯 Python 标准库（3.9 起），支持 macOS 和 Linux。数据全部留在本机的 `~/.agent-kit`（一个 git 仓库）。

![架构](docs/architecture.png)

## 安装

```sh
git clone https://github.com/zwboss/agent-kit ~/.agent-kit-src
~/.agent-kit-src/bin/agent-kit init
```

也可以直接对 agent 说"装上 agent-kit"：自带的技能先给你看要做哪些改动（`init --plan`），用各家自己的提问工具问你两个问题，再装好。在哪一家里装，就只装那一家（各家各装自己的那部分，共用同一个数据目录）；在终端里运行时，装找到的每一家，或者用 `--harness` 指定。只问两件事：

1. **让 agent-kit 管规范和记忆吗？** 会先给已有的打快照（随时能撤回），再接管，并关掉 Claude Code 自带的自动记忆。选"不用"，记忆留给各家自己的机制，规则、待办、规范照常能用。
2. **每天什么时候自动核对？** 会装一个定时任务（launchd、systemd 用户计时器或 cron），也可以不装。

装完之后：

- **Claude Code** 的钩子写进 `~/.claude/settings.json`，运行中的会话会重新读这个文件：已经开着的窗口下一次动作就用上 agent-kit，不用重启。插件里只放技能、命令和面板。
- **Codex** 会请你信任一次插件的 hook（"Hooks need review" → 信任，或者输入 `/hooks`）。
- `agent-kit doctor` 列出各家 hook 的情况和耗时、每条规则在各家怎么生效、最近每个会话拿到了什么、各项大小上限用了多少。

运行 `agent-kit setup` 可以查看钩子心跳，以及单窗口使用和多窗口治理的配置命令。在 Claude Code 中用 `/agent-kit:setup` 可以逐步配置，也可以随时用 `agent-kit setup --skip` 跳过。

`init --plan` 和 `init --dry-run` 什么都不写；不在终端里运行时要带 `--yes` 并写明答案，有一步失败就返回非零。重复接管不会重复导入。`agent-kit uninstall` 会把 `~/.claude/settings.json` 逐字节恢复成安装前的样子（安装后别人改过的话，只撤掉 agent-kit 加的部分），把接管过的规范文件恢复成原样（你之后另加的内容保留）。

**机器上已经有自己的一套**（自己的钩子脚本、共用的待办文件、定时自检）也用同一条命令迁过来：把你的 `policy.json`、`config.json` 和 `rules/` 放在一个配置目录里，运行 `agent-kit init --profile 目录`。策略里的 `adopt` 写明要接管什么：

| `adopt` 的键 | 安装时 | 卸载时 |
|---|---|---|
| `hooks` | settings.json 里命令含这些字样的 Claude 钩子，和 agent-kit 的钩子在同一次写入里换下：任何时刻每个窗口都有钩子，也不会两套同时跑 | 放回去 |
| `todos` | 按 `## <窗口>` 分小节的待办文件，拆进各窗口的待办（不认识的小节交给治理窗口）；核对命令等用户批准一次 | 各窗口的待办留在数据目录里 |
| `jobs` | 由每日任务接替的定时任务（`launchd:<标签>` 或 `systemd:<单元>`）停掉 | 重新启动 |
| `checks` | 每日任务运行的自检命令；失败时收件里列出没写 OK 的那几行，完整输出存成文件 | – |
| `acceptance` | 装完立刻运行的验收命令；有一条失败就立刻整个退回 | – |

配置目录的 `config.json` 可以预先回答那两个问题（`"init": {"manage": true, "daily": "07:50"}`）；`init --plan --profile 目录` 在写任何东西之前列出以上全部改动。`agent-kit doctor` 列出每个登记的窗口，以及安装后有没有收到过它的钩子。

不用 `init`，按家手动装：

| 工具 | 命令 |
|---|---|
| Claude Code | `claude plugin marketplace add ~/.agent-kit-src && claude plugin install agent-kit@agent-kit`（面板再装 `agent-kit-pane@agent-kit`），钩子再运行 `agent-kit init --harness claude` |
| Codex | `codex plugin marketplace add ~/.agent-kit-src && codex plugin add agent-kit@agent-kit`，再信任一次 hook |
| Antigravity | 把仓库链接成插件：`ln -s ~/.agent-kit-src ~/.gemini/config/plugins/agent-kit` |

## 怎么运作

三层，上层优先；有冲突时以上层为准，由治理窗口修正下层。

| | 规范 | 全局记忆 | 窗口记忆 |
|---|---|---|---|
| 在哪 | `~/.agent-kit/norms.md`（写进 CLAUDE.md、AGENTS.md、GEMINI.md），以及项目自己的 `AGENTS.md`、`CLAUDE.md` | `~/.agent-kit/global/memory/` | `~/.agent-kit/seats/<窗口>/memory/` |
| 谁写 | 治理窗口（项目自己的规范文件归这个项目的窗口） | 治理窗口 | 这个窗口自己 |
| 对谁生效 | 所有窗口 | 所有窗口 | 这个窗口 |
| 什么时候出现 | 各家自己加载，全文 | 索引写在规范下面；带触发条件的，在触发时以提醒或拦截出现 | 开场和压缩后的索引里 |
| 靠什么保持正确 | 每日巡检：每条规范靠什么执行、只有文字的规范有增减时报出来 | 每日巡检：过期、核对失败、从没触发过的规则、等你确认的规则 | 每日巡检：过期、像规则的句子、多个窗口都有的事实（提升为全局） |

**规则就是带触发条件的全局记忆。** 一条规则一个 Markdown 文件，写法参考 Hookify：`when`（事件加正则、条件或路径）、`action`（`remind` 提醒或 `block` 拦截）、三个登记字段、必须拦和必须放的例子，正文是给 agent 的话。规则里注明它执行的是哪条规范（`norm: 不要强推`），规范正文不写规则编号，`agent-kit norms list` 照样能列出每条规范的实际力度。内置规则对谁都成立：不跳过提交钩子、不强推、不打印私钥、不让管道吞掉测试的退出码、不原地改正在运行的脚本、agent-kit 自己的状态只能通过它的命令改、承诺要进待办、长期要求要落地、最终回复用用户的语言。复杂的检查写成 `~/.agent-kit/rules/` 里的 Python 脚本；每天自测所有例子。所有命令检查都走同一个 shell 解析器（管道、`&&`、`bash -c`、`ssh 主机 '…'`、`env`/`sudo`/`timeout` 这类包装、heredoc）。一条规则写坏了，其余规则照常生效。打开 `"confirm_new_rules": true` 后，新规则或改过的规则先试运行，等你确认这个版本才生效。可选的场景包：`"packs": ["coding"]`（不提交密钥、不 `curl | sh`、CI 过了才算推送完成）、`"research"`（原始数据只读、结论要写明结果文件）、`"ops"`（生产操作只能由有运维权限的窗口做）。

**窗口在什么时候拿到什么。** 默认窗口会长期开着。开场：全量（职责、记忆索引、待办、通知；规范只在各家不会自己加载时才给）。每次压缩后：各家不会自己恢复的（职责、记忆索引、一句待办指向）。每条消息前：只给变了的。每个会话自己记着上次看到的样子（规范、每条全局和本窗口记忆、待办、职责），和文件一比就知道变了什么，所以不管是谁、用什么方式改的（别的窗口、shell 命令、编辑器、每日任务）都能收到；自己写的不会再报给自己。开场或压缩那一下漏了（hook 失败，或者那一家没有这个事件），下一条消息时补上。

**档位由你决定。** 0 档（默认）：没有治理窗口，每个窗口各管各的，回复结束时的检查只提醒、不把 agent 打回去。1 档：你指定一个治理窗口（在那个窗口里说一声，它运行 `agent-kit seat governance`）。规范和规则由它落地，窗口由它登记；每日巡检和记忆整理归日志窗口（标签 `journal`，没有登记时由治理窗口做）（治理窗口如果是按项目目录认的而不是有名字的窗口，只有你指定的那个会话是治理窗口，同一项目里另开的窗口是工作窗口）；新窗口会请你确认一次职责；治理窗口也可以先登记好职责和范围再开窗口（`agent-kit seat new`）；登记了范围的窗口不能往范围外写（另可登记输入目录 `read_scope`：程序可以去读，不能往里写），带 `readonly` 标签的窗口哪里都不能写（不登记范围等于不检查）（临时目录和各家自己的工作目录除外；通过 `ssh` 在别的机器上执行的不按本机范围判）。2 档（`"strict": true`）：没纳入的窗口只能读（提问、发消息不受影响），还可以指定只有某个窗口有某项权限。

**治理收件箱。** 需要判断的事由代码放进收件箱：新窗口、提议的规则、纠正、自测失败、要转给别的窗口的活、等你确认的规则和核对命令、每日巡检（规范、全局记忆、每个窗口的记忆、超过一周没处理的收件，以及回看工作日志里上次巡检以来各窗口的每一轮）、每周简报。**两个窗口，各改各的。** 带 `journal` 标签的窗口（日志窗口）接下所有"每天例行、要读很多东西"的事，治理窗口的上下文就不会被这些撑满：每日任务把巡检和昨天那一页交给它，它给你几句要点，记忆里的问题自己改掉（各窗口的记忆和全局记忆里的事实），再关掉这件巡检；工作窗口提议进记忆的事也归它。要改规范、规则、登记表或策略的，它每件写成一条简短的提议交给治理窗口。治理窗口不再有每日例行，只定方向、派活、对送来的事拍板（提议、新窗口、把犯过的错落成规则、要你原话的批准）；给它登记了范围后，范围外的活它做不了，只能派给对应的窗口。日志窗口的工作只靠文件，所以它的对话可以每天清空。一件收件只有写明"留下了什么"才能关。治理窗口用 `agent-kit transcript <窗口>` 读某个窗口说过什么（各家自己的对话记录），不用打断任何窗口来回答。暂停、批准、确认这几件事要你的原话（从同一个窗口引用、要说到这个动作），这是防手滑，不是身份认证。

详见 [DESIGN.md](DESIGN.md)、[治理流程图](docs/governance.png)、[三个闭环](docs/loops.png)。

## 各家支持情况

每家都实机测过：拦截工具调用、开场注入、回复结束时的检查，以及那一家有的压缩。

| | Claude Code | Codex | Antigravity |
|---|---|---|---|
| 拦截工具调用 | ✓ | ✓ | ✓ |
| 写入后的反馈 | ✓ | ✓（shell 写的文件也查） | 下一步才给（它的 PostToolUse 到不了模型） |
| 回复结束时的检查，每条规则每轮最多一次（语言检查最多两次：重写后还不是中文再打回一次） | ✓ | ✓ | ✓（回复从它的对话记录里读） |
| 压缩后补上下文 | ✓（压缩事件） | ✓（压缩事件；协议里有，测试里没能触发） | 没有压缩事件：对话记录里出现检查点就当作压缩，另外每 30 轮补一次 |
| 回合结束时一行后台摘要（`show_background`） | ✓ | ✓ | – |
| 对话旁的面板 | ✓（`/agent-kit-pane`） | 在终端里开 `agent-kit watch` | 在终端里开 `agent-kit watch` |

## 命令

Claude Code 里：`/agent-kit:memory`（查看和整理记忆）、`/agent-kit:learn`（回看本次对话，你选了之后把该留下的留下）、`/agent-kit:todo`、`/agent-kit:review`（治理用）、`/agent-kit-pane`（后台面板）。Codex 和 Antigravity 里直接说要做哪件事，自带的技能里有步骤。

```
agent-kit doctor                      hook 和耗时、各家的规则、会话、每条规范靠什么执行、大小上限
agent-kit activity [--all]            本窗口在后台发生了什么（watch：实时跟着看）
agent-kit journal [日期] [--detail]   某一天的工作日志（today、yesterday 或 YYYY-MM-DD）；--since：那以后的每一轮
agent-kit memory list [--all|--json]  记忆及其状态：过期、最近使用
agent-kit memory promote <文件>        把窗口的记忆提升为全局记忆（治理用）
agent-kit memory confirm <名字>        让试运行的规则生效，要带用户原话（--quote）
agent-kit norms list                  每条规范和它的实际力度
agent-kit propose "<改什么、为什么>"    窗口把事交给治理窗口（--kind crossseat：转给别的窗口的活）
agent-kit seat governance             把本窗口指定为治理窗口（进入 1 档），要带用户原话
agent-kit seat new <名字> --duty …     治理窗口先登记好再开窗口，并给出启动命令
agent-kit seat rename <旧名> --to <新名>  治理窗口给窗口改名；它的记忆、待办、会话和记录一起跟过去
agent-kit tell <窗口> "<内容>"         治理窗口通知某个窗口（它在下一条消息前收到）
agent-kit transcript <窗口>           治理窗口读某个窗口说过什么（--paths：只列记录在哪）
agent-kit inbox [show|close]          治理收件箱
agent-kit todo [list|check|approve]   待办；approve 让一条核对命令能在每日核对里运行
agent-kit rules [list|test]           规则和命中次数，以及自测
agent-kit rules try --seat <窗口> "<命令>"  治理用：某个窗口发出这条命令（或 --write <路径>）规则会怎么判；不留记录
agent-kit daily                       定时任务实际运行的内容
agent-kit off / on                    本项目暂停或恢复（agent 运行时要带用户原话）
agent-kit uninstall                   卸载装过的那几家和定时任务，恢复 settings.json；数据保留
```

## 开发

```sh
python3 -m unittest discover -s tests
claude plugin test plugins/claude-pane
python3 tests/smoke/run.py          # 在 Claude Code、Codex、Antigravity 上实机跑（每家几次模型调用）
```

## 许可

MIT
