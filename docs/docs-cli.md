# 飞书 / Lark 云文档与知识库 CLI 使用指南 (`lark doc` / `lark wiki`)

复用同一份 `lark auth qr` / Cookie 登录态，无需单独配置机器人应用权限，也无需启动浏览器，即可在终端或 AI Agent 中直接检索、阅读、导出和管理飞书云空间与知识库文档。

---

## 1. 浏览与检索云空间

```bash
# 列出「我的空间」文档与文件夹
lark doc ls [--limit 50] [--json]

# 列出指定文件夹下的内容（支持 folder_token 或完整 URL）
lark doc ls <folder_token_or_url> [--json]

# 查看星标文档与回收站
lark doc star [--json]
lark doc trash [--json]

# 全文搜索云文档、电子表格、多维表格、知识库
lark doc search "架构方案" [--count 20] [--json]
```

---

## 2. 读取文档为 Markdown (`lark doc read`)

支持直接传入裸 `token`、`/docx/<token>` URL 或 `/wiki/<token>` 知识库链接（自动反查底层 `obj_token`）：

```bash
# 终端直接输出格式化 Markdown（标题、列表、代码块、表格、引用、行内加粗/代码/链接）
lark doc read "https://example.feishu.cn/docx/<doc_token>"

# 读取知识库文档并保存为本地 .md 文件
lark doc read "https://example.feishu.cn/wiki/<wiki_token>" -o ./doc.md

# 获取结构化 JSON（含 title、token、wiki_token、block_count、markdown）
lark doc read <doc_token> --json
```

---

## 3. 导出与下载 (`lark doc export` / `lark doc download`)

```bash
# 将云文档导出为 .docx 或 .pdf 并自动轮询下载到本地
lark doc export <doc_token_or_url> --format docx -o ./output.docx
lark doc export <doc_token_or_url> --format pdf -o ./output.pdf

# 导出电子表格为 .xlsx
lark doc export <sheet_token_or_url> --type sheet --format xlsx -o ./sheet.xlsx

# 直接下载云盘中的普通文件
lark doc download <file_token_or_url> -o ./attachment.zip
```

---

## 4. 知识库浏览 (`lark wiki`)

```bash
# 列出有权限访问的所有知识库空间
lark wiki spaces [--json]

# 展示指定知识库的完整层级目录树
lark wiki tree <space_id> [--json]

# 解析单个知识库节点（拿到 obj_token、obj_type、space_id）
lark wiki node "https://example.feishu.cn/wiki/<wiki_token>" [--json]
```

---

## 5. 云空间文档管理（带 `--dry-run` / `--yes` 安全护栏）

```bash
# 新建文档 / 表格 / 多维表格 / 思维笔记 / 幻灯片
lark doc create "会议纪要" --type docx [--parent <folder_token>] [--dry-run]

# 新建文件夹
lark doc mkdir "季度复盘" [--parent <folder_token>] [--dry-run]

# 重命名节点
lark doc rename <node_token> "新名称" [--dry-run]

# 移入回收站（高危操作，非交互式或 --json 下必须传 --yes）
lark doc rm <node_token> --dry-run
lark doc rm <node_token> --yes
```

> 提示：租户域名（`https://<tenant>.feishu.cn`）会自动通过登录态重定向发现；如需显式指定，可传 `--origin https://...` 或设置环境变量 `LARKX_DOCS_ORIGIN`。
