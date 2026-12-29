"""Workspace 对外协议。应用版本随场景绑定，脚本只能传操作名和参数。"""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


Name = Annotated[str, Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_]{0,62}$")]
Statement = Annotated[str, Field(min_length=1, max_length=8000)]


class Binding(Strict):
    workspace: UUID
    app: Name
    version: int = Field(ge=1)


class Parameter(Strict):
    name: Name
    type: Literal[
        "text",
        "integer",
        "bigint",
        "numeric",
        "boolean",
        "date",
        "timestamptz",
        "uuid",
        "jsonb",
    ]
    nullable: bool = False


class Operation(Strict):
    name: Name
    description: str = Field(min_length=1, max_length=240)
    parameters: list[Parameter] = Field(default_factory=list, max_length=24)
    sql: Statement

    @model_validator(mode="after")
    def unique(self):
        if len({p.name for p in self.parameters}) != len(self.parameters):
            raise ValueError("参数名重复")
        return self


class Release(Strict):
    app: Name
    version: int = Field(ge=0)
    ddl: list[Statement] = Field(default_factory=list, max_length=24)
    operations: list[Operation] = Field(default_factory=list, max_length=24)

    @model_validator(mode="after")
    def valid(self):
        if not self.operations and not self.ddl:
            raise ValueError("版本内容不能为空")
        if len({o.name for o in self.operations}) != len(self.operations):
            raise ValueError("操作名重复")
        if len(self.model_dump_json()) > 64000:
            raise ValueError("发布内容过长")
        return self


class Invocation(Strict):
    binding: Binding
    name: Name
    args: dict[Name, object] = Field(default_factory=dict, max_length=24)
    request_id: UUID
    confirm: bool = False
