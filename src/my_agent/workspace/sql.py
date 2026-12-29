"""只接受一条 PostgreSQL 语句。将 AST 中每张表绑定到当前 Schema。"""

import json
from decimal import Decimal, InvalidOperation

from pglast import ast, parse_sql
from pglast.parser import ParseError
from pglast.stream import RawStream
from pglast.visitors import Visitor

from .models import Operation

_DDL = {"CreateStmt", "AlterTableStmt", "IndexStmt", "CommentStmt", "ViewStmt"}
_WRITE = {"InsertStmt", "UpdateStmt", "DeleteStmt"}
_EXPRESSIONS = {
    "SelectStmt",
    "ResTarget",
    "RangeVar",
    "Alias",
    "JoinExpr",
    "RangeSubselect",
    "SubLink",
    "ColumnRef",
    "A_Star",
    "A_Expr",
    "A_Const",
    "String",
    "Integer",
    "Float",
    "Boolean",
    "BitString",
    "NullTest",
    "BooleanTest",
    "BoolExpr",
    "CaseExpr",
    "CaseWhen",
    "CoalesceExpr",
    "MinMaxExpr",
    "FuncCall",
    "SQLValueFunction",
    "SortBy",
    "TypeCast",
    "TypeName",
    "WindowDef",
    "GroupingSet",
    "A_Indirection",
    "A_Indices",
    "RowExpr",
}
_FUNCTIONS = {
    "count",
    "sum",
    "min",
    "max",
    "avg",
    "round",
    "abs",
    "floor",
    "ceil",
    "trunc",
    "greatest",
    "least",
    "lower",
    "upper",
    "length",
    "char_length",
    "trim",
    "btrim",
    "ltrim",
    "rtrim",
    "concat",
    "concat_ws",
    "substring",
    "substr",
    "replace",
    "left",
    "right",
    "now",
    "date_trunc",
    "date_part",
    "extract",
    "to_char",
    "to_date",
    "timezone",
    "age",
    "make_date",
    "gen_random_uuid",
    "jsonb_build_object",
    "jsonb_build_array",
    "jsonb_agg",
    "jsonb_array_length",
    "jsonb_typeof",
    "bool_and",
    "bool_or",
    "string_agg",
    "row_number",
    "rank",
    "dense_rank",
    "lag",
    "lead",
    "first_value",
    "last_value",
}
_TYPES = {
    "uuid",
    "text",
    "varchar",
    "bpchar",
    "int",
    "int2",
    "int4",
    "int8",
    "integer",
    "smallint",
    "bigint",
    "float4",
    "float8",
    "numeric",
    "decimal",
    "bool",
    "boolean",
    "date",
    "time",
    "timestamp",
    "timestamptz",
    "interval",
    "jsonb",
    "serial",
    "bigserial",
}


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def builtin(names, allowed):
    parts = [n.sval for n in names]
    require(
        parts[:-1] in ([], ["pg_catalog"]) and parts[-1] in allowed,
        "不支持的函数或类型",
    )


