from __future__ import annotations

import curses
import json
import os
import shlex
import shutil
import sys
import webbrowser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlparse

from jumpserver_pty import run_with_secret
from jumpserver_ws_shell import WebSocketError, run_terminal


DEFAULT_SETTINGS = {
    "server_action": "ask",
    "database_action": "ask",
}
SERVER_ACTION_LABELS = {
    "ask": "每次询问",
    "shell": "直接打开 Shell",
    "files": "打开网页文件管理",
    "sftp": "启动终端 SFTP",
}
DATABASE_ACTION_LABELS = {
    "ask": "每次询问",
    "client": "直接启动数据库客户端",
    "credentials": "只显示账号密码",
}


def env_value(
    env: dict[str, str],
    name: str,
    default: str = "",
) -> str:
    return os.getenv(name, env.get(name, default)).strip()


def settings_path(env: dict[str, str]) -> Path:
    configured = env_value(env, "JUMPSERVER_SETTINGS_FILE")
    if configured:
        return Path(configured).expanduser()
    config_root = os.getenv("XDG_CONFIG_HOME")
    if config_root:
        return Path(config_root).expanduser() / "jumpserver-cli/settings.json"
    return Path.home() / ".config/jumpserver-cli/settings.json"


def load_settings(env: dict[str, str]) -> dict[str, str]:
    path = settings_path(env)
    settings = DEFAULT_SETTINGS.copy()
    if not path.is_file():
        return settings
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"无法读取设置文件 {path}：{exc}") from exc
    if not isinstance(value, dict):
        raise RuntimeError(f"设置文件格式错误：{path}")
    server_action = str(value.get("server_action") or "")
    database_action = str(value.get("database_action") or "")
    if server_action in SERVER_ACTION_LABELS:
        settings["server_action"] = server_action
    if database_action in DATABASE_ACTION_LABELS:
        settings["database_action"] = database_action
    return settings


