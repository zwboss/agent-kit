# agent-kit

[English](README.md)

[在 macOS 终端中使用 Antigravity 和 Codex 窗口协作图](sidecars/terminal_desk/README.md)

让你的 agent **说一次就记住，犯一次就不再犯**。Claude Code、Codex、Antigravity 都能用，共用一份记忆。

- **从一条规范长出来。** 我说过一次的要求，你犯过一次的错，都要变成以后不用我再提的东西。能交给程序把关的就交给程序，只有靠判断的才写成文字。其余的规范、规则、记忆，都从你的要求和纠正里长出来。
- **规范**（以后都要这样做或不这样做）只写一份，写进各家自己的规范文件，压缩后由各家自己重新加载。
- **记忆**分为窗口记忆、领域共享记忆和全局记忆。总控窗口整理全局记忆，领域主管管理本领域的共享条目。一事一文件，每次写入都检查格式、大小、密钥和出处，并为通过检查的条目更新索引。经你同意，安装时可关闭 Claude Code 自带的自动记忆，卸载时恢复。
- **待办**写清怎样算做完：一条已获批准的核对命令、一个日期，或者"等用户"。每天自动核对。`due:` 晚于后天时，用 `after: <依赖>` 或 `waiting: user` 写明在等什么。回复里说了"之后我会……"却没记下来，这一轮就不算完。
- **犯过的错会回流。** 纠正、拦截、收回说过的话、回滚、反复返工都会被记下来。总控窗口找根因，落成带测试的规则；同一种错再犯，就往上升一层（文字 → 提醒 → 拦截）。
- **治理不打扰你干活。** 不往工作窗口的输入框里打字；通知在你下一条消息前悄悄进入 agent 的上下文；总控窗口想了解某个窗口的事，直接读那个窗口的对话，不去问它。想看的时候再看：`agent-kit activity`、`agent-kit watch`、Claude Code 里的 `/agent-kit-pane`。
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
- `agent-kit doctor` 列出各家 hook 的情况和耗时、每条规则在各家怎么生效、最近每个会话拿到了什么、各项大小上限用了多少。Claude Code 缺少 Monitor 完成事件或 Bash 失败事件订阅时会提示用 `agent-kit refresh-claude-hooks` 补齐。此命令保留现有 hook 设置、各家安装登记和每日任务配置。

运行 `agent-kit setup` 可以查看钩子心跳，并按需要配置最多三级席位。

- **1 级（单窗口）**适合初次使用（Tier 0）。各窗口自理记忆和待办。
- **2 级（总控 + 工作窗口）**由总控制定规范与规则、登记工作范围，工作窗口直接向总控汇报。
- **3 级（总控 + 业务主管 + 工作窗口）**按当前项目的业务线或模块设置主管席位（例如「前端主管」「后端主管」「数据主管」）。临时工作窗口仍可直接挂在总控下。

2 级和 3 级都建议配一个带 `journal` 标签的全局记忆巡检窗口。它每天看日志、做简报、整理过期或有冲突的记忆。也可以暂缓登记，由总控负责每日巡检。

每个窗口都可以自取显示名，比如用「CEO / CEO 助理」「总控窗口 / 记忆巡检窗口」，也可以起「整理助手」这样的名字。在命令里用 `agent-kit seat list` 显示的窗口标识来定位窗口。

