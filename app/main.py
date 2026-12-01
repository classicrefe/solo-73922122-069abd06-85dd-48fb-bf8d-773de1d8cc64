"""FastAPI service: shim allocation for exhibition-stand feet.

Run via Docker Compose (see docker-compose.yml) or locally:

    uvicorn app.main:app --reload
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone

from fastapi import Depends, FastAPI, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, selectinload

from . import solver
from .db import get_db, init_db
from .models import (
    Foot,
    HeightRecord,
    SheetLine,
    ShimSheet,
    ShimType,
    TighteningRecord,
    utcnow,
)
from .schemas import (
    DeletedOut,
    FootCreate,
    FootDetailOut,
    FootOut,
    HeightCorrection,
    HeightRecordOut,
    SheetLineOut,
    SheetSummaryOut,
    ShimSheetOut,
    ShimTypeCreate,
    ShimTypeOut,
    ShimTypeUpdate,
    StackPieceOut,
    TighteningRecordOut,
    TighteningUpdate,
)

MAX_SHIM_TYPES = 4

logger = logging.getLogger("stand_shim")


class FootSnapshot:
    """Immutable copy of a foot's committed state at issue time."""

    __slots__ = ("id", "label", "unshimmed_height_dmm", "tightened", "actual_stack")

    def __init__(self, foot: Foot):
        self.id = foot.id
        self.label = foot.label
        self.unshimmed_height_dmm = foot.unshimmed_height_dmm
        self.tightened = foot.tightened
        self.actual_stack = tuple(sorted(foot.actual_stack or []))

    def to_state(self) -> dict:
        return {
            "foot_id": self.id,
            "label": self.label,
            "unshimmed_height_dmm": self.unshimmed_height_dmm,
            "tightened": self.tightened,
            "actual_stack": list(self.actual_stack),
        }

    def to_spec(self) -> solver.FootSpec:
        return solver.FootSpec(
            id=self.id,
            label=self.label,
            unshimmed_height_dmm=self.unshimmed_height_dmm,
            tightened=self.tightened,
            actual_stack=self.actual_stack,
        )


class LinePayload:
    """Plain data for one sheet line, independent of any ORM session."""

    __slots__ = (
        "foot_id",
        "foot_label",
        "tightened",
        "actual_stack",
        "required_add_dmm",
        "stack",
        "rework",
    )

    def __init__(
        self,
        foot_id: int,
        foot_label: str,
        tightened: bool,
        actual_stack: list[int],
        required_add_dmm: int | None,
        stack: list[int],
        rework: bool,
    ):
        self.foot_id = foot_id
        self.foot_label = foot_label
        self.tightened = tightened
        self.actual_stack = actual_stack
        self.required_add_dmm = required_add_dmm
        self.stack = stack
        self.rework = rework


@dataclass(frozen=True)
class SheetPayload:
    """Everything needed to persist a sheet, as immutable plain data."""

    feasible: bool
    reason: str | None
    target_height_dmm: int | None
    rework_count: int
    total_pieces: int
    candidate_heights_dmm: tuple[int, ...]
    shim_types: tuple[dict, ...]
    usage: dict[str, int]
    kept_usage: dict[str, int]
    new_usage: dict[str, int]
    foot_states: tuple[dict, ...]
    lines: tuple[LinePayload, ...]


class ShimSnapshot:
    """Immutable copy of a shim catalogue entry at issue time."""

    __slots__ = ("id", "label", "thickness_dmm", "total_pieces")

    def __init__(self, shim: ShimType):
        self.id = shim.id
        self.label = shim.label
        self.thickness_dmm = shim.thickness_dmm
        self.total_pieces = shim.total_pieces

    def to_catalogue(self) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "thickness_dmm": self.thickness_dmm,
            "total_pieces": self.total_pieces,
        }

    def to_spec(self) -> solver.ShimTypeSpec:
        return solver.ShimTypeSpec(
            id=self.id,
            label=self.label,
            thickness_dmm=self.thickness_dmm,
            total_pieces=self.total_pieces,
        )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="展台调平配垫服务",
    summary="为展台板脚配垫：少返工、少用片；保留实装记录。",
    description=(
        "尺寸一律以**十分之一毫米**（0.1 mm）为单位。\n\n"
        "典型流程：\n"
        "1. 登记 2～6 个板脚的未垫高度（`POST /feet`）\n"
        "2. 登记至多 4 种垫片及其总片数（`POST /shim-types`）\n"
        "3. 需要时登记已拧紧的脚与实际叠法（`POST /feet/{id}/tightening`）\n"
        "4. 开配垫单（`POST /sheets`）——每脚最多两片，垫后同高，"
        "各厚度用量不超过总片数；先少返工，再少用片\n"
        "5. 发现未垫高度记错时更正（`POST /feet/{id}/height-correction`），"
        "再开单即可得到返工单\n\n"
        "开单只生成建议，不会改动实装记录；无解时也照常留单并说明原因。"
    ),
    lifespan=lifespan,
)