def save_settings(
    env: dict[str, str],
    settings: dict[str, str],
) -> Path:
    path = settings_path(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(
            json.dumps(settings, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.chmod(0o600)
        temporary.replace(path)
    except OSError as exc:
        raise RuntimeError(f"无法保存设置文件 {path}：{exc}") from exc
    return path


def configure_colors(screen: Any) -> dict[str, int]:
    fallback = {
        "title": curses.A_BOLD,
        "normal": curses.A_NORMAL,
        "subtitle": curses.A_BOLD,
        "selected": curses.A_REVERSE | curses.A_BOLD,
        "hint": curses.A_BOLD,
        "meta": curses.A_NORMAL,
        "divider": curses.A_BOLD,
    }
    if not curses.has_colors():
        return fallback
    try:
        curses.start_color()
        if curses.COLORS >= 256:
            foreground = 16
            background = 231
            title = 27
            selected_foreground = 231
            selected_background = 27
            green = 28
        else:
            foreground = curses.COLOR_BLACK
            background = curses.COLOR_WHITE
            title = curses.COLOR_BLUE
            selected_foreground = curses.COLOR_WHITE
            selected_background = curses.COLOR_BLUE
            green = curses.COLOR_GREEN
        curses.init_pair(1, title, background)
        curses.init_pair(2, foreground, background)
        curses.init_pair(
            3,
            selected_foreground,
            selected_background,
        )
        curses.init_pair(4, green, background)
        styles = {
            "title": curses.color_pair(1) | curses.A_BOLD,
            "normal": curses.color_pair(2),
            "subtitle": curses.color_pair(2) | curses.A_BOLD,
            "selected": curses.color_pair(3) | curses.A_BOLD,
            "hint": curses.color_pair(4) | curses.A_BOLD,
            "meta": curses.color_pair(4),
            "divider": curses.color_pair(1),
        }
        screen.bkgd(" ", styles["normal"])
        return styles
    except curses.error:
        return fallback


def _trim(value: str, width: int) -> str:
    if len(value) <= width:
        return value
    if width <= 1:
        return value[:width]
    return f"{value[:width - 1]}…"


def choose(
    title: str,
    items: list[Any],
    render: Callable[[Any], str],
    *,
    subtitle: str = "",
    meta: str = "",
) -> Any | None:
    if not items:
        return None

    def draw(screen: Any) -> Any | None:
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        screen.keypad(True)
        styles = configure_colors(screen)
        selected = 0
        top = 0
        while True:
            screen.erase()
            height, width = screen.getmaxyx()
            headers = [
                (title, styles["title"]),
            ]
            if subtitle:
                headers.append((subtitle, styles["subtitle"]))
            if meta:
                headers.append((meta, styles["meta"]))
            item_start = len(headers) + 2
            visible = max(1, height - item_start - 2)
            if selected < top:
                top = selected
            if selected >= top + visible:
                top = selected - visible + 1
            try:
                for row, (text, style) in enumerate(headers):
                    screen.addnstr(
                        row,
                        0,
                        text,
                        max(1, width - 1),
                        style,
                    )
                divider_width = min(max(1, width - 1), 72)
                screen.addnstr(
                    len(headers),
                    0,
                    "─" * divider_width,
                    divider_width,
                    styles["divider"],
                )
                for row, index in enumerate(
                    range(top, min(len(items), top + visible)),
                    start=item_start,
                ):
                    marker = "› " if index == selected else "  "
                    label = marker + _trim(render(items[index]), max(1, width - 3))
                    style = (
                        styles["selected"]
                        if index == selected
                        else styles["normal"]
                    )
                    screen.addnstr(row, 0, label, max(1, width - 1), style)
                hint = "↑/↓ 选择  Enter 确认  q/Esc 返回"
                screen.addnstr(
                    height - 1,
                    0,
                    hint,
                    max(1, width - 1),
                    styles["hint"],
                )
            except curses.error:
                pass
            screen.refresh()
            key = screen.getch()
            if key in (curses.KEY_UP, ord("k")):
                selected = (selected - 1) % len(items)
            elif key in (curses.KEY_DOWN, ord("j")):
                selected = (selected + 1) % len(items)
            elif key == curses.KEY_PPAGE:
                selected = max(0, selected - visible)
            elif key == curses.KEY_NPAGE:
                selected = min(len(items) - 1, selected + visible)
            elif key in (curses.KEY_ENTER, 10, 13):
                return items[selected]
            elif key in (27, ord("q")):
                return None

    try:
        return curses.wrapper(draw)
    except KeyboardInterrupt:
        return None


def pause() -> None:
    try:
        input("\n按 Enter 返回菜单...")
    except (EOFError, KeyboardInterrupt):
        pass


def choose_system_user(
    users: list[dict[str, Any]],
    *,
    protocol: str,
) -> dict[str, Any] | None:
    matching = [
        item
        for item in users
        if str(item.get("protocol") or "").lower() == protocol
    ]
    if not matching:
        matching = users
    if len(matching) == 1:
        return matching[0]
    return choose(
        "选择登录账号",
        matching,
        lambda item: (
            f"{item.get('name') or '-'}  "
            f"({item.get('username') or '-'})"
        ),
    )


def choose_defaultable_action(
    configured: str,
    *,
    title: str,
    labels: dict[str, str],
) -> str | None:
    if configured != "ask":
        return configured
    choices = [
        (value, label)
        for value, label in labels.items()
        if value != "ask"
    ]
    selected = choose(
        title,
        choices,
        lambda item: item[1],
        subtitle="可在“设置”中修改默认行为",
    )
    return selected[0] if selected else None


def open_asset_shell(
    client: Any,
    asset_id: str,
    system_user_id: str,
) -> None:
    parsed = urlparse(client.base_url)
    websocket_scheme = "wss" if parsed.scheme == "https" else "ws"
    base_path = parsed.path.rstrip("/")

    def create_websocket_url() -> str:
        token = client.create_connection_token(
            system_user_id,
            asset_id=asset_id,
        )
        token_id = quote(str(token["id"]), safe="")
        return (
            f"{websocket_scheme}://{parsed.netloc}{base_path}"
            f"/koko/ws/token/?target_id={token_id}"
        )

    if parsed.scheme != "https":
        print("警告：当前 JumpServer 使用 HTTP，终端流量未加密。")
    exit_code = run_terminal(create_websocket_url)
    if exit_code != 130:
        pause()


def open_web_file_manager(client: Any, asset_id: str) -> None:
    encoded_asset_id = quote(asset_id, safe="")
    url = (
        f"{client.base_url}/koko/elfinder/sftp/"
        f"{encoded_asset_id}/"
    )
    if not webbrowser.open_new_tab(url):
        raise RuntimeError(f"无法打开浏览器，请手动访问：{url}")
    print("\n已在浏览器打开 JumpServer 文件管理。")
    print("该页面使用浏览器现有登录态；如已退出，请先完成网页登录。")
    pause()


def open_asset_sftp(
    client: Any,
    env: dict[str, str],
    asset_id: str,
    system_user_id: str,
) -> None:
    sftp = shutil.which("sftp")
    if not sftp:
        raise RuntimeError("未找到 sftp 客户端，请先安装 OpenSSH 客户端")
    token = client.create_connection_token(
        system_user_id,
        asset_id=asset_id,
    )
    parsed = urlparse(client.base_url)
    host = env_value(
        env,
        "JUMPSERVER_SSH_HOST",
        parsed.hostname or "",
    )
    try:
        port = int(env_value(env, "JUMPSERVER_SSH_PORT", "2222"))
    except ValueError as exc:
        raise RuntimeError("JUMPSERVER_SSH_PORT 必须是数字") from exc
    token_id = str(token.get("id") or "")
    secret = str(token.get("secret") or "")
    if not token_id or not secret:
        raise RuntimeError("JumpServer 未返回 SFTP 连接令牌")
    print("\nSFTP 文件管理")
    print("=" * 72)
    print(f"连接：JMS-{token_id}@{host}:{port}")
    print("常用命令：ls、cd、pwd、lpwd、get、put、mkdir、rm")
    print("输入 exit 返回 JumpServer 菜单；临时密码会自动填写且不会落盘。\n")
    exit_code = run_with_secret(
        [
            sftp,
            "-P",
            str(port),
            "-o",
            "PreferredAuthentications=password",
            "-o",
            "PubkeyAuthentication=no",
            "-o",
            "NumberOfPasswordPrompts=1",
            "-o",
            "StrictHostKeyChecking=accept-new",
            f"JMS-{token_id}@{host}",
        ],
        secret,
    )
    if exit_code:
        raise RuntimeError(f"SFTP 客户端退出码：{exit_code}")


def open_server(
    client: Any,
    env: dict[str, str],
    settings: dict[str, str],
    available_assets: list[dict[str, Any]] | None = None,
) -> None:
    assets = [
        item
        for item in (
            available_assets
            if available_assets is not None
            else client.assets()
        )
        if any(
            str(protocol).lower().startswith("ssh")
            for protocol in item.get("protocols") or []
        )
    ]
    asset = choose(
        "选择服务器",
        assets,
        lambda item: (
            f"{item.get('hostname') or '-':<28} "
            f"{item.get('ip') or '-'}"
        ),
    )
    if asset is None:
        return
    asset_id = str(asset.get("id") or "")
    action = choose_defaultable_action(
        settings["server_action"],
        title="服务器：请选择操作",
        labels=SERVER_ACTION_LABELS,
    )
    if action is None:
        return
    if action == "files":
        open_web_file_manager(client, asset_id)
        return
    system_user = choose_system_user(
        client.system_users(asset_id),
        protocol="ssh",
    )
    if system_user is None:
        return
    if action == "shell":
        open_asset_shell(
            client,
            asset_id,
            str(system_user.get("id") or ""),
        )
    elif action == "sftp":
        open_asset_sftp(
            client,
            env,
            asset_id,
            str(system_user.get("id") or ""),
        )


def database_connection_info(
    client: Any,
    env: dict[str, str],
    application: dict[str, Any],
    system_user: dict[str, Any],
) -> dict[str, Any]:
    app_id = str(application.get("id") or "")
    attrs = application.get("attrs") or {}
    database = str(attrs.get("database") or "")
    if not database:
        raise RuntimeError("该数据库应用没有配置默认数据库名")
    token = client.create_connection_token(
        str(system_user.get("id") or ""),
        application_id=app_id,
    )
    parsed = urlparse(client.base_url)
    host = env_value(
        env,
        "JUMPSERVER_MYSQL_HOST",
        parsed.hostname or "",
    )
    try:
        port = int(env_value(env, "JUMPSERVER_MYSQL_PORT", "33060"))
    except ValueError as exc:
        raise RuntimeError("JUMPSERVER_MYSQL_PORT 必须是数字") from exc
    return {
        "application": application,
        "system_user": system_user,
        "database": database,
        "protocol": str(application.get("type") or "mysql").lower(),
        "host": host,
        "port": port,
        "username": str(token["id"]),
        "password": str(token["secret"]),
        "expire_time": int(token.get("expire_time") or 0),
    }


def show_database_credentials(
    client: Any,
    info: dict[str, Any],
) -> None:
    application = info["application"]
    attrs = application.get("attrs") or {}
    command = (
        f"mysql --host={shlex.quote(info['host'])} "
        f"--port={info['port']} "
        f"--user={shlex.quote(info['username'])} "
        f"--password {shlex.quote(info['database'])}"
    )
    print("\n数据库临时连接信息")
    print("=" * 72)
    print(f"JumpServer 网址：{client.base_url}")
    print(f"代理主机：        {info['host']}")
    print(f"代理端口：        {info['port']}")
    print(f"数据库应用：      {application.get('name') or '-'}")
    print(
        "目标地址：        "
        f"{attrs.get('host') or '-'}:{attrs.get('port') or '-'}"
    )
    print(f"数据库：          {info['database']}")
    print(f"协议：            {info['protocol']}")
    print(f"用户名：          {info['username']}")
    print(f"密码：            {info['password']}")
    print(f"有效期：          约 {info['expire_time']} 秒")
    print("\n连接命令（运行后在密码提示处粘贴上面的密码）：")
    print(command)
    print("\n该临时数据库密码只显示在当前终端，不会写入本地文件。")
    pause()


def open_database_client(info: dict[str, Any]) -> None:
    executable = shutil.which("mysql") or shutil.which("mariadb")
    if not executable:
        raise RuntimeError(
            "未找到 mysql 或 mariadb 客户端；"
            "请先安装客户端，或在设置中改为“只显示账号密码”"
        )
    print(
        f"\n正在连接 {info['application'].get('name') or '-'}，"
        "临时密码会自动填写且不会落盘。\n"
    )
    exit_code = run_with_secret(
        [
            executable,
            f"--host={info['host']}",
            f"--port={info['port']}",
            f"--user={info['username']}",
            "--password",
            info["database"],
        ],
        info["password"],
        prompts=(b"enter password:", b"password:"),
    )
    if exit_code:
        raise RuntimeError(f"数据库客户端退出码：{exit_code}")


def open_database(
    client: Any,
    env: dict[str, str],
    settings: dict[str, str],
    applications: list[dict[str, Any]] | None = None,
) -> None:
    if applications is None:
        applications = client.database_applications()
    application = choose(
        "选择数据库",
        applications,
        lambda item: (
            f"{item.get('name') or '-':<30} "
            f"{(item.get('attrs') or {}).get('database') or '-':<20} "
            f"{(item.get('attrs') or {}).get('host') or '-'}"
        ),
    )
    if application is None:
        return
    app_id = str(application.get("id") or "")
    app_type = str(application.get("type") or "mysql").lower()
    system_user = choose_system_user(
        client.application_system_users(app_id),
        protocol=app_type,
    )
    if system_user is None:
        return
    action = choose_defaultable_action(
        settings["database_action"],
        title="数据库：请选择操作",
        labels=DATABASE_ACTION_LABELS,
    )
    if action is None:
        return
    info = database_connection_info(client, env, application, system_user)
    if action == "client":
        open_database_client(info)
    elif action == "credentials":
        show_database_credentials(client, info)


def edit_settings(
    env: dict[str, str],
    settings: dict[str, str],
) -> None:
    while True:
        entries = [
            (
                "server_action",
                "服务器默认操作",
                SERVER_ACTION_LABELS[settings["server_action"]],
            ),
            (
                "database_action",
                "数据库默认操作",
                DATABASE_ACTION_LABELS[settings["database_action"]],
            ),
            ("back", "返回主菜单", ""),
        ]
        selected = choose(
            "JumpServer 设置",
            entries,
            lambda item: f"{item[1]:<20} {item[2]}",
            subtitle=f"设置文件：{settings_path(env)}",
            meta="这里只保存操作偏好，不保存连接令牌或临时密码",
        )
        if selected is None or selected[0] == "back":
            return
        key = selected[0]
        labels = (
            SERVER_ACTION_LABELS
            if key == "server_action"
            else DATABASE_ACTION_LABELS
        )
        choice = choose(
            selected[1],
            list(labels.items()),
            lambda item: item[1],
        )
        if choice is None:
            continue
        settings[key] = choice[0]
        path = save_settings(env, settings)
        print(f"\n设置已保存：{path}")


def run_menu(client: Any, env: dict[str, str]) -> int:
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("交互菜单需要在真实终端中运行。", file=sys.stderr)
        return 1
    try:
        profile = client.profile()
        assets = client.assets()
        databases = client.database_applications()
        settings = load_settings(env)
    except KeyboardInterrupt:
        return 130
    except RuntimeError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    name = str(profile.get("name") or profile.get("username") or "用户")
    username = str(profile.get("username") or "")
    account = f"  @{username}" if username else ""
    host = urlparse(client.base_url).hostname or client.base_url
    actions = [
        (
            "服务器",
            f"[ SSH ]  服务器               {len(assets)} 台可用",
        ),
        (
            "数据库",
            f"[ DB  ]  数据库               {len(databases)} 个可用",
        ),
        (
            "设置",
            "[ SET ]  默认操作与客户端设置",
        ),
        (
            "退出",
            "[  Q  ]  退出",
        ),
    ]
    while True:
        selected = choose(
            "JumpServer 控制台",
            actions,
            lambda item: item[1],
            subtitle=f"欢迎，{name}{account}",
            meta=(
                f"{host}  ·  {len(assets)} 台服务器"
                f"  ·  {len(databases)} 个数据库"
            ),
        )
        action = selected[0] if selected else None
        if action in (None, "退出"):
            return 0
        try:
            if action == "服务器":
                open_server(client, env, settings, assets)
            elif action == "数据库":
                open_database(client, env, settings, databases)
            elif action == "设置":
                edit_settings(env, settings)
        except KeyboardInterrupt:
            return 130
        except (
            WebSocketError,
            OSError,
            RuntimeError,
        ) as exc:
            print(f"\n错误：{exc}", file=sys.stderr)
            pause()