- 在选定的总控窗口中运行 `agent-kit seat governance --name "CEO" --quote "<确认设为总控窗口的用户原话>"`。
- 在 Antigravity 中，可以在同一个工作区打开独立的侧栏对话。由总控运行 `agent-kit seat new ceo-assistant --name "CEO 助理" --duty "每日看日志整理记忆并提优化建议" --tags journal --session <conversation-id>`。登记主管时，另开一个对话并运行 `agent-kit seat new backend-lead --lead --name "后端主管" --session <conversation-id>`（在 CLI + tmux 中还会自动打开同名 tmux 窗口并运行 `agy --conversation <conversation-id>`，可加 `--task "<初始任务>"` 立即执行，或 `--no-tmux` 跳过开窗）。已有命名席位可用 `agent-kit seat admit name:<席位名> --session <conversation-id>` 绑定，发送下一条消息时生效。
- 在 Claude Code 或 Codex 中，由总控运行 `agent-kit seat new memory-review --name "CEO 助理" --duty "每日看日志整理记忆并提优化建议" --tags journal` 获取启动命令，Codex 加 `--harness codex`。登记已有窗口用 `agent-kit seat admit <窗口> --tags journal`，可同时设置 `--name` 和 `--duty`。
- 已登记的窗口可以用 `agent-kit seat admit <窗口标识> --name "<新显示名>"` 改名。
- 总控可用 `agent-kit seat new backend-lead --lead --name "后端主管"` 新建主管，或用 `agent-kit seat admit <窗口> --lead` 任命已有窗口。可选 `--scope <目录>` 限制写入范围。用 `seat new <工作窗口> --parent <主管>` 或 `seat admit <工作窗口> --parent <主管>` 登记下属。已登记的工作窗口由总控用 `seat move <工作窗口> --parent <主管|governance>` 迁移。用 `agent-kit seat list --tree` 查看席位关系，在 CLI + tmux 中可用 `agent-kit org` 打开可鼠标点击切窗的协作图（支持 `--popup` / `--sidebar` / `--install-tmux`）。
- 跨席位双向沟通默认均为被动投递：向下用 `agent-kit tell <席位> "<内容>"`，向上用 `agent-kit propose "<内容>"`（不打断对方）；需要主动状态感知唤醒时，向下用 `agent-kit dispatch <席位> "<任务>"`（或 `tell --now`），向上用 `agent-kit propose "<内容>" --wakeup [--reply-to <N-xxxx>]`：对方空闲即刻唤醒，运行中自动排队待空闲后合并唤醒，并内置三条防乒乓护栏（单条仅唤醒一次且关单回执绝不反向唤醒、默认 `max_hops=3` 跳数上限降级告警、同对席位默认 30s 冷却合并）。

在 Claude Code 中用 `/agent-kit:setup` 可以逐步配置，也可以直接请 agent 引导。随时可用 `agent-kit setup --skip` 跳过引导。

### 随时切换级别（1 ↔ 2 ↔ 3）

可以直接在窗口里说「帮我升级成三级」「降回二级」或「退回单窗口」。用
`agent-kit setup --level <1|2|3>` 预览切换步骤，把占位符换成目标级别数字即可。加上 `--json` 可查看结构化计划。

| 切换 | 操作 |
| --- | --- |
| 1 → 2 | 在选定窗口运行 `agent-kit seat governance --quote "..."`，引用你指定总控的原话。建议配一个带 `journal` 标签的全局记忆巡检窗口。 |
| 2 → 3 | 由总控运行 `agent-kit seat new <主管> --lead --adopt <工作窗口1,工作窗口2>`。任命已有窗口时用 `seat admit`。 |
| 3 → 2 | 由总控运行 `agent-kit seat flatten` 撤销所有主管角色。只撤销一个主管时用 `agent-kit seat demote <主管>`。 |
| 2 → 1 或 3 → 1 | 由总控运行 `agent-kit seat governance --clear --quote "..."`，引用你要求退回单窗口的原话。你也可以在终端亲自确认。命令会同时撤销现有主管角色，预览会列出阻止退回单窗口的 `policy.json` 设置。 |

降级会保留各窗口的记忆、待办和全局规范。停用领域的文件留在原目录，领域待处理事项转入总控收件箱。

`init --plan` 和 `init --dry-run` 什么都不写；不在终端里运行时要带 `--yes` 并写明答案，有一步失败就返回非零。重复接管不会重复导入。`agent-kit uninstall` 会把 `~/.claude/settings.json` 逐字节恢复成安装前的样子（安装后别人改过的话，只撤掉 agent-kit 加的部分），把接管过的规范文件恢复成原样（你之后另加的内容保留）。

**机器上已经有自己的一套**（自己的钩子脚本、共用的待办文件、定时自检）也用同一条命令迁过来：把你的 `policy.json`、`config.json` 和 `rules/` 放在一个配置目录里，运行 `agent-kit init --profile 目录`。策略里的 `adopt` 写明要接管什么：

| `adopt` 的键 | 安装时 | 卸载时 |
|---|---|---|
| `hooks` | settings.json 里命令含这些字样的 Claude 钩子，和 agent-kit 的钩子在同一次写入里换下：任何时刻每个窗口都有钩子，也不会两套同时跑 | 放回去 |
| `todos` | 按 `## <窗口>` 拆分待办，不认识的小节交给总控窗口。核对命令默认需要逐条手动批准。开启 `auto_approve_readonly_verify` 后，通过静态只读检查的命令可自动获批。 | 各窗口的待办留在数据目录里 |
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