# ------------------------------------------------------------------ helpers


@app.get("/health", tags=["运维"])
def health():
    """存活探针。"""
    return {"status": "ok"}


def _get_or_404(db: Session, model, obj_id: int, what: str):
    obj = db.get(model, obj_id)
    if obj is None:
        raise HTTPException(status_code=404, detail=f"{what} {obj_id} 不存在")
    return obj


def _check_labels_free(db: Session, label: str, exclude_id: int | None = None) -> None:
    stmt = select(ShimType).where(ShimType.label == label)
    existing = db.scalar(stmt)
    if existing is not None and existing.id != exclude_id:
        raise HTTPException(status_code=409, detail=f"垫片型号名称 {label!r} 已存在")


def _check_thickness_free(
    db: Session, thickness: int, exclude_id: int | None = None
) -> None:
    existing = db.scalar(
        select(ShimType).where(ShimType.thickness_dmm == thickness)
    )
    if existing is not None and existing.id != exclude_id:
        raise HTTPException(
            status_code=409,
            detail=f"厚度 {thickness}（十分之一毫米）已登记为 {existing.label!r}",
        )


def _check_foot_labels_free(db: Session, label: str) -> None:
    if db.scalar(select(Foot).where(Foot.label == label)) is not None:
        raise HTTPException(status_code=409, detail=f"板脚名称 {label!r} 已存在")


def _validate_stack_ids(db: Session, stack: list[int]) -> None:
    if not stack:
        return
    ids = set(stack)
    found = set(db.scalars(select(ShimType.id).where(ShimType.id.in_(ids))))
    missing = sorted(ids - found)
    if missing:
        raise HTTPException(
            status_code=422,
            detail=f"实际叠法引用了不存在的垫片型号 id: {missing}",
        )


def _capture_snapshot(
    db: Session,
) -> tuple[tuple[FootSnapshot, ...], tuple[ShimSnapshot, ...]]:
    """Read one consistent committed snapshot, then release the read lock.

    Everything that participates in solving and in archiving must come from
    this snapshot, so a height correction, stock edit or foot deletion that
    happens while the solver runs can neither mix states into the sheet nor
    block on the sheet request's open transaction.
    """
    feet = tuple(
        FootSnapshot(f)
        for f in db.scalars(select(Foot).order_by(Foot.id)).all()
    )
    shims = tuple(
        ShimSnapshot(s)
        for s in db.scalars(select(ShimType).order_by(ShimType.id)).all()
    )
    # Nothing was modified: end the implicit transaction so SQLite drops its
    # read lock and concurrent on-site edits need not wait for the solver.
    db.rollback()
    return feet, shims


