"""Build native rich text in either send or edit content messages."""
from __future__ import annotations

import re

from ..proto import gateway, proto_pb2 as P
from ..proto.ids import generate_request_cid

Element = gateway.resolve_type("entities.RichTextElement")
CodeBlock = Element.CodeBlockV2Property
_LANG = {"py": "PYTHON", "js": "JAVASCRIPT", "ts": "TYPESCRIPT", "sh": "BASH",
         "yml": "YAML", "md": "MARKDOWN", "c++": "CPP", "c#": "C_SHARP",
         "dockerfile": "DOCKER_FILE", "rs": "RUST", "rb": "RUBY", "golang": "GO"}
_INLINE = re.compile(
    r"(?P<code>`[^`\n]+`)|\[(?P<label>[^\]\n]+)\]\((?P<url>https?://[^\s)]+)\)"
    r"|(?P<bold>\*\*[^\n]+?\*\*)|(?P<strike>~~[^\n]+?~~)|(?P<italic>\*[^*\n]+\*)"
)
_STYLE = {"bold": ("fontWeight", "bold", 2), "italic": ("fontStyle", "italic", 1),
          "strike": ("textDecoration", "lineThrough", 2)}
_HEADING = re.compile(r"^(#{1,6})\s+(.+)")
_LIST = re.compile(r"^(?:[-*]|(\d{1,9})\.)\s+(.+)")
_FENCE = re.compile(r"^(`{3,}|~{3,})\s*(\S*)")
_RULE = re.compile(r"^(?:-{3,}|\*{3,})$")


def _cells(line):
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _table(lines, i):
    if i + 1 >= len(lines) or "|" not in lines[i] or "|" not in lines[i + 1]:
        return False
    cells = _cells(lines[i + 1])
    return len(cells) == len(_cells(lines[i])) and all(
        re.fullmatch(r":?-+:?", c) for c in cells
    )


def has_rich_markdown(text: str, title: str | None = None) -> bool:
    if title or _INLINE.search(text):
        return True
    lines = text.splitlines()
    return any(_HEADING.match(line) or _LIST.match(line) or _FENCE.match(line)
               or _RULE.match(line) or line.startswith("> ") or _table(lines, i)
               for i, line in enumerate(map(str.strip, lines)))


def parse_mention_spec(spec: str) -> dict:
    uid, _, name = spec.partition(":")
    uid = uid.strip()
    if not uid or any(c.isspace() for c in uid):
        raise ValueError("Expected user_id or user_id:DisplayName")
    return {"user_id": uid, "name": name.strip().lstrip("@") or uid}


def _code_property(lang, lines):
    name = _LANG.get(lang.lower(), lang.upper())
    prop = CodeBlock(language=dict(CodeBlock.Language.items()).get(name, 0),
                     wordWrap=False, version=0)
    for line in lines:
        prop.contents.add().contents.add(content=line, type=0)
    return prop


