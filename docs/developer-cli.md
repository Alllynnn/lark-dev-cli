# 飞书 / Lark 开发者后台自动化 CLI（`lark dev` / `lark-dev`）

本模块基于 `LarkAgentX` 既有登录态二次开发，通过纯 HTTP + CSRF 直接调用飞书/Lark 开放平台开发者后台接口（`https://open.feishu.cn/developers/v1|v2/*` 与 `https://open.larksuite.com/developers/v1|v2/*`），**无需启动 Playwright 或无头浏览器**，在终端一键完成高频后台配置操作。

> **合规与协议说明**：本模块调用的是开发者后台网页端接口（非官方稳定 OpenAPI），仅供开发者管理本人拥有权限的自建应用，权限边界与审批流完全受飞书服务端约束。网页协议变更时可能需要跟进适配。

---

## 1. 认证方式（自动复用，免重复扫码）

按以下优先级自动加载登录态：

1. **`--cookie-file <path>`**：显式指定包含完整 Cookie 的文本文件（不改写既有登录凭证）。
2. **`LARKX_DEV_COOKIE` 环境变量**：适合 CI 或临时注入。
3. **自动复用 `LarkAgentX` 登录态（推荐）**：直接复用 `lark auth qr` 或 `lark auth import` 保存的 `~/.larkx/credentials.json`（或 `LARKX_HOME/credentials.json`），自动根据凭证区域匹配飞书国内版（`feishu`）或 Lark 国际版（`lark`）。

```bash
# 如尚未登录，先使用 LarkAgentX 扫码登录
lark auth qr

# 检查开发者后台连通性与 CSRF Token
lark dev doctor
# 或使用独立入口：
lark-dev doctor --json
```

---

## 2. 命令总览（均支持 `--json` 输出与 `--dry-run` 预览）

### 应用管理（`app`）
```bash
lark dev app list [-q 关键词] [--json]
lark dev app get cli_example
lark dev app create --name "测试应用" --desc "自动化创建" --dry-run
lark dev app update-base cli_example --name "新名称" --desc "新简介" --dry-run
lark dev app stop cli_example --dry-run        # 高危：真实执行须加 --yes
lark dev app delete cli_example --dry-run      # 高危：真实执行须加 --yes
```

### 应用凭证（`cred`）
```bash
# 默认首尾脱敏（eQLQ****bRaR），显式传 --reveal 才显示明文
lark dev cred get cli_example
lark dev cred get cli_example --reveal
lark dev cred reset cli_example --dry-run      # 高危：真实执行须加 --yes
```

### 机器人能力（`robot`）
```bash
lark dev robot get cli_example
lark dev robot enable cli_example --dry-run
lark dev robot disable cli_example --dry-run   # 高危：须加 --yes
lark dev robot card-mode cli_example --mode websocket --dry-run
lark dev robot card-mode cli_example --mode webhook --url https://example.com/card --dry-run
```

### 权限范围（`scope`）
```bash
# 查看已申请/已生效权限
lark dev scope list cli_example [--identity app|user|all] [-q im:message]

# 在全量权限目录中搜索
lark dev scope search cli_example im:message --limit 20

# 批量勾选/申请（自动将权限名映射为内部数字 ID，--identity auto|app|user|both）
lark dev scope add cli_example im:message:send_as_bot im:chat:read --dry-run
lark dev scope add cli_example --from-file scopes.txt --identity app --dry-run

# 批量移除权限（高危：真实执行须加 --yes）
lark dev scope remove cli_example im:chat:read --dry-run
```

### 事件订阅（`event`）与回调（`callback`）
```bash
# 事件订阅
lark dev event get cli_example [--reveal]
lark dev event search cli_example im.message --limit 20
lark dev event mode cli_example --mode websocket --dry-run
lark dev event mode cli_example --mode webhook --url https://example.com/event --dry-run
lark dev event add cli_example im.message.receive_v1 --dry-run
lark dev event remove cli_example im.message.receive_v1 --dry-run   # 高危：须加 --yes
lark dev event reset-token cli_example --type verification_token --dry-run  # 高危：须加 --yes

# 回调订阅（如卡片回传交互）
lark dev callback get cli_example
lark dev callback search cli_example card
lark dev callback mode cli_example --mode websocket --dry-run
lark dev callback add cli_example card.action.trigger --dry-run
lark dev callback remove cli_example card.action.trigger --dry-run  # 高危：须加 --yes
```

### 安全设置（`security`）
```bash
lark dev security get cli_example
lark dev security redirect-url cli_example --add https://example.com/oauth/callback --dry-run
lark dev security redirect-url cli_example --remove https://old.example.com/cb --dry-run
lark dev security ip-whitelist cli_example --add 203.0.113.10 --dry-run
lark dev security safe-domain cli_example --field safeWebURL --add https://app.example.com --dry-run
lark dev security refresh-token cli_example enable --dry-run
```

### 版本管理与提交发布（`version`）
```bash
# 查看版本历史（自动给出下一个建议 patch 版本号）与未发布变更 diff
lark dev version list cli_example
lark dev version diff cli_example
lark dev version visibility cli_example
lark dev version audit-rule cli_example

# 创建草稿版本（--version auto 自动递增 patch，自动继承线上可用范围与默认能力）
lark dev version create cli_example --version auto --changelog "新增消息权限" --dry-run

# 提交审核/发布、撤回、正式发布、删除草稿（均为高危操作，须显式 --yes）
lark dev version commit cli_example <version_id> --dry-run
lark dev version commit cli_example <version_id> --yes
lark dev version cancel cli_example <version_id> --yes
lark dev version release cli_example <version_id> --yes
lark dev version delete cli_example <version_id> --yes
```

### 通用逃生通道（`raw`）
```bash
# 调用任意 /developers/v1|v2|v5 端点（非 GET 写操作须显式 --yes）
lark dev raw GET /v1/contact_range/cli_example --json
```

---

## 3. 安全护栏

1. **全量写操作支持 `--dry-run`**：仅输出即将发送的方法、URL、脱敏请求体与 diff，不触发网络写请求。
2. **高危操作强制 `--yes`**：`app stop/delete`、`cred reset`、`robot disable`、`scope remove`、`event remove/reset-token`、`callback remove`、`version commit/cancel/release/delete` 及非 GET 的 `raw` 调用，在非交互终端或 `--json` 模式下缺少 `--yes` 将直接阻断（返回退出码 `2`）。
3. **默认脱敏**：`cred get`、`event get` 与 `raw` 输出自动对 `secret / token / encryptKey` 做首尾脱敏，仅显式 `--reveal` 时展示明文。
4. **写操作网络超时不盲目重试**：读/写 CSRF 失效（`code=9499`）自动刷新重发一次；写操作遇到网络超时直接报错并提示“执行结果未知，请回查状态后再决定是否重试”，避免重复创建或误发布。
5. **路径注入校验**：所有 `app_id` / `version_id` 严格限制为 `[A-Za-z0-9_-]+`，拒绝 `../` 等非法输入。

---

## 4. Python SDK 调用示例

```python
from larkx import DeveloperClient

with DeveloperClient() as client:
    apps = client.list_apps()
    preview = client.update_scopes(
        "cli_example",
        app_scope_ids=["100032"],
        user_scope_ids=[],
        operation="add",
        dry_run=True,
    )
    print(preview)
```

---

## 5. 本地测试

```bash
python3 -m unittest discover -s tests -p 'test_developer.py' -v
```
