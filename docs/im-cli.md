# 飞书 / Lark 网页版 IM CLI 使用指南

除开发者后台管理（`lark dev ...`）外，`lark-dev-cli` 全面增强了基于 `LarkAgentX` 网页协议的 IM 聊天操作能力——复用同一份扫码/Cookie 登录态即可在终端或 Agent 中完成富文本发送、图片/文件上传发送、表情回复、消息编辑/撤回/合并转发、云端全文搜索、置顶、收藏、群聊管理、在线收件箱与自定义状态设置。

---

## 1. 富文本 / Markdown / `@提醒` / 图片与文件发送

```bash
# 发送普通文本
lark send <chat_id> "你好，任务已完成"

# 发送 Markdown 富文本（正文放前面，或通过 --stdin / --file 传入）
lark send <chat_id> "## 已完成\n- 构建通过\n- 单元测试 100%" --title "发版进度" --md

# 从文件或 stdin 读取长正文 + @指定成员（可重复）+ 回复进话题
lark send <chat_id> --file report.md --at 100001:Member --root <root_msg_id>

# @所有人（支持先 --dry-run 预览）
lark send <chat_id> "请大家查收最新通知" --at-all --dry-run

# 上传并发送本地图片（<4MB 走单次上传，>=4MB 自动分片+CRC32 校验）
lark send-image <chat_id> ./screenshot.png [--root <root_msg_id>] [--json]

# 也可以直接复用已有 imageKey
lark send-image <chat_id> img_v3_xxxx

# 上传并发送本地文件（支持 --name 覆盖展示文件名）
lark send-file <chat_id> ./report.pdf --name "季度报告.pdf" [--root <root_msg_id>] [--json]
```

---

## 2. 表情回复 / 编辑 / 撤回 / 合并转发

```bash
# 添加 / 取消 / 查询表情回复
lark react <msg_id> THUMBSUP
lark unreact <msg_id> THUMBSUP
lark reactions <msg_id> --json

# 编辑已发送的文本或富文本消息
lark edit <msg_id> "修正后的文案"
lark edit <msg_id> "**最新结论**：已修复" --md --title "更新标题"

# 撤回消息（高危操作，需 --yes；支持 --dry-run）
lark recall <msg_id> --dry-run
lark recall <msg_id> --yes

# 合并转发多条消息到指定会话（需 --yes）
lark forward <to_chat_id> <msg_id_1> <msg_id_2> --dry-run
lark forward <to_chat_id> <msg_id_1> <msg_id_2> --yes
```

---

## 3. 已读回执 / 加急提醒 / 置顶 / 话题上下文 / 云端搜索

```bash
# 查询消息已读/未读统计及人员 ID
lark read-state <chat_id> <msg_id> [--json]

# 发送加急提醒（高危操作，默认仅针对未读成员，需 --yes）
lark urgent <chat_id> <msg_id> --type app --unread --dry-run
lark urgent <chat_id> <msg_id> --type app --users 100001 100002 --yes

# 查询加急确认状态
lark urgent-status <msg_id>

# 会话置顶 (Pin) 管理
lark pin list <chat_id> [--json]
lark pin add <chat_id> <msg_id>
lark pin remove <chat_id> <pin_id> --yes

# 拉取完整话题/线程上下文
lark thread <root_msg_id> [--count 50] [--json]

# 云端全文搜索消息（可按会话与发送人过滤）
lark search-msg "发版计划" [--chat <chat_id>] [--from <user_id>] [--limit 20] [--json]
```

---

## 4. 在线收件箱 / 免打扰 / 群聊管理 / 收藏夹 / 自定义状态

```bash
# 查看在线收件箱与未读会话
lark inbox [--unread-only] [--count 30] [--json]

# 设置 / 取消会话免打扰
lark mute <chat_id> [--mute-at-all]
lark mute <chat_id> --unmute

# 群聊管理
lark group create "项目讨论群" --members 100001 100002 --desc "协作群" [--thread-mode]
lark group members <chat_id> [--json]
lark group add-member <chat_id> 100003
lark group remove-member <chat_id> 100003 --yes
lark group update <chat_id> --name "新群名" --desc "新简介" --announcement "群公告"
lark group tabs <chat_id>
lark group add-tab <chat_id> "项目文档" "https://example.com/docs"
lark group delete-tab <chat_id> <tab_id> --yes

# 个人收藏夹
lark fav list [--count 30] [--json]
lark fav add <chat_id> <msg_id>
lark fav remove <fav_id> --yes

# 个人自定义在线状态
lark status list [--json]
lark status create "专注编码" --icon GeneralInMeetingBusy --dnd
lark status set <status_id> --duration 90 --dnd
lark status clear [<status_id>]
lark status delete <status_id> --yes
```

---

## 5. 长连接监听稳定性增强（`lark listen`）

```bash
# 启用健康探针 + 断线重连 Feed 补齐 + 实时表情回复入库（默认开启）
lark listen --catchup --health-file ./data/listener_health.json
```

新增生产级稳定性能力：
- **协议版本升级**：默认网关版本 `7.72.0`，自动识别并补拉旧版降级占位消息（`当前版本暂不支持查看此消息`）。
- **压缩帧与多版本载荷兼容**：透明解压 gzip/deflate WS 帧，优先解析 `versionPayloads` 中最高版本结构，并支持话题群 `PushTopicMessages (cmd=8320)`。
- **实时表情回复入库**：监听 `cmd=27 / cmd=137` 表情推送并写入 SQLite `message_reactions` 表（内置跨命令去重）。
- **断线重连补齐**：开启 `--catchup` 后，每次 WS 重连自动拉取活跃 Feed 与本地 `last_position` 比对并补齐遗漏消息。
- **原子健康探针**：持续原子写入 `listener_health.json`（含 `pid`、`state`、`last_heartbeat_ok_ts`、`last_msg_ts`、`connect_count` 等字段），便于 systemd/supervisor 巡检。

---

## 6. 安全边界

- 所有破坏性或高影响操作（`recall`、`forward`、`urgent`、`pin remove`、`group remove-member`、`group delete-tab`、`fav remove`、`status delete`）均支持 `--dry-run`，且在非交互式终端或 `--json` 模式下**必须**显式传入 `--yes`（否则以退出码 `2` 拒绝执行）。
- `lark send`、`send-image`、`send-file`、`edit`、`group create/update/add-member/add-tab`、`status create/set/clear` 均支持 `--dry-run` 预演，方便自动化脚本与 AI Agent 先预览再执行。
