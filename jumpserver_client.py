#!/usr/bin/env python3

from __future__ import annotations

import argparse
import base64
import getpass
import hashlib
import hmac
import json
import os
import shlex
import shutil
import socket
import sys
from datetime import UTC, date, datetime, time as dt_time
from decimal import Decimal
from email.utils import format_datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse
from urllib.request import ProxyHandler, Request, build_opener

from jumpserver_ws_shell import WebSocketError, run_terminal


DEFAULT_ORG_ID = "00000000-0000-0000-0000-000000000002"
CLI_SCHEMA_VERSION = 1


class JumpServerError(RuntimeError):
    pass


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name = name.strip()
        value = value.strip()
        if (
            len(value) >= 2
            and value[0] == value[-1]
            and value[0] in {'"', "'"}
        ):
            value = value[1:-1]
        if name:
            values[name] = value
    return values


def setting(env: dict[str, str], name: str, default: str = "") -> str:
    return os.getenv(name, env.get(name, default)).strip()


def config_directory() -> Path:
    configured = os.getenv("XDG_CONFIG_HOME", "").strip()
    if configured:
        return Path(configured).expanduser() / "jumpserver-cli"
    return Path.home() / ".config/jumpserver-cli"


def default_env_file() -> Path:
    configured = os.getenv("JUMPSERVER_ENV_FILE", "").strip()
    if configured:
        return Path(configured).expanduser()
    central = config_directory() / ".env"
    if central.is_file():
        return central
    adjacent = Path(__file__).resolve().with_name(".env")
    if adjacent.is_file():
        return adjacent
    return central


def _prompt(
    label: str,
    current: str,
    *,
    secret: bool = False,
) -> str:
    if secret:
        suffix = "（留空保留现有值）" if current else ""
        prompt = f"{label}{suffix}："
    else:
        suffix = f" [{current}]" if current else ""
        prompt = f"{label}{suffix}："
    try:
        value = getpass.getpass(prompt) if secret else input(prompt)
    except (EOFError, KeyboardInterrupt) as exc:
        raise JumpServerError("配置已取消") from exc
    value = value.strip()
    return value or current


