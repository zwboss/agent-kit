# 本机终端协作图

在 macOS 上，左栏显示窗口层级、状态和协作流，右侧保留原生 CLI，底栏可点选窗口。
两套入口分别使用独立的 tmux 服务、工作目录和缓存。

| 入口 | 内容 |
| --- | --- |
| `agy-desk` | 本地 Antigravity CLI 窗口和 Agent Kit 桌面协作图。按桌面图的结构边展示上下级，支持 24 小时、7 天、未闭环。 |
| `codex-desk` | 本地 Codex CLI 窗口、上下级和草稿投递时间。仅列出从此入口开启的终端。 |

## 安装和使用

需要 tmux 3.3+、带 curses 的系统 Python 3.9+ 和所用平台的 CLI。桌面图还需要 Node.js 20+ 和本机已配置的 Agent Kit。首次使用按各 CLI 提示完成登录、主题和信任选择。

从仓库根目录运行以下命令。

```sh
sh sidecars/terminal_desk/install.sh
~/.local/bin/agy-desk
```

也可双击 `~/Applications` 下对应的同名 `.command`。安装器只复制运行文件到 `~/.local/share/agent-kit-desk`，保留已有同名外部入口。重复安装后，重新开关一次侧栏来加载新代码。

```sh
codex-desk start
codex-desk new Example --parent 0 --cwd .
codex-desk list
codex-desk 0
```

首次启动默认在主目录下创建与入口同名的工作目录。可用 `--cwd` 指定新窗口的目录。再次运行入口会接回当前会话。

| 按键 | 操作 |
| --- | --- |
| Ctrl+b 后按 c 或逗号 | 新建或重命名 CLI 窗口 |
| Ctrl+b 后按 g 或 G | 弹出大图或开关侧栏。终端不足 92 列时自动隐藏侧栏 |
| Ctrl+b 后按 d | 离开并保留会话 |
| 图内 ↑ ↓、回车、单击 | 选择或打开目标 |
| 图内 f、l、r、t | 待关注、协作流、刷新、切换桌面图时间范围 |
| 图内 d | 为当前目标撰写草稿 |
| 图内 q | 关闭当前视图 |

## 与桌面协作图配合

Antigravity 入口优先读取本机插件的 `OrgPaneStore`，找不到模块时使用安装时复制的仓库版本。状态来自本地记录，刷新间隔和 App 的实时状态可能不同。单击已唯一绑定的 App 节点打开最近的对话记录，查看范围为本地日志末尾 512 KiB 内的用户消息和公开回复。原会话继续在 App 里运行。已安装的插件提供桌面会话发送接口时，按回车写消息并输入 y 确认。目标忙碌、离线或绑定不唯一时停止发送。

新建 CLI 使用自己的窗口树。临时 Antigravity CLI 不自动申请桌面席位。CLI 草稿只粘贴到空闲的原生输入框，需自行回车发送。侧栏根据可见终端提示估计 CLI 状态。各平台沿用原有权限设置。

窗口缓存和套接字位于 `~/.local/state/agent-kit-desk` 下各自的私有目录。缓存可能含窗口名、会话标识和协作摘要，请勿分享。安装器不复制用户注册表、聊天记录、凭据或插件配置。

## 本地测试

在此目录执行。测试仅使用示例数据。

```sh
/usr/bin/python3 -B -m unittest test_desk
node --test source.test.mjs
```
