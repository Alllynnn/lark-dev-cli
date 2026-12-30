"""Instant messaging RPCs and JSON-safe views of gateway responses."""
from __future__ import annotations

import base64
import json
import time

from ..proto import decoders, gateway, proto_pb2 as P
from ..proto.ids import generate_long_request_id, generate_request_cid
from .richtext import build_post_content, build_text_with_mentions, has_rich_markdown


def _json_safe(value):
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    return value


def _send_proto(client, req_name, req_msg):
    # Named client.api calls rebuild the request from JSON and ignore raw bytes.
    cmd, _, response = gateway.resolve_cmd(req_name)
    packet = gateway.build_packet(cmd, generate_long_request_id(), req_msg=req_msg)
    reply = P.Packet.FromString(client._gateway_post(packet))
    if reply.status not in (0, 200):
        raise RuntimeError(f"{req_name} failed with gateway status {reply.status}")
    return _json_safe(gateway.response_to_dict(response, reply.payload))


def _ids(values):
    return [str(v) for v in values]


def _message(mid, msg):
    kind = msg.get("type", 0)
    text, _ = decoders.decode_message_content(kind, msg.get("content", b""))
    return {
        "msg_id": str(msg.get("id") or mid), "msg_type": kind, "content": text,
        "chat_id": msg.get("chatId") or msg.get("channelId", ""),
        "from_id": msg.get("fromId", ""), "thread_id": msg.get("threadId", ""),
        "root_id": msg.get("rootId", ""), "parent_id": msg.get("parentId", ""),
        "thread_position": msg.get("threadPosition", 0), "position": msg.get("position", 0),
        "create_time": msg.get("createTime", 0), "reply_count": int(msg.get("replyCount") or 0),
    }


