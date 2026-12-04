from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

VALID_PROC_STATUSES: frozenset[str] = frozenset(
    {"ACTIVE", "SUPERSEDED", "REVOKED", "WITHDRAWN", "OVERLAP_CONFLICT"}
)

VALID_BATCH_STATUSES: frozenset[str] = frozenset({"PUBLISHED", "WITHDRAWN", "SUPERSEDED"})
VALID_BATCH_MODES: frozenset[str] = frozenset({"FULL", "PARTIAL"})

# 条款版本依据种类：同一答复内不得混用新旧版，但可显式标注来自前批的继承条款。
BASIS_CURRENT_BATCH = "CURRENT_BATCH"
BASIS_INHERITED = "INHERITED_FROM_EARLIER_BATCH"
BASIS_LEGACY = "LEGACY_VERSION"

# 批次对单个条款槽位的支撑判定。
COVERAGE_SUPPORTED = "SUPPORTED_BY_BATCH"
COVERAGE_SHADOWED = "SHADOWED_BY_LATER_BATCH"
COVERAGE_DEPENDS_ON_EARLIER = "DEPENDS_ON_EARLIER_BATCH"
COVERAGE_EXPIRED = "UNSUPPORTED_EXPIRED"
COVERAGE_WITHDRAWN = "UNSUPPORTED_WITHDRAWN"
COVERAGE_MISSING = "UNSUPPORTED_MISSING"


def parse_iso_utc(raw: str | None) -> datetime | None:
    if raw is None or not str(raw).strip():
        return None
    normalized = str(raw).strip()
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    parsed = datetime.fromisoformat(normalized)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class ProcedureValidationError(ValueError):
    """规程版本或条款结构不合法时抛出。"""


class EffectiveOverlapError(ValueError):
    """同规程编码在半开生效时间窗 [start, end) 出现重叠时抛出（TRAP-25）。"""

    def __init__(self, conflicts: tuple[OverlapConflict, ...]) -> None:
        self.conflicts = conflicts
        summary = ", ".join(
            f"{item.procedure_code}:{item.existing_version} vs {item.candidate_version}"
            for item in conflicts
        )
        super().__init__(f"检测到规程生效时间窗重叠冲突: {summary}")


class StaleProcedureVersionError(RuntimeError):
    """规程修订乐观锁版本号冲突（TRAP-26）。"""

    def __init__(self, procedure_code: str, version_label: str, expected_rev: int, actual_rev: int | None) -> None:
        self.procedure_code = procedure_code
        self.version_label = version_label
        self.expected_rev = expected_rev
        self.actual_rev = actual_rev
        super().__init__(
            f"规程 {procedure_code}@{version_label} 乐观锁不匹配: 期望={expected_rev}, 当前={actual_rev}"
        )


class ProcedureBatchError(RuntimeError):
    """规程批次发布/撤回事务失败时抛出（整批失败，整体回滚）。"""


class BatchAlreadyWithdrawnError(ProcedureBatchError):
    def __init__(self, batch_id: str) -> None:
        self.batch_id = batch_id
        super().__init__(f"批次 {batch_id} 已被撤回，不能重复撤回")


@dataclass(frozen=True)
class OverlapConflict:
    procedure_code: str
    existing_version: str
    candidate_version: str
    overlap_start: str
    overlap_end: str | None
    interval_notation: str = "[effective_from, effective_to)"

    def to_dict(self) -> dict[str, Any]:
        return {
            "procedure_code": self.procedure_code,
            "existing_version": self.existing_version,
            "candidate_version": self.candidate_version,
            "overlap_start": self.overlap_start,
            "overlap_end": self.overlap_end,
            "interval_notation": self.interval_notation,
        }


