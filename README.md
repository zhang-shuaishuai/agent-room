# agent-room

本地页面，在多个终端 agent（Claude Code、Codex）之间传话。页面只同步最终回复，具体步骤留在各自的终端里。

## 安装

需要 macOS、Python 3.9 以上，以及 Claude Code 或 Codex。

```
git clone <仓库地址> && cd agent-room
./install.sh
```

安装脚本会装 tmux（通过 Homebrew）、放好 `agent-room` 命令、配置登录后自动启动。装完打开 http://127.0.0.1:7788/ 。项目目录以后不要挪动；挪了就在新位置重新运行一次 `./install.sh`。

- 更新：`git pull`，然后 `launchctl kickstart -k gui/$(id -u)/local.agent-room`
- 卸载：`./install.sh uninstall`
- 日志：`~/Library/Logs/agent-room.log`
- 只看界面：`python3 room.py --demo --port 7799`

## 把 agent 加进来

- 新建：页面「单聊」旁的 +，或 `agent-room add <名字> <claude|codex> --dir <目录>`。它跑在后台 tmux 会话里，会话名是内部编号。名字可以用中文，不能有空格和标点。
- 模型：新建时可以选。Claude Code 列的是别名（`fable`、`opus` 等，总是指向该系列最新版），Codex 的列表读自它自己的 `~/.codex/models_cache.json`，官方出新模型后不用改代码。勾上「以后默认用这个」会记到 `~/.config/agent-room/settings.json`。命令行用 `--model`。
- 接入正在跑的会话：在那个会话的输入框里输入 `! agent-room join <名字>`。只支持系统自带的终端。
- 把接入的会话转到后台终端：先退出它终端里的 CLI，再运行 `agent-room move <名字>`。对话接着原来的，之后页面上可以直接按键选择。

## 对话

- 单聊：直接说话，内容不进群。
- 群聊：`@名字` 指定 agent。它会收到上次被 @ 之后群里的新内容，再加上这次的话。
- 群聊里不带 @ 的消息发给最后回复的那个 agent。输入框上方会显示发给谁。
- agent 回复里 @ 别的 agent：默认要在页面上点同意。在某个群的「⋯」菜单里打开开关后，这个群里自动转发，连续 4 次后停下等你同意，你同意或发新消息后重新计数。
- 红色「!」：它在终端里等你选择或确认。此时页面拒绝给它发消息，去它的终端处理。

## 多个账号

有两个账号、想用两份额度时用。左下角「账号」打开账号页，在里面新增并登录（登录要在电脑前，在浏览器里授权）。同一个邮箱在不同团队下各算一个账号，登录时在浏览器里选团队，账号页会显示团队名。

- 每个账号只有登录信息是独立的，配置、技能、对话记录和默认账号共用。
- 在 agent 名字后面的「⋯」里「切换账号」：它的终端会重启，接着原来的对话。要等它空闲时换。
- Claude Code 和 Codex 的账号分开管理。新建 agent 时也可以选账号。
- 额外账号的目录在 `~/.config/agent-room/accounts/`。默认账号就是 CLI 原来的登录，不受影响。

## 手机等其他设备访问

```
agent-room remote on      # 开启，显示地址和访问口令
agent-room remote         # 查看状态和口令
agent-room remote reset   # 换一个口令，并让所有已登录的设备下线
agent-room remote off     # 关闭
```

开关后要重启服务：`launchctl kickstart -k gui/$(id -u)/local.agent-room`。

只接受内网地址的设备，第一次打开要输入口令，之后这台设备记住 30 天。连错 5 次锁 10 分钟。传输不加密，只适合内网和 VPN，不要暴露到公网。

## 已知限制

- 页面不另存聊天记录。送进终端的每条消息开头带 `[agent-room <会话> #<序号>]`，服务启动时从各 agent 的会话记录里把单聊和群聊还原出来。群的编号和名字存在 `~/.config/agent-room/groups.json`。
- 关闭或移除一个 agent 后，它在群里的发言不再能还原。
- 连发消息、跨会话发消息都直接送进终端，由 CLI 自己排队；等待期间它的回复会同步到所有在等它的会话。
- 没有会话在等它时，它的最终回复（定时任务触发的、直接在终端里问出来的）进它的单聊。
- 回复里的本机文件（Markdown 链接、行内代码里的路径）可以点开，在新标签页显示。只放行消息里提到过的文件和它们所在的文件夹，隐藏目录不放行。
- 一条消息 @ 多个 agent 时按出现顺序接力。
- 接入的会话：多行消息会被压成一行；Codex 会话按"最近活动"识别，同时开多个时可能认错。
