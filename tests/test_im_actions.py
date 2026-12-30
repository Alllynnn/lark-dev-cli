"""Offline wire-format and normalization tests using synthetic fixtures."""
import base64
import itertools
import json
import unittest
from unittest.mock import Mock, patch

from google.protobuf.json_format import ParseDict

from larkx.im import LarkIMActions
from larkx.im.richtext import (
    build_post_content, build_text_with_mentions, has_rich_markdown,
    parse_mention_spec, populate_richtext,
)
from larkx.proto import gateway, proto_pb2 as P

Element = gateway.resolve_type("entities.RichTextElement")
URL = "https://example.invalid/test"


def encoded(msg):
    return base64.b64encode(msg.SerializeToString()).decode("ascii")


class RichTextTests(unittest.TestCase):
    def render(self, source, **kwargs):
        content = P.PutMessageRequest().content
        text = build_post_content(content, source, cid_fn=itertools.count().__next__, **kwargs)
        rich = P.RichText.FromString(content.richText.SerializeToString())
        self.assertEqual(text, rich.innerText)
        self.check_tree(rich)
        return rich

    def check_tree(self, rich):
        nodes = rich.elements.dictionary
        seen = set()
        pending = list(rich.elementIds)
        while pending:
            key = pending.pop()
            self.assertIn(key, nodes)
            self.assertNotIn(key, seen)
            seen.add(key)
            self.assertTrue(nodes[key].HasField("property"))
            pending.extend(nodes[key].childIds)
        self.assertEqual(seen, set(nodes))

    @staticmethod
    def tags(rich):
        return [rich.elements.dictionary[key].tag for key in rich.elementIds]

    def test_detection(self):
        for source in ["# a", "- a", "* b", "1. x", "> q", "---", "***", "**x**", "*x*",
                       "~~x~~", "`a`", "[x](" + URL + ")", "a|b\n---|---", "~~~go", "```"]:
            self.assertTrue(has_rich_markdown(source), source)
        self.assertFalse(has_rich_markdown("3 * 2"))
        self.assertTrue(has_rich_markdown("body", "title"))

    def test_headings_and_inline(self):
        rich = self.render("# a\n## b\n### c\n#### d\n##### e\n###### f\n"
                           "**b** *i* ~~s~~ `code` [link](" + URL + ")")
        self.assertEqual(self.tags(rich), [23, 24, 25, 25, 25, 25, 3])
        nodes = rich.elements.dictionary
        styles = {P.TextProperty.FromString(n.property).content: dict(n.style)
                  for n in nodes.values() if n.tag == 1 and n.style}
        self.assertEqual(styles["b"], {"fontWeight": "bold"})
        self.assertEqual(styles["i"], {"fontStyle": "italic"})
        self.assertEqual(styles["s"], {"textDecoration": "lineThrough"})
        code = next(n for n in nodes.values() if n.tag == 30)
        self.assertEqual(nodes[code.childIds[0]].tag, 1)
        self.assertEqual(len(rich.anchorIds), 1)
        link = nodes[rich.anchorIds[0]]
        self.assertEqual(link.tag, 6)
        prop = Element.AnchorProperty.FromString(link.property)
        self.assertEqual((prop.href, prop.content, prop.textContent), (URL, "link", "link"))
        self.assertTrue(rich.innerText.endswith("b i s code link"))

    def test_code_block_languages_and_lines(self):
        for lang, number in {"python": 50, "bash": 6, "js": 32, "ts": 64, "json": 30,
                             "yaml": 68, "go": 23, "rust": 53, "sql": 56, "html": 26,
                             "css": 12, "markdown": 40, "other": 0}.items():
            fence = "~~~" if number % 2 else "```"
            rich = self.render(f"{fence}{lang}\n  **literal**\n\nx\n{fence}")
            self.assertEqual(self.tags(rich), [37])
            node = rich.elements.dictionary[rich.elementIds[0]]
            self.assertFalse(node.childIds)
            prop = Element.CodeBlockV2Property.FromString(node.property)
            self.assertEqual(prop.language, number)
            self.assertTrue(prop.HasField("wordWrap") and prop.HasField("version"))
            self.assertEqual((prop.wordWrap, prop.version), (False, 0))
            self.assertEqual([(x.contents[0].content, x.contents[0].type) for x in prop.contents],
                             [("  **literal**", 0), ("", 0), ("x", 0)])

    def test_blocks(self):
        rich = self.render("- a\n* b\n1. a\n2. b\n4. c\n\n5. d\n> q\n> r\n---\n***\n"
                           "| a | b |\n| :--- | ---: |\n| x | y |\n| z | w |")
        self.assertEqual(self.tags(rich), [26, 27, 3, 3, 29, 32, 32, 26])
        for key in rich.elementIds:
            node = rich.elements.dictionary[key]
            if node.tag in (26, 27, 29):
                self.assertEqual([rich.elements.dictionary[c].tag for c in node.childIds],
                                 [3, 3] if node.tag == 29 else [28, 28])
        self.assertIn("4. c\n5. d", rich.innerText)
        self.assertIn("a: x · b: y", rich.innerText)

    def test_mentions(self):
        target = parse_mention_spec(" 7 : @Member ")
        self.assertEqual(target, {"user_id": "7", "name": "Member"})
        self.assertEqual(parse_mention_spec("8"), {"user_id": "8", "name": "8"})
        for spec in ("", " :x", "a b"):
            with self.assertRaises(ValueError):
                parse_mention_spec(spec)
        rich = self.render("@Member hello", mentions=[target], at_all=True)
        props = [P.AtProperty.FromString(rich.elements.dictionary[k].property) for k in rich.atIds]
        self.assertEqual([(p.userId, p.content) for p in props], [("all", "@所有人"), ("7", "@Member")])
        self.assertEqual(rich.innerText.count("@Member"), 1)
        content = P.PutMessageRequest().content
        value = build_text_with_mentions(content, "@All @Member **literal**", mentions=[target],
                                         at_all=True, locale="en_US")
        self.assertEqual(value, "@All @Member **literal**")
        self.assertEqual(self.tags(content.richText), [5, 5, 1])
        self.check_tree(content.richText)
        self.assertEqual(build_text_with_mentions(content, "@Members", mentions=[target]),
                         "@Member @Members")
        self.assertEqual(len(content.richText.atIds), 1)

    def test_edit_and_send_round_trip(self):
        for cls in (P.PutMessageRequest, gateway.resolve_type("messages.PutMessageRequest"),
                    gateway.resolve_type("messages.EditMessageRequest")):
            req = cls()
            build_post_content(req.content, "# title\n~~~js\nx\n~~~", title="subject")
            content = type(req.content).FromString(req.content.SerializeToString())
            self.assertEqual(content.title, "subject")
            self.assertEqual(self.tags(content.richText), [23, 37])
            self.check_tree(content.richText)
            self.assertEqual(populate_richtext(content.richText, "replacement"), "replacement")
            self.check_tree(content.richText)


class ActionTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.client.auth.region.locale = "en_US"
        self.actions = LarkIMActions(self.client)
        self.calls = []
        self.responses = []
        self.client.api.side_effect = self.api
        self.client._gateway_post.side_effect = self.post

    def response(self, cls):
        return ParseDict(self.responses.pop(0) if self.responses else {}, cls()).SerializeToString()

    def api(self, name, data):
        _, req, resp = gateway.resolve_cmd(name)
        # Strict parsing catches misspelled fields silently ignored by client.api.
        wire = ParseDict(data, req()).SerializeToString()
        self.assertTrue(req.FromString(wire).IsInitialized())
        self.calls.append((name, data))
        return gateway.response_to_dict(resp, self.response(resp))

    def post(self, packet):
        self.assertTrue(packet.cid)
        self.assertEqual(packet.payloadType, 1)
        name = {900010: "messages.EditMessageRequest", 11021: "usearch.UniversalSearchRequest"}[packet.cmd]
        _, req, resp = gateway.resolve_cmd(name)
        msg = req.FromString(packet.payload)
        self.assertTrue(msg.IsInitialized())
        self.calls.append((name, msg))
        return P.Packet(cmd=packet.cmd, payload=self.response(resp)).SerializeToString()

    def check(self, name, data, result):
        self.assertEqual(self.calls.pop(0), (name, data))
        json.dumps(result)
        return result

    def tearDown(self):
        self.assertFalse(self.calls)
        self.assertFalse(self.responses)

    def test_reactions(self):
        data = {"messageId": "1", "reactionType": "OK"}
        self.check("reactions.PutReactionRequest", data, self.actions.react("1", "OK"))
        self.check("reactions.DeleteReactionRequest", data, self.actions.unreact("1", "OK"))
        self.responses = [{"messageReactions": [{"messageId": "1", "reactions": [
            {"type": "OK", "count": 2, "chatterIds": ["3"]}]}]}]
        result = self.check("reactions.PullReactionsRequest", {
            "messageIds": ["1"], "fetchUsers": True, "fetchChatters": True}, self.actions.list_reactions("1"))
        self.assertEqual(result["reactions"], [{"emoji_type": "OK", "count": 2, "user_ids": ["3"]}])
        self.assertIn("messageReactions", result["raw"])

    def test_edit(self):
        for text, kwargs, kind in [("hello", {}, 4), ("# title", {}, 2), ("body", {"title": "T"}, 2),
                                   ("body", {"markdown": True}, 2)]:
            self.responses = [{"message": {"id": "1", "content": "YWJj"}}]
            result = self.actions.edit_message("1", text, **kwargs)
            self.assertEqual(result["message"]["content"], "YWJj")
            name, req = self.calls.pop()
            self.assertEqual(name, "messages.EditMessageRequest")
            self.assertEqual((req.msgId, req.type, req.content.title), (1, kind, kwargs.get("title", "")))
            self.assertTrue(req.cid)
            self.assertEqual(req.content.richText.innerText, text.lstrip("# "))
            self.assertTrue(all(n.HasField("property") for n in req.content.richText.elements.dictionary.values()))
        self.client.api.assert_not_called()

    @patch("larkx.im.actions.generate_request_cid", side_effect=["c1", "c2"])
    def test_recall_forward(self, _cid):
        self.check("messages.DeleteMessageRequest", {"id": "1"}, self.actions.recall_message("1"))
        self.check("messages.PutMergeForwardMessageRequest", {
            "messageIds": ["1", "2"], "toChatIds": ["3", "4"], "type": 1,
            "cids": {"3": "c1", "4": "c2"}, "locale": "en_US"},
            self.actions.merge_forward(["1", "2"], ["3", "4"]))

    def test_read_state(self):
        self.responses = [{"readStates": {"1": {"readCount": 4, "unreadCount": 1,
                                                 "readUserIds": ["3"], "unreadUserIds": ["4"]}}}]
        result = self.check("messages.PullMessageReadStateRequest", {
            "pairs": [{"chatId": "2", "messageId": "1"}], "needUsers": True},
            self.actions.get_read_state("2", "1"))
        self.assertEqual((result["read_count"], result["unread_count"]), (4, 1))
        self.assertEqual((result["read_user_ids"], result["unread_user_ids"]), (["3"], ["4"]))

    def test_urgent(self):
        for kind, selection, recipients, expected in [
            ("app", None, [], (1, 2)), ("sms", None, ["3"], (2, 1)), ("phone", "all", [], (3, 3))
        ]:
            self.check("urgent.PutUrgentRequest", {"messageId": "1", "chatId": "2",
                       "chatterIds": recipients, "urgentType": expected[0], "selectType": expected[1],
                       "urgentMessage": "test"}, self.actions.send_urgent(
                           "2", "1", chatter_ids=recipients, urgent_type=kind,
                           select_type=selection, urgent_message="test"))
        self.check("urgent.PullUrgentsAckStatusRequest", {"messageIds": ["1"]},
                   self.actions.get_urgent_status(["1"]))
        self.check("urgent.ConfirmUrgentAckByIdRequest", {"urgentAckId": "5"}, self.actions.ack_urgent("5"))

    def test_pins(self):
        pin = {"id": 3, "type": 1, "messagePinData": {"messageId": 1}, "chatterId": 5, "createTime": 8}
        self.responses = [{"pins": [pin, {"id": 4, "urlPinData": {"url": URL}}],
                           "topPins": [pin], "nextPageToken": "next"}, {"pins": [pin]}]
        result = self.check("chat_pin.PullUniversalChatPinsRequest", {
            "chatId": 2, "count": 5, "pageToken": "cursor", "getTopPins": True},
            self.actions.list_pins("2", count=5, page_token="cursor"))
        self.assertEqual(len(result["pins"]), 2)
        self.assertEqual(result["pins"][0], {"pin_id": "3", "msg_id": "1", "type": 1,
                         "is_top": True, "chatter_id": "5", "create_time": 8})
        self.assertEqual(result["pins"][1]["url"], URL)
        result = self.check("chat_pin.CreateMessageChatPinRequest", {
            "chatId": 2, "messageId": 1, "replaceOldestPin": True},
            self.actions.pin_message("2", "1", replace_oldest=True))
        self.assertEqual(result["pin_id"], 3)
        self.check("chat_pin.DeleteUniversalChatPinRequest", {"chatId": 2, "pinId": 3},
                   self.actions.unpin("2", "3"))

    def test_thread(self):
        content = encoded(P.TextContent(text="body"))
        self.responses = [{"messages": {"1": {"chatId": "2", "threadId": "3", "rootId": "4",
                                               "type": 4, "content": content, "replyCount": "2"}}},
                          {"messages": {"5": {"threadPosition": 2, "type": 4, "content": content},
                                        "6": {"threadPosition": 1, "type": 4, "content": content}}}]
        result = self.actions.get_thread("1", start=0, count=2)
        self.check("messages.PullMessagesByIdsRequest", {"messageIds": ["1"]}, result)
        self.check("thread.PullThreadMessagesByPositionsRequest", {"threadId": "3", "downPositions": [1, 2],
                   "direction": 2, "channelId": "2", "channelType": 1}, result)
        self.assertEqual(result["root"]["content"], "body")
        self.assertEqual(result["root"]["reply_count"], 2)
        self.assertEqual([m["msg_id"] for m in result["messages"]], ["6", "5"])
        self.assertEqual(result["messages"][0]["content"], "body")

    def test_missing_root(self):
        result = self.actions.get_thread("1", start=3, count=1)
        self.check("messages.PullMessagesByIdsRequest", {"messageIds": ["1"]}, result)
        self.check("thread.PullThreadMessagesByPositionsRequest", {"threadId": "1", "downPositions": [3],
                   "direction": 2}, result)
        self.check("thread.PullThreadMessagesByPositionsRequest", {"threadId": "1", "positions": [3]}, result)
        self.assertIsNone(result["root"])

    def test_search(self):
        self.responses = [{"header": {"hasMore": True, "paginationToken": "next"}, "results": [
            {"titleHighlighted": "title", "summaryHighlighted": "match", "resultMeta": {"messageMeta": {
                "id": "1", "fromId": "3", "chatId": "2", "createTime": 7, "position": 8, "threadId": "4"}}}]}]
        result = self.actions.search_messages("term", chat_id="2", creator_id="3", limit=7,
                                              pagination_token="page")
        name, req = self.calls.pop()
        self.assertEqual(name, "usearch.UniversalSearchRequest")
        h = req.header
        self.assertTrue(h.searchSession)
        self.assertEqual((h.sessionSeqId, h.query, h.pageSize, h.locale, h.paginationToken),
                         (1, "term", 7, "en_US", "page"))
        context = h.searchContext
        self.assertEqual((context.tagName, context.sourceKey), ("MESSAGE_SEARCH", "messenger"))
        self.assertTrue(context.commonFilter.includeOuterTenant)
        entity, = context.entityItems
        self.assertEqual(entity.type, 5)
        self.assertEqual(list(entity.filter.messageFilter.chatIds), ["2"])
        self.assertEqual(list(entity.filter.messageFilter.creatorIds), ["3"])
        self.assertEqual(result, {"has_more": True, "pagination_token": "next", "results": [{
            "msg_id": "1", "from_id": "3", "chat_id": "2", "create_time": 7, "position": 8,
            "thread_id": "4", "title": "title", "summary": "match"}]})

    @patch("larkx.im.actions.generate_request_cid", return_value="cid")
    def test_groups(self, _cid):
        self.responses = [{"chat": {"id": "2"}}, {"chatters": {"3": {"name": "Member",
                           "enUsName": "Test", "type": 1}}, "nextCursor": 7}]
        result = self.check("chats.PutChatRequest", {"type": 2, "groupName": "group",
            "groupDesc": "test", "chatterIds": ["3"], "chatMode": 2, "isPublic": True, "cid": "cid"},
            self.actions.create_group("group", desc="test", member_ids=["3"], thread_mode=True, is_public=True))
        self.assertEqual(result["chat_id"], "2")
        result = self.check("chats.PullChatChattersRequest", {"chatId": "2", "needChatters": True,
                            "cursor": 4, "limit": 9}, self.actions.list_members("2", cursor=4, limit=9))
        self.assertEqual(result, {"members": [{"user_id": "3", "name": "Member", "en_name": "Test",
                                               "type": 1}], "next_cursor": 7})
        data = {"chatId": "2", "chatterIds": ["3"]}
        self.check("chats.PutChatChatterRequest", data, self.actions.add_members("2", ["3"]))
        self.check("chats.DeleteChatChatterRequest", data, self.actions.remove_members("2", ["3"]))
        self.check("chats.PatchGroupChatRequest", {"chatId": 2, "name": "new", "description": "",
                   "announcement": "test", "updateFields": [1, 3, 4]},
                   self.actions.update_group("2", name="new", desc="", announcement="test"))
        self.check("chats.PatchGroupChatRequest", {"chatId": 2, "description": "", "updateFields": [3]},
                   self.actions.update_group("2", desc=""))

    def test_tabs(self):
        tab = {"name": "link", "tabType": 7, "payloadJson": json.dumps({"url": URL})}
        self.responses = [{"chatTabs": [{"id": 5, **tab}]}, {"addTabId": 5}]
        result = self.check("chats.PullChatTabsRequest", {"chatId": 2}, self.actions.list_tabs("2"))
        self.assertEqual(result["tabs"], [{"id": "5", "name": "link", "type": 7, "url": URL}])
        result = self.check("chats.CreateChatTabRequest", {"chatId": 2, "chatTab": tab},
                            self.actions.add_url_tab("2", "link", URL))
        self.assertEqual(result["tab_id"], 5)
        self.check("chats.DeleteChatTabRequest", {"chatId": 2, "chatTabId": 5}, self.actions.delete_tab("2", "5"))

    def test_inbox_and_mute(self):
        self.responses = [{"cards": [{"id": "2", "type": 1, "updateTime": 6}, {"id": "3"}],
                           "chats": {"2": {"name": "group", "type": 2, "newMessageCount": 4,
                                          "lastMessageId": "1", "isRemind": False}},
                           "messages": {"1": {"type": 4, "content": encoded(P.TextContent(text="test"))}}}]
        result = self.check("feed.PullFeedCardsRequest", {"type": 1, "pullType": 1, "count": 30,
                            "withMessageEntity": True}, self.actions.list_inbox(unread_only=True))
        self.assertEqual(result["items"], [{"chat_id": "2", "type": 1, "name": "group", "chat_type": 2,
                         "unread_count": 4, "is_muted": True, "last_msg_id": "1",
                         "last_msg_preview": "test", "update_time": 6}])
        self.check("feed.PullFeedCardsRequest", {"type": 2, "pullType": 1, "count": 5,
                   "withMessageEntity": True}, self.actions.list_inbox(count=5, feed_type="done"))
        for mute in (True, False):
            self.check("feed.BatchMuteFeedCardsRequest", {"feedCards": [{"id": "2", "type": 1}],
                       "unmute": not mute, "isMuteAtAll": mute, "muteType": [1, 2] if mute else [1]},
                       self.actions.set_chat_mute("2", mute=mute, mute_at_all=mute))

    def test_favorites(self):
        msg = gateway.resolve_type("entities.Message")(id="1", type=4, chatId="2",
                                                       content=P.TextContent(text="test").SerializeToString())
        self.responses = [{"favs": [{"id": 3, "type": 1, "content": encoded(msg), "createTime": 7},
                                    {"id": 4, "type": 1, "content": "/w=="}], "hasMore": True}]
        result = self.check("favorite.PullAllFavoritesRequest", {"lastId": 8, "count": 9},
                            self.actions.list_favorites(count=9, last_id=8))
        self.assertTrue(result["has_more"])
        self.assertEqual(result["items"][0], {"id": "3", "type": 1, "msg_id": "1", "chat_id": "2",
                                              "preview": "test", "create_time": 7})
        self.assertEqual(result["items"][1]["preview"], "")
        self.check("favorite.PutFavoriteRequest", {"favs": [{"id": 1, "type": 1, "chatId": 2}]},
                   self.actions.add_favorite("2", "1"))
        self.check("favorite.DeleteFavoriteRequest", {"ids": [3, 4]}, self.actions.remove_favorite(["3", "4"]))

    @patch("larkx.im.actions.time.time", return_value=100)
    def test_statuses(self, _time):
        statuses = {"customStatuses": [
            {"id": 1, "effectiveInterval": {"startTime": 100, "endTime": 120}},
            {"id": 2, "effectiveInterval": {"startTime": 80, "endTime": 100}},
            {"id": 3, "effectiveInterval": {"startTime": 80, "endTime": 99}}, {"id": 4}]}
        self.responses = [statuses, {"customStatus": {"id": 5}}]
        pull = "im_settings.PullUserCustomStatusesRequest"
        update = "im_settings.UpdateUserCustomStatusRequest"
        result = self.check(pull, {"version": 0}, self.actions.list_statuses())
        self.assertEqual([s["active"] for s in result["statuses"]], [True, True, False, False])
        result = self.check("im_settings.CreateUserCustomStatusRequest", {"title": "busy",
                            "iconKey": "GeneralInMeetingBusy", "isNotDisturbMode": True},
                            self.actions.create_status("busy", dnd=True))
        self.assertEqual(result["status_id"], 5)
        for dnd in (False, None):
            item = {"id": 5, "effectiveInterval": {"startTime": 100, "endTime": 220, "isShowEndTime": True},
                    "fields": [4]}
            if dnd is not None:
                item.update(fields=[4, 3], isNotDisturbMode=False)
            self.check(update, {"updateStatuses": [item]},
                       self.actions.activate_status("5", duration_minutes=2, dnd=dnd))
        self.responses = [statuses]
        result = self.actions.clear_status()
        self.check(pull, {"version": 0}, result)
        clear = {"fields": [4], "effectiveInterval": {"startTime": 0, "endTime": 0}}
        self.check(update, {"updateStatuses": [{"id": i, **clear} for i in (1, 2)]}, result)
        self.assertEqual(result["cleared_ids"], ["1", "2"])
        self.check(update, {"updateStatuses": [{"id": 5, **clear}]}, self.actions.clear_status("5"))
        self.assertEqual(self.check(pull, {"version": 0}, self.actions.clear_status()), {"cleared_ids": []})
        self.check("im_settings.DeleteUserCustomStatusesRequest", {"customStatusId": [5]},
                   self.actions.delete_status("5"))

    def test_unfiltered_search_error(self):
        self.responses = [{"header": {"errorCode": 1, "errorMessage": "failed"}}]
        with self.assertRaisesRegex(RuntimeError, "failed"):
            self.actions.search_messages("test", locale="zh_CN")
        _, req = self.calls.pop()
        self.assertEqual(req.header.locale, "zh_CN")
        self.assertFalse(req.header.HasField("paginationToken"))
        item, = req.header.searchContext.entityItems
        self.assertTrue(item.filter.HasField("messageFilter"))
        self.assertFalse(item.filter.messageFilter.ListFields())

    def test_edit_gateway_failure(self):
        self.client._gateway_post.side_effect = None
        self.client._gateway_post.return_value = P.Packet(status=403).SerializeToString()
        with self.assertRaisesRegex(RuntimeError, "403"):
            self.actions.edit_message("1", "body")
        self.client._gateway_post.assert_called_once()

    def test_validation_before_dispatch(self):
        a = self.actions
        for action in (lambda: a.update_group("2"), lambda: a.send_urgent("2", "1", urgent_type="bad"),
                       lambda: a.send_urgent("2", "1", select_type="bad"),
                       lambda: a.send_urgent("2", "1", select_type="some"),
                       lambda: a.list_inbox(feed_type="bad"), lambda: a.search_messages("x", limit=0),
                       lambda: a.get_thread("1", count=0), lambda: a.activate_status("1", duration_minutes=0)):
            with self.assertRaises(ValueError):
                action()
        self.client.api.assert_not_called()
        self.client._gateway_post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