def _as_utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _decorate_sheet(sheet: ShimSheet) -> dict:
    """Turn a stored sheet into the response dict with per-line detail."""
    types = {int(t["id"]): t for t in sheet.shim_types}
    # The foot id stored on a line is SET NULL once the foot is deleted.  The
    # sheet's own foot snapshot keeps the id the line was opened with, so the
    # query always returns the numbering used when the sheet was issued.
    snapshot_id_by_label = {
        str(state["label"]): int(state["foot_id"])
        for state in (sheet.foot_states or [])
    }
    lines = []
    rework_feet = []
    for line in sheet.lines:
        foot_id = line.foot_id
        if foot_id is None:
            foot_id = snapshot_id_by_label.get(line.foot_label)
        detail = [
            StackPieceOut(
                shim_type_id=type_id,
                label=types.get(type_id, {}).get("label", f"#{type_id}"),
                thickness_dmm=types.get(type_id, {}).get("thickness_dmm", 0),
            )
            for type_id in line.stack
        ]
        if line.rework:
            rework_feet.append(line.foot_label)
        lines.append(SheetLineOut(
            id=line.id,
            foot_id=foot_id,
            foot_label=line.foot_label,
            tightened=line.tightened,
            actual_stack=list(line.actual_stack or []),
            required_add_dmm=line.required_add_dmm,
            stack=list(line.stack or []),
            stack_detail=detail,
            rework=line.rework,
        ))
    return {
        "id": sheet.id,
        "created_at": _as_utc(sheet.created_at),
        "feasible": sheet.feasible,
        "reason": sheet.reason,
        "target_height_dmm": sheet.target_height_dmm,
        "rework_count": sheet.rework_count,
        "rework_feet": rework_feet,
        "total_pieces": sheet.total_pieces,
        "candidate_heights_dmm": list(sheet.candidate_heights_dmm or []),
        "shim_types": list(sheet.shim_types or []),
        "usage": dict(sheet.usage or {}),
        "kept_usage": dict(sheet.kept_usage or {}),
        "new_usage": dict(sheet.new_usage or {}),
        "foot_states": list(sheet.foot_states or []),
        "lines": [line.model_dump() for line in lines],
    }


def _load_sheet(db: Session, sheet_id: int) -> dict:
    sheet = db.scalar(
        select(ShimSheet)
        .where(ShimSheet.id == sheet_id)
        .options(selectinload(ShimSheet.lines))
    )
    if sheet is None:
        raise HTTPException(status_code=404, detail=f"配垫单 {sheet_id} 不存在")
    return _decorate_sheet(sheet)


# --------------------------------------------------------------- shim types


@app.post(
    "/shim-types",
    response_model=ShimTypeOut,
    status_code=status.HTTP_201_CREATED,
    tags=["垫片"],
)
def create_shim_type(payload: ShimTypeCreate, db: Session = Depends(get_db)):
    """登记一种垫片。至多 4 种。"""
    existing_count = db.scalar(select(func.count()).select_from(ShimType)) or 0
    if existing_count >= MAX_SHIM_TYPES:
        raise HTTPException(
            status_code=409, detail=f"垫片型号至多 {MAX_SHIM_TYPES} 种"
        )
    _check_labels_free(db, payload.label)
    _check_thickness_free(db, payload.thickness_dmm)
    shim = ShimType(
        label=payload.label,
        thickness_dmm=payload.thickness_dmm,
        total_pieces=payload.total_pieces,
    )
    db.add(shim)
    db.commit()
    db.refresh(shim)
    return shim


@app.get("/shim-types", response_model=list[ShimTypeOut], tags=["垫片"])
def list_shim_types(db: Session = Depends(get_db)):
    """列出全部垫片型号。"""
    return db.scalars(select(ShimType).order_by(ShimType.id)).all()


@app.patch("/shim-types/{shim_id}", response_model=ShimTypeOut, tags=["垫片"])
def update_shim_type(
    shim_id: int, payload: ShimTypeUpdate, db: Session = Depends(get_db)
):
    """更正垫片厚度或总片数。"""
    shim = _get_or_404(db, ShimType, shim_id, "垫片型号")
    if payload.label is not None:
        _check_labels_free(db, payload.label, exclude_id=shim.id)
        shim.label = payload.label
    if payload.thickness_dmm is not None:
        _check_thickness_free(db, payload.thickness_dmm, exclude_id=shim.id)
        shim.thickness_dmm = payload.thickness_dmm
    if payload.total_pieces is not None:
        shim.total_pieces = payload.total_pieces
    db.commit()
    db.refresh(shim)
    return shim


@app.delete(
    "/shim-types/{shim_id}",
    response_model=DeletedOut,
    tags=["垫片"],
)
def delete_shim_type(shim_id: int, db: Session = Depends(get_db)):
    """删除一种垫片（其历史单据快照不受影响）。"""
    shim = _get_or_404(db, ShimType, shim_id, "垫片型号")
    db.delete(shim)
    db.commit()
    return DeletedOut()


# --------------------------------------------------------------------- feet


