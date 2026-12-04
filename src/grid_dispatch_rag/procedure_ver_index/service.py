from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from grid_dispatch_rag.procedure_ver_index.contracts import (
    BASIS_CURRENT_BATCH,
    BASIS_INHERITED,
    BASIS_LEGACY,
    COVERAGE_DEPENDS_ON_EARLIER,
    COVERAGE_EXPIRED,
    COVERAGE_MISSING,
    COVERAGE_SHADOWED,
    COVERAGE_SUPPORTED,
    COVERAGE_WITHDRAWN,
    BatchAlreadyWithdrawnError,
    BatchPublishResult,
    BatchSupportAssessment,
    BatchWithdrawResult,
    ClauseBasis,
    ClauseDocument,
    EffectiveOverlapError,
    OverlapConflict,
    ProcedureBatchError,
    ProcedureValidationError,
    ProcedureVersion,
    StaleProcedureVersionError,
    parse_iso_utc,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def intervals_overlap(
    start_a: datetime,
    end_a: datetime | None,
    start_b: datetime,
    end_b: datetime | None,
) -> tuple[bool, datetime | None, datetime | None]:
    """左闭右开区间 [start, end) 重叠判定；首尾相接 [T1, T2) 与 [T2, T3) 视为不重叠。"""
    overlap_start = max(start_a, start_b)
    if end_a is None and end_b is None:
        return True, overlap_start, None
    if end_a is None:
        return overlap_start < end_b, overlap_start, end_b
    if end_b is None:
        return overlap_start < end_a, overlap_start, end_a
    overlap_end = min(end_a, end_b)
    return overlap_start < overlap_end, overlap_start, overlap_end


class ProcedureVersionIndex:
    """配网倒闸规程修订版本库与条款索引（SQLite WAL + 时间窗重叠检测 + 世代递增）。"""

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self._db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS index_meta (
                    meta_key TEXT PRIMARY KEY,
                    meta_value INTEGER NOT NULL
                );
                INSERT OR IGNORE INTO index_meta (meta_key, meta_value) VALUES ('index_generation', 1);

                CREATE TABLE IF NOT EXISTS procedure_versions (
                    procedure_code TEXT NOT NULL,
                    version_label TEXT NOT NULL,
                    substation_id TEXT NOT NULL,
                    category TEXT NOT NULL,
                    clearance TEXT NOT NULL,
                    status TEXT NOT NULL,
                    effective_from TEXT NOT NULL,
                    effective_to TEXT,
                    declared_effective_to TEXT,
                    effective_to_truncated INTEGER NOT NULL DEFAULT 0,
                    title TEXT NOT NULL,
                    lock_revision INTEGER NOT NULL DEFAULT 1,
                    overlap_flag INTEGER NOT NULL DEFAULT 0,
                    batch_id TEXT,
                    batch_mode TEXT NOT NULL DEFAULT 'FULL',
                    replaces_version_label TEXT,
                    superseded_by_batch TEXT,
                    publish_seq INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (procedure_code, version_label)
                );

                CREATE TABLE IF NOT EXISTS procedure_clauses (
                    clause_id TEXT PRIMARY KEY,
                    procedure_code TEXT NOT NULL,
                    version_label TEXT NOT NULL,
                    clause_no TEXT NOT NULL,
                    clause_slot TEXT NOT NULL DEFAULT '',
                    text TEXT NOT NULL,
                    equipment_tags_json TEXT NOT NULL,
                    exposure_rank INTEGER NOT NULL DEFAULT 1,
                    FOREIGN KEY (procedure_code, version_label)
                        REFERENCES procedure_versions(procedure_code, version_label)
                        ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_proc_sub_status ON procedure_versions(substation_id, status);

                CREATE TABLE IF NOT EXISTS procedure_batches (
                    batch_id TEXT PRIMARY KEY,
                    substation_id TEXT NOT NULL,
                    batch_mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    published_at TEXT NOT NULL,
                    publish_seq INTEGER NOT NULL,
                    withdrawn_at TEXT,
                    note TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS procedure_batch_versions (
                    batch_id TEXT NOT NULL,
                    procedure_code TEXT NOT NULL,
                    version_label TEXT NOT NULL,
                    replaced_version_label TEXT,
                    PRIMARY KEY (batch_id, procedure_code, version_label),
                    FOREIGN KEY (batch_id) REFERENCES procedure_batches(batch_id)
                );
                CREATE INDEX IF NOT EXISTS idx_batch_seq ON procedure_batches(publish_seq);

                CREATE TABLE IF NOT EXISTS procedure_batch_rollbacks (
                    restore_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    procedure_code TEXT NOT NULL,
                    version_label TEXT NOT NULL,
                    effective_to_at_withdraw TEXT,
                    restored_at TEXT NOT NULL
                );
                """
            )
            self._migrate_schema(conn)

    def _migrate_schema(self, conn: sqlite3.Connection) -> None:
        """对既有数据库做向前兼容的列补齐（旧库无批次列时自动增补）。"""
        existing_cols = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(procedure_versions)").fetchall()
        }
        additions = {
            "declared_effective_to": "TEXT",
            "effective_to_truncated": "INTEGER NOT NULL DEFAULT 0",
            "batch_id": "TEXT",
            "batch_mode": "TEXT NOT NULL DEFAULT 'FULL'",
            "replaces_version_label": "TEXT",
            "superseded_by_batch": "TEXT",
            "publish_seq": "INTEGER NOT NULL DEFAULT 0",
        }
        for column, decl in additions.items():
            if column not in existing_cols:
                conn.execute(f"ALTER TABLE procedure_versions ADD COLUMN {column} {decl}")
        clause_cols = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(procedure_clauses)").fetchall()
        }
        if "clause_slot" not in clause_cols:
            conn.execute(
                "ALTER TABLE procedure_clauses ADD COLUMN clause_slot TEXT NOT NULL DEFAULT ''"
            )

    def get_generation(self) -> int:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT meta_value FROM index_meta WHERE meta_key = 'index_generation'"
            ).fetchone()
            return int(row["meta_value"]) if row else 1

    def _bump_generation(self, conn: sqlite3.Connection) -> int:
        conn.execute(
            "UPDATE index_meta SET meta_value = meta_value + 1 WHERE meta_key = 'index_generation'"
        )
        row = conn.execute(
            "SELECT meta_value FROM index_meta WHERE meta_key = 'index_generation'"
        ).fetchone()
        return int(row["meta_value"])

    def compute_corpus_digest(self) -> str:
        versions = self.list_versions(active_only=False)
        canonical = [item.to_dict() for item in sorted(versions, key=lambda v: (v.procedure_code, v.version_label))]
        raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    def detect_overlaps(self, candidate: ProcedureVersion) -> list[OverlapConflict]:
        """检测同规程编码与已有 ACTIVE 版本在 [effective_from, effective_to) 上是否重叠（TRAP-25）。"""
        cand_start = parse_iso_utc(candidate.effective_from)
        cand_end = parse_iso_utc(candidate.effective_to)
        if cand_start is None:
            raise ProcedureValidationError("candidate.effective_from 非法")

        existing_versions = self.list_versions(
            procedure_code=candidate.procedure_code,
            active_only=True,
        )
        conflicts: list[OverlapConflict] = []
        for existing in existing_versions:
            if existing.version_label == candidate.version_label:
                continue
            ex_start = parse_iso_utc(existing.effective_from)
            ex_end = parse_iso_utc(existing.effective_to)
            if ex_start is None:
                continue
            overlapped, ov_start, ov_end = intervals_overlap(ex_start, ex_end, cand_start, cand_end)
            if overlapped and ov_start is not None:
                conflicts.append(
                    OverlapConflict(
                        procedure_code=candidate.procedure_code,
                        existing_version=existing.version_label,
                        candidate_version=candidate.version_label,
                        overlap_start=_format_utc(ov_start) or candidate.effective_from,
                        overlap_end=_format_utc(ov_end),
                    )
                )
        return conflicts

    def register_version(
        self,
        procedure: ProcedureVersion,
        *,
        strict_overlap: bool = True,
    ) -> tuple[ProcedureVersion, list[OverlapConflict]]:
        """登记规程版本；若与现行版本时间窗重叠，严格模式拒绝，非严格模式标记 OVERLAP_CONFLICT。"""
        procedure.validate()
        conflicts: list[OverlapConflict] = []
        effective_status = procedure.status
        if procedure.status == "ACTIVE":
            conflicts = self.detect_overlaps(procedure)
            if conflicts:
                if strict_overlap:
                    raise EffectiveOverlapError(tuple(conflicts))
                effective_status = "OVERLAP_CONFLICT"

        now = _utc_now_iso()
        with self._connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM procedure_versions WHERE procedure_code = ? AND version_label = ?",
                (procedure.procedure_code, procedure.version_label),
            ).fetchone()
            if exists is not None:
                raise ProcedureValidationError(
                    f"规程版本已存在: {procedure.procedure_code}@{procedure.version_label}"
                )
            conn.execute(
                """
                INSERT INTO procedure_versions (
                    procedure_code, version_label, substation_id, category,
                    clearance, status, effective_from, effective_to, declared_effective_to,
                    title, lock_revision, overlap_flag, batch_id, batch_mode,
                    replaces_version_label, publish_seq, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    procedure.procedure_code,
                    procedure.version_label,
                    procedure.substation_id,
                    procedure.category,
                    procedure.clearance,
                    effective_status,
                    procedure.effective_from,
                    procedure.effective_to,
                    procedure.own_effective_to,
                    procedure.title,
                    procedure.lock_revision,
                    1 if conflicts else 0,
                    procedure.batch_id,
                    procedure.batch_mode,
                    procedure.replaces_version_label,
                    procedure.publish_seq,
                    now,
                ),
            )
            for clause in procedure.clauses:
                conn.execute(
                    """
                    INSERT INTO procedure_clauses (
                        clause_id, procedure_code, version_label, clause_no, clause_slot,
                        text, equipment_tags_json, exposure_rank
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clause.clause_id,
                        procedure.procedure_code,
                        procedure.version_label,
                        clause.clause_no,
                        clause.slot_key,
                        clause.text,
                        json.dumps(list(clause.equipment_tags), ensure_ascii=False),
                        clause.exposure_rank,
                    ),
                )
            self._bump_generation(conn)

        stored = self.get_version(procedure.procedure_code, procedure.version_label)
        assert stored is not None
        return stored, conflicts

    def seed_procedures(self, procedures: Iterable[ProcedureVersion]) -> int:
        count = 0
        for proc in procedures:
            if self.get_version(proc.procedure_code, proc.version_label) is None:
                self.register_version(proc, strict_overlap=True)
                count += 1
        return count

    def supersede_and_publish(
        self,
        old_version_label: str,
        expected_old_lock_rev: int,
        new_procedure: ProcedureVersion,
    ) -> tuple[ProcedureVersion, int]:
        """以原子事务将旧规程截断至新版本生效时刻并置为 SUPERSEDED，随后发布新版本并递增世代。"""
        new_procedure.validate()
        new_start = parse_iso_utc(new_procedure.effective_from)
        if new_start is None:
            raise ProcedureValidationError("新规程生效时间非法")
        now = _utc_now_iso()
        with self._connect() as conn:
            old_row = conn.execute(
                "SELECT * FROM procedure_versions WHERE procedure_code = ? AND version_label = ?",
                (new_procedure.procedure_code, old_version_label),
            ).fetchone()
            if old_row is None:
                raise StaleProcedureVersionError(
                    new_procedure.procedure_code, old_version_label, expected_old_lock_rev, None
                )
            actual_rev = int(old_row["lock_revision"])
            if actual_rev != expected_old_lock_rev:
                raise StaleProcedureVersionError(
                    new_procedure.procedure_code, old_version_label, expected_old_lock_rev, actual_rev
                )
            old_start = parse_iso_utc(str(old_row["effective_from"]))
            if old_start is not None and new_start <= old_start:
                raise ProcedureValidationError("新版本生效时间必须晚于旧版本生效时间")
            cursor = conn.execute(
                """
                UPDATE procedure_versions
                SET status = 'SUPERSEDED', effective_to = ?, lock_revision = lock_revision + 1, updated_at = ?
                WHERE procedure_code = ? AND version_label = ? AND lock_revision = ?
                """,
                (
                    new_procedure.effective_from,
                    now,
                    new_procedure.procedure_code,
                    old_version_label,
                    expected_old_lock_rev,
                ),
            )
            if cursor.rowcount != 1:
                raise StaleProcedureVersionError(
                    new_procedure.procedure_code, old_version_label, expected_old_lock_rev, actual_rev
                )
            conn.execute(
                """
                INSERT INTO procedure_versions (
                    procedure_code, version_label, substation_id, category,
                    clearance, status, effective_from, effective_to, declared_effective_to,
                    title, lock_revision, overlap_flag, batch_id, batch_mode,
                    replaces_version_label, publish_seq, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?, ?, ?, ?)
                """,
                (
                    new_procedure.procedure_code,
                    new_procedure.version_label,
                    new_procedure.substation_id,
                    new_procedure.category,
                    new_procedure.clearance,
                    "ACTIVE",
                    new_procedure.effective_from,
                    new_procedure.effective_to,
                    new_procedure.own_effective_to,
                    new_procedure.title,
                    new_procedure.batch_id,
                    new_procedure.batch_mode,
                    new_procedure.replaces_version_label,
                    new_procedure.publish_seq,
                    now,
                ),
            )
            for clause in new_procedure.clauses:
                conn.execute(
                    """
                    INSERT INTO procedure_clauses (
                        clause_id, procedure_code, version_label, clause_no, clause_slot,
                        text, equipment_tags_json, exposure_rank
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clause.clause_id,
                        new_procedure.procedure_code,
                        new_procedure.version_label,
                        clause.clause_no,
                        clause.slot_key,
                        clause.text,
                        json.dumps(list(clause.equipment_tags), ensure_ascii=False),
                        clause.exposure_rank,
                    ),
                )
            generation = self._bump_generation(conn)
        published = self.get_version(new_procedure.procedure_code, new_procedure.version_label)
        assert published is not None
        return published, generation

    def revoke_version(
        self,
        procedure_code: str,
        version_label: str,
        expected_lock_rev: int,
    ) -> tuple[ProcedureVersion, int]:
        now = _utc_now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT lock_revision FROM procedure_versions WHERE procedure_code = ? AND version_label = ?",
                (procedure_code, version_label),
            ).fetchone()
            if row is None:
                raise StaleProcedureVersionError(procedure_code, version_label, expected_lock_rev, None)
            actual_rev = int(row["lock_revision"])
            if actual_rev != expected_lock_rev:
                raise StaleProcedureVersionError(procedure_code, version_label, expected_lock_rev, actual_rev)
            cursor = conn.execute(
                """
                UPDATE procedure_versions
                SET status = 'REVOKED', lock_revision = lock_revision + 1, updated_at = ?
                WHERE procedure_code = ? AND version_label = ? AND lock_revision = ?
                """,
                (now, procedure_code, version_label, expected_lock_rev),
            )
            if cursor.rowcount != 1:
                raise StaleProcedureVersionError(procedure_code, version_label, expected_lock_rev, actual_rev)
            generation = self._bump_generation(conn)
        revoked = self.get_version(procedure_code, version_label)
        assert revoked is not None
        return revoked, generation

    # ------------------------------------------------------------------
    # 批次发布 / 整批切换 / 安全撤回 / 有效条款解析
    # ------------------------------------------------------------------
    def get_batch(self, batch_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM procedure_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if row is None:
                return None
            mapping_rows = conn.execute(
                """
                SELECT procedure_code, version_label, replaced_version_label
                FROM procedure_batch_versions WHERE batch_id = ?
                """,
                (batch_id,),
            ).fetchall()
        payload = dict(row)
        payload["versions"] = [dict(item) for item in mapping_rows]
        return payload

    def list_batches(
        self,
        *,
        substation_id: str | None = None,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        filters: list[str] = []
        params: list[object] = []
        if substation_id:
            filters.append("substation_id = ?")
            params.append(substation_id)
        if status:
            filters.append("status = ?")
            params.append(status.upper())
        where = f" WHERE {' AND '.join(filters)}" if filters else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM procedure_batches{where} ORDER BY publish_seq ASC",
                params,
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                mapping_rows = conn.execute(
                    """
                    SELECT procedure_code, version_label, replaced_version_label
                    FROM procedure_batch_versions WHERE batch_id = ?
                    """,
                    (row["batch_id"],),
                ).fetchall()
                item = dict(row)
                item["versions"] = [dict(m) for m in mapping_rows]
                result.append(item)
            return result

    def _next_publish_seq(self, conn: sqlite3.Connection) -> int:
        row = conn.execute(
            "SELECT COALESCE(MAX(publish_seq), 0) AS seq FROM procedure_batches"
        ).fetchone()
        return int(row["seq"]) + 1

    def publish_batch(
        self,
        procedures: Iterable[ProcedureVersion],
        *,
        batch_id: str | None = None,
        substation_id: str | None = None,
        batch_mode: str = "FULL",
        note: str = "",
    ) -> BatchPublishResult:
        """成批发布规程条款：在单个事务内整批原子切换，同一答复绝不混用新旧版。

        整批原子性保证：任意一条版本校验（时间窗重叠 / 主键冲突）失败即整体回滚，
        不会出现“半批已发布、半批仍是旧版”的中间态。发布完成后世代只递增一次，
        因此并发问答看到的要么全是旧批、要么全是新批。
        """
        mode = batch_mode.strip().upper()
        if mode not in ("FULL", "PARTIAL"):
            raise ProcedureValidationError(f"非法批次模式: {batch_mode}")
        candidates = [ProcedureVersion.from_dict(p.to_dict()) for p in procedures]
        if not candidates:
            raise ProcedureValidationError("批量发布至少需要 1 个规程版本")

        resolved_substation = substation_id or candidates[0].substation_id
        for cand in candidates:
            cand.validate()
            if cand.substation_id != resolved_substation:
                raise ProcedureValidationError(
                    f"批量发布仅支持单一变电站，混入 {cand.substation_id}"
                )

        # FULL 批整规程接管，不允许同规程出现重复编码；PARTIAL 批必须存在可继承的前批。
        codes_seen: set[str] = set()
        for cand in candidates:
            if cand.procedure_code in codes_seen:
                raise ProcedureValidationError(
                    f"同一批次内规程编码重复: {cand.procedure_code}"
                )
            codes_seen.add(cand.procedure_code)

        now = _utc_now_iso()
        assigned_batch = batch_id or f"BATCH-{uuid.uuid4().hex[:10].upper()}"
        with self._connect() as conn:
            if conn.execute(
                "SELECT 1 FROM procedure_batches WHERE batch_id = ?", (assigned_batch,)
            ).fetchone() is not None:
                raise ProcedureValidationError(f"批次编号已存在: {assigned_batch}")

            if mode == "PARTIAL":
                for cand in candidates:
                    prior = conn.execute(
                        """
                        SELECT 1 FROM procedure_versions
                        WHERE procedure_code = ? AND status = 'ACTIVE'
                          AND effective_from <= ?
                        LIMIT 1
                        """,
                        (cand.procedure_code, cand.effective_from),
                    ).fetchone()
                    if prior is None:
                        raise ProcedureValidationError(
                            f"PARTIAL 批次要求规程 {cand.procedure_code} 存在前批可继承版本"
                        )
                    # PARTIAL 批不改写全部槽位，前批继续 ACTIVE；按槽位发布序解析，
                    # 因此允许时间窗重叠，由槽位优先级与继承语义消解。

            publish_seq = self._next_publish_seq(conn)
            ph_keys = ",".join("?" for _ in candidates)
            exists = conn.execute(
                f"SELECT procedure_code, version_label FROM procedure_versions "
                f"WHERE procedure_code IN ({ph_keys})",
                tuple(c.procedure_code for c in candidates),
            ).fetchall()
            existing_keys = {(r["procedure_code"], r["version_label"]) for r in exists}
            for cand in candidates:
                if (cand.procedure_code, cand.version_label) in existing_keys:
                    raise ProcedureValidationError(
                        f"规程版本已存在: {cand.procedure_code}@{cand.version_label}"
                    )

            # 记录被替换的旧版本（同规程）以支持安全撤回回滚
            superseded_labels: list[str] = []
            version_replacements: dict[str, str | None] = {}
            for cand in candidates:
                previous = conn.execute(
                    """
                    SELECT version_label, effective_from FROM procedure_versions
                    WHERE procedure_code = ? AND status IN ('ACTIVE', 'OVERLAP_CONFLICT')
                    ORDER BY effective_from DESC, version_label DESC
                    """,
                    (cand.procedure_code,),
                ).fetchall()
                if mode == "FULL":
                    # FULL 批整体接管：截断并置旧版 SUPERSEDED。
                    # 新版本生效时刻必须不早于任一被接管旧版本，否则截断后仍会重叠。
                    cand_start = parse_iso_utc(cand.effective_from)
                    for prev in previous:
                        if str(prev["version_label"]) == cand.version_label:
                            continue
                        prev_start = parse_iso_utc(str(prev["effective_from"]))
                        if cand_start is None or prev_start is None or cand_start < prev_start:
                            raise ProcedureValidationError(
                                f"新版本 {cand.version_label} 生效时刻不得早于旧版 {prev['version_label']}"
                            )
                    for prev in previous:
                        if str(prev["version_label"]) == cand.version_label:
                            continue
                        superseded_labels.append(f"{cand.procedure_code}@{prev['version_label']}")
                    immediate = previous[0]["version_label"] if previous else None
                    version_replacements[cand.version_label] = (
                        str(immediate) if immediate is not None and str(immediate) != cand.version_label else None
                    )
                    for prev in previous:
                        if str(prev["version_label"]) == cand.version_label:
                            continue
                        # 保留原始声明的有效截止时刻，供撤回回滚恢复
                        conn.execute(
                            """
                            UPDATE procedure_versions
                            SET status = 'SUPERSEDED',
                                declared_effective_to = CASE
                                    WHEN effective_to_truncated = 1 THEN declared_effective_to
                                    ELSE effective_to
                                END,
                                effective_to_truncated = 1,
                                superseded_by_batch = ?,
                                effective_to = ?,
                                lock_revision = lock_revision + 1, updated_at = ?
                            WHERE procedure_code = ? AND version_label = ?
                            """,
                            (assigned_batch, cand.effective_from, now, cand.procedure_code, str(prev["version_label"])),
                        )
                else:
                    # PARTIAL 批只改写部分槽位，前批继续 ACTIVE 以支撑未改写条款
                    version_replacements[cand.version_label] = None

            # 插入整批新版本
            for cand in candidates:
                replaced_label = version_replacements.get(cand.version_label)
                conn.execute(
                    """
                    INSERT INTO procedure_versions (
                        procedure_code, version_label, substation_id, category,
                        clearance, status, effective_from, effective_to, declared_effective_to,
                        title, lock_revision, overlap_flag, batch_id, batch_mode,
                        replaces_version_label, publish_seq, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?, 1, 0, ?, ?, ?, ?, ?)
                    """,
                    (
                        cand.procedure_code,
                        cand.version_label,
                        cand.substation_id,
                        cand.category,
                        cand.clearance,
                        cand.effective_from,
                        cand.own_effective_to,
                        cand.own_effective_to,
                        cand.title,
                        assigned_batch,
                        mode,
                        replaced_label,
                        publish_seq,
                        now,
                    ),
                )
                for clause in cand.clauses:
                    conn.execute(
                        """
                        INSERT INTO procedure_clauses (
                            clause_id, procedure_code, version_label, clause_no, clause_slot,
                            text, equipment_tags_json, exposure_rank
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clause.clause_id,
                            cand.procedure_code,
                            cand.version_label,
                            clause.clause_no,
                            clause.slot_key,
                            clause.text,
                            json.dumps(list(clause.equipment_tags), ensure_ascii=False),
                            clause.exposure_rank,
                        ),
                    )

            conn.execute(
                """
                INSERT INTO procedure_batches (
                    batch_id, substation_id, batch_mode, status,
                    published_at, publish_seq, withdrawn_at, note
                ) VALUES (?, ?, ?, 'PUBLISHED', ?, ?, NULL, ?)
                """,
                (assigned_batch, resolved_substation, mode, now, publish_seq, note),
            )
            for cand in candidates:
                conn.execute(
                    """
                    INSERT INTO procedure_batch_versions (
                        batch_id, procedure_code, version_label, replaced_version_label
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (
                        assigned_batch,
                        cand.procedure_code,
                        cand.version_label,
                        version_replacements.get(cand.version_label),
                    ),
                )
            generation = self._bump_generation(conn)

        published_versions = tuple(
            self.get_version(c.procedure_code, c.version_label) for c in candidates
        )
        assert all(item is not None for item in published_versions)
        return BatchPublishResult(
            batch_id=assigned_batch,
            index_generation=generation,
            published_versions=tuple(v for v in published_versions if v is not None),
            superseded_versions=tuple(superseded_labels),
            batch_mode=mode,
        )

    def withdraw_batch(self, batch_id: str) -> BatchWithdrawResult:
        """安全撤回整批规程：仅回滚本批仍未被后批取代的条款。

        关键防护：
        - 后批（publish_seq 更大）已独立生效的条款绝不误删，仍可被检索到；
        - 本批版本若其后已被后批升版接管（status != ACTIVE 或无同槽位新条款），
          则只标记撤回、不恢复旧版本，避免覆盖后批；
        - 回滚时按原始声明的 effective_to 恢复，已过期条款不会因回滚重新进入召回；
        - 撤回在同一事务内完成，世代只递增一次。
        """
        now = _utc_now_iso()
        with self._connect() as conn:
            batch_row = conn.execute(
                "SELECT * FROM procedure_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            if batch_row is None:
                raise ProcedureValidationError(f"未找到批次: {batch_id}")
            if str(batch_row["status"]) == "WITHDRAWN":
                raise BatchAlreadyWithdrawnError(batch_id)

            batch_seq = int(batch_row["publish_seq"])
            mapping_rows = conn.execute(
                """
                SELECT procedure_code, version_label, replaced_version_label
                FROM procedure_batch_versions WHERE batch_id = ?
                """,
                (batch_id,),
            ).fetchall()

            reverted: list[str] = []
            withdrawn_only: list[str] = []
            preserved_batches: set[str] = set()
            preserved_clauses: list[str] = []
            expired_clauses: list[str] = []

            target_dt = datetime.now(timezone.utc)
            for item in mapping_rows:
                code = str(item["procedure_code"])
                ver = str(item["version_label"])
                replaced = item["replaced_version_label"]
                version_row = conn.execute(
                    "SELECT * FROM procedure_versions WHERE procedure_code = ? AND version_label = ?",
                    (code, ver),
                ).fetchone()
                if version_row is None:
                    continue

                # 找出本批版本之后（publish_seq 更大）仍在生效的同规程版本
                later_rows = conn.execute(
                    """
                    SELECT v.version_label, v.status, v.batch_id, v.publish_seq, v.batch_mode
                    FROM procedure_versions v
                    WHERE v.procedure_code = ? AND v.batch_id IS NOT NULL
                      AND v.batch_id != ? AND v.publish_seq > ?
                      AND v.status = 'ACTIVE'
                    ORDER BY v.publish_seq ASC
                    """,
                    (code, batch_id, batch_seq),
                ).fetchall()

                # 后批已独立生效的条款必须保留：整批撤回不得误删
                later_full_takeover = False
                for later in later_rows:
                    preserved_batches.add(str(later["batch_id"]))
                    if str(later["batch_mode"]) == "FULL":
                        later_full_takeover = True
                    clause_rows = conn.execute(
                        "SELECT clause_id FROM procedure_clauses WHERE procedure_code = ? AND version_label = ?",
                        (code, str(later["version_label"]),
                        )).fetchall()
                    preserved_clauses.extend(str(r["clause_id"]) for r in clause_rows)

                # 本批版本置为 WITHDRAWN（不删除其条款，保留供审计追溯）
                conn.execute(
                    """
                    UPDATE procedure_versions
                    SET status = 'WITHDRAWN', lock_revision = lock_revision + 1,
                        effective_to = ?, updated_at = ?
                    WHERE procedure_code = ? AND version_label = ?
                    """,
                    (now, now, code, ver),
                )
                withdrawn_only.append(f"{code}@{ver}")

                # 若后批已 FULL 接管整规程，则本批前端版本不再回滚复活；
                # 若后批仅 PARTIAL 接管部分槽位，则回滚被本批接管的所有旧版以支撑其余槽位。
                if not later_full_takeover:
                    # 识别被本批截断的旧版本：优先按本批 publish_seq 匹配 superseded_by_batch，
                    # 兼容历史数据时退回到 replaces_version_label。
                    superseded_rows = conn.execute(
                        """
                        SELECT * FROM procedure_versions
                        WHERE procedure_code = ? AND status = 'SUPERSEDED'
                          AND (batch_id IS NULL OR batch_id != ?)
                          AND (superseded_by_batch = ? OR version_label = ?)
                        """,
                        (code, batch_id, batch_id, str(replaced) if replaced is not None else ""),
                    ).fetchall()
                    for old_row in superseded_rows:
                        # 旧版本原始有效截止时刻：若被升版截断过则取 declared_effective_to
                        # （该值可能为 NULL，代表原本无限期有效）。
                        truncated = (
                            int(old_row["effective_to_truncated"] or 0)
                            if "effective_to_truncated" in old_row.keys()
                            else 1
                        )
                        declared_to = old_row["declared_effective_to"]
                        if truncated:
                            original_to = str(declared_to) if declared_to is not None else None
                        else:
                            original_to = (
                                None
                                if old_row["effective_to"] is None
                                else str(old_row["effective_to"])
                            )
                        old_label = str(old_row["version_label"])
                        # 已过期条款不得因回滚重新进入召回
                        old_end_dt = parse_iso_utc(original_to)
                        if old_end_dt is not None and target_dt >= old_end_dt:
                            clause_rows = conn.execute(
                                "SELECT clause_id FROM procedure_clauses WHERE procedure_code = ? AND version_label = ?",
                                (code, old_label),
                            ).fetchall()
                            expired_clauses.extend(str(r["clause_id"]) for r in clause_rows)
                            continue
                        conn.execute(
                            """
                            UPDATE procedure_versions
                            SET status = 'ACTIVE', effective_to = ?,
                                effective_to_truncated = 0, superseded_by_batch = NULL,
                                lock_revision = lock_revision + 1, updated_at = ?
                            WHERE procedure_code = ? AND version_label = ?
                            """,
                            (original_to, now, code, old_label),
                        )
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO procedure_batch_rollbacks (
                                restore_id, batch_id, procedure_code, version_label, restored_at
                            ) VALUES (?, ?, ?, ?, ?)
                            """,
                            (
                                f"RB-{uuid.uuid4().hex[:10].upper()}",
                                batch_id,
                                code,
                                old_label,
                                now,
                            ),
                        )
                        reverted.append(f"{code}@{old_label}")

            conn.execute(
                """
                UPDATE procedure_batches
                SET status = 'WITHDRAWN', withdrawn_at = ?
                WHERE batch_id = ?
                """,
                (now, batch_id),
            )
            generation = self._bump_generation(conn)

        return BatchWithdrawResult(
            batch_id=batch_id,
            index_generation=generation,
            reverted_version_labels=tuple(reverted),
            withdrawn_only_version_labels=tuple(withdrawn_only),
            preserved_later_batch_ids=tuple(sorted(preserved_batches)),
            preserved_later_clause_ids=tuple(sorted(set(preserved_clauses))),
            expired_clause_ids=tuple(sorted(set(expired_clauses))),
        )

    def get_version(self, procedure_code: str, version_label: str) -> ProcedureVersion | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM procedure_versions WHERE procedure_code = ? AND version_label = ?",
                (procedure_code, version_label),
            ).fetchone()
            if row is None:
                return None
            return self._hydrate_version(conn, row)

    def list_versions(
        self,
        *,
        procedure_code: str | None = None,
        substation_id: str | None = None,
        active_only: bool = True,
    ) -> list[ProcedureVersion]:
        clauses_sql: list[str] = []
        params: list[object] = []
        if procedure_code:
            clauses_sql.append("procedure_code = ?")
            params.append(procedure_code)
        if substation_id:
            clauses_sql.append("substation_id = ?")
            params.append(substation_id)
        if active_only:
            clauses_sql.append("status = 'ACTIVE'")
        where_part = f" WHERE {' AND '.join(clauses_sql)}" if clauses_sql else ""
        sql = f"SELECT * FROM procedure_versions{where_part} ORDER BY procedure_code ASC, effective_from ASC"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
            return [self._hydrate_version(conn, row) for row in rows]

    def query_active_clauses(
        self,
        *,
        substation_id: str | None = None,
        as_of: str | None = None,
    ) -> list[ClauseDocument]:
        """返回在给定时刻 as_of 处于左闭右开有效窗内的全部现行有效条款。

        以条款槽位（clause_slot）为粒度解析：同一槽位只采用发布序最靠后的现行版本，
        因此同一答复绝不混用同一槽位的新旧版；后批为 PARTIAL 批次时未改写的槽位
        仍由前批现行版本支撑，并标注 basis_kind=INHERITED_FROM_EARLIER_BATCH。
        解析在单个读事务内完成，保证并发换版时得到一致快照。
        """
        clauses, _ = self.snapshot_effective_clauses(substation_id=substation_id, as_of=as_of)
        return clauses

    def snapshot_effective_clauses(
        self,
        *,
        substation_id: str | None = None,
        as_of: str | None = None,
    ) -> tuple[list[ClauseDocument], int]:
        """在单个读事务内解析现行有效条款并同时返回 index_generation，避免换版撕裂读。"""
        target_dt = parse_iso_utc(as_of) if as_of else datetime.now(timezone.utc)
        with self._connect() as conn:
            conn.execute("BEGIN")
            version_rows = conn.execute(
                "SELECT * FROM procedure_versions ORDER BY procedure_code ASC,"
                " publish_seq DESC, effective_from DESC, version_label DESC"
            ).fetchall()
            gen_row = conn.execute(
                "SELECT meta_value FROM index_meta WHERE meta_key = 'index_generation'"
            ).fetchone()
            generation = int(gen_row["meta_value"]) if gen_row else 1
            versions = [self._hydrate_version(conn, row) for row in version_rows]
        return (
            self._resolve_effective_clauses(versions, substation_id=substation_id, target_dt=target_dt),
            generation,
        )

    @staticmethod
    def _in_window(proc: ProcedureVersion, target_dt: datetime | None) -> bool:
        if target_dt is None:
            return True
        start_dt = parse_iso_utc(proc.effective_from)
        end_dt = parse_iso_utc(proc.effective_to)
        if start_dt is None:
            return False
        if target_dt < start_dt:
            return False
        if end_dt is not None and target_dt >= end_dt:
            return False
        return True

    def _resolve_effective_clauses(
        self,
        versions: list[ProcedureVersion],
        *,
        substation_id: str | None,
        target_dt: datetime | None,
    ) -> list[ClauseDocument]:
        from dataclasses import replace

        grouped: dict[str, list[ProcedureVersion]] = {}
        for ver in versions:
            if substation_id and ver.substation_id != substation_id:
                continue
            grouped.setdefault(ver.procedure_code, []).append(ver)

        results: list[ClauseDocument] = []
        epoch = datetime.min.replace(tzinfo=timezone.utc)
        for code in sorted(grouped):
            ordered = sorted(
                grouped[code],
                key=lambda v: (v.publish_seq, parse_iso_utc(v.effective_from) or epoch, v.version_label),
                reverse=True,
            )
            active_in_window = [v for v in ordered if v.status == "ACTIVE" and self._in_window(v, target_dt)]
            if not active_in_window:
                continue
            newest_active = active_in_window[0]
            newest_slots = {c.slot_key for c in newest_active.clauses}

            chosen: dict[str, ClauseDocument] = {}
            for ver in active_in_window:
                for clause in ver.clauses:
                    if clause.slot_key in chosen:
                        continue
                    if ver.version_label == newest_active.version_label:
                        basis = (
                            BASIS_CURRENT_BATCH if ver.batch_id else BASIS_LEGACY
                        )
                    elif newest_active.batch_mode == "PARTIAL" and clause.slot_key not in newest_slots:
                        basis = BASIS_INHERITED
                    else:
                        # 后批未覆盖该槽位（例如前批 PARTIAL 被后批 PARTIAL 叠加）仍视为继承
                        basis = BASIS_INHERITED
                    chosen[clause.slot_key] = replace(
                        clause,
                        batch_id=ver.batch_id,
                        basis_kind=basis,
                        supporting_batch_id=ver.batch_id,
                        version_label=ver.version_label,
                    )
            results.extend(chosen[slot] for slot in sorted(chosen))
        return results

    def assess_batch_support(
        self,
        batch_id: str,
        *,
        as_of: str | None = None,
    ) -> BatchSupportAssessment:
        """判定指定批次在 as_of 时刻还能支撑哪些条款、哪些已由后批接管或依赖前批。"""
        target_dt = parse_iso_utc(as_of) if as_of else datetime.now(timezone.utc)
        with self._connect() as conn:
            batch_row = conn.execute(
                "SELECT * FROM procedure_batches WHERE batch_id = ?", (batch_id,)
            ).fetchone()
            mapping_rows = conn.execute(
                """
                SELECT procedure_code, version_label FROM procedure_batch_versions WHERE batch_id = ?
                """,
                (batch_id,),
            ).fetchall()
            version_rows = conn.execute(
                "SELECT * FROM procedure_versions ORDER BY procedure_code ASC,"
                " publish_seq DESC, effective_from DESC, version_label DESC"
            ).fetchall()
            versions = [self._hydrate_version(conn, row) for row in version_rows]
        _ = batch_row
        effective = self._resolve_effective_clauses(versions, substation_id=None, target_dt=target_dt)
        effective_by_slot = {(c.procedure_code, c.slot_key): c for c in effective}
        version_lookup = {(v.procedure_code, v.version_label): v for v in versions}

        supported: list[str] = []
        shadowed: list[str] = []
        depends_batches: set[str] = set()
        unsupported: list[dict[str, Any]] = []

        for mapping in mapping_rows:
            code = str(mapping["procedure_code"])
            ver_label = str(mapping["version_label"])
            version = version_lookup.get((code, ver_label))
            if version is None:
                unsupported.append(
                    {"procedure_code": code, "version_label": ver_label, "code": COVERAGE_MISSING}
                )
                continue
            if version.status == "WITHDRAWN":
                unsupported.append(
                    {"procedure_code": code, "version_label": ver_label, "code": COVERAGE_WITHDRAWN,
                     "detail": "本批已被撤回"}
                )
                continue
            if not self._in_window(version, target_dt):
                unsupported.append(
                    {"procedure_code": code, "version_label": ver_label, "code": COVERAGE_EXPIRED,
                     "detail": "版本已超出有效时间窗，回滚不得重新召回"}
                )
                continue
            for clause in version.clauses:
                eff = effective_by_slot.get((code, clause.slot_key))
                if eff is None:
                    unsupported.append(
                        {"procedure_code": code, "version_label": ver_label,
                         "clause_id": clause.clause_id, "code": COVERAGE_EXPIRED,
                         "detail": "该槽位在目标时刻无现行条款"}
                    )
                    continue
                if eff.clause_id == clause.clause_id:
                    supported.append(clause.clause_id)
                elif eff.supporting_batch_id and eff.supporting_batch_id != batch_id and \
                        eff.version_label != ver_label:
                    # 该槽位已被后批或其它批次接管
                    shadowed.append(clause.clause_id)
                else:
                    shadowed.append(clause.clause_id)
            # 本批为 PARTIAL 时，未改写槽位依赖前批
            if version.batch_mode == "PARTIAL":
                for eff in effective:
                    if eff.procedure_code == code and eff.slot_key not in {c.slot_key for c in version.clauses}:
                        if eff.supporting_batch_id and eff.supporting_batch_id != batch_id:
                            depends_batches.add(eff.supporting_batch_id)
                        elif eff.batch_id:
                            depends_batches.add(eff.batch_id)
                        else:
                            depends_batches.add("LEGACY")
        return BatchSupportAssessment(
            batch_id=batch_id,
            as_of=as_of,
            supported_clause_ids=tuple(sorted(supported)),
            shadowed_clause_ids=tuple(sorted(shadowed)),
            depends_on_earlier_batch_ids=tuple(sorted(depends_batches)),
            unsupported=tuple(unsupported),
        )

    def batch_basis_for_clause(self, clause_id: str) -> ClauseBasis | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT c.clause_id, c.clause_no, c.clause_slot, c.procedure_code, c.version_label,
                       v.batch_id
                FROM procedure_clauses c
                JOIN procedure_versions v
                  ON c.procedure_code = v.procedure_code AND c.version_label = v.version_label
                WHERE c.clause_id = ?
                """,
                (clause_id,),
            ).fetchone()
        if row is None:
            return None
        batch = str(row["batch_id"]) if row["batch_id"] is not None else None
        return ClauseBasis(
            clause_id=str(row["clause_id"]),
            procedure_code=str(row["procedure_code"]),
            version_label=str(row["version_label"]),
            batch_id=batch,
            basis_kind=BASIS_CURRENT_BATCH if batch else BASIS_LEGACY,
            clause_no=str(row["clause_slot"] or row["clause_no"]),
        )


    def get_clause_status(self, clause_id: str) -> dict[str, object] | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT c.clause_id, c.clause_no, c.procedure_code, c.version_label,
                       v.status, v.substation_id, v.category, v.clearance,
                       v.effective_from, v.effective_to
                FROM procedure_clauses c
                JOIN procedure_versions v
                  ON c.procedure_code = v.procedure_code AND c.version_label = v.version_label
                WHERE c.clause_id = ?
                """,
                (clause_id,),
            ).fetchone()
            if row is None:
                return None
            return dict(row)

    @staticmethod
    def _hydrate_version(conn: sqlite3.Connection, row: sqlite3.Row) -> ProcedureVersion:
        clause_rows = conn.execute(
            """
            SELECT * FROM procedure_clauses
            WHERE procedure_code = ? AND version_label = ?
            ORDER BY clause_no ASC, clause_id ASC
            """,
            (row["procedure_code"], row["version_label"]),
        ).fetchall()
        row_keys = set(row.keys())
        batch_id = str(row["batch_id"]) if "batch_id" in row_keys and row["batch_id"] is not None else None
        declared_to = (
            row["declared_effective_to"]
            if "declared_effective_to" in row_keys
            else None
        )
        clauses = tuple(
            ClauseDocument(
                clause_id=str(crow["clause_id"]),
                procedure_code=str(row["procedure_code"]),
                version_label=str(row["version_label"]),
                substation_id=str(row["substation_id"]),
                category=str(row["category"]),
                clearance=str(row["clearance"]),
                clause_no=str(crow["clause_no"]),
                text=str(crow["text"]),
                equipment_tags=tuple(json.loads(crow["equipment_tags_json"])),
                exposure_rank=int(crow["exposure_rank"]),
                status=str(row["status"]),
                clause_slot=str(crow["clause_slot"] or crow["clause_no"]),
                batch_id=batch_id,
                basis_kind=BASIS_CURRENT_BATCH if batch_id else BASIS_LEGACY,
                supporting_batch_id=batch_id,
            )
            for crow in clause_rows
        )
        return ProcedureVersion(
            procedure_code=str(row["procedure_code"]),
            version_label=str(row["version_label"]),
            substation_id=str(row["substation_id"]),
            category=str(row["category"]),
            clearance=str(row["clearance"]),
            status=str(row["status"]),
            effective_from=str(row["effective_from"]),
            effective_to=row["effective_to"],
            title=str(row["title"]),
            clauses=clauses,
            lock_revision=int(row["lock_revision"]),
            batch_id=batch_id,
            batch_mode=str(row["batch_mode"]) if "batch_mode" in row_keys else "FULL",
            declared_effective_to=declared_to,
            replaces_version_label=(
                str(row["replaces_version_label"])
                if "replaces_version_label" in row_keys and row["replaces_version_label"] is not None
                else None
            ),
            publish_seq=int(row["publish_seq"]) if "publish_seq" in row_keys else 0,
        )
