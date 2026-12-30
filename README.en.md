<div align="center">

# lark-dev-cli (`LarkAgentX` + Developer Console CLI)

**Automate Feishu / Lark Open Platform Developer Console configurations from your terminal — zero browser required.**

[![CI](https://github.com/Alllynnn/lark-dev-cli/actions/workflows/test.yml/badge.svg)](https://github.com/Alllynnn/lark-dev-cli/actions/workflows/test.yml)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue)](https://www.python.org/)

[中文文档 (README.md)](README.md) · [Developer CLI Guide (中文)](docs/developer-cli.md) · [Web IM CLI Guide (中文)](docs/im-cli.md) · [Cloud Docs & Wiki Guide (中文)](docs/docs-cli.md) · [AI Agent Skill](skills/lark-dev-cli/SKILL.md)

</div>

> Built on top of [cv-cat/LarkAgentX](https://github.com/cv-cat/LarkAgentX). Combines a zero-browser **Feishu/Lark Developer Console CLI** (`lark-dev` / `lark dev`), a full-featured **Web IM Automation CLI** (`lark`), and a **Cloud Docs / Drive / Wiki CLI** (`lark doc` / `lark wiki`) — all sharing one QR/cookie login session.

---

## Why `lark-dev-cli`?

Official Feishu/Lark Open APIs (`application/v6`) only cover read-only inspection for a single bound app. Routine tasks — batch-enabling scopes, switching event/callback modes to WebSocket, configuring redirect URLs or IP whitelists, setting contact data ranges, managing collaborators, syncing staging → production configs, and creating/submitting versions — still force developers to click through dozens of console pages.

`lark-dev-cli` talks directly to `open.feishu.cn/developers/*` (and `open.larksuite.com/developers/*`) over pure HTTP + automatic `window.csrfToken` bootstrap:

- **Zero Playwright / Chromium overhead** — sub-second responses, pure Python stdlib + `requests`.
- **Automatic auth reuse** — reuses your existing `lark auth qr` session (`~/.larkx/credentials.json`), or accepts `LARKX_DEV_COOKIE` / `--cookie-file`.
- **Both Feishu (CN) and Lark (Global)** via `--region feishu|lark`.
- **AI-Agent native** — deterministic `--json` output envelope on every command + bundled [`skills/lark-dev-cli/SKILL.md`](skills/lark-dev-cli/SKILL.md).
- **Production safety guardrails** — secret masking by default (`--reveal` opt-in), `--dry-run` on every write, mandatory `--yes` (exit code `2`) on high-risk mutations, path-injection validation, and no blind retries on write timeouts.

---

## Quick Start

```bash
git clone https://github.com/Alllynnn/lark-dev-cli.git
cd lark-dev-cli
pip install -e .

# 1. Authenticate once (QR scan in terminal)
lark auth qr

# 2. Verify Developer Console connectivity
lark-dev doctor

# 3. List apps & set default context
lark-dev app list
lark-dev use cli_example
```

---

## Command Highlights

| Category | Commands |
|---|---|
| **Context & Health** | `lark-dev doctor`, `lark-dev use [app_id \| --clear]` |
| **Apps & Credentials** | `app list\|get\|create\|update-base\|set-avatar\|stop\|delete`, `cred get [--reveal]\|reset` |
| **Bot & Web App** | `robot get\|enable\|disable\|card-mode\|update-config`, `web get\|set\|disable`, `msg-action`, `shortcut` |
| **Scopes & Contact Range** | `scope list\|search\|add\|remove`, `contact-range get\|set` |
| **Events & Callbacks** | `event get\|search\|mode\|add [--with-scopes]\|remove\|reset-token`, `callback get\|search\|mode\|add\|remove`, `url-preview` |
| **Security** | `security get\|redirect-url\|ip-whitelist\|safe-domain\|refresh-token` |
| **Team & Visibility** | `role list\|add\|update\|remove`, `admins`, `visible search` |
| **Versions & Publishing** | `version list\|get\|diff\|visibility\|audit-rule\|create\|commit\|cancel\|release\|delete\|ship` |
| **Declarative Sync (IaC)** | `config export`, `config diff`, `config apply [--dry-run] [--prune --yes]` |
| **One-Command Workflows** | `bootstrap-bot --name "..." --preset im-bot\|card-agent\|web-sso\|full-agent` |
| **Analytics & Testing** | `usage overview\|trend`, `alarm list\|update`, `test-app bind\|cancel` |
| **Raw Escape Hatch** | `raw <METHOD> <PATH> [--data JSON]` (access all 324 `/developers/*` endpoints) |
| **Web IM Messaging (`lark`)** | `send [--md --title --at --at-all]`, `send-image`, `send-file`, `react`/`unreact`/`reactions`, `edit`, `recall`, `forward` |
| **Web IM Collaboration (`lark`)** | `read-state`, `urgent`/`urgent-status`, `pin list\|add\|remove`, `thread`, `search-msg`, `inbox`, `mute`, `group ...`, `fav ...`, `status ...`, `listen [--catchup --health-file]` |
| **Cloud Docs & Wiki (`lark doc`/`wiki`)** | `doc ls\|star\|trash\|search\|read\|export\|download\|create\|mkdir\|rename\|rm`, `wiki spaces\|tree\|node` |

---

## Declarative Config Sync Example

```bash
# Export staging app configuration (secret-free JSON snapshot)
lark-dev config export cli_staging -o app-config.json

# Diff against production app
lark-dev config diff cli_prod -f app-config.json

# Preview & apply changes safely
lark-dev config apply cli_prod -f app-config.json --dry-run
lark-dev config apply cli_prod -f app-config.json
```

---

## AI Agent Skill Installation

Install the bundled skill for Claude Code / Codex / Antigravity / OpenClaw:

```bash
npx skills add Alllynnn/lark-dev-cli -y
```

---

## Testing

```bash
python -m unittest discover -s tests -p 'test_*.py' -v
```

---

## Disclaimer

This tool calls Feishu/Lark Developer Console web endpoints (not the official stable OpenAPI). Use it only on applications you are authorized to manage. All role checks, permission scopes, and enterprise approval policies are strictly enforced server-side.
