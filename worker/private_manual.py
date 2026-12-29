"""An administrator's one-page selection, independent of all recurring grants."""

import re
from dataclasses import dataclass

from . import private_fx as fx
from .capture_plan import SECTIONS


def _target(db, handle):
    """Never promote an arbitrary handle, public success or stale protected job."""
    if not isinstance(handle, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,15}", handle):
        return None
    return next(
        (t for t in fx.list_targets(db) if t["kind"] == "timeline" and t["target"].lower() == handle.lower()),
        None,
    )


def subject(db, handle):
    target = _target(db, handle)
    if target:
        return {**target, "resolvedUid": fx._progress(db, target)["uid"]}
    return None


@dataclass(frozen=True)
class _Selection:
    section: str
    expected_uid: str | None

    def payload(self, target, snap):
        uid = snap["uid"]
        if uid and self.expected_uid is not None and self.expected_uid != uid:
            raise fx.Refused("账号身份已变化，请刷新后重新确认。")
        if not uid:
            if self.section != "profile":
                raise fx.Refused("请先单独刷新账号资料，确认账号 ID 后再获取内容。")
            return {"kind": "profile", "target": fx.handle(target["target"])}
        if not re.fullmatch(r"[1-9][0-9]{0,19}", uid):
            raise fx.Refused(fx.MESSAGES["mismatch"])
        if self.section == "profile":
            return {"kind": "profile", "target": "id:" + uid}
        # The provider has no separate repost timeline. Grant only this read
        # the right to return repost events, then discard all other rows.
        payload = {"kind": "timeline", "target": "id:" + uid, "listing": self.section}
        if self.section == "reposts":
            payload.update(listing="statuses", includeReposts=True)
        return payload

    def matches(self, item):
        kind = item["kind"]
        if self.section == "reposts":
            return kind == "repost"
        if self.section == "replies":
            return kind == "reply"
        if self.section == "media":
            return kind != "repost" and bool(item["media"])
        if self.section == "articles":
            return kind == "original" and bool((item.get("article") or "").strip())
        return (
            self.section == "statuses"
            and kind == "original"
            and not item.get("article")
            and not item["_evidence"].get("article")
        )

    def select(self, items):
        selected = [item for item in items if self.matches(item)]
        if (
            self.section == "articles"
            and not selected
            and any(
                i["kind"] == "original" and isinstance(i["_evidence"].get("article"), dict) for i in items
            )
        ):
            raise fx.Refused("来源只返回了文章预览，未提供正文。本次未保存，也未额外请求单帖。")
        return selected

    def events(self, db, uid, data):
        if self.section == "profile" or not uid:
            return set()
        rows = data.get("results")
        if not isinstance(rows, list) or len(rows) > 20:
            raise fx.Refused(fx.MESSAGES["mismatch"])
        ids = [row["id"] for row in rows if isinstance(row, dict) and isinstance(row.get("id"), str)]
        return {
            row["source_event_id"]
            for row in db.execute(
                """SELECT source_event_id FROM timeline_events
                   WHERE owner_user_id=%s AND source_event_id=ANY(%s)""",
                (uid, ids),
            )
        }


def execute(handle, section, *, confirm, reviewed_at=None, expected_uid=None):
    """Reserve once, release the transaction, then revalidate before ingest."""
    if confirm is not True or section not in SECTIONS:
        raise fx.Refused("请确认本次要获取的一项内容。", 400)
    selection = _Selection(section, expected_uid)

    def reserve():
        with fx.connect() as db:
            db.execute("SELECT pg_advisory_xact_lock(%s)", (fx.LOCK,))
            actor_id = fx.require_admin(db)
            fx.guard(db)
            target = _target(db, handle)
            if not target:
                raise fx.Refused("没有可用于此账号的私密任务，请刷新后查看。", 404)
            fx._require_idle(db, target["id"])
            fx._check_review(target, reviewed_at)
            tag = fx.session_tag()
            if not tag:
                raise fx.Refused("本机私有 FxEmbed 未就绪。", 503)
            payload = selection.payload(target, fx._progress(db, target))
            seq, *_ = fx._charge(db, {}, target, tag, payload)
        return seq, target, tag, payload, actor_id

    return {**fx._read_once(reserve, manual=selection), "section": section}
