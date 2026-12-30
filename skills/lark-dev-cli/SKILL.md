---
name: lark-dev-cli
description: Automate Feishu / Lark Open Platform Developer Console configurations via `lark-dev` / `lark dev` CLI without browser clicking. Use when inspecting apps, credentials, robot settings, batch-adding scopes, configuring WebSocket/Webhook events & callbacks, managing security settings (redirect URLs, IP whitelists), web apps, contact data ranges, collaborator roles, declarative config export/diff/apply, or creating and submitting app versions.
---

# Feishu / Lark Developer Console CLI (`lark-dev`)

Use `lark-dev` (or `lark dev`) to inspect and configure Feishu (`open.feishu.cn`) and Lark (`open.larksuite.com`) Open Platform apps directly from the terminal.

## Core Safety Rules (ALWAYS FOLLOW)

1. **Always check health & context first**:
   ```bash
   lark-dev doctor --json
   lark-dev app list --json
   ```
2. **Always `--dry-run` before mutating**:
   Every write command supports `--dry-run`. Preview the exact HTTP method, URL, payload, and diff before executing.
3. **Never pass `--yes` on high-risk commands without explicit user approval**:
   High-risk operations (`app stop/delete`, `cred reset`, `robot disable`, `scope remove`, `event remove/reset-token`, `callback remove`, `role remove`, `version commit/cancel/release/delete`, `config apply --prune`, non-GET `raw`) require `--yes` and exit with code `2` otherwise.
4. **Never leak plaintext secrets**:
   `cred get` and `event get` mask secrets by default. Only use `--reveal` when explicitly requested and never paste plaintext secrets into public chats or commits.
5. **Always verify version status after `commit`**:
   `version commit` (or `version ship --commit`) may auto-publish if tenant auto-approval is enabled, or enter `under_audit`. Always inspect the returned status (`version get <app_id> <version_id>`).

## High-Frequency Playbooks

### Set Default App Context (avoid repeating `cli_xxx`)
```bash
lark-dev use cli_example
lark-dev use          # show current default app
lark-dev use --clear  # clear default app
```

### Inspect an App
```bash
lark-dev app get [app_id] --json
lark-dev cred get [app_id] --json
lark-dev robot get [app_id] --json
lark-dev web get [app_id] --json
lark-dev scope list [app_id] --json
lark-dev event get [app_id] --json
lark-dev callback get [app_id] --json
lark-dev security get [app_id] --json
lark-dev contact-range get [app_id] --json
lark-dev role list [app_id] --json
lark-dev version list [app_id] --json
lark-dev version diff [app_id] --json
```

### Add Scopes & Events (Auto-Resolve Rely Scopes)
```bash
# Search available scopes or events (requires explicit <app_id>)
lark-dev scope search <app_id> im:message
lark-dev event search <app_id> im.message

# Batch add scopes by name (auto-maps to numeric IDs & app/user identity)
lark-dev scope add <app_id> im:message:send_as_bot im:chat:read --dry-run
lark-dev scope add <app_id> im:message:send_as_bot im:chat:read

# Subscribe events AND auto-add any missing relyScopes
lark-dev event add <app_id> im.message.receive_v1 --with-scopes --dry-run
lark-dev event add <app_id> im.message.receive_v1 --with-scopes
```

### Declarative Config Sync (Export / Diff / Apply)
```bash
lark-dev config export cli_staging -o app-config.json
lark-dev config diff cli_prod -f app-config.json --json
lark-dev config apply cli_prod -f app-config.json --dry-run --json
lark-dev config apply cli_prod -f app-config.json           # additive apply
lark-dev config apply cli_prod -f app-config.json --prune --yes  # includes removals
```

### Bootstrap a New Bot or Ship a Version
```bash
# One-command bot bootstrap from curated preset (im-bot | card-agent | web-sso | full-agent)
lark-dev bootstrap-bot --name "My Bot" --desc "Automation bot" --preset card-agent --dry-run

# Create & optionally commit a version (inherits online visibility & default abilities)
lark-dev version ship [app_id] --version auto --changelog "Add message scopes" --dry-run
lark-dev version ship [app_id] --version auto --changelog "Add message scopes" --commit --yes
```

### Collaborators, Contact Range, Security, Web App, Analytics
```bash
lark-dev visible search "Alice" --type user --json
lark-dev role add [app_id] --user-id <uid> --role developer --dry-run
lark-dev contact-range set [app_id] --equal-to-visible --dry-run
lark-dev web set [app_id] --pc-url https://app.example.com --mobile-url https://m.example.com --dry-run
lark-dev security redirect-url <app_id> --add https://app.example.com/oauth/callback --dry-run
lark-dev usage overview [app_id] --date 2026-12-29 --json
```

### Raw Escape Hatch (All 324 `/developers/*` Endpoints)
```bash
lark-dev raw GET /v1/admins/cli_example --json
```
