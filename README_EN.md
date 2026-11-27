# JumpServer CLI

![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/Platform-macOS%20%7C%20Linux-555555)
![Dependencies](https://img.shields.io/badge/Python%20Dependencies-None-2ea44f)
[![License](https://img.shields.io/badge/License-MIT-yellow.svg)](./LICENSE)

[简体中文](./README.md) | [English](./README_EN.md)

A lightweight JumpServer CLI powered by API Keys, featuring server shells, file management, temporary database credentials, and native database client connections.

> Currently developed against JumpServer v2.25.x. Other versions may work, but their APIs and file management routes may differ.

## Features

- Light terminal UI with keyboard navigation
- Dynamically loads servers and databases authorized for the current user
- Server shells over the browser or WebSocket
- Web file management and terminal SFTP
- Launches local `mysql`/`mariadb` with an automatically supplied one-time password
- Displays temporary database credentials and copyable connection commands
- Persists action preferences without storing temporary passwords
- Guided configuration with `setup` and diagnostics with `doctor`

## Requirements

- Python 3.11+
- macOS or Linux
- A valid JumpServer account, Access Key, and asset permissions
- Optional: a `mysql` or `mariadb` client
- Optional: an OpenSSH `sftp` client

The Python implementation uses only the standard library.

## Quick Start

```bash
git clone https://github.com/QiliChen/jumpserver-cli.git
cd jumpserver-cli
./install.sh
```

The installer checks Python, installs the `jms` command, and starts the configuration wizard on first install.

```bash
jms doctor
jms
```

If your shell cannot find `jms`, add the following line to `~/.zshrc` or `~/.bashrc`:

```sh
export PATH="$HOME/.local/bin:$PATH"
```

## Configuration

The first installation runs `jms setup` and asks for:

```dotenv
JUMPSERVER_BASE_URL=https://jumpserver.example.com
JUMPSERVER_ACCESS_KEY_ID=your-access-key-id
JUMPSERVER_ACCESS_KEY_SECRET=your-access-key-secret
```

`JUMPSERVER_BASE_URL` must contain only the scheme and host. Do not include `/luna/` or `login_to` parameters.

Personal configuration is stored at:

```text
~/.config/jumpserver-cli/.env
```

The file mode is automatically set to `600`. To update the configuration:

```bash
jms setup
```

Common optional variables:

| Variable | Default | Purpose |
| --- | --- | --- |
| `JUMPSERVER_SSH_HOST` | JumpServer host | SFTP proxy host |
| `JUMPSERVER_SSH_PORT` | `2222` | SFTP proxy port |
| `JUMPSERVER_MYSQL_HOST` | JumpServer host | Database proxy host |
| `JUMPSERVER_MYSQL_PORT` | `33060` | Database proxy port |
| `JUMPSERVER_ORG_ID` | Default organization | JumpServer organization ID |
| `JUMPSERVER_TIMEOUT_SECONDS` | `20` | API request timeout |
| `JUMPSERVER_ENV_FILE` | XDG config directory | Custom `.env` path |

Environment variables take precedence over `.env`.

## Usage

### Interactive Menu

```bash
jms
```

The main menu provides servers, databases, and default action settings. Both server and database actions default to “ask every time.”

Preferences are stored in `~/.config/jumpserver-cli/settings.json`. The file contains no tokens or temporary passwords.

### Server Shell

```bash
jms shell --asset-name example-server
```

Run a command and exit:

```bash
jms shell \
  --asset-name example-server \
  --exec 'whoami; hostname'
```

When stdout is not a TTY (e.g., scripts or AI agents), `shell --exec` automatically strips banners and ANSI escape sequences, preserves the real remote exit code, and applies default `--exec-timeout 45` and `--max-bytes 32768` safeguards. Pass `--raw` for the unstripped stream.

Press `q`, `Esc`, or `Ctrl-C` to cancel while an interactive connection is
being established, including while waiting for the target server's shell
prompt. When the session ends, the interactive menu preserves the current
terminal output until you confirm returning to the main menu.

### File Management

The server menu provides:

- **Web file manager**: opens JumpServer file management in a regular browser tab and uses the existing browser session
- **Terminal SFTP**: starts the local `sftp` client with a one-time connection token

Use the web file manager when port `2222` is unavailable.

### Databases

The database menu provides:

- **Launch database client**: starts local `mysql`/`mariadb` and supplies the one-time password
- **Show credentials**: prints the proxy address, database, temporary username, password, and connection command

Temporary passwords only exist in the current process or terminal output and are never written to configuration files.

### Non-interactive Commands

```bash
# List authorized servers
jms assets --compact

# List authorized databases
jms databases --compact

# Print temporary database connection details
jms db-info \
  --application-name example-mysql \
  --reveal-secret \
  --compact

# Run single or batched SQL statements using one in-memory temporary credential
# (requires PyMySQL or mysql-connector-python)
jms sql \
  --application-name example-mysql \
  --sql 'SELECT 1 AS ok' \
  --compact

jms sql \
  --application-name example-mysql \
  --query-file - \
  --compact <<'EOF'
[
  {"name": "q1", "sql": "SELECT id, name FROM app_db.users WHERE id = %s LIMIT 20", "params": [1]}
]
EOF
```

`db-info --reveal-secret` prints a temporary password. Do not send its output to logs. `jms sql` keeps credentials strictly in memory, caps rows at `--max-rows 200` by default, and redacts secrets from errors.

## Diagnostics

```bash
jms doctor
```

Checks Python, configuration permissions, API authentication, local clients, and SFTP/database proxy ports. `FAIL` indicates a required fix; `WARN` means an optional feature is unavailable.

## Upgrade and Uninstall

Upgrade:

```bash
git pull
./install.sh
```

Reinstalling does not overwrite personal configuration.

Uninstall while keeping configuration:

```bash
./uninstall.sh
```

Remove personal configuration and preferences as well:

```bash
./uninstall.sh --purge
```

## Security

- Never commit `.env` or real Access Keys
- Never disclose tokens or temporary passwords in issues, logs, or screenshots
- Each user should use an individual Access Key for correct authorization and auditing
- Use HTTPS for the JumpServer deployment whenever possible
- Revoke and regenerate any exposed token immediately

## Contributing

Issues and pull requests are welcome. Before submitting, remove internal domains, asset names, IP addresses, usernames, and secrets.

JumpServer is an independent open-source project maintained at [jumpserver/jumpserver](https://github.com/jumpserver/jumpserver). This repository is not an official JumpServer client.

## License

[MIT License](./LICENSE)