def write_env(path: Path, values: dict[str, str]) -> None:
    required = (
        "JUMPSERVER_BASE_URL",
        "JUMPSERVER_ACCESS_KEY_ID",
        "JUMPSERVER_ACCESS_KEY_SECRET",
    )
    ordered_names = list(required)
    ordered_names.extend(
        sorted(name for name in values if name not in required)
    )
    lines: list[str] = []
    for name in ordered_names:
        value = values.get(name, "")
        if not value:
            continue
        if "\n" in value or "\r" in value:
            raise JumpServerError(f"{name} 不能包含换行符")
        lines.append(f"{name}={value}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.parent == config_directory():
            path.parent.chmod(0o700)
        temporary = path.with_name(f"{path.name}.tmp")
        temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
        temporary.chmod(0o600)
        temporary.replace(path)
    except OSError as exc:
        raise JumpServerError(f"无法保存配置文件 {path}：{exc}") from exc


def run_setup(env_file: Path) -> None:
    current = load_env(env_file)
    print("配置 JumpServer CLI")
    print(f"配置文件：{env_file}")
    print("留空会保留已有值；Access Key Secret 输入时不会显示。\n")
    base_url = _prompt(
        "JumpServer 根地址",
        current.get("JUMPSERVER_BASE_URL", ""),
    ).rstrip("/")
    parsed = urlparse(base_url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.netloc
        or parsed.path.rstrip("/")
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        raise JumpServerError(
            "JumpServer 根地址应类似 "
            "https://jumpserver.example.com，不能包含 /luna/ 或查询参数"
        )
    access_key_id = _prompt(
        "Access Key ID",
        current.get("JUMPSERVER_ACCESS_KEY_ID", ""),
    )
    access_key_secret = _prompt(
        "Access Key Secret",
        current.get("JUMPSERVER_ACCESS_KEY_SECRET", ""),
        secret=True,
    )
    if not access_key_id or not access_key_secret:
        raise JumpServerError("Access Key ID 和 Secret 都不能为空")
    current.update(
        {
            "JUMPSERVER_BASE_URL": base_url,
            "JUMPSERVER_ACCESS_KEY_ID": access_key_id,
            "JUMPSERVER_ACCESS_KEY_SECRET": access_key_secret,
        }
    )
    write_env(env_file, current)
    print(f"\n配置已保存：{env_file}")
    print("下一步运行：jms doctor")


class JumpServerClient:
    def __init__(
        self,
        base_url: str,
        access_key_id: str,
        access_key_secret: str,
        *,
        org_id: str = DEFAULT_ORG_ID,
        timeout_seconds: float = 20,
        trust_env: bool = False,
    ) -> None:
        parsed = urlparse(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise JumpServerError("JUMPSERVER_BASE_URL 必须是 HTTP(S) 地址")
        if not access_key_id or not access_key_secret:
            raise JumpServerError(
                "请配置 JUMPSERVER_ACCESS_KEY_ID 和 "
                "JUMPSERVER_ACCESS_KEY_SECRET"
            )
        self.base_url = base_url.rstrip("/")
        self.access_key_id = access_key_id
        self.access_key_secret = access_key_secret
        self.org_id = org_id or DEFAULT_ORG_ID
        self.timeout_seconds = timeout_seconds
        self.opener = build_opener() if trust_env else build_opener(ProxyHandler({}))

    def _signed_headers(self, method: str, target: str) -> dict[str, str]:
        date = format_datetime(datetime.now(UTC), usegmt=True)
        signing_string = (
            f"(request-target): {method.lower()} {target}\n"
            f"accept: application/json\n"
            f"date: {date}"
        )
        digest = hmac.new(
            self.access_key_secret.encode(),
            signing_string.encode(),
            hashlib.sha256,
        ).digest()
        signature = base64.b64encode(digest).decode()
        authorization = (
            f'Signature keyId="{self.access_key_id}",'
            'algorithm="hmac-sha256",'
            'headers="(request-target) accept date",'
            f'signature="{signature}"'
        )
        return {
            "Accept": "application/json",
            "Date": date,
            "Authorization": authorization,
            "X-JMS-ORG": self.org_id,
        }

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        payload: dict[str, Any] | None = None,
    ) -> Any:
        target = path if path.startswith("/") else f"/{path}"
        if params:
            target = f"{target}?{urlencode(params)}"
        headers = self._signed_headers(method, target)
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode()
            headers["Content-Type"] = "application/json"
        request = Request(
            f"{self.base_url}{target}",
            data=body,
            headers=headers,
            method=method.upper(),
        )
        try:
            with self.opener.open(
                request,
                timeout=self.timeout_seconds,
            ) as response:
                raw = response.read()
        except HTTPError as exc:
            raw = exc.read()
            try:
                detail = json.loads(raw).get("detail") or raw.decode()
            except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
                detail = f"HTTP {exc.code}"
            raise JumpServerError(
                f"JumpServer 请求失败（HTTP {exc.code}）：{detail}"
            ) from exc
        except URLError as exc:
            raise JumpServerError(f"无法连接 JumpServer：{exc.reason}") from exc
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise JumpServerError("JumpServer 返回了非 JSON 响应") from exc

    def profile(self) -> dict[str, Any]:
        value = self.request("GET", "/api/v1/users/profile/")
        if not isinstance(value, dict):
            raise JumpServerError("JumpServer 用户信息格式异常")
        return value

    def asset(self, asset_id: str) -> dict[str, Any]:
        value = self.request(
            "GET",
            "/api/v1/perms/users/assets/tree/",
            params={"id": asset_id},
        )
        assets = value if isinstance(value, list) else []
        if not assets:
            raise JumpServerError(f"当前账号无权访问资产 {asset_id}")
        return assets[0]

    @staticmethod
    def _results(value: Any, description: str) -> list[dict[str, Any]]:
        if isinstance(value, list):
            return value
        if isinstance(value, dict) and isinstance(value.get("results"), list):
            return value["results"]
        raise JumpServerError(f"JumpServer {description}响应格式异常")

    def assets(self) -> list[dict[str, Any]]:
        value = self.request(
            "GET",
            "/api/v1/perms/users/assets/",
            params={"limit": "0"},
        )
        return self._results(value, "资产列表")

    def system_users(self, asset_id: str) -> list[dict[str, Any]]:
        value = self.request(
            "GET",
            f"/api/v1/perms/users/assets/{asset_id}/system-users/",
        )
        return self._results(value, "资产账号")

    def database_applications(self) -> list[dict[str, Any]]:
        value = self.request(
            "GET",
            "/api/v1/perms/users/applications/",
            params={
                "category": "db",
                "type__in": "mysql,mariadb",
                "limit": "0",
            },
        )
        return self._results(value, "数据库列表")

    def application_system_users(
        self,
        application_id: str,
    ) -> list[dict[str, Any]]:
        value = self.request(
            "GET",
            (
                "/api/v1/perms/users/applications/"
                f"{application_id}/system-users/"
            ),
        )
        return self._results(value, "数据库账号")

    def create_connection_token(
        self,
        system_user_id: str,
        *,
        asset_id: str = "",
        application_id: str = "",
    ) -> dict[str, Any]:
        if bool(asset_id) == bool(application_id):
            raise JumpServerError("必须且只能指定资产或数据库应用之一")
        resource_type = "asset" if asset_id else "application"
        resource_id = asset_id or application_id
        value = self.request(
            "POST",
            "/api/v1/authentication/connection-token/",
            payload={
                "type": resource_type,
                resource_type: resource_id,
                "system_user": system_user_id,
            },
        )
        if not isinstance(value, dict) or not value.get("secret"):
            raise JumpServerError("JumpServer 未返回连接令牌")
        return value

    def connection_url(
        self,
        asset_id: str,
        system_user_id: str = "",
    ) -> tuple[str, dict[str, Any]]:
        self.asset(asset_id)
        users = self.system_users(asset_id)
        if system_user_id:
            matches = [
                item
                for item in users
                if str(item.get("id") or "") == system_user_id
            ]
            if not matches:
                raise JumpServerError(
                    f"资产没有授权账号 {system_user_id}"
                )
        elif len(users) == 1:
            system_user_id = str(users[0].get("id") or "")
        elif not users:
            raise JumpServerError("资产没有可用的授权账号")
        else:
            choices = ", ".join(
                f"{item.get('name') or item.get('username')}"
                f"={item.get('id')}"
                for item in users
            )
            raise JumpServerError(
                "资产有多个授权账号，请使用 --system-user-id 指定："
                f"{choices}"
            )
        token = self.create_connection_token(
            system_user_id,
            asset_id=asset_id,
        )
        token_id = quote(str(token["id"]), safe="")
        return f"{self.base_url}/luna/?token={token_id}", token


def build_client(env_file: Path) -> tuple[JumpServerClient, dict[str, str]]:
    env = load_env(env_file)
    timeout_raw = setting(env, "JUMPSERVER_TIMEOUT_SECONDS", "20")
    try:
        timeout_seconds = float(timeout_raw)
    except ValueError as exc:
        raise JumpServerError("JUMPSERVER_TIMEOUT_SECONDS 必须是数字") from exc
    trust_env = setting(
        env,
        "JUMPSERVER_TRUST_ENV",
        "false",
    ).lower() in {"1", "true", "yes", "on"}
    client = JumpServerClient(
        setting(env, "JUMPSERVER_BASE_URL"),
        setting(env, "JUMPSERVER_ACCESS_KEY_ID"),
        setting(env, "JUMPSERVER_ACCESS_KEY_SECRET"),
        org_id=setting(env, "JUMPSERVER_ORG_ID", DEFAULT_ORG_ID),
        timeout_seconds=timeout_seconds,
        trust_env=trust_env,
    )
    return client, env


def _doctor_line(status: str, label: str, detail: str) -> None:
    print(f"[{status:<4}] {label:<18} {detail}")


def _port_reachable(host: str, port: int) -> tuple[bool, str]:
    try:
        with socket.create_connection((host, port), timeout=2):
            return True, f"{host}:{port} 可连接"
    except OSError as exc:
        return False, f"{host}:{port} 不可连接（{exc}）"


def run_doctor(env_file: Path) -> int:
    failures = 0
    env = load_env(env_file)
    print("JumpServer CLI 环境检查")
    print("=" * 72)

    if sys.version_info >= (3, 11):
        _doctor_line(
            "OK",
            "Python",
            f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        )
    else:
        failures += 1
        _doctor_line("FAIL", "Python", "需要 Python 3.11 或更高版本")

    if env_file.is_file():
        mode = env_file.stat().st_mode & 0o777
        if mode & 0o077:
            _doctor_line(
                "WARN",
                "配置文件权限",
                f"{env_file} 当前为 {mode:o}，建议执行 chmod 600",
            )
        else:
            _doctor_line("OK", "配置文件", str(env_file))
    elif all(
        setting(env, name)
        for name in (
            "JUMPSERVER_BASE_URL",
            "JUMPSERVER_ACCESS_KEY_ID",
            "JUMPSERVER_ACCESS_KEY_SECRET",
        )
    ):
        _doctor_line("OK", "配置来源", "使用环境变量")
    else:
        failures += 1
        _doctor_line(
            "FAIL",
            "配置文件",
            f"未找到 {env_file}，请运行 jms setup",
        )

    client: JumpServerClient | None = None
    try:
        client, env = build_client(env_file)
        profile = client.profile()
        identity = str(
            profile.get("name")
            or profile.get("username")
            or "已认证用户"
        )
        _doctor_line("OK", "JumpServer API", identity)
    except (JumpServerError, OSError) as exc:
        failures += 1
        _doctor_line("FAIL", "JumpServer API", str(exc))

    database_client = shutil.which("mysql") or shutil.which("mariadb")
    if database_client:
        _doctor_line("OK", "数据库客户端", database_client)
    else:
        _doctor_line(
            "WARN",
            "数据库客户端",
            "未找到 mysql/mariadb；仍可使用“只显示账号密码”",
        )

    sftp_client = shutil.which("sftp")
    if sftp_client:
        _doctor_line("OK", "SFTP 客户端", sftp_client)
    else:
        _doctor_line(
            "WARN",
            "SFTP 客户端",
            "未找到 sftp；仍可使用网页文件管理",
        )

    if client is not None:
        parsed = urlparse(client.base_url)
        default_host = parsed.hostname or ""
        ssh_host = setting(env, "JUMPSERVER_SSH_HOST", default_host)
        mysql_host = setting(env, "JUMPSERVER_MYSQL_HOST", default_host)
        for label, host, port_name, default_port in (
            ("SFTP 端口", ssh_host, "JUMPSERVER_SSH_PORT", "2222"),
            (
                "数据库代理端口",
                mysql_host,
                "JUMPSERVER_MYSQL_PORT",
                "33060",
            ),
        ):
            try:
                port = int(setting(env, port_name, default_port))
            except ValueError:
                _doctor_line("WARN", label, f"{port_name} 不是数字")
                continue
            reachable, detail = _port_reachable(host, port)
            _doctor_line("OK" if reachable else "WARN", label, detail)

    print("=" * 72)
    if failures:
        print(f"检查完成：{failures} 项必须修复。")
        return 1
    print("检查完成：必需项正常；WARN 为可选功能提示。")
    return 0


def emit_json(
    data: Any,
    *,
    ok: bool = True,
    compact: bool = False,
    stream: Any = sys.stdout,
) -> None:
    payload = {
        "schema_version": CLI_SCHEMA_VERSION,
        "ok": ok,
    }
    if ok:
        payload["data"] = data
    else:
        payload["error"] = data
    print(
        json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":") if compact else None,
            indent=None if compact else 2,
        ),
        file=stream,
    )