@app.post(
    "/feet",
    response_model=FootOut,
    status_code=status.HTTP_201_CREATED,
    tags=["板脚"],
)
def create_foot(payload: FootCreate, db: Session = Depends(get_db)):
    """登记一个板脚及其未垫高度。总脚数 2～6。"""
    foot_count = db.scalar(select(func.count()).select_from(Foot)) or 0
    if foot_count >= 6:
        raise HTTPException(status_code=409, detail="板脚至多 6 个")
    _check_foot_labels_free(db, payload.label)
    foot = Foot(label=payload.label, unshimmed_height_dmm=payload.unshimmed_height_dmm)
    db.add(foot)
    db.flush()
    db.add(HeightRecord(foot_id=foot.id, height_dmm=payload.unshimmed_height_dmm))
    db.commit()
    db.refresh(foot)
    return foot


@app.get("/feet", response_model=list[FootOut], tags=["板脚"])
def list_feet(db: Session = Depends(get_db)):
    """列出全部板脚的最新状态。"""
    return db.scalars(select(Foot).order_by(Foot.id)).all()


@app.get("/feet/{foot_id}", response_model=FootDetailOut, tags=["板脚"])
def get_foot(foot_id: int, db: Session = Depends(get_db)):
    """查看一个板脚及其高度、紧固历史（最新在前）。"""
    foot = db.scalar(
        select(Foot)
        .where(Foot.id == foot_id)
        .options(
            selectinload(Foot.height_records),
            selectinload(Foot.tightening_records),
        )
    )
    if foot is None:
        raise HTTPException(status_code=404, detail=f"板脚 {foot_id} 不存在")
    foot.height_records.sort(key=lambda r: (r.recorded_at, r.id), reverse=True)
    foot.tightening_records.sort(key=lambda r: (r.recorded_at, r.id), reverse=True)
    return foot


@app.delete("/feet/{foot_id}", response_model=DeletedOut, tags=["板脚"])
def delete_foot(foot_id: int, db: Session = Depends(get_db)):
    """删除一个板脚（历史单据保留快照）。"""
    foot = _get_or_404(db, Foot, foot_id, "板脚")
    db.delete(foot)
    db.commit()
    return DeletedOut()


@app.post(
    "/feet/{foot_id}/height-correction",
    response_model=FootOut,
    tags=["板脚"],
)
def correct_height(
    foot_id: int, payload: HeightCorrection, db: Session = Depends(get_db)
):
    """更正未垫高度：更新最新状态并追加一条高度记录。"""
    foot = _get_or_404(db, Foot, foot_id, "板脚")
    foot.unshimmed_height_dmm = payload.unshimmed_height_dmm
    foot.updated_at = utcnow()
    db.add(HeightRecord(foot_id=foot.id, height_dmm=payload.unshimmed_height_dmm))
    db.commit()
    db.refresh(foot)
    return foot


@app.post(
    "/feet/{foot_id}/tightening",
    response_model=FootOut,
    tags=["板脚"],
)
def record_tightening(
    foot_id: int, payload: TighteningUpdate, db: Session = Depends(get_db)
):
    """登记脚已拧紧及实际叠法；也可传 tightened=false 撤销紧固。"""
    foot = _get_or_404(db, Foot, foot_id, "板脚")
    _validate_stack_ids(db, payload.actual_stack)
    if not payload.tightened and payload.actual_stack:
        raise HTTPException(
            status_code=422, detail="未拧紧的脚不应登记实际叠法"
        )
    foot.tightened = payload.tightened
    foot.actual_stack = sorted(payload.actual_stack)
    foot.updated_at = utcnow()
    db.add(
        TighteningRecord(
            foot_id=foot.id,
            tightened=payload.tightened,
            actual_stack=sorted(payload.actual_stack),
        )
    )
    db.commit()
    db.refresh(foot)
    return foot


@app.get(
    "/feet/{foot_id}/records",
    tags=["板脚"],
)
def list_records(foot_id: int, db: Session = Depends(get_db)):
    """按时间倒序列出一个脚的更正与紧固记录。"""
    foot = _get_or_404(db, Foot, foot_id, "板脚")
    heights = db.scalars(
        select(HeightRecord)
        .where(HeightRecord.foot_id == foot.id)
        .order_by(HeightRecord.recorded_at.desc(), HeightRecord.id.desc())
    ).all()
    tightenings = db.scalars(
        select(TighteningRecord)
        .where(TighteningRecord.foot_id == foot.id)
        .order_by(TighteningRecord.recorded_at.desc(), TighteningRecord.id.desc())
    ).all()
    return {
        "foot_id": foot.id,
        "foot_label": foot.label,
        "height_records": [HeightRecordOut.model_validate(r) for r in heights],
        "tightening_records": [
            TighteningRecordOut.model_validate(r) for r in tightenings
        ],
    }


