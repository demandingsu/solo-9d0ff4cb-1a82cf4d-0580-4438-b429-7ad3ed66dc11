"""请求数据模型（Pydantic）。"""

from typing import Literal

from pydantic import BaseModel, Field, model_validator

from .data import DAY_MINUTES


class ClosureIn(BaseModel):
    """一条封道申报：当日分钟区间，含起点、不含终点。"""

    corridor_id: str = Field(description="过道编号，如 C3", examples=["C3"])
    start_minute: int = Field(
        ge=0, le=DAY_MINUTES - 1, description="开始分钟（含），0-1439", examples=[620]
    )
    end_minute: int = Field(
        ge=1, le=DAY_MINUTES, description="结束分钟（不含），1-1440", examples=[700]
    )

    @model_validator(mode="after")
    def start_before_end(self):
        if self.start_minute >= self.end_minute:
            raise ValueError("start_minute 必须小于 end_minute（含起点、不含终点）")
        return self


class BatchIn(BaseModel):
    """一批封道申报：整批同过同退。"""

    note: str | None = Field(default=None, description="批次备注", examples=["换展封道"])
    closures: list[ClosureIn] = Field(min_length=1, description="封道明细，至少一条")


class FenceConfirmIn(BaseModel):
    """场务确认一条围栏交接待办。

    待办由 ``GET /fences/todos`` 按某当日分钟对照生成，其中带
    ``fence_version``（该过道最近一次摆撤确认的记录 id，无记录为 0）。
    确认时原样回传 ``expected_version``；服务端在同一把写锁/事务内
    依次核对"取单后记录是否更新"与"办理分钟下动作是否仍有效"。
    """

    corridor_id: str = Field(description="过道编号，如 C9", examples=["C9"])
    action: Literal["place", "remove"] = Field(
        description="确认的动作：place=摆放围栏，remove=撤除围栏",
        examples=["place"],
    )
    handled_minute: int = Field(
        ge=0,
        le=DAY_MINUTES - 1,
        description="办理分钟（当日分钟，0-1439，含起点语义）",
        examples=[635],
    )
    expected_version: int = Field(
        ge=0,
        description="取待办时响应中的 fence_version：该处最近一次摆撤确认 id；从无确认传 0",
        examples=[0],
    )
    note: str | None = Field(default=None, description="办理备注", examples=["已在 C9 摆好围栏"])
