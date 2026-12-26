#!/bin/sh
# 安装 agent-room：放好 agent-room 命令，并配置登录后自动启动。
#   ./install.sh             安装或更新（可以重复运行）
#   ./install.sh uninstall   卸载（保留 ~/.config/agent-room 里的配置）
set -eu

LABEL=local.agent-room
HERE=$(cd "$(dirname "$0")" && pwd)
BIN="$HOME/.local/bin"
CMD="$BIN/agent-room"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
LOG="$HOME/Library/Logs/agent-room.log"
PORT=7788
DOMAIN="gui/$(id -u)"

die() { echo "安装失败：$*" >&2; exit 1; }

[ "$(uname)" = Darwin ] || die "只支持 macOS。"

if [ "${1:-}" = uninstall ]; then
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    rm -f "$PLIST" "$CMD"
    echo "已卸载。配置还在 ~/.config/agent-room，不需要可以自己删除。"
    exit 0
fi

PY=$(command -v python3) || die "找不到 python3。请先安装 Python 3.9 或更高版本。"
"$PY" -c 'import sys; sys.exit(sys.version_info < (3, 9))' || die "Python 版本太低，需要 3.9 或更高。"

if ! command -v tmux >/dev/null; then
    command -v brew >/dev/null || die "找不到 tmux。请先安装 Homebrew（https://brew.sh），或自己装好 tmux 后重新运行。"
    echo "正在用 Homebrew 安装 tmux…"
    brew install tmux
fi

command -v claude >/dev/null || command -v codex >/dev/null || \
    echo "提示：没有找到 claude 或 codex 命令。装好其中一个后才能新建 agent。"

# 服务由系统在后台启动，不会读你的 shell 配置，所以把用得到的命令所在目录写进它的 PATH
SVC_PATH="$BIN"
add_dir() { case ":$SVC_PATH:" in *":$1:"*) ;; *) SVC_PATH="$SVC_PATH:$1" ;; esac; }
for tool in "$PY" tmux claude codex node; do
    p=$(command -v "$tool" 2>/dev/null) || continue
    add_dir "$(dirname "$p")"
done
for d in /opt/homebrew/bin /usr/local/bin /usr/bin /bin /usr/sbin /sbin; do add_dir "$d"; done

mkdir -p "$BIN" "$(dirname "$PLIST")" "$(dirname "$LOG")"

cat > "$CMD" <<EOF
#!/bin/sh
exec "$PY" "$HERE/room.py" "\$@"
EOF
chmod +x "$CMD"

cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PY</string>
    <string>$HERE/room.py</string>
    <string>--no-open</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$SVC_PATH</string>
    <key>LANG</key><string>en_US.UTF-8</string>
    <key>TERM</key><string>xterm-256color</string>
  </dict>
  <key>WorkingDirectory</key><string>$HOME</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>AbandonProcessGroup</key><true/>
  <key>ThrottleInterval</key><integer>5</integer>
  <key>StandardOutPath</key><string>$LOG</string>
  <key>StandardErrorPath</key><string>$LOG</string>
</dict>
</plist>
EOF

# 先卸掉旧的再加载。卸载要一小会儿才完成，没卸完时加载会失败，所以等它卸完并重试几次
launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
loaded=
for _ in 1 2 3 4 5 6 7 8 9 10; do
    if ! launchctl print "$DOMAIN/$LABEL" >/dev/null 2>&1 && launchctl bootstrap "$DOMAIN" "$PLIST" 2>/dev/null; then
        loaded=1; break
    fi
    sleep 1
done
[ -n "$loaded" ] || die "系统没有接受自启配置。可以手动试：launchctl bootstrap $DOMAIN $PLIST"

ok=
for _ in 1 2 3 4 5 6 7 8 9 10; do
    sleep 1
    if curl -fs -o /dev/null "http://127.0.0.1:$PORT/"; then ok=1; break; fi
done
[ -n "$ok" ] || die "服务没有启动起来。可能是 $PORT 端口被占用，日志在 $LOG"

echo "安装完成。页面：http://127.0.0.1:$PORT/"
echo "登录后会自动启动。使用说明在页面左下角。"
case ":$PATH:" in
    *":$BIN:"*) ;;
    *) echo "还差一步：把下面这行加进 ~/.zshrc，然后重开终端，agent-room 命令才能用："
       echo "  export PATH=\"\$HOME/.local/bin:\$PATH\"" ;;
esac