def resolve_named_item(
    items: list[dict[str, Any]],
    *,
    resource_id: str,
    resource_name: str,
    name_field: str,
    description: str,
) -> dict[str, Any]:
    if resource_id and resource_name:
        raise JumpServerError(
            f"{description} ID 和名称不能同时指定"
        )
    if resource_id:
        matches = [
            item
            for item in items
            if str(item.get("id") or "") == resource_id
        ]
    elif resource_name:
        matches = [
            item
            for item in items
            if str(item.get(name_field) or "") == resource_name
        ]
    else:
        raise JumpServerError(
            f"请指定{description} ID 或名称"
        )
    if not matches:
        value = resource_id or resource_name
        raise JumpServerError(f"未找到有权限的{description}：{value}")
    if len(matches) > 1:
        raise JumpServerError(
            f"{description}名称不唯一，请改用 ID"
        )
    return matches[0]


def resolve_system_user(
    users: list[dict[str, Any]],
    system_user_id: str,
    *,
    description: str,
) -> dict[str, Any]:
    if system_user_id:
        matches = [
            item
            for item in users
            if str(item.get("id") or "") == system_user_id
        ]
        if not matches:
            raise JumpServerError(
                f"{description}没有授权账号 {system_user_id}"
            )
        return matches[0]
    if len(users) == 1:
        return users[0]
    if not users:
        raise JumpServerError(f"{description}没有可用的授权账号")
    choices = [
        {
            "id": item.get("id"),
            "name": item.get("name"),
            "username": item.get("username"),
            "protocol": item.get("protocol"),
        }
        for item in users
    ]
    raise JumpServerError(
        "存在多个授权账号，请使用 --system-user-id 指定："
        + json.dumps(choices, ensure_ascii=False)
    )


