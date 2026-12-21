#!/bin/sh
set -eu
umask 077
cd "$(dirname "$0")"
dest="$HOME/.local/share/agent-kit-desk"
bin="$HOME/.local/bin"
apps="$HOME/Applications"
mkdir -p "$bin" "$dest" "$apps"
for tool in tmux node agy codex; do
    command -v "$tool" >/dev/null || echo "未找到 ${tool}，对应功能需要单独安装" >&2
done
for name in agy-desk codex-desk; do
    for file in "$bin/$name" "$apps/$name.command"; do
        if [ -e "$file" ] || [ -L "$file" ]; then
            if [ "$(readlink "$file" || true)" != "$dest/$name" ]; then
                echo "保留已有文件，无法安装 $file" >&2
                exit 1
            fi
        fi
    done
done
for f in desk.py desk.conf graph.py source.mjs ../org_pane/store.mjs; do
    install -m 600 "$f" "$dest/$(basename "$f")"
done
for name in agy-desk codex-desk; do
    # A fixed launcher keeps the CLI identity across .command files and tmux popups.
    printf '%s\n' '#!/bin/sh' "exec /usr/bin/python3 -I \"\$HOME/.local/share/agent-kit-desk/desk.py\" $name \"\$@\"" > "$dest/$name"
    chmod 700 "$dest/$name"
    ln -sfn "$dest/$name" "$bin/$name"
    ln -sfn "$dest/$name" "$apps/$name.command"
    echo "$bin/$name"
done
