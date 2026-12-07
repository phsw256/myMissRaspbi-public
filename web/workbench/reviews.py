"""Private per-answer reviews for the loopback workbench."""
from contextlib import closing
import sqlite3


class Reviews:
    def __init__(self, path):
        self.path = path
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS reviews (
                    run_id TEXT NOT NULL, question_id TEXT NOT NULL, variant TEXT NOT NULL,
                    score INTEGER CHECK(score BETWEEN 1 AND 5), note TEXT NOT NULL DEFAULT '',
                    starred INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (run_id, question_id, variant)
                )
            """)
            if "preference" in {row[1] for row in db.execute("PRAGMA table_info(reviews)")}:
                db.execute("ALTER TABLE reviews ADD COLUMN score INTEGER CHECK(score BETWEEN 1 AND 5)")
                db.execute("""UPDATE reviews SET score = CASE preference
                              WHEN 'like' THEN 4 WHEN 'dislike' THEN 2 WHEN '' THEN NULL ELSE 0 END""")
                db.execute("ALTER TABLE reviews DROP COLUMN preference")

    def for_run(self, run_id):
        with closing(sqlite3.connect(self.path)) as db:
            return [
                {"question": question, "variant": variant,
                 "score": score, "note": note, "starred": bool(starred)}
                for question, variant, score, note, starred in db.execute("""
                    SELECT question_id, variant, score, note, starred
                    FROM reviews WHERE run_id=?
                """, (run_id,))
            ]

    def save(self, run_id, question, variant, changes):
        if not isinstance(changes, dict) or not changes:
            raise ValueError("请提交至少一个明评字段。")
        if "preference" in changes:
            changes = changes.copy()
            preference = changes.pop("preference")
            if "score" in changes or preference not in ("", "like", "dislike"):
                raise ValueError("旧版偏好字段无效。")
            changes["score"] = {"": None, "like": 4, "dislike": 2}[preference]
        valid = {
            "score": lambda value: value is None or (type(value) is int and 1 <= value <= 5),
            "note": lambda value: isinstance(value, str) and len(value) <= 10000,
            "starred": lambda value: type(value) is bool,
        }
        if any(key not in valid or not valid[key](value) for key, value in changes.items()):
            raise ValueError("明评格式无效，说明最多一万个字符。")
        if "note" in changes:
            changes["note"].encode("utf-8")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT OR IGNORE INTO reviews (run_id,question_id,variant) VALUES (?,?,?)",
                       (run_id, question, variant))
            columns = ", ".join(f"{key}=?" for key in changes)  # Names were validated above.
            db.execute(f"UPDATE reviews SET {columns} WHERE run_id=? AND question_id=? AND variant=?",
                       (*changes.values(), run_id, question, variant))
            db.execute("""DELETE FROM reviews WHERE run_id=? AND question_id=? AND variant=?
                          AND score IS NULL AND note='' AND starred=0""", (run_id, question, variant))