class Scope(Visitor):
    def __init__(self, schema, root, parameters):
        self.schema = schema
        self.root = root
        self.parameters = parameters
        self.used = set()
        self.allowed = _EXPRESSIONS.copy()
        if type(root).__name__ in _DDL:
            self.allowed |= {"ColumnDef", "Constraint", "AlterTableCmd", "IndexElem"}
        elif type(root).__name__ in _WRITE:
            self.allowed |= {
                "ReturningClause",
                "SetToDefault",
                "OnConflictClause",
                "InferClause",
                "IndexElem",
                "ParamRef",
            }
        else:
            self.allowed.add("ParamRef")

    def visit(self, ancestors, node):
        kind = type(node).__name__
        require(node is self.root or kind in self.allowed, f"不支持 SQL 节点 {kind}")
        if kind == "RangeVar":
            require(
                not node.schemaname
                and not node.catalogname
                and node.relpersistence == "p",
                "只允许本空间的普通表名",
            )
            require(not node.relname.startswith("pg_"), "保留表名")
            node.schemaname = self.schema
        elif kind == "FuncCall":
            builtin(node.funcname, _FUNCTIONS)
        elif kind == "TypeName":
            require(
                node.names
                and not node.arrayBounds
                and not node.setof
                and not node.pct_type,
                "不支持该类型",
            )
            builtin(node.names, _TYPES)
        elif kind == "ParamRef":
            require(1 <= node.number <= len(self.parameters), "参数序号越界")
            self.used.add(node.number)
            # 类型来自 Parameter 的封闭枚举。值始终由驱动使用原生 $n 绑定。
            typ = self.parameters[node.number - 1].type
            return parse_sql(f"SELECT ${node.number}::{typ}")[0].stmt.targetList[0].val
        elif kind == "A_Expr":
            require(len(node.name or ()) <= 1, "不允许指定运算符来源")
        elif kind == "ColumnRef":
            require(len(node.fields) <= 2, "列名只能包含表别名")
        elif kind == "SQLValueFunction":
            require(
                node.op.name
                in {
                    "SVFOP_CURRENT_DATE",
                    "SVFOP_CURRENT_TIMESTAMP",
                    "SVFOP_CURRENT_TIME",
                    "SVFOP_LOCALTIMESTAMP",
                },
                "仅支持日期时间常量",
            )
        elif kind == "SelectStmt":
            require(
                not (node.intoClause or node.withClause or node.lockingClause),
                "查询不允许建表、WITH 或锁行",
            )
        elif kind in ("UpdateStmt", "DeleteStmt"):
            require(node.whereClause is not None, "修改或删除必须限定 WHERE")
        elif kind == "CreateStmt":
            require(
                node.tableElts
                and not (
                    node.inhRelations
                    or node.options
                    or node.tablespacename
                    or node.accessMethod
                    or node.ofTypename
                ),
                "仅支持普通建表",
            )
        elif kind == "Constraint":
            require(
                not node.options
                and not node.indexspace
                and not node.access_method
                and not node.exclusions,
                "不支持该约束选项",
            )
        elif kind == "AlterTableStmt":
            require(node.objtype.name == "OBJECT_TABLE", "仅可修改表")
        elif kind == "AlterTableCmd":
            require(node.subtype.name == "AT_AddColumn", "仅允许 ADD COLUMN")
        elif kind == "IndexStmt":
            require(
                node.accessMethod in {"btree", "gin"}
                and not (node.concurrent or node.tableSpace or node.options),
                "只允许普通 btree / gin 索引",
            )
        elif kind == "IndexElem":
            require(
                not (node.opclass or node.collation or node.opclassopts),
                "不支持自定义索引选项",
            )
        elif kind == "ViewStmt":
            require(not node.replace and not node.options, "不能覆盖视图")
        elif kind == "CommentStmt":
            parts = {"OBJECT_TABLE": 1, "OBJECT_COLUMN": 2}.get(node.objtype.name)
            require(parts and len(node.object) == parts, "只允许当前空间的表和列注释")
            node.object = (ast.String(sval=self.schema), *node.object)


def compile_sql(schema: str, statement: str, operation: Operation | None = None):
    try:
        stmts = parse_sql(statement)
        require(len(stmts) == 1, "每项只能提交一条 SQL")
        root = stmts[0].stmt
        kind = type(root).__name__
        allowed = _WRITE | {"SelectStmt"} if operation else _DDL
        require(kind in allowed, "不允许该类型的 SQL")
        scope = Scope(schema, root, operation.parameters if operation else [])
        scope(root)
        require(len(scope.used) == len(scope.parameters), "存在未使用的参数")
        return RawStream()(root), "write" if kind in _WRITE else "read"
    except (
        ParseError,
        RecursionError,
        AttributeError,
        IndexError,
        TypeError,
        NotImplementedError,
    ) as exc:
        raise ValueError("无法解析或不支持此 SQL") from exc


def bind(op: Operation, args: dict) -> list:
    require(args.keys() == {p.name for p in op.parameters}, "参数名称不匹配")
    values = []
    for param in op.parameters:
        value = args[param.name]
        if value is None:
            require(param.nullable, f"{param.name} 不允许为空")
        elif param.type == "jsonb":
            value = json.dumps(value, ensure_ascii=False, allow_nan=False)
        elif param.type == "boolean":
            require(type(value) is bool, "需要布尔值")
        elif param.type in ("integer", "bigint"):
            require(type(value) is int, "需要整数")
        elif param.type == "numeric":
            try:
                value = Decimal(str(value))
                require(value.is_finite(), "需要有限数值")
            except InvalidOperation as exc:
                raise ValueError("需要数值") from exc
        else:
            require(isinstance(value, str), f"{param.name} 需要字符串")
        values.append(value)
    return values
