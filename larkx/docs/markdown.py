"""Render Web Docx block maps without fetching embedded content."""

from __future__ import annotations

import re
from textwrap import indent
from urllib.parse import unquote

_RUN = re.compile(r"((?:\*[0-9a-z]+)*)(?:\|[0-9a-z]+)?\+([0-9a-z]+)")
_LANG = {
    1: "", 2: "abap", 3: "ada", 4: "apache", 5: "apex", 6: "asm", 7: "bash",
    8: "csharp", 9: "cpp", 10: "c", 11: "cobol", 12: "css", 13: "coffeescript",
    14: "d", 15: "dart", 16: "delphi", 17: "django", 18: "dockerfile", 19: "erlang",
    20: "fortran", 21: "foxpro", 22: "go", 23: "groovy", 24: "html", 25: "htmlbars",
    26: "http", 27: "haskell", 28: "json", 29: "java", 30: "javascript", 31: "julia",
    32: "kotlin", 33: "latex", 34: "lisp", 35: "logo", 36: "lua", 37: "matlab",
    38: "makefile", 39: "markdown", 40: "nginx", 41: "objective-c", 42: "openedgeabl",
    43: "php", 44: "perl", 45: "postscript", 46: "powershell", 47: "prolog",
    48: "protobuf", 49: "python", 50: "r", 51: "rpg", 52: "ruby", 53: "rust",
    54: "sas", 55: "scss", 56: "sql", 57: "scala", 58: "scheme", 59: "scratch",
    60: "shell", 61: "swift", 62: "thrift", 63: "typescript", 64: "vbscript",
    65: "vb", 66: "xml", 67: "yaml", 68: "cmake", 69: "diff", 70: "gherkin",
    71: "graphql", 72: "glsl", 73: "properties", 74: "solidity", 75: "toml",
}


def _ticks(value, minimum):
    longest = max((len(run) for run in re.findall(r"`+", value)), default=0)
    return "`" * max(minimum, longest + 1)


def _inline(value, attrs):
    if not value.strip():
        return value
    body = value.strip()
    if attrs.get("inlineCode") in ("true", True):
        fence = _ticks(body, 1)
        if body.startswith("`") or body.endswith("`"):
            body = f" {body} "
        body = fence + body + fence
    for key, marker in (("bold", "**"), ("italic", "*"), ("strikethrough", "~~")):
        if attrs.get(key) in ("true", True):
            body = marker + body + marker
    if attrs.get("link"):
        body = f"[{body}]({unquote(attrs['link'])})"
    return value[:len(value) - len(value.lstrip())] + body + value[len(value.rstrip()):]


def _format_chunk(value, runs, pool):
    if not runs:
        return value
    # The web editor counts UTF-16 code units, including surrogate pairs.
    raw = value.encode("utf-16-le")
    cursor = pos = 0
    parts = []
    try:
        while pos < len(runs):
            match = _RUN.match(runs, pos)
            if not match:
                return value
            attrs = {}
            for index in match[1].split("*")[1:]:
                key, flag = pool[str(int(index, 36))]
                attrs[key] = flag
            end = cursor + 2 * int(match[2], 36)
            if end > len(raw) or end == cursor:
                return value
            parts.append(_inline(raw[cursor:end].decode("utf-16-le"), attrs))
            cursor, pos = end, match.end()
        return "".join(parts) if cursor == len(raw) else value
    except (KeyError, TypeError, ValueError, IndexError):
        return value


def _text(data, *, plain=False):
    text = data.get("text") or {}
    if isinstance(text, str):
        return text
    initial = text.get("initialAttributedTexts") or {}
    chunks = initial.get("text") or {}
    runs = initial.get("attribs") or {}
    pool = (text.get("apool") or {}).get("numToAttrib") or {}
    if isinstance(chunks, str):
        return chunks
    if plain or data.get("type") == "code" or not isinstance(runs, dict):
        runs = {}
    return "".join(
        _format_chunk(chunks[key], runs.get(key), pool)
        for key in sorted(chunks, key=lambda k: int(k) if str(k).isdigit() else -1)
    ).rstrip("\n")


