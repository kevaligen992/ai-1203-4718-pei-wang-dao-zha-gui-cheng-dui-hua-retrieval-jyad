from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from grid_dispatch_rag.grounded_answer_synth import GroundedAnswerSynthesizer
from grid_dispatch_rag.procedure_ver_index import (
    BASIS_CURRENT_BATCH,
    BASIS_INHERITED,
    BatchAlreadyWithdrawnError,
    EffectiveOverlapError,
    ProcedureValidationError,
    ProcedureVersion,
    ProcedureVersionIndex,
)
from grid_dispatch_rag.scoped_clause_recall import ScopedClauseRecallService
from grid_dispatch_rag.substation_acl_store import AclRule, SubstationAclStore
from grid_dispatch_rag.turn_context_resolver import TurnContextResolver


def _clause(cid: str, slot: str, text: str, tags: list[str] | None = None) -> dict:
    return {
        "clause_id": cid,
        "clause_no": slot,
        "equipment_tags": tags or [],
        "exposure_rank": 2,
        "text": text,
    }


def _proc(
    code: str,
    ver: str,
    frm: str,
    to: str | None,
    clauses: list[dict],
    *,
    substation: str = "SUB-35KV-DONGCHENG",
    category: str = "BUS_TRANSFER",
    clearance: str = "STATION_OPS",
    mode: str = "FULL",
) -> ProcedureVersion:
    return ProcedureVersion.from_dict(
        {
            "procedure_code": code,
            "version_label": ver,
            "substation_id": substation,
            "category": category,
            "clearance": clearance,
            "status": "ACTIVE",
            "effective_from": frm,
            "effective_to": to,
            "title": ver,
            "batch_mode": mode,
            "clauses": clauses,
        }
    )