def asset_summary(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "hostname": item.get("hostname"),
        "ip": item.get("ip"),
        "protocols": item.get("protocols") or [],
        "platform": item.get("platform"),
        "comment": item.get("comment"),
        "is_active": item.get("is_active"),
    }


def database_summary(item: dict[str, Any]) -> dict[str, Any]:
    attrs = item.get("attrs") or {}
    return {
        "id": item.get("id"),
        "name": item.get("name"),
        "type": item.get("type"),
        "host": attrs.get("host"),
        "port": attrs.get("port"),
        "database": attrs.get("database"),
        "comment": item.get("comment"),
    }


SQL_LINK_ERROR_CODES = {1044, 1045, 2003, 2006, 2013, 2014, 2055}


def load_sql_statements(
    sql_text: str,
    query_file: str,
) -> list[dict[str, Any]]:
    statements: list[dict[str, Any]] = []
    inline_sql = sql_text.strip()
    file_arg = query_file.strip()
    if not inline_sql and not file_arg:
        raise JumpServerError("sql 子命令需要传入 --sql 或 --query-file")
    if inline_sql:
        statements.append({"name": "q1", "sql": inline_sql, "params": None})
    if file_arg:
        try:
            raw = (
                sys.stdin.read()
                if file_arg == "-"
                else Path(file_arg).expanduser().read_text(encoding="utf-8")
            )
        except OSError as exc:
            raise JumpServerError(f"无法读取 SQL 文件 {file_arg}：{exc}") from exc
        if not raw.strip():
            raise JumpServerError("SQL 查询输入为空")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise JumpServerError(f"SQL 查询 JSON 解析失败：{exc}") from exc
        if isinstance(payload, dict):
            items = [payload]
        elif isinstance(payload, list) and payload:
            items = payload
        else:
            raise JumpServerError("--query-file 必须是非空 JSON 数组或对象")
        start_index = len(statements) + 1
        for offset, item in enumerate(items):
            idx = start_index + offset
            if not isinstance(item, dict) or not str(item.get("sql") or "").strip():
                raise JumpServerError(f"第 {offset + 1} 条语句缺少非空 sql 字段")
            params = item.get("params")
            if params is not None and not isinstance(params, (list, tuple, dict)):
                raise JumpServerError(
                    f"第 {offset + 1} 条语句的 params 必须是数组或对象"
                )
            statements.append(
                {
                    "name": str(item.get("name") or f"q{idx}"),
                    "sql": str(item["sql"]).strip(),
                    "params": list(params) if isinstance(params, tuple) else params,
                }
            )
    return statements


