import json
from datetime import datetime
from sqlalchemy import create_engine, desc, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from ..config import load_config
from ..proto.decoders import is_unsupported_message_placeholder
from .models import AgentSession, Base, Chat, Message, MessageReaction


def _json_default(o):
    # 内联缩略图等原始字节对入库无用,转成字符串会撑爆长度上限、截断出非法 JSON
    if isinstance(o, (bytes, bytearray)):
        return f'<{len(o)} bytes>'
    return str(o)


class Storage:
    def __init__(self, url: str=None):
        cfg = load_config()
        self.url = url or cfg['storage_url']
        self.engine = create_engine(self.url, pool_pre_ping=True)
        Base.metadata.create_all(self.engine)
        self.Session = sessionmaker(bind=self.engine)

    def save_message(self, msg: dict, sender_name='', chat_name='', direction='in') -> bool:
        s = self.Session()
        try:
            fields = dict(msg_id=str(msg['msg_id']), chat_id=str(msg['chat_id']), chat_name=chat_name or '', chat_type=msg.get('chat_type', 0), scope=msg.get('scope', 'chat'), anchor=msg.get('anchor', '') or '', root_id=msg.get('root_id', '') or '', parent_id=msg.get('parent_id', '') or '', sender_id=str(msg.get('from_id') or ''), sender_name=sender_name or '', msg_type=msg.get('msg_type', 0), msg_type_name=msg.get('msg_type_name', ''), content=msg.get('content', '') or '', content_data=json.dumps(msg.get('content_data'), ensure_ascii=False, default=_json_default)[:20000] if msg.get('content_data') is not None else '', position=msg.get('position') or 0, create_time=msg.get('create_time') or 0, direction=direction)
            row = s.query(Message).filter_by(msg_id=fields['msg_id'], chat_id=fields['chat_id']).first()
            if row:
                # 若旧库行存的是"不支持查看"降级占位文本，而新拉取拿到了真实正文，允许原地升级
                upgrade_placeholder = (
                    is_unsupported_message_placeholder(row.content or '')
                    and bool(fields['content'].strip())
                    and not is_unsupported_message_placeholder(fields['content'])
                )
                if upgrade_placeholder:
                    row.msg_type = fields['msg_type']
                    row.msg_type_name = fields['msg_type_name']
                    row.content = fields['content']
                    row.content_data = fields['content_data']
                    if not row.position and fields['position']:
                        row.position = fields['position']
                    if not row.sender_name and fields['sender_name']:
                        row.sender_name = fields['sender_name']
                    if not row.chat_name and fields['chat_name']:
                        row.chat_name = fields['chat_name']
                else:
                    # lark send 先落的记录没有 position;WS 回显到达时用回显补全,并视作首次入库
                    if row.position or not fields['position']:
                        return False
                    for k, v in fields.items():
                        setattr(row, k, v)
            else:
                row = Message(**fields)
                s.add(row)
            self._touch_chat(s, row)
            s.commit()
            return True
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    def _touch_chat(self, s, row: Message):
        chat = s.query(Chat).filter_by(chat_id=row.chat_id).first()
        if not chat:
            chat = Chat(chat_id=row.chat_id, chat_type=row.chat_type)
            s.add(chat)
        if row.chat_name and (not chat.name):
            chat.name = row.chat_name
        if row.position and row.position > (chat.last_position or 0):
            chat.last_position = row.position
        chat.updated_at = datetime.now()

    def update_chat_name(self, chat_id: str, name: str, chat_type: int=0):
        s = self.Session()
        try:
            chat = s.query(Chat).filter_by(chat_id=str(chat_id)).first()
            if not chat:
                chat = Chat(chat_id=str(chat_id), chat_type=chat_type)
                s.add(chat)
            chat.name = name
            s.commit()
        finally:
            s.close()

    def list_chats(self, limit=50):
        s = self.Session()
        try:
            return s.query(Chat).order_by(desc(Chat.updated_at)).limit(limit).all()
        finally:
            s.close()

    def get_messages(self, chat_id: str, anchor: str=None, limit=50, before_ts: int=None):
        s = self.Session()
        try:
            q = s.query(Message).filter(Message.chat_id == str(chat_id))
            if anchor is not None:
                q = q.filter(Message.anchor == anchor)
            if before_ts:
                q = q.filter(Message.create_time < before_ts)
            rows = q.order_by(desc(Message.create_time)).limit(limit).all()
            rows.reverse()
            return rows
        finally:
            s.close()

    def get_chat_name(self, chat_id: str) -> str:
        s = self.Session()
        try:
            chat = s.query(Chat).filter_by(chat_id=str(chat_id)).first()
            return chat.name if chat else ''
        finally:
            s.close()

    def session_get(self, session_key: str):
        s = self.Session()
        try:
            return s.query(AgentSession).filter_by(session_key=session_key).first()
        finally:
            s.close()

    def session_upsert(self, session_key: str, chat_id: str, anchor: str, agent_session_id: str, started: bool):
        s = self.Session()
        try:
            row = s.query(AgentSession).filter_by(session_key=session_key).first()
            if not row:
                row = AgentSession(session_key=session_key, chat_id=chat_id, anchor=anchor or '')
                s.add(row)
            row.agent_session_id = agent_session_id
            row.started = 1 if started else 0
            s.commit()
        finally:
            s.close()

    def session_touch(self, session_key: str):
        s = self.Session()
        try:
            row = s.query(AgentSession).filter_by(session_key=session_key).first()
            if row:
                row.msg_count = (row.msg_count or 0) + 1
                row.last_active = datetime.now()
                s.commit()
        finally:
            s.close()

    def list_sessions(self, limit=50):
        s = self.Session()
        try:
            return s.query(AgentSession).order_by(desc(AgentSession.last_active)).limit(limit).all()
        finally:
            s.close()

    def get_chat_max_position(self, chat_id: str) -> int:
        s = self.Session()
        try:
            cid = str(chat_id)
            chat = s.query(Chat).filter_by(chat_id=cid).first()
            c_pos = int(chat.last_position or 0) if chat else 0
            m_pos = s.query(func.coalesce(func.max(Message.position), 0)).filter(Message.chat_id == cid).scalar() or 0
            return max(c_pos, int(m_pos))
        finally:
            s.close()

    def get_message_by_id(self, msg_id: str):
        s = self.Session()
        try:
            return s.query(Message).filter(Message.msg_id == str(msg_id)).order_by(desc(Message.id)).first()
        finally:
            s.close()

    def save_reaction(
        self,
        ev: dict,
        chat_id: str = '',
        chat_name: str = '',
        chat_type: int = 0,
        operator_name: str = '',
        source: str = 'ws',
    ) -> bool:
        msg_id = str(ev.get('msg_id') or '').strip()
        emoji_type = str(ev.get('emoji_type') or '').strip()
        operator_id = str(ev.get('operator_id') or '').strip()
        action = str(ev.get('action') or 'add').strip().lower()
        if not msg_id or not emoji_type or not operator_id:
            return False
        nano_time = int(ev.get('nano_time') or 0)
        action_time = int(ev.get('action_time') or 0)
        if action_time <= 0 and nano_time > 0:
            action_time = int(nano_time // 1_000_000_000)
        if action_time <= 0:
            action_time = int(datetime.now().timestamp())

        s = self.Session()
        try:
            existing = None
            if nano_time > 0:
                existing = (
                    s.query(MessageReaction)
                    .filter_by(
                        msg_id=msg_id,
                        emoji_type=emoji_type,
                        operator_id=operator_id,
                        action=action,
                        nano_time=nano_time,
                    )
                    .first()
                )
            if existing is not None:
                changed = False
                if chat_id and not existing.chat_id:
                    existing.chat_id = str(chat_id)
                    changed = True
                if chat_name and not existing.chat_name:
                    existing.chat_name = chat_name
                    changed = True
                if chat_type and not existing.chat_type:
                    existing.chat_type = int(chat_type)
                    changed = True
                if operator_name and not existing.operator_name:
                    existing.operator_name = operator_name
                    changed = True
                if changed:
                    s.commit()
                return False

            # Check latest state transition across ALL actions for (msg_id, emoji_type, operator_id)
            # so add -> remove -> add is NEVER suppressed by an older add!
            latest = (
                s.query(MessageReaction)
                .filter_by(
                    msg_id=msg_id,
                    emoji_type=emoji_type,
                    operator_id=operator_id,
                )
                .order_by(desc(MessageReaction.action_time), desc(MessageReaction.id))
                .first()
            )
            if latest is not None and latest.action == action:
                if nano_time == 0 and abs(int(latest.action_time or 0) - action_time) <= 2:
                    changed = False
                    if chat_id and not latest.chat_id:
                        latest.chat_id = str(chat_id)
                        changed = True
                    if chat_name and not latest.chat_name:
                        latest.chat_name = chat_name
                        changed = True
                    if chat_type and not latest.chat_type:
                        latest.chat_type = int(chat_type)
                        changed = True
                    if operator_name and not latest.operator_name:
                        latest.operator_name = operator_name
                        changed = True
                    if changed:
                        s.commit()
                    return False
                if (
                    nano_time > 0
                    and int(latest.nano_time or 0) == 0
                    and abs(int(latest.action_time or 0) - action_time) <= 2
                ):
                    # Cross-cmd duplicate where one push lacked nano_time for the same consecutive action
                    return False

            row = MessageReaction(
                msg_id=msg_id,
                chat_id=str(chat_id or ''),
                chat_name=chat_name or '',
                chat_type=int(chat_type or 0),
                emoji_type=emoji_type,
                operator_id=operator_id,
                operator_name=operator_name or '',
                action=action,
                action_time=action_time,
                nano_time=nano_time if nano_time > 0 else None,
                source=source or 'ws',
            )
            s.add(row)
            s.commit()
            return True
        except IntegrityError:
            s.rollback()
            return False
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()

    def list_reactions(self, msg_id: str = None, chat_id: str = None, limit: int = 50):
        s = self.Session()
        try:
            q = s.query(MessageReaction)
            if msg_id:
                q = q.filter(MessageReaction.msg_id == str(msg_id))
            if chat_id:
                q = q.filter(MessageReaction.chat_id == str(chat_id))
            return q.order_by(desc(MessageReaction.action_time), desc(MessageReaction.id)).limit(limit).all()
        finally:
            s.close()
