"""场景源码和已确认的修改独立存档，不参与聊天历史检索。"""

import json
import sqlite3

from pydantic import BaseModel, ConfigDict, Field, model_validator

from my_agent.scene import Scene
from my_agent.world import Operation, Place


class SavedPlace(Place):
    model_config = ConfigDict(extra="forbid")

    scene: Scene
    answer: str = Field(max_length=32768)
    changes: list[Operation] = Field(default_factory=list, max_length=256)
    full: bool = False

    @model_validator(mode="after")
    def check_changes(self):
        for change in self.changes:
            if change.op == "animate" or change.after_ms or change.persist is False:
                raise ValueError("不可存档临时动作")
            runs_code = change.op == "call" or (
                change.op == "define" and change.run is not False
            )
            if runs_code and not change.persist:
                raise ValueError("执行初始化代码需要显式启用持久化")
        if len(self.model_dump_json(exclude_none=True)) > 280000:
            raise ValueError("场景存档过大")
        return self


class SceneSave(BaseModel):
    model_config = ConfigDict(extra="forbid")

    revision: int = Field(ge=0, le=2**53 - 1)
    pages: list[SavedPlace] = Field(min_length=1, max_length=6)

    @model_validator(mode="after")
    def unique_places(self):
        if len({p.id for p in self.pages}) != len(self.pages):
            raise ValueError("地点标识不能重复")
        return self


class SceneArchive:
    def __init__(self, db_path: str):
        self.db_path = db_path
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS scene_archives (
                    user_id TEXT PRIMARY KEY,
                    revision INTEGER NOT NULL,
                    pages TEXT NOT NULL
                )"""
            )

    def load(self, user_id: str) -> dict:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT revision, pages FROM scene_archives WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        if row is None:
            return {"revision": 0, "pages": []}
        return {"revision": row[0], "pages": json.loads(row[1])}

    def save(self, user_id: str, data: SceneSave) -> int | None:
        pages = json.dumps(
            data.model_dump(exclude_none=True)["pages"],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        # 校验版本与写入在同一条 SQL 中完成，旧标签页不能覆盖另一个页面的修改。
        with sqlite3.connect(self.db_path) as conn:
            if data.revision == 0:
                cursor = conn.execute(
                    "INSERT OR IGNORE INTO scene_archives VALUES (?, 1, ?)",
                    (user_id, pages),
                )
            else:
                cursor = conn.execute(
                    """UPDATE scene_archives SET pages = ?, revision = revision + 1
                       WHERE user_id = ? AND revision = ?""",
                    (pages, user_id, data.revision),
                )
            return data.revision + 1 if cursor.rowcount else None