class LarkIMActions:
    def __init__(self, client):
        self.client = client

    def _call(self, rpc_name, **data):
        return _json_safe(self.client.api(rpc_name, data) or {})

    def react(self, msg_id: str, emoji_type: str) -> dict:
        return self._call("reactions.PutReactionRequest", messageId=str(msg_id), reactionType=emoji_type)

    def unreact(self, msg_id: str, emoji_type: str) -> dict:
        return self._call("reactions.DeleteReactionRequest", messageId=str(msg_id), reactionType=emoji_type)

    def list_reactions(self, msg_id: str) -> dict:
        raw = self._call("reactions.PullReactionsRequest", messageIds=[str(msg_id)],
                         fetchUsers=True, fetchChatters=True)
        reactions = []
        for group in raw.get("messageReactions", []):
            if group.get("messageId", str(msg_id)) != str(msg_id):
                continue
            for reaction in group.get("reactions", []):
                users = reaction.get("userIds") or reaction.get("chatterIds", [])
                count = reaction.get("count", len(users))
                if count <= 0 and not users:
                    continue
                reactions.append({"emoji_type": reaction.get("type", ""),
                                  "count": count, "user_ids": users})
        return {"reactions": reactions, "raw": raw}

    def edit_message(self, msg_id: str, text: str, *, title: str | None = None,
                     markdown: bool = False) -> dict:
        name = "messages.EditMessageRequest"
        post = markdown or has_rich_markdown(text, title)
        req = gateway.resolve_type(name)(msgId=int(msg_id), cid=generate_request_cid(),
                                         type=2 if post else 4)
        if post:
            build_post_content(req.content, text, title=title)
        else:
            build_text_with_mentions(req.content, text)
        return _send_proto(self.client, name, req)

    def recall_message(self, msg_id: str) -> dict:
        return self._call("messages.DeleteMessageRequest", id=str(msg_id))

    def merge_forward(self, message_ids: list[str], to_chat_ids: list[str], *,
                      locale: str | None = None) -> dict:
        targets = _ids(to_chat_ids)
        return self._call("messages.PutMergeForwardMessageRequest", messageIds=_ids(message_ids),
                          toChatIds=targets, type=1, cids={t: generate_request_cid() for t in targets},
                          locale=locale or self.client.auth.region.locale)

    def get_read_state(self, chat_id: str, msg_id: str, *, need_users: bool = True) -> dict:
        raw = self._call("messages.PullMessageReadStateRequest", needUsers=need_users,
                         pairs=[{"chatId": str(chat_id), "messageId": str(msg_id)}])
        states = raw.get("readStates", {})
        state = states.get(str(msg_id)) or next(iter(states.values()), {})
        read, unread = state.get("readUserIds", []), state.get("unreadUserIds", [])
        return {"chat_id": str(chat_id), "msg_id": str(msg_id), "raw": raw,
                "read_count": state.get("readCount", len(read)),
                "unread_count": state.get("unreadCount", len(unread)),
                "read_user_ids": read, "unread_user_ids": unread}

    def send_urgent(self, chat_id: str, msg_id: str, *, chatter_ids: list[str] | None = None,
                    urgent_type: str = "app", select_type: str | None = None,
                    urgent_message: str | None = None) -> dict:
        types = {"app": 1, "sms": 2, "phone": 3}
        selections = {"some": 1, "unread": 2, "all": 3}
        if select_type is None:
            select_type = "some" if chatter_ids else "unread"
        if urgent_type not in types or select_type not in selections:
            raise ValueError("Unknown urgent type or recipient selection")
        if select_type == "some" and not chatter_ids:
            raise ValueError("Selecting specific recipients requires chatter_ids")
        data = {"chatId": str(chat_id), "messageId": str(msg_id), "urgentType": types[urgent_type],
                "selectType": selections[select_type], "chatterIds": _ids(chatter_ids or [])}
        if urgent_message is not None:
            data["urgentMessage"] = urgent_message
        return self._call("urgent.PutUrgentRequest", **data)

    def get_urgent_status(self, msg_ids: list[str]) -> dict:
        return self._call("urgent.PullUrgentsAckStatusRequest", messageIds=_ids(msg_ids))

    def ack_urgent(self, urgent_id: str) -> dict:
        return self._call("urgent.ConfirmUrgentAckByIdRequest", urgentAckId=str(urgent_id))

    def list_pins(self, chat_id: str, *, count: int = 50, page_token: str = "",
                  get_top_pins: bool = True) -> dict:
        raw = self._call("chat_pin.PullUniversalChatPinsRequest", chatId=int(chat_id),
                         count=count, pageToken=page_token, getTopPins=get_top_pins)
        pins = {}
        for key in ("topPins", "pins"):
            for pin in raw.get(key, []):
                pid = str(pin["id"])
                if pid in pins:
                    continue
                item = {"pin_id": pid, "type": pin.get("type"),
                        "create_time": pin.get("createTime", 0),
                        "chatter_id": str(pin.get("chatterId", "")),
                        "is_top": key == "topPins" or pin.get("isTop", False)}
                if "messagePinData" in pin:
                    item["msg_id"] = str(pin["messagePinData"].get("messageId", ""))
                if "urlPinData" in pin:
                    item["url"] = pin["urlPinData"].get("url", "")
                pins[pid] = item
        return {"pins": list(pins.values()), "next_page_token": raw.get("nextPageToken", "")}

    def pin_message(self, chat_id: str, msg_id: str, *, replace_oldest: bool = False) -> dict:
        raw = self._call("chat_pin.CreateMessageChatPinRequest", chatId=int(chat_id),
                         messageId=int(msg_id), replaceOldestPin=replace_oldest)
        pid = next((p["id"] for p in raw.get("pins", [])
                    if p.get("messagePinData", {}).get("messageId") == int(msg_id)), None)
        return {"pin_id": pid, "raw": raw}

    def unpin(self, chat_id: str, pin_id: str) -> dict:
        return self._call("chat_pin.DeleteUniversalChatPinRequest", chatId=int(chat_id), pinId=int(pin_id))

    def get_thread(self, root_msg_id: str, *, count: int = 50, start: int = 1) -> dict:
        if count < 1:
            raise ValueError("count must be positive")
        mid = str(root_msg_id)
        raw = self.client.api("messages.PullMessagesByIdsRequest", {"messageIds": [mid]})
        root = raw.get("messages", {}).get(mid, {})
        thread_id = root.get("threadId") or root.get("rootId") or mid
        start = max(1, start)
        positions = list(range(start, start + count))
        data = {"threadId": str(thread_id), "downPositions": positions, "direction": 2}
        chat = root.get("chatId") or root.get("channelId")
        if chat:
            data.update(channelId=str(chat), channelType=1)
        result = self.client.api("thread.PullThreadMessagesByPositionsRequest", data)
        if not (result or {}).get("messages"):
            fallback = dict(data)
            fallback.pop("downPositions", None)
            fallback.pop("direction", None)
            fallback["positions"] = positions
            fb_res = self.client.api("thread.PullThreadMessagesByPositionsRequest", fallback)
            if (fb_res or {}).get("messages"):
                result = fb_res
        messages = [_message(k, m) for k, m in result.get("messages", {}).items()]
        messages.sort(key=lambda m: (m["thread_position"] or m["position"], m["create_time"]))
        return {"thread_id": str(thread_id), "root": _message(mid, root) if root else None,
                "messages": messages, "has_more": result.get("hasMore", False),
                "next_position": result.get("nextPosition")}

    def search_messages(self, query: str, *, chat_id: str | None = None,
                        creator_id: str | None = None, limit: int = 20,
                        pagination_token: str = "", locale: str | None = None) -> dict:
        if limit < 1:
            raise ValueError("limit must be positive")
        name = "usearch.UniversalSearchRequest"
        req = gateway.resolve_type(name)()
        header = req.header
        header.searchSession = generate_request_cid()
        header.sessionSeqId = 1
        header.query = query
        header.pageSize = limit
        header.locale = locale or self.client.auth.region.locale
        if pagination_token:
            header.paginationToken = pagination_token
        context = header.searchContext
        context.tagName = "MESSAGE_SEARCH"
        context.sourceKey = "messenger"
        context.commonFilter.includeOuterTenant = True
        filters = context.entityItems.add(type=5).filter.messageFilter
        filters.SetInParent()
        if chat_id:
            filters.chatIds.append(str(chat_id))
        if creator_id:
            filters.creatorIds.append(str(creator_id))
        response = _send_proto(self.client, name, req)
        info = response.get("header", {})
        if info.get("errorCode"):
            raise RuntimeError(info.get("errorMessage") or f"Search error {info['errorCode']}")
        results = []
        for hit in response.get("results", []):
            meta = hit.get("resultMeta", {}).get("messageMeta", {})
            results.append({
                "msg_id": meta.get("id") or hit.get("id", ""), "chat_id": meta.get("chatId", ""),
                "from_id": meta.get("fromId", ""), "create_time": meta.get("createTime", 0),
                "position": meta.get("position", 0), "thread_id": meta.get("threadId", ""),
                "title": hit.get("titleHighlighted", ""), "summary": hit.get("summaryHighlighted", ""),
            })
        return {"results": results, "has_more": info.get("hasMore", False),
                "pagination_token": info.get("paginationToken", "")}

    def create_group(self, name: str, *, member_ids: list[str] | None = None, desc: str = "",
                     thread_mode: bool = False, is_public: bool = False) -> dict:
        raw = self._call("chats.PutChatRequest", type=2, groupName=name, groupDesc=desc,
                         chatterIds=_ids(member_ids or []), chatMode=2 if thread_mode else 1,
                         isPublic=is_public, cid=generate_request_cid())
        return {"chat_id": raw.get("chat", {}).get("id"), "raw": raw}

    def list_members(self, chat_id: str, *, limit: int = 50, cursor: int = 0) -> dict:
        params = {"chatId": str(chat_id), "needChatters": True, "limit": limit}
        if cursor:
            params["cursor"] = cursor
        raw = self._call("chats.PullChatChattersRequest", **params)
        members = [{"user_id": user.get("id") or uid, "name": user.get("name", ""),
                    "en_name": user.get("enUsName", ""), "type": user.get("type")}
                   for uid, user in raw.get("chatters", {}).items()]
        return {"members": members, "next_cursor": raw.get("nextCursor", 0)}

    def add_members(self, chat_id: str, member_ids: list[str]) -> dict:
        return self._call("chats.PutChatChatterRequest", chatId=str(chat_id), chatterIds=_ids(member_ids))

    def remove_members(self, chat_id: str, member_ids: list[str]) -> dict:
        return self._call("chats.DeleteChatChatterRequest", chatId=str(chat_id), chatterIds=_ids(member_ids))

    def update_group(self, chat_id: str, *, name: str | None = None, desc: str | None = None,
                     announcement: str | None = None) -> dict:
        fields = []
        data = {}
        for number, key, value in ((1, "name", name), (3, "description", desc),
                                   (4, "announcement", announcement)):
            if value is not None:
                fields.append(number)
                data[key] = value
        if not fields:
            raise ValueError("Provide a name, description or announcement")
        return self._call("chats.PatchGroupChatRequest", chatId=int(chat_id), updateFields=fields, **data)

    def list_tabs(self, chat_id: str) -> dict:
        raw = self._call("chats.PullChatTabsRequest", chatId=int(chat_id))
        tabs = []
        for tab in raw.get("chatTabs", []):
            try:
                payload = json.loads(tab.get("payloadJson") or "{}")
            except ValueError:
                payload = {}
            tabs.append({"id": str(tab["id"]), "type": tab.get("tabType"),
                         "name": tab.get("name", ""),
                         "url": payload.get("url") if isinstance(payload, dict) else None})
        return {"tabs": tabs}

    def add_url_tab(self, chat_id: str, name: str, url: str) -> dict:
        raw = self._call("chats.CreateChatTabRequest", chatId=int(chat_id),
                         chatTab={"name": name, "tabType": 7, "payloadJson": json.dumps({"url": url})})
        return {"tab_id": raw.get("addTabId"), "raw": raw}

    def delete_tab(self, chat_id: str, tab_id: str) -> dict:
        return self._call("chats.DeleteChatTabRequest", chatId=int(chat_id), chatTabId=int(tab_id))

    def list_inbox(self, *, count: int = 30, unread_only: bool = False,
                   feed_type: str = "inbox") -> dict:
        if feed_type not in ("inbox", "done"):
            raise ValueError("Expected inbox or done")
        raw = self.client.api("feed.PullFeedCardsRequest", {
            "type": 1 if feed_type == "inbox" else 2, "pullType": 1,
            "count": count, "withMessageEntity": True,
        })
        items = []
        for card in raw.get("cards", []):
            cid = str(card["id"])
            chat = {**raw.get("chats", {}).get(cid, {}), **raw.get("chatMutableInfos", {}).get(cid, {})}
            unread = chat.get("newMessageCount")
            if unread is None:
                unread = max(0, chat.get("lastMessagePositionBadgeCount", 0)
                             - chat.get("readPositionBadgeCount", 0))
            if unread_only and unread <= 0:
                continue
            mid = chat.get("lastVisibleMessageId") or chat.get("lastMessageId", "")
            msg = raw.get("messages", {}).get(mid)
            items.append({
                "chat_id": cid, "type": card.get("type"), "name": chat.get("name", ""),
                "chat_type": chat.get("type"), "unread_count": unread,
                "is_muted": not chat.get("isRemind", True), "last_msg_id": mid,
                "last_msg_preview": _message(mid, msg)["content"] if msg else "",
                "update_time": card.get("updateTime", chat.get("updateTime", 0)),
            })
        return {"items": items, "next_cursor": raw.get("nextCursor", 0)}

    def set_chat_mute(self, chat_id: str, *, mute: bool = True, mute_at_all: bool = False) -> dict:
        return self._call("feed.BatchMuteFeedCardsRequest", feedCards=[{"id": str(chat_id), "type": 1}],
                          unmute=not mute, isMuteAtAll=mute_at_all, muteType=[1, 2] if mute_at_all else [1])

    def list_favorites(self, *, count: int = 30, last_id: int = 0) -> dict:
        from google.protobuf.message import DecodeError

        raw = self.client.api("favorite.PullAllFavoritesRequest", {"lastId": int(last_id), "count": int(count)})
        items = []
        for fav in raw.get("favs", []):
            item = {"id": str(fav["id"]), "type": fav.get("type"),
                    "create_time": fav.get("createTime", 0), "preview": ""}
            # FavObject.content is opaque. Decode only recognizable single messages.
            if fav.get("type") == 1 and fav.get("content"):
                try:
                    msg = gateway.response_to_dict(gateway.resolve_type("entities.Message"), fav["content"])
                except DecodeError:
                    msg = {}
                if msg.get("id") and "content" in msg:
                    item.update(msg_id=msg["id"], chat_id=msg.get("chatId", ""),
                                preview=_message(msg["id"], msg)["content"])
            items.append(item)
        return {"items": items, "has_more": raw.get("hasMore", False)}

    def add_favorite(self, chat_id: str, msg_id: str) -> dict:
        return self._call("favorite.PutFavoriteRequest",
                          favs=[{"id": int(msg_id), "type": 1, "chatId": int(chat_id)}])

    def remove_favorite(self, fav_ids: list[str]) -> dict:
        return self._call("favorite.DeleteFavoriteRequest", ids=[int(x) for x in fav_ids])

    def list_statuses(self) -> dict:
        raw = self._call("im_settings.PullUserCustomStatusesRequest", version=0)
        now = int(time.time())
        statuses = []
        for status in raw.get("customStatuses", []):
            interval = status.get("effectiveInterval", {})
            start, end = interval.get("startTime", 0), interval.get("endTime", 0)
            open_ended = bool(interval.get("isOpenWithoutEndTime")) and start > 0 and end == 0 and start <= now
            statuses.append({**status, "start_time": start, "end_time": end,
                             "icon_key": status.get("iconKey", ""),
                             "is_dnd": status.get("isNotDisturbMode", False),
                             "active": open_ended or (start > 0 and start <= now <= end)})
        return {"statuses": statuses}

    def create_status(self, title: str, *, icon_key: str = "GeneralInMeetingBusy",
                      dnd: bool = False) -> dict:
        raw = self._call("im_settings.CreateUserCustomStatusRequest", title=title,
                         iconKey=icon_key, isNotDisturbMode=dnd)
        return {"status_id": raw.get("customStatus", {}).get("id"), "raw": raw}

    def activate_status(self, status_id: str, *, duration_minutes: int = 60,
                        dnd: bool | None = None) -> dict:
        if duration_minutes <= 0:
            raise ValueError("duration_minutes must be positive")
        now = int(time.time())
        update = {"id": int(status_id), "fields": [4], "effectiveInterval": {
            "startTime": now, "endTime": now + duration_minutes * 60, "isShowEndTime": True,
        }}
        if dnd is not None:
            update["fields"].append(3)
            update["isNotDisturbMode"] = dnd
        return self._call("im_settings.UpdateUserCustomStatusRequest", updateStatuses=[update])

    def clear_status(self, status_id: str | None = None) -> dict:
        ids = ([int(status_id)] if status_id is not None else
               [int(s["id"]) for s in self.list_statuses()["statuses"] if s["active"]])
        if not ids:
            return {"cleared_ids": []}
        updates = [{"id": sid, "effectiveInterval": {"startTime": 0, "endTime": 0},
                    "fields": [4]} for sid in ids]
        raw = self._call("im_settings.UpdateUserCustomStatusRequest", updateStatuses=updates)
        return {"cleared_ids": _ids(ids), "raw": raw}

    def delete_status(self, status_id: str) -> dict:
        return self._call("im_settings.DeleteUserCustomStatusesRequest", customStatusId=[int(status_id)])