# ------------------------------------------------------------------- sheets


def _build_payload(
    feet: tuple[FootSnapshot, ...],
    shims: tuple[ShimSnapshot, ...],
    outcome: solver.SolveOutcome | None,
    reason: str | None,
) -> SheetPayload:
    """Assemble the sheet content purely from the snapshot (no ORM, no DB)."""
    candidate_heights = outcome.candidate_heights_dmm if outcome else ()
    label_by_id = {s.id: s.label for s in shims}
    feet_by_id = {f.id: f for f in feet}
    lines: list[LinePayload] = []

    if outcome is not None and outcome.plan is not None:
        plan = outcome.plan
        feasible = True
        target_height_dmm = plan.target_height_dmm
        rework_count = plan.rework_count
        total_pieces = plan.total_pieces
        usage = {label_by_id[k]: v for k, v in plan.usage.items()}
        kept_usage = {label_by_id[k]: v for k, v in plan.kept_usage.items()}
        new_usage = {label_by_id[k]: v for k, v in plan.new_usage.items()}
        for foot_plan in plan.feet:
            foot = feet_by_id[foot_plan.foot_id]
            lines.append(
                LinePayload(
                    foot_id=foot.id,
                    foot_label=foot.label,
                    tightened=foot.tightened,
                    actual_stack=list(foot.actual_stack),
                    required_add_dmm=foot_plan.required_add_dmm,
                    stack=list(foot_plan.stack),
                    rework=foot_plan.rework,
                )
            )
    else:
        # Even with no solution, keep one line per foot so the
        # tightened/actual records remain visible on the sheet.
        feasible = False
        target_height_dmm = None
        rework_count = 0
        total_pieces = 0
        usage = {}
        kept_usage = {}
        new_usage = {}
        for foot in feet:
            lines.append(
                LinePayload(
                    foot_id=foot.id,
                    foot_label=foot.label,
                    tightened=foot.tightened,
                    actual_stack=list(foot.actual_stack),
                    required_add_dmm=None,  # no suggestion was possible
                    stack=[],
                    rework=False,
                )
            )

    return SheetPayload(
        feasible=feasible,
        reason=reason,
        target_height_dmm=target_height_dmm,
        rework_count=rework_count,
        total_pieces=total_pieces,
        candidate_heights_dmm=tuple(candidate_heights),
        shim_types=tuple(s.to_catalogue() for s in shims),
        usage=usage,
        kept_usage=kept_usage,
        new_usage=new_usage,
        foot_states=tuple(f.to_state() for f in feet),
        lines=tuple(lines),
    )


def _new_sheet_objects(payload: SheetPayload, detached_foot_ids: set[int]) -> ShimSheet:
    """Build fresh ORM objects for one persist attempt."""
    sheet = ShimSheet(
        feasible=payload.feasible,
        reason=payload.reason,
        target_height_dmm=payload.target_height_dmm,
        rework_count=payload.rework_count,
        total_pieces=payload.total_pieces,
        candidate_heights_dmm=list(payload.candidate_heights_dmm),
        shim_types=[dict(t) for t in payload.shim_types],
        usage=dict(payload.usage),
        kept_usage=dict(payload.kept_usage),
        new_usage=dict(payload.new_usage),
        foot_states=[dict(s) for s in payload.foot_states],
    )
    for line in payload.lines:
        sheet.lines.append(
            SheetLine(
                foot_id=None if line.foot_id in detached_foot_ids else line.foot_id,
                foot_label=line.foot_label,
                tightened=line.tightened,
                actual_stack=list(line.actual_stack),
                required_add_dmm=line.required_add_dmm,
                stack=list(line.stack),
                rework=line.rework,
            )
        )
    return sheet