上下文按全局规范、项目规范、领域规范、全局记忆、领域记忆、窗口记忆、待办的顺序处理。领域主管在 `~/.agent-kit/domains/<id>/` 管理本域的 `norms.md` 和 `memory/`。域内窗口可用 `agent-kit memory list --domain` 查看共享条目。

| | 规范 | 全局记忆 | 窗口记忆 |
|---|---|---|---|
| 在哪 | `~/.agent-kit/norms.md`（写进 CLAUDE.md、AGENTS.md、GEMINI.md），以及项目自己的 `AGENTS.md`、`CLAUDE.md` | `~/.agent-kit/global/memory/` | `~/.agent-kit/seats/<窗口>/memory/` |
| 谁写 | 总控窗口（项目自己的规范文件归这个项目的窗口） | 总控窗口 | 这个窗口自己 |
| 对谁生效 | 所有窗口 | 所有窗口 | 这个窗口 |
| 什么时候出现 | 各家自己加载，全文 | 索引写在规范下面；带触发条件的，在触发时以提醒或拦截出现 | 开场和压缩后的索引里 |
| 靠什么保持正确 | 每日巡检：每条规范靠什么执行、只有文字的规范有增减时报出来 | 每日巡检：过期、核对失败、从没触发过的规则、等你确认的规则 | 每日巡检：过期、像规则的句子、多个窗口都有的事实（提升为全局） |

**声明式规则存放在全局记忆或领域记忆里。** 每条规则用一个 Markdown 文件，包含 `when`（事件与正则、条件或路径）、`action`（`remind` 或 `block`）、`fields` 和 `examples`。正文是触发时给 agent 的话。领域规则只约束本域主管和工作窗口，内置规则与全局规则同时生效。总控可用 `action: off`，或在策略的 `rule_overrides` 中按 `<领域ID>:<规则名>` 停用某条领域规则。

- `AK-promise-todo` 提醒 agent 对能开始的承诺本轮就动手，等结果时挂后台等待，由工具通知本会话。现在做不了才写进待办并写明依赖。本轮工具事件显示已动手或已挂后台等待时即可放行。只读查询和帮助命令仍照常检查。等待工具名和命令可用 `patterns.background_wait_tools` 和 `patterns.background_wait_commands` 配置。
- `AK-dangling-question` 检查回复最后一段是否把决定留给用户，且本轮没有调用提问工具。匹配模式可用 `patterns.dangling_question` 覆盖。
- `AK-run-it-yourself` 检查回复是否让用户运行行内代码或命令代码块中的命令，跳过单纯展示的示例和已执行的命令。`patterns.user_only_commands` 列出需要用户亲自运行的命令，默认包含 `gh auth login` 等交互登录命令。

这三条回复检查每轮各触发一次，Tier 0 发提醒，Tier 1 起打回回复。匹配模式在 `policy.json` 中配置。

在 `policy.json` 中设置 `"language": "zh"` 或 `"language": "en"`，可指定钩子消息的语言。选用中文时，`AK-reply-language` 还会检查最终回复是否以英文为主，除非你在本轮明确要求用英文回复。省略该项、设为 `""` 或 `"auto"` 时，沿用 `config.json` 的设置。如果两处都没有指定 `zh` 或 `en`，则依次取 `LC_ALL`、`LC_MESSAGES`、`LANG` 中第一个非空值。以 `zh` 开头时使用中文，其余情况使用英文。无效的策略值和策略包中的语言设置都会触发警告并被忽略。

`AK-diagram-as-image` 在 Claude Code 调用 `Artifact` 发布前检查（`action` 为 `publish` 或省略）。同一轮同一文件只拦一次，提示用 `SendUserFile` 直接交付 PNG 或 SVG。标题或文件名用不区分大小写的正则 `patterns.diagram_words` 匹配，默认包含架构图、流程图、系统架构、diagram、architecture、flowchart、flow chart 等图名，英文按词边界匹配。系统架构说明、Architecture Decision Records、Diagram API Reference 等文档标题交给正文判断。