def redact_secret(text: str, secrets_list: list[str]) -> str:
    result = text
    for secret in secrets_list:
        if secret and secret in result:
            result = result.replace(secret, "[REDACTED]")
    return result


def json_safe_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date, dt_time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, set):
        return [json_safe_value(item) for item in value]
    if isinstance(value, (list, tuple)):
        return [json_safe_value(item) for item in value]
    if isinstance(value, dict):
        return {str(k): json_safe_value(v) for k, v in value.items()}
    return value


def _sql_link_failed(exc: BaseException) -> bool:
    args = getattr(exc, "args", ())
    if args and isinstance(args[0], int) and args[0] in SQL_LINK_ERROR_CODES:
        return True
    text = str(exc).lower()
    return any(
        part in text
        for part in (
            "access denied",
            "lost connection",
            "server has gone away",
            "can't connect",
            "cannot connect",
            "connection reset",
        )
    )


def connect_mysql_driver(
    *,
    host: str,
    port: int,
    user: str,
    password: str,
    database: str | None,
    timeout: int,
) -> tuple[str, Any]:
    timeout_sec = max(1, int(timeout))
    try:
        import pymysql  # type: ignore

        conn = pymysql.connect(
            host=host,
            port=port,
            user=user,
            password=password,
            database=database or None,
            charset="utf8mb4",
            connect_timeout=timeout_sec,
            read_timeout=max(timeout_sec, 30),
            write_timeout=max(timeout_sec, 30),
            autocommit=True,
            cursorclass=pymysql.cursors.DictCursor,
        )
        return "pymysql", conn
    except ImportError:
        pass
    try:
        import mysql.connector  # type: ignore

        conn = mysql.connector.connect(
            host=host,
            port=port,
            user=user,
            password=password,
            database=database or None,
            connection_timeout=timeout_sec,
            autocommit=True,
            charset="utf8mb4",
            use_pure=True,
        )
        return "mysql.connector", conn
    except ImportError as exc:
        raise JumpServerError(
            "未安装 MySQL Python 驱动，请安装 PyMySQL（pip install PyMySQL）"
        ) from exc