@dataclass(frozen=True)
class ClauseDocument:
    clause_id: str
    procedure_code: str
    version_label: str
    substation_id: str
    category: str
    clearance: str
    clause_no: str
    text: str
    equipment_tags: tuple[str, ...]
    exposure_rank: int = 1
    status: str = "ACTIVE"
    clause_slot: str = ""
    batch_id: str | None = None
    basis_kind: str = BASIS_LEGACY
    supporting_batch_id: str | None = None

    def validate(self) -> None:
        if not self.clause_id.strip() or not self.text.strip():
            raise ProcedureValidationError("clause_id 与条款正文均不能为空")
        if self.exposure_rank < 1:
            raise ProcedureValidationError("exposure_rank 必须 >= 1")
        if not (self.clause_slot or self.clause_no).strip():
            raise ProcedureValidationError("clause_no / clause_slot 不能为空")

    @property
    def slot_key(self) -> str:
        return (self.clause_slot or self.clause_no).strip()

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "procedure_code": self.procedure_code,
            "version_label": self.version_label,
            "substation_id": self.substation_id,
            "category": self.category,
            "clearance": self.clearance,
            "clause_no": self.clause_no,
            "text": self.text,
            "equipment_tags": list(self.equipment_tags),
            "exposure_rank": self.exposure_rank,
            "status": self.status,
            "clause_slot": self.slot_key,
            "batch_id": self.batch_id,
            "basis_kind": self.basis_kind,
            "supporting_batch_id": self.supporting_batch_id,
        }


@dataclass(frozen=True)
class ProcedureVersion:
    procedure_code: str
    version_label: str
    substation_id: str
    category: str
    clearance: str
    status: str
    effective_from: str
    effective_to: str | None
    title: str
    clauses: tuple[ClauseDocument, ...]
    lock_revision: int = 1
    interval_notation: str = "[effective_from, effective_to)"
    batch_id: str | None = None
    batch_mode: str = "FULL"
    declared_effective_to: str | None = None
    replaces_version_label: str | None = None
    publish_seq: int = 0

    @property
    def own_effective_to(self) -> str | None:
        """返回该版本发布时声明的原始有效截止时刻（不被后续升版截断所覆盖）。"""
        return self.declared_effective_to if self.declared_effective_to is not None else self.effective_to

    def validate(self) -> None:
        if not self.procedure_code.strip() or not self.version_label.strip():
            raise ProcedureValidationError("procedure_code 与 version_label 不能为空")
        if self.status not in VALID_PROC_STATUSES:
            raise ProcedureValidationError(f"非法规程状态: {self.status}")
        if self.batch_mode not in VALID_BATCH_MODES:
            raise ProcedureValidationError(f"非法批次模式: {self.batch_mode}")
        start_dt = parse_iso_utc(self.effective_from)
        end_dt = parse_iso_utc(self.effective_to)
        if start_dt is None:
            raise ProcedureValidationError("effective_from 必须为合法 ISO-8601 时间")
        if end_dt is not None and end_dt <= start_dt:
            raise ProcedureValidationError(
                f"半开区间 [effective_from, effective_to) 要求 effective_to > effective_from"
            )
        if not self.clauses:
            raise ProcedureValidationError("规程版本至少包含 1 条正文条款")
        for clause in self.clauses:
            clause.validate()

    def to_dict(self) -> dict[str, Any]:
        return {
            "procedure_code": self.procedure_code,
            "version_label": self.version_label,
            "substation_id": self.substation_id,
            "category": self.category,
            "clearance": self.clearance,
            "status": self.status,
            "effective_from": self.effective_from,
            "effective_to": self.effective_to,
            "title": self.title,
            "lock_revision": self.lock_revision,
            "interval_notation": self.interval_notation,
            "batch_id": self.batch_id,
            "batch_mode": self.batch_mode,
            "declared_effective_to": self.own_effective_to,
            "replaces_version_label": self.replaces_version_label,
            "publish_seq": self.publish_seq,
            "clauses": [clause.to_dict() for clause in self.clauses],
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> ProcedureVersion:
        code = str(payload["procedure_code"]).strip()
        ver = str(payload["version_label"]).strip()
        substation_id = str(payload["substation_id"]).strip()
        category = str(payload["category"]).strip()
        clearance = str(payload["clearance"]).strip()
        status = str(payload.get("status", "ACTIVE")).strip().upper()
        clauses = tuple(
            ClauseDocument(
                clause_id=str(item["clause_id"]).strip(),
                procedure_code=code,
                version_label=ver,
                substation_id=substation_id,
                category=category,
                clearance=clearance,
                clause_no=str(item.get("clause_no", "1.0")).strip(),
                text=str(item["text"]).strip(),
                equipment_tags=tuple(str(tag).strip() for tag in item.get("equipment_tags", [])),
                exposure_rank=int(item.get("exposure_rank", 1)),
                status=status,
                clause_slot=str(item.get("clause_slot", item.get("clause_no", ""))).strip(),
            )
            for item in payload.get("clauses", [])
        )
        proc = cls(
            procedure_code=code,
            version_label=ver,
            substation_id=substation_id,
            category=category,
            clearance=clearance,
            status=status,
            effective_from=str(payload["effective_from"]).strip(),
            effective_to=payload.get("effective_to"),
            title=str(payload.get("title", "")).strip(),
            clauses=clauses,
            lock_revision=int(payload.get("lock_revision", 1)),
            batch_id=payload.get("batch_id"),
            batch_mode=str(payload.get("batch_mode", "FULL")).strip().upper(),
            declared_effective_to=payload.get("declared_effective_to"),
            replaces_version_label=payload.get("replaces_version_label"),
            publish_seq=int(payload.get("publish_seq", 0)),
        )
        proc.validate()
        return proc


@dataclass(frozen=True)
class ClauseBasis:
    """答复中单个条款实际采用的版本依据，供检索结果与审计台账显式说明。"""

    clause_id: str
    procedure_code: str
    version_label: str
    batch_id: str | None
    basis_kind: str
    clause_no: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "clause_id": self.clause_id,
            "procedure_code": self.procedure_code,
            "version_label": self.version_label,
            "batch_id": self.batch_id,
            "basis_kind": self.basis_kind,
            "clause_no": self.clause_no,
        }