def _join(parts, separator="\n\n"):
    return separator.join(part for part in parts if part)


def render_docx_markdown(block_map: dict, root_id: str | None = None) -> tuple[str, str]:
    """Return the plain page title and Markdown for its reachable blocks."""
    def data_for(key):
        return block_map.get(key, {}).get("data") or {}

    if root_id not in block_map:
        root_id = next((k for k in block_map if data_for(k).get("type") == "page"), None)
    visited = set()
    lists = {"bullet", "ordered", "todo"}

    def siblings(keys):
        output = []
        previous = None
        number = 0
        for key in keys:
            kind = data_for(key).get("type")
            number = number + 1 if kind == "ordered" else 0
            body = render(key, number)
            if body:
                if output:
                    output.append("\n" if kind in lists and previous in lists else "\n\n")
                output.append(body)
                previous = kind
        return "".join(output)

    def table(data):
        rows, cols, cells = (data.get(k) for k in ("rows_id", "columns_id", "cell_set"))
        if not (rows and cols and isinstance(cells, dict) and cells):
            return ""
        lines = []
        found = False
        for row in rows:
            values = []
            for col in cols:
                cell = cells.get(f"{row}_{col}") or cells.get(f"{row}{col}")
                if not cell and isinstance(cells.get(row), dict):
                    cell = cells[row].get(col)
                if isinstance(cell, dict):
                    cell = cell.get("block_id") or cell.get("id")
                if cell in block_map:
                    found = True
                value = render(cell).replace("|", "\\|").replace("\n\n", "\n")
                values.append(value.replace("\n", "<br>"))
            lines.append("| " + " | ".join(values) + " |")
        lines.insert(1, "| " + " | ".join(["---"] * len(cols)) + " |")
        return "\n".join(lines) if found else ""

    def render(key, number=1):
        if key in visited or key not in block_map:
            return ""
        visited.add(key)
        data = data_for(key)
        kind = data.get("type", "")
        value = _text(data)
        if kind == "table":
            grid = table(data)
            if grid:
                return grid
        children = siblings(data.get("children") or [])
        if kind == "page" and value:
            value = "# " + value
        elif re.fullmatch("heading[1-9]", kind):
            value = "#" * min(6, int(kind[-1])) + " " + value
        elif kind in lists:
            prefix = "- "
            if kind == "ordered":
                prefix = f"{number}. "
            elif kind == "todo":
                prefix = "- [x] " if data.get("done") else "- [ ] "
            return _join([prefix + value, indent(children, "    ")], "\n")
        elif kind == "code":
            lang = str(data.get("language") or "").strip().lower()
            if lang.isdecimal():
                lang = _LANG.get(int(lang), "")
            fence = _ticks(value, 3)
            value = f"{fence}{lang}\n{value}\n{fence}"
        elif kind in ("quote", "quote_container", "callout"):
            content = _join(["[!NOTE]" if kind == "callout" else "", value, children], "\n")
            return "\n".join("> " + line if line else ">" for line in content.splitlines())
        elif kind == "divider":
            value = "---"
        elif kind in ("image", "file", "bitable", "sheet", "mindnote", "board"):
            info = data.get(kind) or {}
            token = info.get("token") or data.get("token", "")
            if kind == "image":
                value = f"![image]({token})"
            elif kind == "file":
                name = info.get("name") or data.get("name", "")
                value = f"[文件: {name}]({token})"
            else:
                value = f"[{kind}]({token})" if token else f"[{kind}]"
        elif kind in ("synced_block", "grid", "grid_column") and not (value or children):
            value = f"[{kind}]"
        return _join([value, children])

    if root_id is None:
        return "", siblings(block_map)
    return _text(data_for(root_id), plain=True), render(root_id)