正文检查只读取不超过 512 KiB 的本地 `.html` 和 `.htm` 文件，在相同上限内对内存副本应用发布编辑。页面需以唯一的 SVG 为主，SVG 外至多有一段短文本。`budgets.diagram_visible_text` 设置非空白字符上限，默认 120。本轮最后一条明确交付指令要求网页、页面、网站、HTML 或 artifact 时放行。网页和图片请求分别用不区分大小写的正则列表 `patterns.diagram_page_ok` 和 `patterns.diagram_image_request` 配置。内置样例使用默认策略。此规则目前覆盖 Claude Code。Codex 和 Antigravity 适配器尚未映射同类发布工具。

规则加载失败时，agent-kit 跳过该规则并发提醒，其余规则照常运行。`before_tool` 阶段的 `block` 规则执行失败时，agent-kit 拦截这次工具调用，并报出规则 ID 和错误。其他事件或其他力度的规则执行失败时只发提醒。工具调用后的规则命中作为提醒投递，试运行命中照常记录。策略正则无效时逐项提醒并回退到内置默认值，格式无效的 `rule_overrides` 条目逐项跳过。

需要临时暂停时，用户可在代理会话外的终端进入项目目录，运行 `agent-kit off` 并确认，修复后在同一终端运行 `agent-kit on` 恢复。若只停用故障规则，可在策略的 `rule_overrides` 中把该规则的 `action` 设为 `off`。

规则可用 `norm: 不要强推` 关联规范，`agent-kit norms list` 会列出执行力度。每日任务自测规则示例。打开 `"confirm_new_rules": true` 后，新规则和修改过的规则先试运行，等你确认当前版本才生效。复杂的全局检查可以写在 `~/.agent-kit/rules/` 下。除了 `coding`、`research` 和 `ops`，还可以启用两个协作规则包。

`multi-window` 要求在新建会话或注册窗口前检查能否复用已有窗口，限制每个主管下的工作窗口数，并在移交任务时检查回复是否说明已唤醒目标窗口。Shell 命令通过 `AGENT_KIT_REUSE_CHECKED` 提供至少 8 个字符的复用检查理由。MCP 会话创建调用可在参数中提供 `reuse_reason`、`reuse_checked` 或 `AGENT_KIT_REUSE_CHECKED`。如果工具不接受这些参数，可使用 `agentapi new-conversation` 命令并设置该环境变量。

`multi-window` 的 `PK-ceo-no-hands-on-work` 要求治理窗口将项目写入、任务执行和治理仓库以外的 Git 变更交给工作窗口。可用 `ceo_guard.allowed_write_paths` 和 `ceo_guard.allowed_git_repos` 扩充允许范围，用 `ceo_guard.blocked_commands` 添加需要委派的命令名或命令前缀。

`git-workflow` 的 `PK-prefer-main-branch` 默认只允许创建 `main` 和 `master`。分支名区分大小写，可通过 `git_workflow.main_branches` 修改。`PK-github-privacy-guard` 在提交和推送前检查身份、提交说明和新增行，也检查待推送的附注标签。只有本地 `FETCH_HEAD` 能将缓存的提交与推送目标对应起来时，守卫才跳过该提交及其祖先。公开远端由 `github_privacy.public_remotes` 指定，默认是 `github.com`。同一配置下的 `blocked_identity_patterns` 和 `sensitive_patterns` 默认均为空，可填写正则表达式，后者也接受含 `label` 和 `pattern` 的对象。`require_noreply_email` 和 `scan_home_path` 默认开启。

向公开远端推送时，若使用 `:` 或 `push.default=matching` 匹配分支，守卫会要求显式指定要推送的分支，例如 `git push origin main`，以便在本地核对待推送内容。

`codex-collab` 要求 Antigravity 将后端代码修改交给 Codex，提醒它通过 Codex 操作浏览器，并检查 `codex-task start` 执行开发和审查任务时使用的模型。`PK-codex-work-verify-remind` 会在实现任务缺少 `--verify-cmd` 时提醒补充验证命令。

在 `policy.json` 中按下面的示例启用这三个包。窗口上限和两个模型名均为默认值，每项都可以单独修改。

```json
{
  "packs": ["git-workflow", "multi-window", "codex-collab"],
  "max_l3_per_lead": 4,
  "codex_collab": {
    "work_model": "gpt-6.2-astra",
    "review_model": "gpt-6.2-sol"
  }
}
```