@dataclass(frozen=True)
class BatchSupportAssessment:
    """判定某批次在给定时刻还能支撑哪些条款槽位、哪些已由后批接管或依赖前批。"""

    batch_id: str
    as_of: str | None
    supported_clause_ids: tuple[str, ...]
    shadowed_clause_ids: tuple[str, ...]
    depends_on_earlier_batch_ids: tuple[str, ...]
    unsupported: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "as_of": self.as_of,
            "supported_clause_ids": list(self.supported_clause_ids),
            "shadowed_clause_ids": list(self.shadowed_clause_ids),
            "depends_on_earlier_batch_ids": list(self.depends_on_earlier_batch_ids),
            "unsupported": list(self.unsupported),
        }


@dataclass(frozen=True)
class BatchPublishResult:
    batch_id: str
    index_generation: int
    published_versions: tuple[ProcedureVersion, ...]
    superseded_versions: tuple[str, ...]
    batch_mode: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "index_generation": self.index_generation,
            "published_versions": [item.to_dict() for item in self.published_versions],
            "superseded_versions": list(self.superseded_versions),
            "batch_mode": self.batch_mode,
        }


@dataclass(frozen=True)
class BatchWithdrawResult:
    batch_id: str
    index_generation: int
    reverted_version_labels: tuple[str, ...]
    withdrawn_only_version_labels: tuple[str, ...]
    preserved_later_batch_ids: tuple[str, ...]
    preserved_later_clause_ids: tuple[str, ...]
    expired_clause_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "index_generation": self.index_generation,
            "reverted_version_labels": list(self.reverted_version_labels),
            "withdrawn_only_version_labels": list(self.withdrawn_only_version_labels),
            "preserved_later_batch_ids": list(self.preserved_later_batch_ids),
            "preserved_later_clause_ids": list(self.preserved_later_clause_ids),
            "expired_clause_ids": list(self.expired_clause_ids),
        }