def _execute_sql_item(
    driver_name: str,
    connection: Any,
    sql: str,
    params: Any,
    *,
    max_rows: int,
) -> dict[str, Any]:
    if driver_name == "pymysql":
        cursor = connection.cursor()
    else:
        cursor = connection.cursor(dictionary=True)
    try:
        if params is None:
            cursor.execute(sql)
        else:
            cursor.execute(sql, params)
        if cursor.description is None:
            return {"affected_rows": cursor.rowcount}
        columns = [str(col[0]) for col in cursor.description]
        if max_rows > 0:
            fetched = list(cursor.fetchmany(max_rows + 1))
            truncated = len(fetched) > max_rows
            rows = fetched[:max_rows]
        else:
            rows = list(cursor.fetchall())
            truncated = False
        safe_rows = [json_safe_value(dict(row)) for row in rows]
        payload: dict[str, Any] = {
            "columns": columns,
            "row_count": len(safe_rows),
            "rows": safe_rows,
        }
        if truncated:
            payload["truncated"] = True
            payload["max_rows"] = max_rows
        return payload
    finally:
        cursor.close()


def run_sql_batch(
    client: JumpServerClient,
    env: dict[str, str],
    *,
    application_id: str,
    application_name: str,
    system_user_id: str,
    database_override: str,
    statements: list[dict[str, Any]],
    max_rows: int,
    sql_timeout: int,
) -> tuple[dict[str, Any], int]:
    application = resolve_named_item(
        client.database_applications(),
        resource_id=application_id,
        resource_name=application_name,
        name_field="name",
        description="数据库",
    )
    app_id = str(application.get("id") or "")
    system_user = resolve_system_user(
        client.application_system_users(app_id),
        system_user_id,
        description="数据库",
    )
    parsed = urlparse(client.base_url)
    proxy_host = (
        setting(env, "JUMPSERVER_MYSQL_HOST")
        or parsed.hostname
        or ""
    )
    port_raw = setting(env, "JUMPSERVER_MYSQL_PORT", "33060")
    try:
        proxy_port = int(port_raw)
    except ValueError as exc:
        raise JumpServerError("JUMPSERVER_MYSQL_PORT 必须是数字") from exc

    info = database_summary(application)
    effective_db = database_override.strip() or str(info.get("database") or "")
    sys_user_id = str(system_user.get("id") or "")
    secrets_seen: list[str] = []
    credential_refreshed = False
    expires_in = 0
    driver_name = ""
    connection: Any = None

    def open_db_connection() -> None:
        nonlocal connection, driver_name, expires_in
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass
            connection = None
        token = client.create_connection_token(
            sys_user_id,
            application_id=app_id,
        )
        secret = str(token.get("secret") or "")
        if secret:
            secrets_seen.append(secret)
        expires_in = int(token.get("expire_time") or 0)
        try:
            driver_name, connection = connect_mysql_driver(
                host=proxy_host,
                port=proxy_port,
                user=str(token["id"]),
                password=secret,
                database=effective_db or None,
                timeout=sql_timeout,
            )
        except JumpServerError:
            raise
        except Exception as exc:
            raise JumpServerError(
                redact_secret(f"连接数据库失败：{exc}", secrets_seen)
            ) from None

    results: list[dict[str, Any]] = []
    any_error = False
    try:
        open_db_connection()
        for item in statements:
            stmt_name = item["name"]
            sql = item["sql"]
            params = item["params"]
            try:
                outcome = _execute_sql_item(
                    driver_name,
                    connection,
                    sql,
                    params,
                    max_rows=max_rows,
                )
                results.append({"name": stmt_name, "ok": True, **outcome})
            except Exception as exc:
                if not credential_refreshed and _sql_link_failed(exc):
                    credential_refreshed = True
                    try:
                        open_db_connection()
                        outcome = _execute_sql_item(
                            driver_name,
                            connection,
                            sql,
                            params,
                            max_rows=max_rows,
                        )
                        results.append({"name": stmt_name, "ok": True, **outcome})
                        continue
                    except Exception as retry_exc:
                        exc = retry_exc
                any_error = True
                results.append(
                    {
                        "name": stmt_name,
                        "ok": False,
                        "error": redact_secret(str(exc), secrets_seen),
                    }
                )
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception:
                pass
        secrets_seen.clear()

    payload = {
        "application": info.get("name"),
        "database": effective_db or None,
        "expires_in_seconds": expires_in,
        "credential_refreshed": credential_refreshed,
        "statements": results,
    }
    return payload, (1 if any_error else 0)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="使用长期 JumpServer API Key 连接授权资产"
    )
    parser.add_argument(
        "command",
        choices=(
            "menu",
            "setup",
            "doctor",
            "status",
            "assets",
            "accounts",
            "databases",
            "db-info",
            "sql",
            "url",
            "shell",
        ),
        nargs="?",
        default="menu",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=default_env_file(),
    )
    parser.add_argument("--asset-id", default="")
    parser.add_argument("--asset-name", default="")
    parser.add_argument("--application-id", default="")
    parser.add_argument("--application-name", "--application", dest="application_name", default="")
    parser.add_argument("--system-user-id", default="")
    parser.add_argument(
        "--reveal-secret",
        action="store_true",
        help="允许 db-info 在 JSON 标准输出中返回一次性密码",
    )
    parser.add_argument(
        "--compact",
        action="store_true",
        help="机器调用时输出单行 JSON",
    )
    parser.add_argument(
        "--exec",
        dest="remote_command",
        default="",
        help="连接后执行命令并退出；不传则进入交互式 Shell",
    )
    parser.add_argument(
        "--raw",
        action="store_true",
        help="配合 shell --exec 使用，禁用 sentinel 清洗与截断，直出原始终端流",
    )
    parser.add_argument(
        "--exec-timeout",
        type=float,
        default=45.0,
        help="shell --exec 超时秒数（默认 45，0 表示不限制）",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=32768,
        help="shell --exec 非交互清洗模式的最大输出字节数（默认 32768，0 表示不限制）",
    )
    parser.add_argument(
        "--sql",
        default="",
        help="sql 子命令执行的单条 SQL 语句",
    )
    parser.add_argument(
        "--query-file",
        default="",
        help="sql 子命令读取的 JSON 查询文件（或 - 表示 stdin）",
    )
    parser.add_argument(
        "--database",
        default="",
        help="sql 子命令覆盖默认连接库名",
    )
    parser.add_argument(
        "--max-rows",
        type=int,
        default=200,
        help="sql 子命令每条查询最大返回行数（默认 200，0 表示不限制）",
    )
    parser.add_argument(
        "--sql-timeout",
        type=int,
        default=15,
        help="sql 子命令连接超时秒数（默认 15）",
    )
    args = parser.parse_args()
    machine_command = args.command in {
        "assets",
        "databases",
        "db-info",
        "sql",
    }

    try:
        if args.command == "setup":
            run_setup(args.env_file)
            return
        if args.command == "doctor":
            raise SystemExit(run_doctor(args.env_file))
        client, env = build_client(args.env_file)
        if args.command == "menu":
            from jumpserver_menu import run_menu

            raise SystemExit(run_menu(client, env))
        asset_id = (
            args.asset_id.strip()
            or setting(env, "JUMPSERVER_ASSET_ID")
        )
        if args.command == "status":
            profile = client.profile()
            print(
                json.dumps(
                    {
                        "name": profile.get("name"),
                        "username": profile.get("username"),
                        "base_url": client.base_url,
                    },
                    ensure_ascii=False,
                )
            )
            return
        if args.command == "assets":
            rows = sorted(
                (asset_summary(item) for item in client.assets()),
                key=lambda item: str(item.get("hostname") or ""),
            )
            emit_json(rows, compact=args.compact)
            return
        if args.command == "databases":
            rows = sorted(
                (
                    database_summary(item)
                    for item in client.database_applications()
                ),
                key=lambda item: str(item.get("name") or ""),
            )
            emit_json(rows, compact=args.compact)
            return
        if args.command == "db-info":
            if not args.reveal_secret:
                raise JumpServerError(
                    "db-info 会返回临时密码，必须显式传入 "
                    "--reveal-secret"
                )
            application = resolve_named_item(
                client.database_applications(),
                resource_id=args.application_id.strip(),
                resource_name=args.application_name.strip(),
                name_field="name",
                description="数据库",
            )
            application_id = str(application.get("id") or "")
            system_user = resolve_system_user(
                client.application_system_users(application_id),
                args.system_user_id.strip(),
                description="数据库",
            )
            token = client.create_connection_token(
                str(system_user.get("id") or ""),
                application_id=application_id,
            )
            parsed = urlparse(client.base_url)
            proxy_host = (
                setting(env, "JUMPSERVER_MYSQL_HOST")
                or parsed.hostname
                or ""
            )
            port_raw = setting(env, "JUMPSERVER_MYSQL_PORT", "33060")
            try:
                proxy_port = int(port_raw)
            except ValueError as exc:
                raise JumpServerError(
                    "JUMPSERVER_MYSQL_PORT 必须是数字"
                ) from exc
            info = database_summary(application)
            username = str(token["id"])
            command = (
                f"mysql --host={shlex.quote(proxy_host)} "
                f"--port={proxy_port} "
                f"--user={shlex.quote(username)} "
                f"--password {shlex.quote(str(info['database'] or ''))}"
            )
            emit_json(
                {
                    "application": info,
                    "system_user": {
                        "id": system_user.get("id"),
                        "name": system_user.get("name"),
                        "username": system_user.get("username"),
                        "protocol": system_user.get("protocol"),
                    },
                    "proxy": {
                        "base_url": client.base_url,
                        "host": proxy_host,
                        "port": proxy_port,
                        "tls": parsed.scheme == "https",
                    },
                    "credential": {
                        "username": username,
                        "password": str(token["secret"]),
                        "expires_in_seconds": int(
                            token.get("expire_time") or 0
                        ),
                    },
                    "command": command,
                },
                compact=args.compact,
            )
            return
        if args.command == "sql":
            statements = load_sql_statements(args.sql, args.query_file)
            payload, sql_exit = run_sql_batch(
                client,
                env,
                application_id=args.application_id.strip(),
                application_name=args.application_name.strip(),
                system_user_id=args.system_user_id.strip(),
                database_override=args.database,
                statements=statements,
                max_rows=args.max_rows,
                sql_timeout=args.sql_timeout,
            )
            emit_json(payload, ok=(sql_exit == 0), compact=args.compact)
            raise SystemExit(sql_exit)
        if args.asset_name.strip():
            asset = resolve_named_item(
                client.assets(),
                resource_id=args.asset_id.strip(),
                resource_name=args.asset_name.strip(),
                name_field="hostname",
                description="服务器",
            )
            asset_id = str(asset.get("id") or "")
        if not asset_id:
            raise JumpServerError(
                "请配置 JUMPSERVER_ASSET_ID，或传入 "
                "--asset-id/--asset-name"
            )
        if args.command == "accounts":
            client.asset(asset_id)
            rows = [
                {
                    "id": item.get("id"),
                    "name": item.get("name"),
                    "username": item.get("username"),
                    "protocol": item.get("protocol"),
                }
                for item in client.system_users(asset_id)
            ]
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return
        if urlparse(client.base_url).scheme != "https":
            print(
                "警告：当前 JumpServer 使用 HTTP，连接令牌会明文传输。",
                file=sys.stderr,
            )
        if args.command == "shell":
            parsed = urlparse(client.base_url)
            websocket_scheme = "wss" if parsed.scheme == "https" else "ws"
            base_path = parsed.path.rstrip("/")

            def create_websocket_url() -> str:
                _, token = client.connection_url(
                    asset_id,
                    args.system_user_id.strip(),
                )
                token_id = quote(str(token["id"]), safe="")
                return (
                    f"{websocket_scheme}://{parsed.netloc}{base_path}"
                    f"/koko/ws/token/?target_id={token_id}"
                )

            raise SystemExit(
                run_terminal(
                    create_websocket_url,
                    args.remote_command,
                    clean_exec=False if args.raw else None,
                    exec_timeout=args.exec_timeout,
                    max_bytes=args.max_bytes,
                )
            )
        url, token = client.connection_url(
            asset_id,
            args.system_user_id.strip(),
        )
        print(url)
        print(
            f"有效期约 {int(token.get('expire_time') or 0)} 秒；"
            "该链接使用一次后失效。",
            file=sys.stderr,
        )
    except (JumpServerError, WebSocketError, OSError) as exc:
        if machine_command:
            emit_json(
                {
                    "type": type(exc).__name__,
                    "message": str(exc),
                },
                ok=False,
                compact=args.compact,
                stream=sys.stderr,
            )
            raise SystemExit(1)
        parser.exit(1, f"错误：{exc}\n")


if __name__ == "__main__":
    main()