def _persist_payload(
    db: Session, payload: SheetPayload, feet: tuple[FootSnapshot, ...]
) -> int:
    """Persist an immutable sheet payload in a short write transaction.

    A foot may be deleted while the solver runs, either before this function
    reads the current ids or inside the write window.  Such a line cannot keep
    a live foreign key, so it is stored with ``foot_id = NULL``; the original
    number still lives in the sheet's foot snapshot and is restored on every
    query.  Each attempt builds brand-new ORM objects, so a rollback leaves no
    stale state behind and a write error never stores a half-sheet.
    """
    snapshot_ids = [f.id for f in feet]
    last_exc: Exception | None = None

    for attempt in range(2):
        try:
            if attempt == 0:
                existing_ids = set(
                    db.scalars(select(Foot.id).where(Foot.id.in_(snapshot_ids)))
                )
                detached = set(snapshot_ids) - existing_ids
            else:
                # Retry after a foreign-key race: detach every line key.  No
                # data is lost because all numbers remain in foot_states.
                detached = set(snapshot_ids)

            sheet = _new_sheet_objects(payload, detached)
            db.add(sheet)
            db.commit()
            return sheet.id
        except OperationalError as exc:
            db.rollback()
            last_exc = exc
            if attempt == 0 and "locked" in str(exc).lower():
                logger.warning("sheet write hit a database lock, retrying once")
                continue
            logger.error("failed to persist shim sheet: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="配垫单写入失败，请重试；本次单据未保存",
            ) from exc
        except IntegrityError as exc:
            db.rollback()
            last_exc = exc
            if attempt == 0:
                logger.warning("sheet write hit a persistence race, retrying once")
                continue
            logger.error("failed to persist shim sheet: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="配垫单写入失败；本次单据未保存",
            ) from exc
        except Exception as exc:  # pragma: no cover - defensive safety net
            db.rollback()
            logger.error("failed to persist shim sheet: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="配垫单写入失败；本次单据未保存",
            ) from exc

    raise HTTPException(  # pragma: no cover
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="配垫单写入失败；本次单据未保存",
    ) from last_exc


@app.post(
    "/sheets",
    response_model=ShimSheetOut,
    status_code=status.HTTP_201_CREATED,
    tags=["配垫单"],
)
def create_sheet(db: Session = Depends(get_db)):
    """按开单瞬间的已提交实况开一张配垫单。

    * 每脚至多两片，垫后同高，各厚度用量不超过总片数
    * 目标：先尽量减少返工脚数，再尽量减少垫片总片数
    * 保留原叠法的紧固脚继续占用其已实装垫片
    * 只出建议，不改实装记录；无解时同样保留单据并说明原因
    * 参与求解和归档的板脚、实装叠法与垫片目录取自同一份实况快照；
      求解期间现场的更正、库存调整或删脚不影响本单，也无需等待求解结束
    """
    # 1) One consistent, already-committed snapshot; the read lock is
    #    released immediately afterwards.
    feet, shims = _capture_snapshot(db)

    # 2) Pure computation outside any database transaction.
    reason: str | None = None
    if len(feet) < 2 or len(feet) > 6:
        reason = f"板脚数量须为 2～6 个，当前 {len(feet)} 个"
        outcome: solver.SolveOutcome | None = None
    else:
        try:
            outcome = solver.solve(
                [f.to_spec() for f in feet],
                [s.to_spec() for s in shims],
            )
        except ValueError as exc:  # malformed stored data should not 500
            outcome = None
            reason = f"数据不完整，无法配垫：{exc}"
        if outcome is not None and outcome.plan is None:
            reason = outcome.reason

    # 3) Build immutable sheet content from the snapshot, then persist it in
    #    a short write transaction that tolerates feet deleted meanwhile.
    payload = _build_payload(feet, shims, outcome, reason)
    sheet_id = _persist_payload(db, payload, feet)
    return _load_sheet(db, sheet_id)


@app.get("/sheets", response_model=list[SheetSummaryOut], tags=["配垫单"])
def list_sheets(
    limit: int = Query(50, ge=1, le=200), db: Session = Depends(get_db)
):
    """列出配垫单（最新在前）。"""
    return db.scalars(
        select(ShimSheet).order_by(ShimSheet.id.desc()).limit(limit)
    ).all()


@app.get("/sheets/{sheet_id}", response_model=ShimSheetOut, tags=["配垫单"])
def get_sheet(sheet_id: int, db: Session = Depends(get_db)):
    """查看一张配垫单的完整内容。"""
    return _load_sheet(db, sheet_id)
