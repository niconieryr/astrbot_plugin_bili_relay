"""Short-lived associations for OneBot group forwards, outside the video store."""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class QuotedVideo:
    bvid: str
    page: int
    title: str
    card: bytes

    def target(self) -> dict:
        return {"id": self.bvid, "page": self.page}


class ForwardCache:
    """Only successful sends are indexed. No user sessions, URLs or paths."""

    TTL = 24 * 60 * 60
    LIMIT = 128
    MAX_CARD = 1024 * 1024

    def __init__(self, directory: Path):
        self.path = directory / "forwards.sqlite3"

    def _open(self):
        return sqlite3.connect(self.path, timeout=2)

    def cleanup(self):
        if self.path.is_file():
            with closing(self._open()) as db, db:
                db.execute("DELETE FROM forwards WHERE expires <= ?", (time.time(),))

    def save(self, bot: str, group: str, receipt: dict, video: QuotedVideo) -> bool:
        if not isinstance(receipt, dict) or receipt.get("status") == "failed":
            return False
        data = receipt.get("data") or receipt
        if not isinstance(data, dict):
            return False
        msg = str(data.get("message_id") or "")
        fid = str(data.get("forward_id") or data.get("res_id") or "")
        if msg == "0":
            msg = ""
        if not msg and not fid:
            return False
        now = time.time()
        with closing(self._open()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS forwards (
                bot TEXT NOT NULL, room TEXT NOT NULL, msg TEXT NOT NULL,
                fid TEXT NOT NULL, expires REAL NOT NULL, bvid TEXT NOT NULL,
                page INTEGER NOT NULL, title TEXT NOT NULL, card BLOB NOT NULL
            )""")
            db.execute(
                """DELETE FROM forwards WHERE expires <= ? OR
                (bot=? AND room=? AND ((msg<>'' AND msg=?) OR (fid<>'' AND fid=?)))""",
                (now, bot, group, msg, fid),
            )
            db.execute(
                "INSERT INTO forwards VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    bot,
                    group,
                    msg,
                    fid,
                    now + self.TTL,
                    video.bvid,
                    video.page,
                    video.title[:240],
                    video.card if len(video.card) <= self.MAX_CARD else b"",
                ),
            )
            db.execute(
                """DELETE FROM forwards WHERE rowid IN
                (SELECT rowid FROM forwards ORDER BY expires DESC, rowid DESC LIMIT -1 OFFSET ?)""",
                (self.LIMIT,),
            )
        return True

    def lookup(self, bot: str, group: str, msg: str, fid: str) -> QuotedVideo | None:
        if not self.path.is_file() or not (msg or fid):
            return None
        with closing(self._open()) as db:
            # A matching resource can recover a missing/different message ID,
            # but a conflicting resource never matches by message ID alone.
            row = db.execute(
                """SELECT bvid,page,title,card FROM forwards
                WHERE bot=? AND room=? AND expires>? AND
                  ((fid<>'' AND fid=?) OR (msg<>'' AND msg=? AND (fid='' OR ?='')))
                ORDER BY (fid<>'') DESC LIMIT 1""",
                (bot, group, time.time(), fid, msg, fid),
            ).fetchone()
        return QuotedVideo(*row) if row else None
