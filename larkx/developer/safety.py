"""Safety guardrails for Developer Console CLI operations."""

from __future__ import annotations

import re
import sys
from typing import Any, Iterable, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .constants import SENSITIVE_KEY_TOKENS

ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
URL_SENSITIVE_PARAM_TOKENS = (
    "token",
    "secret",
    "key",
    "auth",
    "password",
    "passwd",
    "pwd",
    "sig",
    "signature",
    "credential",
)


def sanitize_url_credentials(url: str) -> str:
    """Strip userinfo and redact sensitive query params from exported URLs."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw
    if not parts.scheme and not parts.netloc:
        return raw
    netloc = parts.netloc
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    query = parts.query
    if query:
        pairs = parse_qsl(query, keep_blank_values=True)
        redacted = []
        changed = False
        for k, v in pairs:
            kl = k.lower()
            if any(tok in kl for tok in URL_SENSITIVE_PARAM_TOKENS):
                redacted.append((k, "<REDACTED>"))
                changed = True
            else:
                redacted.append((k, v))
        if changed:
            query = urlencode(redacted)
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


class HighRiskBlockedError(Exception):
    """Raised when a high-risk operation lacks explicit confirmation."""

    def __init__(self, action: str, target: str, detail: str = ""):
        self.action = action
        self.target = target
        self.detail = detail
        msg = f"高危操作已拦截：{action} ({target})。"
        if detail:
            msg += f" {detail}"
        msg += " 请先使用 --dry-run 预览，确认无误后显式传入 --yes 执行。"
        super().__init__(msg)


def validate_id(value: str, label: str = "ID") -> str:
    """Validate app_id / version_id to prevent path injection."""
    if not isinstance(value, str) or not ID_RE.fullmatch(value):
        raise ValueError(f"{label} 格式无效：{value!r}（仅允许字母、数字、下划线或连字符）")
    return value


def mask_secret(value: str) -> str:
    """Mask sensitive values while keeping short prefix/suffix for identification."""
    if not value:
        return ""
    if len(value) <= 8:
        return "****"
    return f"{value[:4]}****{value[-4:]}"


def redact_data(obj: Any, *, reveal: bool = False) -> Any:
    """Recursively mask sensitive string fields unless reveal=True."""
    if reveal:
        return obj
    if isinstance(obj, dict):
        result = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if isinstance(v, str) and any(tok in kl for tok in SENSITIVE_KEY_TOKENS):
                result[k] = mask_secret(v)
            else:
                result[k] = redact_data(v, reveal=False)
        return result
    if isinstance(obj, list):
        return [redact_data(item, reveal=False) for item in obj]
    return obj


def require_high_risk_confirmation(
    *,
    action: str,
    target: str,
    yes: bool,
    dry_run: bool,
    json_mode: bool,
    detail: str = "",
) -> None:
    """Block high-risk writes unless --dry-run or explicit confirmation is provided."""
    if dry_run or yes:
        return
    if json_mode or not sys.stdin.isatty():
        raise HighRiskBlockedError(action=action, target=target, detail=detail)
    prompt = f"[高危操作] 确认执行 {action}（目标：{target}）？[y/N] "
    if detail:
        print(detail, file=sys.stderr)
    try:
        answer = input(prompt).strip().lower()
    except EOFError:
        answer = ""
    if answer not in ("y", "yes"):
        raise HighRiskBlockedError(action=action, target=target, detail="用户取消确认。")


def compute_list_mutation(
    current: Sequence[str],
    *,
    add: Iterable[str] = (),
    remove: Iterable[str] = (),
    replace: Sequence[str] | None = None,
) -> tuple[list[str], dict[str, list[str]]]:
    """Compute deduplicated target list and diff summary for add/remove/set mutations."""
    cur_clean = _dedupe_preserve_order(str(x).strip() for x in current if str(x).strip())
    if replace is not None:
        nxt = _dedupe_preserve_order(str(x).strip() for x in replace if str(x).strip())
    else:
        remove_set = {str(x).strip() for x in remove if str(x).strip()}
        nxt = [x for x in cur_clean if x not in remove_set]
        for item in add:
            val = str(item).strip()
            if val and val not in nxt:
                nxt.append(val)

    cur_set = set(cur_clean)
    nxt_set = set(nxt)
    diff = {
        "added": [x for x in nxt if x not in cur_set],
        "removed": [x for x in cur_clean if x not in nxt_set],
    }
    return nxt, diff


def _dedupe_preserve_order(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def suggest_next_version(versions: Sequence[dict[str, Any]]) -> str:
    """Suggest the next patch semver string based on existing app versions."""
    best: tuple[int, int, int] | None = None
    for v in versions:
        raw = str(v.get("appVersion") or "").strip()
        m = SEMVER_RE.match(raw)
        if m:
            parsed = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if best is None or parsed > best:
                best = parsed
    if best is None:
        return "1.0.0"
    return f"{best[0]}.{best[1]}.{best[2] + 1}"


def validate_semver(version: str) -> str:
    val = version.strip()
    if not SEMVER_RE.match(val):
        raise ValueError(f"版本号格式无效：{version!r}，必须为 x.y.z（例如 1.0.4）")
    return val


def normalize_visible_range(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Normalize online visible range into createAppVersion visibleSuggest payload."""
    raw = raw or {}

    def _extract_ids(entries: Any) -> list[str]:
        out: list[str] = []
        if not isinstance(entries, list):
            return out
        for item in entries:
            if isinstance(item, dict):
                val = item.get("id")
                if val:
                    out.append(str(val))
            elif isinstance(item, str) and item:
                out.append(item)
        return out

    return {
        "departments": _extract_ids(raw.get("departments")),
        "members": _extract_ids(raw.get("members")),
        "groups": _extract_ids(raw.get("groups")),
        "isAll": int(raw.get("isAll") or 0),
    }
