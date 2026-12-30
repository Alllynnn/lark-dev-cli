"""Offline tests for the web Docs API and block renderer."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import requests

from larkx.docs import LarkDocsClient, parse_doc_target, render_docx_markdown

ORIGIN = "https://example.feishu.cn"


def block(kind, value="", children=(), **fields):
    return {"data": {"type": kind, "text": value, "children": children, **fields}}


def rich(chunks, runs, pool):
    return {"initialAttributedTexts": {"text": chunks, "attribs": runs},
            "apool": {"numToAttrib": pool}}


class MarkdownTests(unittest.TestCase):
    def test_targets(self):
        for path, kind in (("docx", "docx"), ("wiki", "wiki"), ("docs", "doc"),
                           ("sheets", "sheet"), ("base", "bitable"), ("file", "file"),
                           ("drive/folder", "folder")):
            for origin in (ORIGIN, "https://example.larksuite.com"):
                with self.subTest(path=path, origin=origin):
                    self.assertEqual(parse_doc_target(f"{origin}/{path}/fake/?a=1#part"),
                                     {"token": "fake", "kind": kind, "origin": origin})
        self.assertEqual(parse_doc_target("bare"), {"token": "bare", "kind": "unknown", "origin": None})
        for invalid in ("", "../fake", ORIGIN + "/wiki/", "https://invalid.example/docx/fake"):
            with self.assertRaises(ValueError):
                parse_doc_target(invalid)

    def test_inline(self):
        pool = {str(i): [key, "true"] for i, key in enumerate(
            ("bold", "italic", "inlineCode", "strikethrough"))}
        pool["10"] = ["link", "https%3A%2F%2Fexample.org%2F"]
        text = rich({"10": "last", "2": "next", "0": "😀 i c s l\n"},
                    {"0": "*0+2+1*1+1+1*2+1+1*3+1+1*a+1|1+1"}, pool)
        self.assertEqual(render_docx_markdown({"t": block("text", text)})[1],
                         "**😀** *i* `c` ~~s~~ [l](https://example.org/)\nnextlast")

    def test_plain_title_and_formatted_heading(self):
        title = rich({"0": "Title"}, {"0": "*0+5"}, {"0": ["bold", "true"]})
        blocks = {"page": block("page", title, ["code"]), "code": block("code", "x", language="63")}
        self.assertEqual(render_docx_markdown(blocks),
                         ("Title", "# **Title**\n\n```typescript\nx\n```"))

    def test_malformed_runs(self):
        for runs in ("*0+2?", "*0+1", "*0+z", "*b+2", None):
            text = rich({"0": "ab"}, {"0": runs}, {"0": ["bold", "true"]})
            self.assertEqual(render_docx_markdown({"t": block("text", text)})[1], "ab")

    def test_lists_and_cycles(self):
        blocks = {
            "p": block("page", "Title", ["h", "a", "b", "t", "c", "p"]),
            "h": block("heading9", "Section"),
            "a": block("ordered", "A", ["child", "nested"]),
            "child": block("bullet", "Child", ["a"]),
            "nested": block("ordered", "Nested"),
            "b": block("ordered", "B"), "t": block("todo", "Done", ["u"], done=True),
            "u": block("todo", "Open"), "c": block("ordered", "C"),
        }
        self.assertEqual(render_docx_markdown(blocks, "missing"), (
            "Title", "# Title\n\n###### Section\n\n1. A\n    - Child\n    1. Nested\n"
            "2. B\n- [x] Done\n    - [ ] Open\n1. C"))

    def test_containers_and_embeds(self):
        blocks = {
            "p": block("page", "T", ["q", "note", "d", "s", "img", "f", "e", "code"]),
            "q": block("quote_container", children=["text"]), "text": block("text", "Quote"),
            "note": block("callout", "Hint"), "d": block("divider"),
            "s": block("synced_block", children=["grid"]),
            "grid": block("grid", children=["col"]), "col": block("grid_column", children=["py"]),
            "py": block("code", "pass", language=49), "img": block("image", image={"token": "img"}),
            "f": block("file", file={"token": "file", "name": "report"}),
            "e": block("sheet", token="sheet"), "code": block("code", "x", language="JavaScript"),
        }
        self.assertEqual(render_docx_markdown(blocks)[1],
                         "# T\n\n> Quote\n\n> [!NOTE]\n> Hint\n\n---\n\n```python\npass\n```\n\n"
                         "![image](img)\n\n[文件: report](file)\n\n[sheet](sheet)\n\n```javascript\nx\n```")

    def test_table_and_fallback(self):
        blocks = {"t": block("table", children=["a"], rows_id=["r", "s"], columns_id=["x", "y"],
                             cell_set={"r_x": {"block_id": "a"}, "r_y": "b", "s_x": "c"}),
                  "a": block("table_cell", children=["text"]), "text": block("text", "A|A"),
                  "b": block("table_cell", "B"), "c": block("table_cell", "C")}
        self.assertEqual(render_docx_markdown(blocks, "t")[1],
                         "| A\\|A | B |\n| --- | --- |\n| C |  |")
        del blocks["t"]["data"]["cell_set"]
        self.assertEqual(render_docx_markdown(blocks, "t")[1], "A|A")


def response(data=None, status=200, code=0, url=ORIGIN):
    result = Mock(status_code=status, url=url, is_redirect=status == 302)
    result.json.return_value = {"code": code, "data": data, "msg": "example error"}
    return result


class ClientTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"LARKX_DOCS_ORIGIN": ""})
        env.start()
        self.addCleanup(env.stop)
        network = patch("requests.sessions.Session.request", side_effect=AssertionError("offline"))
        network.start()
        self.addCleanup(network.stop)
        request = patch("larkx.docs.client.requests.request")
        self.request = request.start()
        self.addCleanup(request.stop)
        self.auth = SimpleNamespace(region=SimpleNamespace(domain="feishu.cn"),
                                    cookies={"_csrf_token": "dummy"})
        self.client = LarkDocsClient(self.auth, tenant_origin=ORIGIN)
        self.folder = {"node_list": ["root"], "entities": {"nodes": {"root": {"type": 4}}}}

    def test_discover_and_cache(self):
        redirect = response(status=302)
        redirect.headers = {"Location": ORIGIN + "/drive/home/"}
        self.request.side_effect = [redirect, response(), response({})]
        client = LarkDocsClient(self.auth)
        self.assertEqual(client.resolve_origin(), ORIGIN)
        client.list_starred()
        self.assertEqual(self.request.call_count, 3)
        self.assertEqual(self.request.call_args_list[0].args[1], "https://feishu.cn/drive/home/")
        kwargs = self.request.call_args.kwargs
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["cookies"], self.auth.cookies)
        headers = kwargs["headers"]
        self.assertEqual(headers["origin"], ORIGIN)
        self.assertEqual(headers["referer"], ORIGIN + "/drive/home/")
        self.assertEqual(headers["x-csrf-token"], "dummy")
        self.assertIn("Chrome/", headers["user-agent"])

    def test_origin_guards(self):
        redirect = response(status=302)
        redirect.headers = {"Location": "https://feishu.cn.invalid/"}
        self.request.return_value = redirect
        with self.assertRaises(ValueError):
            LarkDocsClient(self.auth).resolve_origin()
        self.request.assert_called_once()
        for origin in ("http://feishu.cn", "https://badfeishu.cn", "https://a@feishu.cn",
                       "https://example.larksuite.com"):
            with self.assertRaises(ValueError):
                LarkDocsClient(self.auth, tenant_origin=origin).resolve_origin()
        os.environ["LARKX_DOCS_ORIGIN"] = "https://feishu.cn/"
        self.assertEqual(LarkDocsClient(self.auth).resolve_origin(), "https://feishu.cn")
        self.assertEqual(LarkDocsClient(self.auth, tenant_origin=ORIGIN).resolve_origin(), ORIGIN)

    def test_drive(self):
        nodes = {"a": {"type": 22, "obj_token": "doc"}, "b": {"type": 3}}
        self.request.side_effect = [response(self.folder), response({"entities": {"nodes": nodes}})]
        space = self.client.list_my_space(7)
        self.assertEqual(space["root_folder_token"], "root")
        self.assertEqual(space["items"][0]["type_name"], "docx")
        self.assertEqual(self.request.call_args.kwargs["params"], {"length": 7})
        self.request.side_effect = None
        self.request.return_value = response({"entities": {"nodes": nodes}, "node_list": ["b", "a"]})
        for method, arg, path in [(self.client.list_folder, "root", "v3/children/list/"),
                                  (self.client.list_starred, 2, "v2/star/list/"),
                                  (self.client.list_trash, 2, "v2/trash/list/")]:
            self.assertEqual([i["token"] for i in method(arg)["items"]], ["b", "a"])
            self.assertTrue(self.request.call_args.args[1].endswith(path))

    def test_search(self):
        self.request.return_value = response({"entities": {"objs": {"a": {"type": 8}}}, "has_more": True})
        result = self.client.search_docs("test", offset=2, count=3)
        self.assertTrue(result["has_more"])
        self.assertEqual(result["items"][0]["type_name"], "bitable")
        self.assertEqual(self.request.call_args.kwargs["params"], {"query": "test", "offset": 2, "count": 3})

    def test_wiki(self):
        node = {"obj_type": 22, "obj_token": "doc"}
        tree = {"root_list": ["a"], "nodes": {"a": node, "b": node},
                "child_map": {"a": ["b"], "b": ["a"]}}
        self.request.side_effect = [response({"spaces": [{"space_id": "s"}]}),
                                    response({"tree": tree}), response(node)]
        self.assertEqual(self.client.list_wiki_spaces()["spaces"][0]["space_id"], "s")
        items = self.client.get_wiki_tree("s")["items"]
        self.assertEqual([(i["wiki_token"], i["depth"]) for i in items], [("a", 0), ("b", 1)])
        self.assertEqual(self.client.get_wiki_node("a")["obj_type_name"], "docx")

    def test_read(self):
        doc = response({"block_map": {"doc": block("page", "Title")}})
        self.request.side_effect = [doc, response({"obj_token": "doc", "obj_type": 22}), doc]
        direct = self.client.read_docx(ORIGIN + "/docx/doc")
        self.assertEqual(direct["markdown"], "# Title")
        wiki = self.client.read_docx(ORIGIN + "/wiki/wiki")
        self.assertEqual(wiki, {**direct, "wiki_token": "wiki"})
        self.assertEqual(self.request.call_args.kwargs["params"], {"id": "doc", "mode": 1})

    def test_export(self):
        binary = response()
        binary.iter_content.return_value = [b"ab", b"cd"]
        result = {"job_status": 0, "file_token": "file", "file_name": "../report", "file_size": 4}
        self.request.side_effect = [response({"obj_token": "obj", "obj_type": 3}),
                                    response({"ticket": "job"}), response({"result": {"job_status": 2}}),
                                    response({"result": result}), binary]
        with TemporaryDirectory() as folder:
            output = self.client.export_doc(ORIGIN + "/wiki/wiki", file_extension="xlsx",
                                            out_path=folder, poll_interval=0)
            self.assertEqual(Path(output["saved_to"]), Path(folder) / "report.xlsx")
            self.assertEqual(Path(output["saved_to"]).read_bytes(), b"abcd")
            self.assertEqual(output["size"], 4)
        calls = self.request.call_args_list
        self.assertEqual(calls[1].kwargs["json"], {"type": "sheet", "token": "obj",
                                                  "event_source": 1, "file_extension": "xlsx"})
        self.assertEqual(calls[2].kwargs["params"], {"type": "sheet", "token": "obj"})
        self.assertEqual(calls[-1].args[1],
                         "https://internal-api-drive-stream.feishu.cn/space/api/box/stream/download/all/file/")

    def test_download_limit(self):
        binary = response()
        binary.iter_content.return_value = [b"abc", b"def"]
        self.request.return_value = binary
        with TemporaryDirectory() as folder:
            path = Path(folder) / "existing"
            path.write_bytes(b"old")
            with self.assertRaisesRegex(RuntimeError, "exceeds"):
                self.client.download_file("file", str(path), max_bytes=4)
            self.assertEqual(path.read_bytes(), b"old")
            self.assertEqual(list(path.parent.iterdir()), [path])
        binary.close.assert_called_once()

    def test_export_failures(self):
        self.request.side_effect = [response({"ticket": "job"}),
                                    response({"result": {"job_status": 3, "job_error_msg": "failed"}}),
                                    response({"ticket": "job"})]
        with self.assertRaisesRegex(RuntimeError, "failed"):
            self.client.export_doc("doc")
        with self.assertRaisesRegex(RuntimeError, "timed out"):
            self.client.export_doc("doc", timeout=0)

    def test_mutations(self):
        self.request.side_effect = [response(self.folder), response({}), response({"token": "new"}),
                                    response({}), response({}), response({})]
        self.assertEqual(self.client.create_object("Test")["token"], "new")
        self.client.create_folder("Folder", parent_token="root")
        self.client.rename("new", "Changed")
        self.client.remove("new")
        expected = [("create/object", {"name": "Test", "type": "22", "parent_token": "root"}),
                    ("create/folder", {"name": "Folder", "parent_token": "root"}),
                    ("rename", {"token": "new", "name": "Changed"}), ("remove", {"token": "new"})]
        for call, (path, fields) in zip(self.request.call_args_list[2:], expected):
            self.assertEqual(call.args, ("POST", ORIGIN + "/space/api/explorer/v2/" + path + "/"))
            self.assertEqual(call.kwargs["data"], fields)

    def test_errors(self):
        self.request.side_effect = [response(code=9), response(status=403), requests.Timeout()]
        for message in ("code=9", "HTTP 403", "Timeout"):
            with self.assertRaisesRegex(RuntimeError, message):
                self.client.list_starred()


if __name__ == "__main__":
    unittest.main()