`coding` 包的 `AK-push-ci` 在推送成功后记录更新的分支和完整 SHA，轮尾限时查询目标仓库的 GitHub Actions。从推送开始的那一秒起匹配分支和 SHA，并排除推送前已见过的同秒运行。至少有一次匹配且所有已出现的匹配运行都成功才算确认。运行还没出现时提示稍等后用 `gh run list --commit <sha>` 查询，运行中提示用 `gh run watch <id> --exit-status` 等待，失败时要求如实报告。查询不可用时，目标已知的推送仍须用工具输出核对同一个 SHA。目标不明的推送只由推送后完成的阻塞等待确认，命令集合由 `patterns.ci_wait_commands` 配置。列表和快照供查找对应运行。工具事件省略输出字段时，成功完成事件可确认等待。有输出时，`gh run watch` 取最后一帧，至少要有一条明确成功的结果，且所有报告的检查都须成功。没配置 CI 的仓库免查。钩子会列出更新的标签供手动确认，批量推送也可能需要手动确认。推送到 fork 时可自动查 fork 自己的 GitHub Actions，上游 PR 检查及目标仓库 GitHub Actions 之外的 CI 需要手动确认。

**窗口在什么时候拿到什么。** 默认窗口会长期开着。开场：全量（职责、记忆索引、待办、通知；规范只在各家不会自己加载时才给）。每次压缩后：各家不会自己恢复的（职责、记忆索引、一句待办指向）。每条消息前：只给变了的。每个会话自己记着上次看到的样子（规范、每条全局和本窗口记忆、待办、职责），和文件一比就知道变了什么，所以不管是谁、用什么方式改的（别的窗口、shell 命令、编辑器、每日任务）都能收到；自己写的不会再报给自己。开场或压缩那一下漏了（hook 失败，或者那一家没有这个事件），下一条消息时补上。

**使用档位**

- **Tier 0（默认）**。每个窗口自行管理，回复结束时的检查只发提醒。
- **Tier 1**。在选定的窗口确认后，agent 运行 `agent-kit seat governance` 将它设为总控窗口。总控窗口负责落实规范和规则，并登记其他窗口。如果按项目目录登记总控窗口，只有你指定的会话负责总控，同项目里的其他会话都是工作窗口。新窗口会请你确认一次职责。总控窗口也可以用 `agent-kit seat new` 提前登记职责和范围。
- **Tier 2（`"strict": true`）**。待登记的窗口只能读，仍可提问和发消息。你可以把某项权限只授给指定窗口。

登记了范围的窗口只能在范围内写入。`read_scope` 可额外指定只读的输入目录。`readonly` 标签将窗口设为只读。未登记范围时，agent-kit 不检查目录范围。各客户端的工作目录和临时目录除外，通过 `ssh` 在远端执行的命令也不受本机范围约束。

在 `policy.json` 中设置 `"delete_extra": ["/mnt/shared"]`，可让受范围约束的窗口删除 `/mnt/shared` 下的内容。默认是空列表，标记为 `readonly` 的窗口仍按原有范围判定。条目按 `scope_extra` 的规则展开 `~` 和环境变量，含未定义变量或展开为相对路径的条目会被跳过。例外适用于 `rm`、`rmdir`、`unlink`、`find … -delete` 和 Antigravity 的 `delete_file`（如果提供此工具）。普通位置参数形式的 `mv` 可把其中的内容移到可写位置。配置的目录本身和祖先不享受例外，移动的目标、复制、编辑、重定向和 `find -exec` 继续按写入范围检查。其他护栏照常生效。`agent-kit doctor`、`agent-kit seat list` 和会话职责说明会显示这两项路径策略。

在 `policy.json` 中设置 `"governance_files_extra": ["/mnt/private-policy/policy.json", "/mnt/private-policy/rules/*.py"]`，可将这些源文件交由总控窗口修改。默认是空列表，路径按 `scope_extra` 的规则展开。目录条目覆盖其内容，`*` 在一个路径分段内匹配。工作窗口仍可读取受保护的文件，并修改同仓库的测试等其他文件。写入、移动和删除均受保护，包括落在 `delete_extra` 下的文件。需要变更时用 `agent-kit propose`，可通过 `agent-kit doctor` 查看生效的路径和通配项。

