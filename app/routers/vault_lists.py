"""Bodies of the vault list routes, and the field types they share with the other vault routes."""

import re
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, StrictInt


def _written_as_a_day(value: Any) -> Any:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        raise ValueError("must be a date like 2027-01-02")
    return value


Day = Annotated[date, BeforeValidator(_written_as_a_day)]
NotePath = Annotated[str, Field(min_length=1, max_length=300)]
ListId = Annotated[str, Field(pattern=r"^[0-9a-f]{12}$")]
MaybeLists = Annotated[list[ListId], Field(max_length=4)]
ItemId = Annotated[str, Field(pattern=r"^[0-9a-f]{20}(-\d{1,3})?$")]
ListName = Annotated[str, Field(min_length=1, max_length=120)]
Noun = Annotated[str, Field(max_length=40)]
ShortText = Annotated[str, Field(max_length=20)]
FactKey = Annotated[str, Field(pattern=r"^[a-z0-9-]{1,40}$")]
FactKind = Literal["money", "number", "words", "date", "yes"]
FactValue = (
    StrictBool
    | StrictInt
    | Annotated[float, Field(strict=True, allow_inf_nan=False)]
    | Annotated[str, Field(max_length=80)]
)


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Fact(Closed):
    key: FactKey
    label: str = Field(min_length=1, max_length=40)
    kind: FactKind
    unit: ShortText = None
    one: ShortText = None
    no: ShortText = None
    better: Literal["low", "high"] = None
    event: StrictBool = None
    off: StrictBool = None


class Step(Closed):
    name: str = Field(min_length=1, max_length=30)
    out: StrictBool = None


Facts = Annotated[list[Fact], Field(max_length=12)]
Steps = Annotated[list[Step], Field(min_length=2, max_length=6)]


class AddChange(Closed):
    do: Literal["add"]
    text: str = Field(min_length=1, max_length=2000)


class SetChange(Closed):
    do: Literal["set"]
    item: ItemId
    step: int = Field(default=None, strict=True, ge=0, le=5)
    on: Day | None = None
    note: str | None = Field(default=None, max_length=2000)
    facts: dict[FactKey, FactValue | None] = Field(default=None, max_length=12)


class RemoveChange(Closed):
    do: Literal["remove"]
    item: ItemId


class MoveChange(Closed):
    do: Literal["move"]
    item: ItemId
    to: ListId


class ClearChange(Closed):
    do: Literal["clear"]


class RenameChange(Closed):
    do: Literal["rename"]
    name: ListName


class SetupChange(Closed):
    do: Literal["setup"]
    one: Noun = None
    many: Noun = None
    facts: Facts = None
    steps: Steps = None
    view: ShortText | None = None
    away: StrictBool = None


class BackChange(Closed):
    do: Literal["back"]
    item: ItemId = None


class SeenChange(Closed):
    do: Literal["seen"]


Change = Annotated[
    AddChange
    | SetChange
    | RemoveChange
    | MoveChange
    | ClearChange
    | RenameChange
    | SetupChange
    | BackChange
    | SeenChange,
    Field(discriminator="do"),
]
Changes = Annotated[list[Change], Field(min_length=1, max_length=50)]


class NewListBody(BaseModel):
    name: ListName


class ChangeBody(BaseModel):
    list: ListId
    changes: Changes


class AnswerBody(BaseModel):
    note: NotePath
    list: ListId | None


class PutBody(BaseModel):
    path: NotePath
    list: ListId
    reason: str = Field(min_length=1, max_length=300)


class StartBody(BaseModel):
    path: NotePath
    others: Annotated[list[NotePath], Field(min_length=2, max_length=11)]
    name: ListName
    reason: str = Field(min_length=1, max_length=300)


class ListBody(BaseModel):
    list: ListId


class OffBody(BaseModel):
    list: ListId
    item: ItemId


class KeepsBody(BaseModel):
    list: ListId
    one: Noun = None
    many: Noun = None
    facts: Facts = None
    steps: Steps = None


class PageFact(BaseModel):
    kind: FactKind
    value: FactValue | None


class LinkFactsBody(BaseModel):
    url: str = Field(min_length=8, max_length=2000)
    facts: dict[FactKey, PageFact] = Field(max_length=12)