class TestProcedureBatchPublish(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "batch.sqlite"
        self.index = ProcedureVersionIndex(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_batch_publish_is_atomic_single_generation_bump(self) -> None:
        """整批发布在一个事务内完成，世代只递增一次，不会出现半批生效。"""
        gen_before = self.index.get_generation()
        result = self.index.publish_batch(
            [
                _proc("P-BUS", "v1", "2026-01-01T00:00:00Z", None, [_clause("C1", "4.1", "甲")]),
                _proc("P-GND", "v1", "2026-01-01T00:00:00Z", None,
                      [_clause("C2", "5.1", "乙")], category="GROUNDING"),
            ],
            batch_id="BATCH-A",
        )
        self.assertEqual(result.batch_mode, "FULL")
        self.assertEqual(result.index_generation, gen_before + 1)
        self.assertEqual(len(result.published_versions), 2)
        # 两条版本共处同一批次
        self.assertEqual({v.batch_id for v in result.published_versions}, {"BATCH-A"})
        clauses = self.index.query_active_clauses(as_of="2026-06-01T00:00:00Z")
        self.assertEqual({c.clause_id for c in clauses}, {"C1", "C2"})

    def test_batch_publish_rejects_duplicate_code_in_single_batch(self) -> None:
        with self.assertRaises(ProcedureValidationError):
            self.index.publish_batch(
                [
                    _proc("P1", "v1", "2026-01-01T00:00:00Z", None, [_clause("C1", "4.1", "甲")]),
                    _proc("P1", "v2", "2026-02-01T00:00:00Z", None, [_clause("C2", "4.1", "乙")]),
                ],
                batch_id="BATCH-DUP",
            )

    def test_batch_publish_overlap_rejected_without_partial_write(self) -> None:
        self.index.publish_batch(
            [_proc("P1", "v1", "2026-06-01T00:00:00Z", None,
                   [_clause("C1", "4.1", "甲")])],
            batch_id="BATCH-1",
        )
        # 整批中某条 FULL 版本起点早于旧版 → 校验失败，整批回滚不留残留
        with self.assertRaises(ProcedureValidationError):
            self.index.publish_batch(
                [
                    _proc("P2", "v1", "2026-01-01T00:00:00Z", None, [_clause("C2", "4.1", "乙")]),
                    _proc("P1", "v1.5", "2026-01-01T00:00:00Z", None, [_clause("C3", "4.1", "丙")]),
                ],
                batch_id="BATCH-2",
            )
        # 整批失败：P2 的批次不得残留
        self.assertIsNone(self.index.get_batch("BATCH-2"))
        self.assertIsNone(self.index.get_version("P2", "v1"))
        self.assertIsNotNone(self.index.get_version("P1", "v1"))

    def test_full_batch_rejects_version_starting_before_old(self) -> None:
        """FULL 批新版本生效时刻早于旧版会导致截断后仍重叠，必须拒绝。"""
        self.index.publish_batch(
            [_proc("P1", "v1", "2026-06-01T00:00:00Z", None, [_clause("C1", "4.1", "甲")])],
            batch_id="BATCH-OLD",
        )
        with self.assertRaises(ProcedureValidationError):
            self.index.publish_batch(
                [_proc("P1", "v0.9", "2026-01-01T00:00:00Z", None,
                       [_clause("C2", "4.1", "乙")])],
                batch_id="BATCH-EARLY",
            )
        self.assertIsNone(self.index.get_batch("BATCH-EARLY"))

    def test_mixed_version_never_in_single_answer_after_full_batch(self) -> None:
        """FULL 新批整批切换后，同一规程槽位只解析出新版本，答辩不混用新旧版。"""
        self.index.publish_batch(
            [_proc("P1", "v1", "2026-01-01T00:00:00Z", None,
                   [_clause("C1", "4.1", "旧甲"), _clause("C2", "4.2", "旧乙")])],
            batch_id="B1",
        )
        self.index.publish_batch(
            [_proc("P1", "v2", "2026-06-01T00:00:00Z", None,
                   [_clause("C1N", "4.1", "新甲"), _clause("C2N", "4.2", "新乙")])],
            batch_id="B2",
        )
        clauses = self.index.query_active_clauses(as_of="2026-07-01T00:00:00Z")
        self.assertEqual([c.clause_id for c in clauses], ["C1N", "C2N"])
        self.assertEqual({c.version_label for c in clauses}, {"v2"})
        self.assertEqual({c.batch_id for c in clauses}, {"B2"})
        # 旧版本被 SUPERSEDED，不再进入召回
        old = self.index.get_version("P1", "v1")
        assert old is not None
        self.assertEqual(old.status, "SUPERSEDED")

    def test_partial_batch_inherits_unrewritten_slots_from_earlier_batch(self) -> None:
        """后批只核准改写部分时，未改写槽位仍依赖前批并显式标注继承依据。"""
        self.index.publish_batch(
            [_proc("P1", "v1", "2026-01-01T00:00:00Z", None,
                   [_clause("C1", "4.1", "甲"), _clause("C2", "4.2", "乙")])],
            batch_id="B1",
        )
        self.index.publish_batch(
            [_proc("P1", "v2", "2026-06-01T00:00:00Z", None, [_clause("C1b", "4.1", "改写甲")],
                   mode="PARTIAL")],
            batch_id="B2",
            batch_mode="PARTIAL",
        )
        clauses = self.index.query_active_clauses(as_of="2026-07-01T00:00:00Z")
        by_id = {c.clause_id: c for c in clauses}
        self.assertEqual(by_id["C1b"].basis_kind, BASIS_CURRENT_BATCH)
        self.assertEqual(by_id["C1b"].batch_id, "B2")
        self.assertEqual(by_id["C2"].basis_kind, BASIS_INHERITED)
        self.assertEqual(by_id["C2"].batch_id, "B1")
        self.assertEqual(by_id["C2"].supporting_batch_id, "B1")

        assessment = self.index.assess_batch_support("B2", as_of="2026-07-01T00:00:00Z")
        self.assertEqual(assessment.supported_clause_ids, ("C1b",))
        self.assertEqual(assessment.depends_on_earlier_batch_ids, ("B1",))

    def test_withdraw_preserves_later_independent_batch_clauses(self) -> None:
        """撤回首（前）批时，后批已独立生效的条款绝不误删，仍能检索到。"""
        self.index.publish_batch(
            [_proc("P1", "v1", "2026-01-01T00:00:00Z", None, [_clause("C1", "4.1", "甲")])],
            batch_id="B1",
        )
        self.index.publish_batch(
            [_proc("P1", "v2", "2026-06-01T00:00:00Z", None,
                   [_clause("C1N", "4.1", "新甲"), _clause("C3", "4.3", "新乙")])],
            batch_id="B2",
        )
        result = self.index.withdraw_batch("B1")
        self.assertEqual(result.preserved_later_batch_ids, ("B2",))
        self.assertEqual(set(result.preserved_later_clause_ids), {"C1N", "C3"})
        clauses = self.index.query_active_clauses(as_of="2026-07-01T00:00:00Z")
        self.assertEqual({c.clause_id for c in clauses}, {"C1N", "C3"})

    def test_withdraw_partial_later_batch_keeps_both_batches_queryable(self) -> None:
        """撤回前批时，后批 PARTIAL 改写的槽位保留后批版本，未改写槽位回退到更前批。"""
        self.index.publish_batch(
            [_proc("P1", "v1", "2026-01-01T00:00:00Z", None,
                   [_clause("C1", "4.1", "甲"), _clause("C2", "4.2", "乙")])],
            batch_id="B1",
        )
        self.index.publish_batch(
            [_proc("P1", "v2", "2026-06-01T00:00:00Z", None, [_clause("C1b", "4.1", "改写甲")],
                   mode="PARTIAL")],
            batch_id="B2",
            batch_mode="PARTIAL",
        )
        # 撤回 B1 时应保留 B2（后批）已独立生效槽位
        result = self.index.withdraw_batch("B1")
        self.assertIn("B2", result.preserved_later_batch_ids)
        clauses = self.index.query_active_clauses(as_of="2026-07-01T00:00:00Z")
        ids = {c.clause_id for c in clauses}
        self.assertIn("C1b", ids)  # 后批改写条款仍在

    def test_withdraw_expired_rollback_never_recalls_expired_clause(self) -> None:
        """回滚目标旧版本有效窗已过期时，不得因撤回重新进入召回。"""
        self.index.publish_batch(
            [_proc("P1", "v1", "2026-01-01T00:00:00Z", "2026-03-01T00:00:00Z",
                   [_clause("C1", "4.1", "旧")])],
            batch_id="B1",
        )
        self.index.publish_batch(
            [_proc("P1", "v2", "2026-03-01T00:00:00Z", None, [_clause("C1N", "4.1", "新")])],
            batch_id="B2",
        )
        result = self.index.withdraw_batch("B2")
        self.assertIn("C1", result.expired_clause_ids)
        self.assertEqual(result.reverted_version_labels, ())
        clauses = self.index.query_active_clauses(as_of="2026-07-01T00:00:00Z")
        self.assertEqual(clauses, [])
        old = self.index.get_version("P1", "v1")
        assert old is not None
        self.assertEqual(old.status, "SUPERSEDED")
        self.assertEqual(old.effective_to, "2026-03-01T00:00:00Z")

    def test_withdraw_twice_rejected(self) -> None:
        self.index.publish_batch(
            [_proc("P1", "v1", "2026-01-01T00:00:00Z", None, [_clause("C1", "4.1", "甲")])],
            batch_id="B1",
        )
        self.index.withdraw_batch("B1")
        with self.assertRaises(BatchAlreadyWithdrawnError):
            self.index.withdraw_batch("B1")

    def test_withdraw_single_batch_restores_previous_version(self) -> None:
        """撤回唯一的新批应恢复被替换的旧版（仍处于有效窗内）。"""
        self.index.publish_batch(
            [_proc("P1", "v1", "2026-01-01T00:00:00Z", None, [_clause("C1", "4.1", "旧")])],
            batch_id="B1",
        )
        self.index.publish_batch(
            [_proc("P1", "v2", "2026-06-01T00:00:00Z", None, [_clause("C1N", "4.1", "新")])],
            batch_id="B2",
        )
        result = self.index.withdraw_batch("B2")
        self.assertEqual(result.reverted_version_labels, ("P1@v1",))
        clauses = self.index.query_active_clauses(as_of="2026-07-01T00:00:00Z")
        self.assertEqual({c.clause_id for c in clauses}, {"C1"})
        # 恢复后旧版显式回到 ACTIVE
        restored = self.index.get_version("P1", "v1")
        assert restored is not None
        self.assertEqual(restored.status, "ACTIVE")

    def test_withdraw_stacked_partial_batch_restores_all_superseded_predecessors(self) -> None:
        """多个 PARTIAL 批叠加后撤回中间批，应恢复其各槽位接管的所有前批版本。"""
        self.index.publish_batch(
            [_proc("P1", "v1", "2026-01-01T00:00:00Z", None,
                   [_clause("C1", "4.1", "甲"), _clause("C2", "4.2", "乙")])],
            batch_id="B1",
        )
        self.index.publish_batch(
            [_proc("P1", "v2", "2026-04-01T00:00:00Z", None, [_clause("C1b", "4.1", "改写甲")],
                   mode="PARTIAL")],
            batch_id="B2",
            batch_mode="PARTIAL",
        )
        self.index.publish_batch(
            [_proc("P1", "v3", "2026-08-01T00:00:00Z", None, [_clause("C2c", "4.2", "改写乙")],
                   mode="PARTIAL")],
            batch_id="B3",
            batch_mode="PARTIAL",
        )
        # B2 被 B3 之后发布但同为 PARTIAL，B2 版本未被截断 SUPERSEDED（仍 ACTIVE）；
        # 撤回 B2 应使其改写槽位回退，且保留 B3 后批
        before = {c.clause_id for c in self.index.query_active_clauses(as_of="2026-09-01T00:00:00Z")}
        self.assertIn("C1b", before)
        self.assertIn("C2c", before)
        result = self.index.withdraw_batch("B2")
        after = {c.clause_id for c in self.index.query_active_clauses(as_of="2026-09-01T00:00:00Z")}
        self.assertNotIn("C1b", after)  # B2 改写条款随撤回退出
        self.assertIn("C2c", after)  # B3 后批条款保留
        self.assertIn("C1", after)  # 槽位 4.1 回退到 B1
        self.assertIn("B3", result.preserved_later_batch_ids)

    def test_assess_support_shows_shadowed_slots_by_later_batch(self) -> None:
        self.index.publish_batch(
            [_proc("P1", "v1", "2026-01-01T00:00:00Z", None,
                   [_clause("C1", "4.1", "甲"), _clause("C2", "4.2", "乙")])],
            batch_id="B1",
        )
        self.index.publish_batch(
            [_proc("P1", "v2", "2026-06-01T00:00:00Z", None, [_clause("C1b", "4.1", "改写甲")],
                   mode="PARTIAL")],
            batch_id="B2",
            batch_mode="PARTIAL",
        )
        assessment = self.index.assess_batch_support("B1", as_of="2026-07-01T00:00:00Z")
        self.assertIn("C1", assessment.shadowed_clause_ids)
        self.assertIn("C2", assessment.supported_clause_ids)


class TestBatchIntegrationWithAnswer(unittest.TestCase):
    """验证检索答复携带实际采用的版本依据，并在 PARTIAL 批下标注继承关系。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "intg.sqlite"
        self.acl_store = SubstationAclStore(self.db_path)
        self.index = ProcedureVersionIndex(self.db_path)
        self._seed_acl()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _seed_acl(self) -> None:
        self.acl_store.create_rule(
            AclRule.from_dict(
                {
                    "rule_id": "ACL-I1",
                    "operator_id": "OP-DC",
                    "role": "SHIFT_OPERATOR",
                    "substation_id": "SUB-35KV-DONGCHENG",
                    "region": "EAST",
                    "max_clearance": "STATION_OPS",
                    "allowed_categories": ["BUS_TRANSFER"],
                    "effect": "ALLOW",
                    "priority": 60,
                }
            )
        )

    def _recall_and_answer(self, query: str):
        recall = ScopedClauseRecallService(self.acl_store, self.index)
        resolved = TurnContextResolver().resolve_turn(query)
        outcome = recall.recall(
            resolved, operator_id="OP-DC",
            substation_id="SUB-35KV-DONGCHENG", as_of="2026-07-01T00:00:00Z",
        )
        synth = GroundedAnswerSynthesizer()
        answer = synth.synthesize(resolved, outcome)
        return outcome, answer

    def test_answer_carries_current_batch_basis(self) -> None:
        self.index.publish_batch(
            [_proc("DL-OP-35KV-BUS", "v1", "2026-01-01T00:00:00Z", None,
                   [_clause("CL-BUS-1", "4.1", "10kV II段母线倒母线前必须先退出母联备自投压板再合上100母联断路器。",
                            ["10kV_BUS_II", "BUS_TIE_100", "BZT"])])],
            batch_id="BATCH-CUR",
        )
        outcome, answer = self._recall_and_answer("10kV II段母线倒母线前备自投压板和母联断路器怎么操作？")
        self.assertEqual(outcome.status_code, "OK")
        self.assertEqual(answer.answer_status, "ANSWERED")
        self.assertIn("BATCH-CUR", answer.effective_batch_ids)
        self.assertIn("现行批次 BATCH-CUR", answer.answer_text)
        self.assertEqual(answer.version_basis[0]["batch_id"], "BATCH-CUR")
        self.assertEqual(answer.version_basis[0]["basis_kind"], BASIS_CURRENT_BATCH)
        self.assertIsNone(outcome.mixed_version_warning)

    def test_partial_batch_answer_marks_inherited_clause(self) -> None:
        self.index.publish_batch(
            [_proc("DL-OP-35KV-BUS", "v1", "2026-01-01T00:00:00Z", None,
                   [_clause("CL-A", "4.1", "倒母线前先退备自投压板并合上100母联断路器。",
                            ["10kV_BUS_II", "BUS_TIE_100", "BZT"])])],
            batch_id="BATCH-OLD",
        )
        self.index.publish_batch(
            [_proc("DL-OP-35KV-BUS", "v2", "2026-06-01T00:00:00Z", None,
                   [_clause("CL-B", "4.2", "负荷转移后断开电压互感器二次空气开关并切换母差保护。",
                            ["10kV_BUS_II", "PT_10KV", "PROTECTION"])],
                   mode="PARTIAL")],
            batch_id="BATCH-NEW",
            batch_mode="PARTIAL",
        )
        # 询问未改写槽位：应命中的是前批继承条款，并显式标注继承来源
        outcome, answer = self._recall_and_answer("倒母线前备自投压板和100母联断路器怎么操作？")
        self.assertEqual(answer.answer_status, "ANSWERED")
        basis = {item["clause_id"]: item for item in answer.version_basis}
        self.assertIn("CL-A", basis)
        self.assertEqual(basis["CL-A"]["basis_kind"], BASIS_INHERITED)
        self.assertEqual(basis["CL-A"]["supporting_batch_id"], "BATCH-OLD")
        self.assertIn("继承自前批 BATCH-OLD", answer.answer_text)


if __name__ == "__main__":
    unittest.main()
