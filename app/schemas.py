from __future__ import annotations

from pydantic import AliasChoices, BaseModel, ConfigDict, Field


class VersionedChangeRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    expected_version: int = Field(
        ...,
        ge=1,
        validation_alias=AliasChoices(
            "expected_version",
            "expectedVersion",
            "version",
            "seen_version",
            "seenVersion",
            "base_version",
        ),
        description="客户端所见的当前版号；过期时服务返回 409 和现行快照。",
    )


class SupplementAcceptanceRequest(VersionedChangeRequest):
    seq: int = Field(
        ...,
        gt=0,
        validation_alias=AliasChoices("seq", "sequence_no", "serial_no", "serialNumber", "流水号"),
        description="全厂唯一且决定事件顺序的整数流水号，可使用已有流水之间的空位。",
    )
    station_code: str = Field(
        ...,
        min_length=1,
        validation_alias=AliasChoices(
            "station_code", "stationCode", "station", "workstation", "工位"
        ),
    )
    cleared_allergens: list[str] = Field(
        default_factory=list,
        validation_alias=AliasChoices(
            "cleared_allergens",
            "clearedAllergens",
            "allergens",
            "cleared",
            "clear_allergens",
            "列明过敏原",
        ),
        description="本验收在该工位列明清除的过敏原代码。",
    )
    note: str = Field(default="", validation_alias=AliasChoices("note", "remark", "备注"))
    strict: bool = Field(
        default=False,
        description="为 true 时，若列明过敏原在验收前不在工位残留中，则按核算失败处理。",
    )


class WithdrawAcceptanceRequest(VersionedChangeRequest):
    reason: str = Field(default="", validation_alias=AliasChoices("reason", "note", "原因", "备注"))