class _Builder:
    def __init__(self, rich, cid_fn):
        self.rich = rich
        self.cid = cid_fn or generate_request_cid
        rich.Clear()

    def node(self, tag, prop=None, children=(), style=None):
        eid = str(self.cid())
        elements = self.rich.elements.dictionary
        if not eid or eid in elements:
            raise ValueError("Element IDs must be nonempty and unique")
        el = elements[eid]
        el.tag = tag
        # Even containers must carry an explicitly present property on the wire.
        el.property = prop.SerializeToString() if prop is not None else b""
        el.childIds.extend(children)
        if style:
            el.style.update(style)
        if tag == Element.AT:
            self.rich.atIds.append(eid)
        elif tag == Element.A:
            self.rich.anchorIds.append(eid)
        return eid

    def text(self, value, style=None):
        return self.node(Element.TEXT, P.TextProperty(content=value), style=style)

    def prefix(self, body, mentions, at_all, locale):
        targets = []
        if at_all:
            targets.append(("all", "All" if locale.startswith("en") else "所有人"))
        for item in mentions or ():
            uid = str(item.get("user_id") or "").strip()
            if not uid:
                raise ValueError("Missing mention user_id")
            targets.append((uid, str(item.get("name") or uid).strip().lstrip("@") or uid))
        ids, labels = [], []
        for uid, name in targets:
            label = "@" + name
            ids.append(self.node(Element.AT, P.AtProperty(userId=uid, content=label)))
            labels.append(label)
        if labels:
            pattern = r"^(" + "|".join(map(re.escape, sorted(labels, key=len, reverse=True))) + r")(?=$|[\s,，:：!！。])"
            body = body.lstrip()
            while (match := re.match(pattern, body)):
                body = body[match.end():].lstrip()
        return ids, " ".join(labels), body

    def inline(self, line, style=None):
        ids, plain = [], []
        pos = 0
        for m in _INLINE.finditer(line):
            if m.start() > pos:
                chunk = line[pos:m.start()]
                ids.append(self.text(chunk, style))
                plain.append(chunk)
            if m["code"]:
                chunk = m[0][1:-1]
                ids.append(self.node(Element.CODE, children=[self.text(chunk, style)]))
            elif m["url"]:
                chunk = m["label"]
                prop = Element.AnchorProperty(href=m["url"], content=chunk, textContent=chunk)
                ids.append(self.node(Element.A, prop, style=style))
            else:
                key, value, width = _STYLE[m.lastgroup]
                nested, chunk = self.inline(m[0][width:-width], {**(style or {}), key: value})
                ids.extend(nested)
            plain.append(chunk)
            pos = m.end()
        if pos < len(line):
            ids.append(self.text(line[pos:], style))
            plain.append(line[pos:])
        return ids, "".join(plain)

    def blocks(self, source):
        lines = source.splitlines()
        plain = []
        roots = self.rich.elementIds

        def paragraph(text, tag=Element.P):
            children, value = self.inline(text)
            plain.append(value)
            return self.node(tag, children=children)

        i = 0
        while i < len(lines):
            line = lines[i].strip()
            i += 1
            if not line:
                continue
            if (fence := _FENCE.match(line)):
                marker, lang = fence.groups()
                code = []
                while i < len(lines) and not re.fullmatch(
                    re.escape(marker[0]) + "{%d,}" % len(marker), lines[i].strip()
                ):
                    code.append(lines[i])
                    i += 1
                i += 1
                roots.append(self.node(Element.CODE_BLOCK_V2, _code_property(lang, code)))
                plain.extend(code)
            elif (heading := _HEADING.match(line)):
                roots.append(paragraph(heading[2], Element.H1 + min(len(heading[1]), 3) - 1))
            elif _RULE.match(line):
                roots.append(self.node(Element.HR))
                plain.append("---")
            elif _table(lines, i - 1):
                headers = _cells(line)
                i += 1
                items = []
                while i < len(lines) and "|" in lines[i]:
                    row = _cells(lines[i])
                    value = " · ".join(f"{headers[j]}: {v}" if j < len(headers) else v
                                       for j, v in enumerate(row))
                    items.append(paragraph(value, Element.LI))
                    i += 1
                roots.append(self.node(Element.UL, children=items or [
                    paragraph(" · ".join(headers), Element.LI)]))
            elif line.startswith("> "):
                quotes = [paragraph(line[2:])]
                while i < len(lines) and lines[i].strip().startswith("> "):
                    quotes.append(paragraph(lines[i].strip()[2:]))
                    i += 1
                roots.append(self.node(Element.QUOTE, children=quotes))
            elif (item := _LIST.match(line)):
                ordered = item[1] is not None
                if ordered and int(item[1]) != 1:
                    roots.append(paragraph(line))
                    continue
                items = [paragraph(item[2], Element.LI)]
                while i < len(lines) and (item := _LIST.match(lines[i].strip())):
                    if (item[1] is not None) != ordered or (ordered and int(item[1]) != len(items) + 1):
                        break
                    items.append(paragraph(item[2], Element.LI))
                    i += 1
                roots.append(self.node(Element.OL if ordered else Element.UL, children=items))
            else:
                roots.append(paragraph(line))
        return "\n".join(plain)


def populate_richtext(rich_text_msg, markdown_text: str, *, title: str | None = None,
                      mentions: list[dict] | None = None, at_all: bool = False,
                      locale: str = "zh_CN", cid_fn=None) -> str:
    """Populate the body. The title belongs to the enclosing content message."""
    builder = _Builder(rich_text_msg, cid_fn)
    ids, labels, body = builder.prefix(markdown_text, mentions, at_all, locale)
    if ids:
        rich_text_msg.elementIds.append(builder.node(Element.P, children=ids))
    value = builder.blocks(body)
    rich_text_msg.innerText = "\n".join(filter(None, (labels, value)))
    return rich_text_msg.innerText


def build_post_content(pm_content, markdown_text: str, *, title: str | None = None,
                       mentions: list[dict] | None = None, at_all: bool = False,
                       locale: str = "zh_CN", cid_fn=None) -> str:
    if title is not None:
        pm_content.title = title
    return populate_richtext(pm_content.richText, markdown_text, title=title,
                             mentions=mentions, at_all=at_all, locale=locale, cid_fn=cid_fn)


def build_text_with_mentions(pm_content, text: str, *, mentions: list[dict] | None = None,
                             at_all: bool = False, locale: str = "zh_CN", cid_fn=None) -> str:
    rich = pm_content.richText
    builder = _Builder(rich, cid_fn)
    ids, labels, body = builder.prefix(text, mentions, at_all, locale)
    rich.elementIds.extend(ids)
    suffix = (" " if labels and body else "") + body
    if suffix or not ids:
        rich.elementIds.append(builder.text(suffix))
    rich.innerText = labels + suffix
    return rich.innerText
