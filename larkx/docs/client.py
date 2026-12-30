"""Cookie-authenticated web client for Drive, Docs and Wiki."""

from __future__ import annotations

import os
from pathlib import Path
import re
import tempfile
import time
from urllib.parse import urljoin, urlsplit

import requests

from ..auth import LarkAuth
from .markdown import render_docx_markdown

DOC_TYPE_NAMES = {
    2: "doc", 3: "sheet", 4: "folder", 8: "bitable", 11: "mindnote",
    12: "file", 15: "slides", 22: "docx", 23: "wiki",
}
DOC_TYPE_NUMS = {DOC_TYPE_NAMES[n]: n for n in (22, 3, 8, 11, 15)}
_KINDS = {
    "docx": "docx", "wiki": "wiki", "docs": "doc", "doc": "doc",
    "sheets": "sheet", "base": "bitable", "file": "file", "drive/folder": "folder",
}
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _token(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError("Invalid or missing token")
    return value


def _origin(url, domains):
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if (parsed.scheme != "https" or parsed.netloc.lower() != host
            or not re.fullmatch(r"[a-z0-9.-]+", host)
            or not any(host == d or host.endswith("." + d) for d in domains)):
        raise ValueError("Expected an HTTPS origin in the configured Lark/Feishu domain")
    return f"https://{host}"


def parse_doc_target(target: str) -> dict:
    target = target.strip()
    if "://" not in target:
        return {"token": _token(target), "kind": "unknown", "origin": None}
    origin = _origin(target, ("feishu.cn", "larksuite.com"))
    path, _, token = urlsplit(target).path.strip("/").rpartition("/")
    if path not in _KINDS:
        raise ValueError("Unsupported document URL")
    return {"token": _token(token), "kind": _KINDS[path], "origin": origin}


def _type_name(number):
    return DOC_TYPE_NAMES.get(int(number), "unknown") if str(number).isdigit() else number or "unknown"


def _items(data, entity="nodes"):
    nodes = (data.get("entities") or {}).get(entity) or {}
    keys = data.get("node_list") if entity == "nodes" else None
    items = []
    for key in nodes if keys is None else keys:
        if key in nodes:
            node = nodes[key]
            items.append({**node, "token": node.get("token") or key,
                          "type_name": _type_name(node.get("type"))})
    return items


def _wiki_node(node):
    return {**node, "obj_type_name": _type_name(node.get("obj_type"))}


class LarkDocsClient:
    def __init__(self, auth: LarkAuth, *, tenant_origin: str | None = None):
        self.auth = auth
        self._origin = tenant_origin or os.environ.get("LARKX_DOCS_ORIGIN")

    def _request(self, method, url, *, origin=None, discovery=False, timeout=30, **kwargs):
        headers = {"user-agent": _UA}
        if origin:
            headers.update({"origin": origin, "referer": origin + "/drive/home/",
                            "x-csrf-token": self.auth.cookies.get("_csrf_token", "")})
        try:
            response = requests.request(method, url, cookies=self.auth.cookies, headers=headers,
                                        timeout=timeout, allow_redirects=False, **kwargs)
        except requests.RequestException as exc:
            raise RuntimeError(f"Docs {method} request failed: {type(exc).__name__}") from exc
        if not (200 <= response.status_code < 300 or (discovery and response.is_redirect)):
            response.close()
            raise RuntimeError(f"Docs {method} returned HTTP {response.status_code}")
        return response

    def resolve_origin(self) -> str:
        domain = self.auth.region.domain
        if self._origin:
            return _origin(self._origin, (domain,))
        url = f"https://{domain}/drive/home/"
        # A plain cookie dict is not scoped to a host. Validate before each hop.
        for _ in range(10):
            origin = _origin(url, (domain,))
            response = self._request("GET", url, discovery=True, origin=origin)
            response.close()
            if not response.is_redirect:
                self._origin = _origin(response.url or url, (domain,))
                return self._origin
            url = urljoin(url, response.headers["Location"])
        raise RuntimeError("Too many redirects discovering Docs origin")

    def _api(self, path, method="GET", **kwargs):
        origin = self.resolve_origin()
        response = self._request(method, origin + "/space/api/" + path, origin=origin, **kwargs)
        try:
            payload = response.json()
        except ValueError as exc:
            raise RuntimeError(f"Invalid JSON from {path}") from exc
        finally:
            response.close()
        if not isinstance(payload, dict) or payload.get("code") not in (0, "0"):
            if not isinstance(payload, dict):
                raise RuntimeError(f"Invalid response from {path}")
            message = payload.get("msg") or payload.get("message") or "request failed"
            raise RuntimeError(f"{path} code={payload.get('code')}: {message}")
        return payload.get("data") or {}

    def list_my_space(self, limit: int = 50) -> dict:
        folders = self._api("explorer/v3/my_space/folder/")
        roots = _items(folders)
        root = (roots[0]["token"] if roots else next(iter(folders.get("node_list") or []), ""))
        data = self._api("explorer/v3/my_space/obj/", params={"length": limit})
        return {"root_folder_token": root, "items": _items(data)}

    def list_folder(self, folder_token: str) -> dict:
        data = self._api("explorer/v3/children/list/", params={"token": folder_token})
        return {"folder_token": folder_token, "items": _items(data)}

    def list_starred(self, limit: int = 50) -> dict:
        return {"items": _items(self._api("explorer/v2/star/list/", params={"length": limit}))}

    def list_trash(self, limit: int = 50) -> dict:
        return {"items": _items(self._api("explorer/v2/trash/list/", params={"length": limit}))}

    def search_docs(self, query: str, *, offset: int = 0, count: int = 20) -> dict:
        params = {"query": query, "offset": offset, "count": count}
        data = self._api("search/refine_search/", params=params)
        return {"items": _items(data, "objs"), "has_more": bool(data.get("has_more"))}

    def list_wiki_spaces(self, size: int = 50) -> dict:
        return self._api("wiki/v2/space/get/", params={"size": size})

    def get_wiki_tree(self, space_id: str) -> dict:
        params = {"space_id": space_id, "with_perm": "true"}
        tree = self._api("wiki/v2/tree/get_info/", params=params).get("tree") or {}
        roots = tree.get("root_list") or []
        nodes = tree.get("nodes") or {}
        children = tree.get("child_map") or {}
        stack = [(key, 0) for key in reversed(roots)]
        items = []
        seen = set()
        while stack:
            key, depth = stack.pop()
            if key in seen:
                continue
            seen.add(key)
            if key in nodes:
                items.append({"wiki_token": key, **_wiki_node(nodes[key]), "depth": depth})
            stack.extend((child, depth + 1) for child in reversed(children.get(key) or []))
        return {"space_id": space_id, "roots": roots, "nodes": nodes, "tree": tree, "items": items}

    def get_wiki_node(self, wiki_token: str) -> dict:
        return _wiki_node(self._api("wiki/v2/tree/get_node/", params={"wiki_token": wiki_token}))

    def _resolve_target(self, target):
        parsed = parse_doc_target(target)
        if parsed["origin"]:
            _origin(parsed["origin"], (self.auth.region.domain,))
        token, kind = parsed["token"], parsed["kind"]
        if kind == "wiki":
            node = self.get_wiki_node(token)
            if not node.get("obj_token"):
                raise RuntimeError("Wiki node has no document token")
            return node["obj_token"], node["obj_type_name"], token
        return token, kind, None

    def read_docx(self, target: str) -> dict:
        token, _, wiki_token = self._resolve_target(target)
        data = self._api("docx/pages/client_vars", params={"id": token, "mode": 1})
        blocks = data.get("block_map") or {}
        title, markdown = render_docx_markdown(blocks, token)
        return {"token": token, "wiki_token": wiki_token, "title": title,
                "block_count": len(blocks), "raw_block_count": len(blocks), "markdown": markdown}

    def export_doc(self, target: str, *, file_extension: str = "docx", doc_type: str | None = None,
                   out_path: str | None = None, poll_interval: float = 1.0,
                   timeout: float = 120.0) -> dict:
        token, kind, wiki_token = self._resolve_target(target)
        kind = doc_type or ("docx" if kind == "unknown" else kind)
        if kind not in ("docx", "sheet", "bitable", "doc") or file_extension not in (
                "docx", "pdf", "xlsx", "csv"):
            raise ValueError("Unsupported document type or export format")
        params = {"token": token, "type": kind}
        job = self._api("export/create/", "POST", json={
            **params, "file_extension": file_extension, "event_source": 1})
        if not job.get("ticket"):
            raise RuntimeError("Export did not return a ticket")
        ticket = _token(job["ticket"])
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("Export timed out")
            data = self._api(f"export/result/{ticket}", params=params, timeout=min(30, remaining))
            result = data.get("result") or {}
            status = result.get("job_status")
            if status == 0:
                break
            if status not in (1, 2):
                raise RuntimeError(f"Export failed ({status}): {result.get('job_error_msg', '')}")
            time.sleep(max(0, min(poll_interval, deadline - time.monotonic())))
        if not result.get("file_token"):
            raise RuntimeError("Export completed without a file token")
        output = {**result, "token": token, "wiki_token": wiki_token, "ticket": ticket}
        if out_path:
            path = Path(out_path)
            if path.is_dir():
                name = Path((result.get("file_name") or token).replace("\\", "/")).name
                name = name.replace(":", "_").replace(chr(0), "_")
                if name in ("", ".", ".."):
                    name = _token(token)
                if not name.lower().endswith("." + file_extension):
                    name += "." + file_extension
                path /= name
            output.update(self.download_file(result["file_token"], out_path=str(path)))
        return output

    def download_file(self, file_token: str, out_path: str, *, max_bytes: int = 200 * 1024 * 1024) -> dict:
        url = (f"https://internal-api-drive-stream.{self.auth.region.domain}"
               f"/space/api/box/stream/download/all/{_token(file_token)}/")
        path = Path(out_path)
        response = self._request("GET", url, origin=self.resolve_origin(), stream=True)
        size = 0
        tmp = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                tmp = Path(stream.name)
                for chunk in response.iter_content(chunk_size=65536):
                    size += len(chunk)
                    if size > max_bytes:
                        raise RuntimeError(f"Download exceeds {max_bytes} bytes")
                    stream.write(chunk)
            tmp.replace(path)
        except (requests.RequestException, OSError) as exc:
            raise RuntimeError(f"Download failed: {type(exc).__name__}") from exc
        finally:
            response.close()
            if tmp is not None:
                tmp.unlink(missing_ok=True)
        return {"file_token": file_token, "saved_to": str(path), "size": size}

    def _create(self, kind, name, parent_token, **fields):
        if parent_token:
            parent = parse_doc_target(parent_token)["token"]
        else:
            parent = self.list_my_space(limit=1)["root_folder_token"]
        if not parent:
            raise RuntimeError("Could not determine root folder")
        return self._api(f"explorer/v2/create/{kind}/", "POST",
                         data={"parent_token": parent, "name": name, **fields})

    def create_object(self, name: str, *, doc_type: str = "docx", parent_token: str = "") -> dict:
        if doc_type not in DOC_TYPE_NUMS:
            raise ValueError("Unsupported object type")
        return self._create("object", name, parent_token, type=str(DOC_TYPE_NUMS[doc_type]))

    def create_folder(self, name: str, *, parent_token: str = "") -> dict:
        return self._create("folder", name, parent_token)

    def rename(self, node_token: str, name: str) -> dict:
        return self._api("explorer/v2/rename/", "POST", data={"token": node_token, "name": name})

    def remove(self, node_token: str) -> dict:
        return self._api("explorer/v2/remove/", "POST", data={"token": node_token})
