#!/bin/sh

set -eu

SOURCE_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
DATA_HOME=${XDG_DATA_HOME:-"$HOME/.local/share"}
CONFIG_HOME=${XDG_CONFIG_HOME:-"$HOME/.config"}
INSTALL_DIR="$DATA_HOME/jumpserver-cli"
CONFIG_DIR="$CONFIG_HOME/jumpserver-cli"
BIN_DIR="$HOME/.local/bin"
COMMAND_PATH="$BIN_DIR/jms"

if ! command -v python3 >/dev/null 2>&1; then
    echo "错误：未找到 python3，请先安装 Python 3.11 或更高版本。" >&2
    exit 1
fi

if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'; then
    echo "错误：当前 python3 低于 3.11。" >&2
    exit 1
fi

for file in \
    jumpserver_client.py \
    jumpserver_menu.py \
    jumpserver_pty.py \
    jumpserver_ws_shell.py \
    README.md \
    .env.example
do
    if [ ! -f "$SOURCE_DIR/$file" ]; then
        echo "错误：项目文件缺失：$file" >&2
        exit 1
    fi
done

mkdir -p "$INSTALL_DIR" "$CONFIG_DIR" "$BIN_DIR"
chmod 700 "$CONFIG_DIR"

install -m 755 "$SOURCE_DIR/jumpserver_client.py" "$INSTALL_DIR/jumpserver_client.py"
install -m 644 "$SOURCE_DIR/jumpserver_menu.py" "$INSTALL_DIR/jumpserver_menu.py"
install -m 644 "$SOURCE_DIR/jumpserver_pty.py" "$INSTALL_DIR/jumpserver_pty.py"
install -m 644 "$SOURCE_DIR/jumpserver_ws_shell.py" "$INSTALL_DIR/jumpserver_ws_shell.py"
install -m 644 "$SOURCE_DIR/README.md" "$INSTALL_DIR/README.md"
install -m 644 "$SOURCE_DIR/.env.example" "$INSTALL_DIR/.env.example"
ln -sfn "$INSTALL_DIR/jumpserver_client.py" "$COMMAND_PATH"

if [ ! -f "$CONFIG_DIR/.env" ] && [ -f "$SOURCE_DIR/.env" ]; then
    install -m 600 "$SOURCE_DIR/.env" "$CONFIG_DIR/.env"
    echo "已把项目目录中的旧配置迁移到：$CONFIG_DIR/.env"
fi

echo "JumpServer CLI 已安装：$COMMAND_PATH"

if [ ! -f "$CONFIG_DIR/.env" ]; then
    if [ -t 0 ] && [ -t 1 ]; then
        "$COMMAND_PATH" setup
    else
        echo "尚未配置，请在终端运行：$COMMAND_PATH setup"
    fi
fi

case ":${PATH:-}:" in
    *":$BIN_DIR:"*)
        echo "运行 jms 即可打开。"
        ;;
    *)
        echo ""
        echo "请把下面一行加入 ~/.zshrc 或 ~/.bashrc："
        echo 'export PATH="$HOME/.local/bin:$PATH"'
        echo "然后重新打开终端，或直接运行：$COMMAND_PATH"
        ;;
esac

echo "可运行 jms doctor 检查环境。"