**每日核对**默认要求逐条批准待办和记忆中的 `verify` 命令。获得用户授权后，可在 `policy.json` 中设置 `"auto_approve_readonly_verify": true`，自动批准通过静态检查的只读命令，如 `test -f ready` 和 `git status --short`。仅在信任 `PATH` 中的程序和本地工具配置时启用。策略包不能修改此开关，`read_commands_extra` 也不能扩大自动批准范围。其余命令仍列在 `agent-kit todo pending` 中。`state/daily.json` 的 `todo` 和 `memory_verify` 分别记录每次执行的批准来源，手动批准 `manual` 优先于自动批准 `auto_readonly`。用 `agent-kit todo revoke "<命令>"` 撤销批准后，这条命令将停止自动获批，直到你重新批准。

agent-kit 会将需要判断的事项放进**总控窗口的收件箱**，包括新窗口登记、规则提议、主动报告的错误、回滚、收回说法、自测失败、跨窗口转交、待确认的规则和核对命令。每日巡检会关闭来源窗口已下线或创建超过 7 天的 `error`、`unapproved` 收件，并记下原因。总控窗口可以用 `agent-kit transcript <窗口>` 直接查看相关对话。处理完一件事项后，须写明结果才能关闭。暂停、批准或确认时，agent 会引用你在当前窗口中明确同意该操作的原话，减少误操作。

登记记忆巡检窗口后，每日任务会把巡检事项和前一天的日志交给它，每周简报和工作窗口提交的记忆建议也由它处理。它会向你汇报各窗口的进展、决定和待关注事项，检查规范、各窗口的记忆及超过一周未处理的事项，并回看上次巡检后的工作日志。它可以直接更新各窗口的记忆和全局记忆里的事实。规范、规则、登记表或策略需要修改时，它会把简短建议交给总控窗口，由总控窗口决定。巡检所需的信息都在文件里，对话可以每天清空。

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
agent-kit memory list [--domain]     查看记忆及过期、最近使用信息
agent-kit memory promote <文件>        把窗口的记忆提升为全局记忆（治理用）
agent-kit memory confirm <规则> --quote "…"  确认当前版本，总控可用 --domain <领域ID或主管>
agent-kit norms list                  每条规范和它的实际力度
agent-kit propose "<改什么、为什么>"    向领域主管提议，--target global 直接交总控
agent-kit seat governance             将本窗口设为总控窗口（Tier 1），须引用用户原话
agent-kit seat new <席位名> --duty …   登记席位并给出启动命令，也可以用 --session 直接绑定会话
agent-kit seat admit name:<席位名> --session <会话 ID>   给命名席位绑定已有会话
agent-kit seat list --tree           查看总控、主管和工作窗口的关系
agent-kit seat move <窗口> --parent <主管|governance>  迁移已登记的工作窗口
agent-kit seat rename <旧名> --to <新名>  修改窗口标识，并迁移它的记忆、待办、会话和记录
agent-kit tell <窗口> "<内容>"         总控窗口通知某个窗口（对方在下一条消息前收到）
agent-kit transcript <窗口>           总控窗口查看某个窗口的对话（--paths：只列记录路径）
agent-kit inbox [show|close]          查看和处理有权限的事项
agent-kit inbox escalate <事项ID> --note "…"  把领域事项交给总控，保留原 ID
agent-kit todo [list|check|approve]   待办；approve 让一条核对命令能在每日核对里运行
agent-kit rules [list|test]           规则和命中次数，以及自测
agent-kit rules try --seat <窗口> "<命令>"  用该窗口的规则判断命令或 --write <路径>
agent-kit daily                       定时任务实际运行的内容
agent-kit off / on                    暂停或恢复当前会话（总控可按项目操作，也可用 --all）
agent-kit uninstall                   卸载装过的那几家和定时任务，恢复 settings.json；数据保留
```

## 开发

```sh
python3 -m unittest discover -s tests
claude plugin test plugins/claude-pane
python3 tests/smoke/run.py          # 在 Claude Code、Codex、Antigravity 上实机跑（每家几次模型调用）
```

往公开仓库推送前，每个检出装一次推送前检查：`sh .githooks/install /path/to/denylist.txt`。词表放在仓库外，每行一个扩展正则，列出不能公开的内容；词表缺失、和 `.githooks/denylist.sha256` 里的哈希不一致，或者要推的任何提交命中词表，都拒绝推送。

## 许可

MIT
