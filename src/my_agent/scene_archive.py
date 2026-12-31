"""场景源码和已确认的修改独立存档，不参与聊天历史检索。"""

import json
from collections.abc import Callable

from psycopg import Cursor
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, model_validator

from my_agent.database import Database
from my_agent.scene import Scene
from my_agent.world import Operation, Place

MAX_PLACE_SIZE = 280_000


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


class PlaceUpdate(Place):
    model_config = ConfigDict(extra="forbid")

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
        if len(self.model_dump_json(exclude_none=True)) > MAX_PLACE_SIZE:
            raise ValueError("场景存档过大")
        return self


class SavedPlace(PlaceUpdate):
    scene: Scene


class ScenePatch(PlaceUpdate):
    """同一地点的最新描述、台词和本次新增的持久操作。"""

    revision: int = Field(ge=1, le=2**53 - 1)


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
    def __init__(self, database: Database):
        self.db = database

    def load(self, user_id: str) -> dict:
        with self.db.transaction() as db:
            # 同一条查询读取路线和文档，不会混用两次提交的版本。
            row = db.execute(
                """SELECT revision, pages,
                   (SELECT jsonb_object_agg(place, data) FROM scene_documents WHERE user_id=a.user_id)
                   FROM scene_archives a WHERE user_id=%s""",
                (user_id,),
            ).fetchone()
        if not row:
            return {"revision": 0, "pages": []}
        revision, pages, documents = row
        for page in pages:
            page.pop("size")
            page.pop("direct_add", None)  # 旧存档中的确认偏好已停用。
            page.update(documents[page["id"]])
        return {"revision": revision, "pages": pages}

    @staticmethod
    def _store(db, user, page):
        body = {key: page.pop(key) for key in ("scene", "changes")}
        db.execute(
            """INSERT INTO scene_documents VALUES (%s,%s,%s)
               ON CONFLICT(user_id, place) DO UPDATE SET data=excluded.data
               WHERE scene_documents.data<>excluded.data""",
            (user, page["id"], Jsonb(body)),
        )
        # 只改台词时也能校验合并后的大小，无需读取 HTML 或历史修改。
        page["size"] = len(encode(body))

    def save(
        self,
        user_id: str,
        data: SceneSave | ScenePatch,
        *,
        sync_route: Callable[[Cursor, str, set[str]], None] | None = None,
    ) -> int | None:
        with self.db.transaction(user_id) as db:
            row = db.execute(
                "SELECT revision,pages FROM scene_archives WHERE user_id=%s", (user_id,)
            ).fetchone()
            if data.revision != (row[0] if row else 0):
                return None

            if isinstance(data, ScenePatch):
                pages = row[1]
                if pages[-1]["id"] != data.id:
                    return None
                self._patch(db, user_id, pages[-1], data)
            else:
                pages = data.model_dump(mode="json", exclude_none=True)["pages"]
                for page in pages:
                    self._store(db, user_id, page)
                db.execute(
                    """DELETE FROM scene_documents WHERE user_id=%s
                       AND place <> ALL(%s::text[])""",
                    (user_id, [p.id for p in data.pages]),
                )

            revision = data.revision + 1
            db.execute(
                "INSERT INTO scene_archives VALUES (%s,%s,%s) "
                "ON CONFLICT (user_id) DO UPDATE SET revision=excluded.revision,pages=excluded.pages",
                (user_id, revision, Jsonb(pages)),
            )
            if sync_route and isinstance(data, SceneSave):
                sync_route(db, user_id, {p.id for p in data.pages})
            return revision

    def _patch(self, db, user, page, data):
        changes = data.model_dump(
            mode="json", exclude_unset=True, exclude_none=True, exclude={"revision"}
        )
        if "guards" in data.model_fields_set and not data.guards:
            page.pop("guards", None)
        edits = changes.pop("changes", [])
        size = page.pop("size")
        if page["full"] and edits:
            raise ValueError("修改记录已满")
        changes["full"] = data.full or page["full"]
        page.pop("direct_add", None)
        page.update(changes)
        if edits:
            body = db.execute(
                "SELECT data FROM scene_documents WHERE user_id=%s AND place=%s",
                (user, data.id),
            ).fetchone()
            page.update(body[0])
            page["changes"].extend(edits)
            SavedPlace.model_validate(page)
            self._store(db, user, page)
        else:
            # 合并两个 JSON 对象时，一对花括号换成一个逗号。
            if len(encode(page)) + size - 1 > MAX_PLACE_SIZE:
                raise ValueError("场景存档过大")
            page["size"] = size
