"""共享目录和每空间独立业务 Schema。只在短事务内切换角色，不持锁等待浏览器或模型。"""

import json
from contextlib import contextmanager
from hashlib import sha256
from uuid import uuid4

import psycopg
from psycopg import RawCursor, RawServerCursor, sql
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool, PoolTimeout

from my_agent.database import new_pool

from .models import Invocation, Operation, Release
from .sql import bind, compile_sql, require


class WorkspaceError(ValueError):
    def __init__(self, message, code="execution"):
        super().__init__(message)
        self.code = code


def encode(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, default=str, allow_nan=False
    )


def request_signature(req: Invocation) -> str:
    return sha256(encode(req.model_dump()).encode()).hexdigest()


@contextmanager
def role(db, schema, suffix):
    db.execute(sql.SQL("SET LOCAL ROLE {}").format(sql.Identifier(schema + suffix)))
    yield
    # 失败时事务回滚自动撤销 SET LOCAL，不在已中止的事务内执行命令。
    db.execute("RESET ROLE")


class WorkspaceStore:
    def __init__(self, source: str | ConnectionPool):
        self.pool = new_pool(source) if isinstance(source, str) else source

    @contextmanager
    def transaction(self):
        try:
            with self.pool.connection() as db, db.transaction():
                db.execute("SET LOCAL search_path = pg_catalog, pg_temp")
                db.execute("SET LOCAL lock_timeout = '1500ms'")
                db.execute("SET LOCAL statement_timeout = '4s'")
                yield db
        except (PoolTimeout, psycopg.OperationalError) as exc:
            raise WorkspaceError("工作区连接或执行超时，请稍后再试") from exc
        except psycopg.Error as exc:
            # 不回传原始参数、凭据、错误详情或堆栈。
            detail = (
                exc.diag.message_primary
                if exc.sqlstate and exc.sqlstate[:2] == "42"
                else None
            )
            raise WorkspaceError(
                f"数据库拒绝操作 {exc.sqlstate or ''} {(detail or '')[:180]}"
            ) from exc

    @staticmethod
    def lock(db, key):
        db.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (str(key),))

    def spaces(self, user):
        with self.transaction() as db:
            return db.execute(
                """
                SELECT w.id::text AS workspace,w.name,w.personal_for IS NOT NULL AS personal,m.role
                FROM platform.workspaces w JOIN platform.workspace_members m ON w.id=m.workspace_id
                WHERE m.user_id=%s ORDER BY personal DESC, w.created_at""",
                (user,),
            ).fetchall()

    def create(self, user, name=None):
        """未指定名称时延迟创建唯一的个人空间。"""
        with self.transaction() as db:
            if name is None:
                self.lock(db, "personal:" + user)
                row = db.execute(
                    "SELECT id::text AS workspace FROM platform.workspaces WHERE personal_for=%s",
                    (user,),
                ).fetchone()
                if row:
                    return row["workspace"]
            else:
                require(0 < len(name.strip()) <= 80, "工作区名称无效")
            wid = db.execute(
                """
                INSERT INTO platform.workspaces(name,created_by,personal_for) VALUES(%s,%s,%s)
                RETURNING id::text AS workspace""",
                (name or "个人空间", user, None if name else user),
            ).fetchone()["workspace"]
            db.execute("SELECT platform.provision(%s)", (wid,))
            db.execute(
                "INSERT INTO platform.workspace_members VALUES(%s,%s,'owner')",
                (wid, user),
            )
            return wid

    @staticmethod
    def access(db, user, workspace):
        row = db.execute(
            """
            SELECT w.schema_name,w.name,w.personal_for,m.role
            FROM platform.workspaces w JOIN platform.workspace_members m ON m.workspace_id=w.id
            WHERE w.id=%s AND m.user_id=%s AND w.database_id='local' FOR SHARE OF m
            """,
            (workspace, user),
        ).fetchone()
        if not row:
            raise WorkspaceError("无法访问该工作区", "access")
        return row

    def member(self, owner, workspace, user, access):
        """仅供本机管理员入口调用，模型和沙箱均无权变更成员。"""
        require(
            access in {"admin", "member", "viewer", "remove"}
            and owner != user
            and 0 < len(user) <= 128,
            "成员或角色无效",
        )
        with self.transaction() as db:
            ws = self.access(db, owner, workspace)
            require(
                ws["role"] == "owner" and ws["personal_for"] is None,
                "仅共享空间所有者可以管理成员",
            )
            if access == "remove":
                db.execute(
                    "DELETE FROM platform.workspace_members WHERE workspace_id=%s AND user_id=%s AND role<>'owner'",
                    (workspace, user),
                )
            else:
                db.execute(
                    """INSERT INTO platform.workspace_members VALUES(%s,%s,%s)
                    ON CONFLICT(workspace_id,user_id) DO UPDATE SET role=EXCLUDED.role
                    WHERE workspace_members.role<>'owner'""",
                    (workspace, user, access),
                )

    @staticmethod
    def _applications(db, workspace, app, include_sql=False):
        return db.execute(
            """
            SELECT a.app,a.version,COALESCE(json_agg(jsonb_build_object('kind',o.kind) ||
              (CASE WHEN %s THEN o.spec ELSE o.spec-'sql' END) ORDER BY o.name)
              FILTER (WHERE o.name IS NOT NULL),'[]') AS operations
            FROM platform.applications a LEFT JOIN platform.operations o USING(workspace_id,app)
            WHERE a.workspace_id=%s AND (%s::text IS NULL OR a.app=%s)
            GROUP BY a.workspace_id,a.app ORDER BY a.app
        """,
            (
                include_sql,
                workspace,
                app,
                app,
            ),
        ).fetchall()

    def catalog(self, user):
        """未绑定地点只提供有限的操作目录。没有 SQL、业务行或其他用户的空间。"""
        with self.transaction() as db:
            apps = db.execute(
                """SELECT jsonb_build_object('workspace',a.workspace_id,'app',a.app,'version',a.version)
                       AS binding,m.role,
                    (SELECT json_agg(op) FROM (
                        SELECT o.name,o.kind,left(o.spec->>'description',60) AS description,
                               CASE WHEN jsonb_array_length(o.spec->'parameters')<=4
                                    THEN o.spec->'parameters' END AS parameters
                        FROM platform.operations o WHERE o.workspace_id=a.workspace_id AND o.app=a.app
                        ORDER BY o.name LIMIT 6
                    ) op) AS operations
                   FROM platform.applications a JOIN platform.workspace_members m USING(workspace_id)
                   JOIN platform.schema_versions v USING(workspace_id,app,version)
                   WHERE m.user_id=%s ORDER BY v.created_at DESC, a.workspace_id,a.app LIMIT 9""",
                (user,),
            ).fetchall()
            if not apps:
                return None
            available = apps[:8]
            while len(available) > 1 and len(encode(available)) > 5000:
                available.pop()
            return {"available": available, "partial": len(available) < len(apps)}

    def contract(self, user, binding):
        """当前地点只带操作签名。省去模型询问操作名的一轮，不预读业务记录。"""
        with self.transaction() as db:
            ws = self.access(db, user, binding.workspace)
            apps = self._applications(db, binding.workspace, binding.app)
            require(apps, "应用已不可用")
            contract = {"role": ws["role"], **apps[0]}
            if binding.version != contract["version"]:
                contract["stale"] = True
                contract["latest_binding"] = {
                    **binding.model_dump(mode="json"), "version": contract["version"],
                }
            if len(encode(contract)) > 5000:
                contract["operations"] = [
                    op["name"] for op in contract["operations"][:48]
                ]
                contract["partial"] = True
            return contract

    def verify_binding(self, user, binding):
        """交付前重新检查成员及版本。可直接读取时至多取一行，不回传数据。"""
        with self.transaction() as db:
            self.access(db, user, binding.workspace)
            app = db.execute(
                """SELECT version,(SELECT name FROM platform.operations o
                    WHERE o.workspace_id=a.workspace_id AND o.app=a.app AND kind='read'
                    AND spec->'parameters'='[]'::jsonb ORDER BY name LIMIT 1) AS probe
                   FROM platform.applications a WHERE workspace_id=%s AND app=%s""",
                (binding.workspace, binding.app),
            ).fetchone()
        if not app or app["version"] != binding.version:
            raise WorkspaceError("应用不存在或版本已更新，请核对最新定义", "version")
        if name := app["probe"]:
            self.invoke(user, Invocation(binding=binding, name=name, request_id=uuid4()), probe=True)
        return name

    def describe(self, user, workspace, app=None):
        with self.transaction() as db:
            ws = self.access(db, user, workspace)
            tables = db.execute(
                """
                SELECT c.relname AS name, obj_description(c.oid,'pg_class') AS description,
                    json_agg(json_build_object('name',a.attname,'type',format_type(a.atttypid,a.atttypmod),
                    'required',a.attnotnull,'description',col_description(c.oid,a.attnum))
                    ORDER BY a.attnum) AS columns,
                    (SELECT json_agg(pg_get_constraintdef(k.oid)) FROM pg_constraint k WHERE k.conrelid=c.oid) AS constraints,
                    (SELECT json_agg(pg_get_indexdef(i.indexrelid)) FROM pg_index i WHERE i.indrelid=c.oid) AS indexes
                FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                JOIN pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
                WHERE n.nspname=%s AND c.relkind IN ('r','v') GROUP BY c.oid ORDER BY c.relname
            """,
                (ws["schema_name"],),
            ).fetchall()
            apps = self._applications(
                db, workspace, app, app is not None and ws["role"] in {"owner", "admin"}
            )
            return {
                "workspace": str(workspace),
                "role": ws["role"],
                "tables": tables,
                "applications": apps,
            }

    def publish(self, user, workspace, release: Release):
        key = (workspace, release.app)
        with self.transaction() as db:
            ws = self.access(db, user, workspace)
            require(ws["role"] in {"owner", "admin"}, "需要工作区管理权限")
            self.lock(db, workspace)
            schema = ws["schema_name"]
            current = db.execute(
                "SELECT version FROM platform.applications WHERE workspace_id=%s AND app=%s FOR UPDATE",
                key,
            ).fetchone()
            if (current["version"] if current else 0) != release.version:
                raise WorkspaceError("应用版本冲突，请重新读取定义", "version")
            version = release.version + 1
            with role(db, schema, "_ddl"):
                for statement in release.ddl:
                    db.execute(compile_sql(schema, statement)[0])
            db.execute(
                """INSERT INTO platform.applications VALUES(%s,%s,%s)
                ON CONFLICT(workspace_id,app) DO UPDATE SET version=EXCLUDED.version""",
                (*key, version),
            )
            for op in release.operations:
                query, kind = compile_sql(schema, op.sql, op)
                with role(db, schema, "_run"):
                    # 在发布事务中解析列、表和参数，绝不试跑写入。
                    db.execute("PREPARE ma_validate AS " + query)
                    db.execute("DEALLOCATE ma_validate")
                db.execute(
                    """INSERT INTO platform.operations VALUES(%s,%s,%s,%s,%s)
                    ON CONFLICT (workspace_id,app,name) DO UPDATE SET spec=EXCLUDED.spec,kind=EXCLUDED.kind""",
                    (*key, op.name, Jsonb(op.model_dump()), kind),
                )
            db.execute(
                "INSERT INTO platform.schema_versions(workspace_id,app,version,definition,created_by) VALUES(%s,%s,%s,%s,%s)",
                (*key, version, Jsonb(release.model_dump()), user),
            )
            return {"workspace": str(workspace), "app": release.app, "version": version}

    def invoke(self, user, req: Invocation, *, allow_write=False, probe=False):
        """默认只读。调用方核对页面交互或本轮委托，操作参数不能授予写权限。"""
        require(len(encode(req.args)) <= 32000, "输入过长")
        b = req.binding
        with self.transaction() as db:
            ws = self.access(db, user, b.workspace)
            row = db.execute(
                """SELECT a.version,o.spec,o.kind FROM platform.applications a
                JOIN platform.operations o USING(workspace_id,app)
                WHERE a.workspace_id=%s AND a.app=%s AND o.name=%s FOR SHARE OF a""",
                (b.workspace, b.app, req.name),
            ).fetchone()
            if not row:
                raise WorkspaceError("操作不存在，请核对已发布操作", "operation")
            if row["version"] != b.version:
                raise WorkspaceError("应用版本已更新，请核对最新定义", "version")
            op = Operation.model_validate(row["spec"])
            query, kind = compile_sql(ws["schema_name"], op.sql, op)
            require(kind == row["kind"], "操作定义不一致")
            values = bind(op, req.args)
            write = kind == "write"
            if probe:
                require(kind == "read", "只允许读取应用")
            if write:
                require(ws["role"] != "viewer", "当前成员只有读取权限")
                if not allow_write:
                    raise WorkspaceError("本次调用只允许读取", "authorization")
                self.lock(db, req.request_id)
                key = (b.workspace, user, req.request_id)
                signature = request_signature(req)
                prior = db.execute(
                    "SELECT signature,result FROM platform.receipts WHERE workspace_id=%s AND user_id=%s AND request_id=%s",
                    key,
                ).fetchone()
                if prior:
                    require(
                        prior["signature"] == signature, "请求标识与此前的写入不匹配"
                    )
                    require(prior["result"] is not None, "写入已完成，回执详情已过期，请查询当前数据")
                    return {**prior["result"], "kind": "write"}
            with role(db, ws["schema_name"], "_run"):
                cursor = RawCursor(db) if write else RawServerCursor(db, "ma_result")
                with cursor:
                    cursor.execute(query, values)
                    if probe:
                        cursor.fetchmany(1)
                        return
                    rows = cursor.fetchmany(201) if cursor.description else []
                    if write:
                        require(
                            0 <= cursor.rowcount <= 200, "单次最多修改 200 行，已回滚"
                        )
                    result = {
                        "kind": kind,
                        "rows": rows[:200],
                        "count": cursor.rowcount if write else min(len(rows), 200),
                        "more": len(rows) > 200,
                    }
                    payload = encode(result)
                    require(len(payload.encode()) <= 128000, "结果过大，请缩小查询范围")
            result = json.loads(payload)
            if write:
                db.execute(
                    "INSERT INTO platform.receipts(workspace_id,user_id,request_id,signature,result) VALUES(%s,%s,%s,%s,%s)",
                    (*key, signature, Jsonb(result)),
                )
            return result
