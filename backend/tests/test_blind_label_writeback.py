import hashlib
import json
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app import main as _app  # register the knowledge model relationships
from app.core.database import Base
from app.models.blind_labeling import BlindLabelLearningReview
from app.models.knowledge import Category, Knowledge, KnowledgeChangeLog, KnowledgeSearchEmbedding, KnowledgeStatus, KnowledgeVectorTask
from app.models.user import User
from app.services import blind_label_writeback as wb
from scripts import apply_blind_knowledge_correction as cli


PLAN_DIGEST = "d" * 64


def _knowledge():
    return Knowledge(id="article", title="合成检修说明", category_id="demo", created_by="synthetic",
                     business_type="self_operated", knowledge_origin="business_accumulation",
                     status=KnowledgeStatus.PUBLISHED,
                     content={"blocks": [{"type": "text", "value": "前。旧规则。后。"},
                                         {"type": "image", "media_id": "untouched"}]})


def _plan(item, **updates):
    return wb.ApprovedCorrection(schema_version=1, work_order_id="w-demo", review_id=1,
        evidence_version="a" * 64, knowledge_id=item.id, knowledge_version=wb._knowledge_version(item),
        approved_by_user_id="editor-id", proof_sha256="b" * 64, proof_kind="independent_case_comparison",
        verdict="exact_change_verified", before="旧规则。", after="新规则。", **updates)


@pytest.fixture
def seeded(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        k = _knowledge()
        db.add_all([Category(id="demo", name="demo"), k,
                    User(id="editor-id", username="independent-editor", password_hash="unused", role="super_admin")])
        db.add(KnowledgeSearchEmbedding(id="old-vector", knowledge_id=k.id, embedding_model="test",
                  embedding_kind="content", content_hash="synthetic", embedding_dimension=1024, embedding=[], source_text="synthetic"))
        db.commit()
        p = _plan(k)
        review = BlindLabelLearningReview(id=1, reviewer_id="different-reviewer", issue_type="knowledge_issue",
                                          evidence_version="a" * 64, knowledge_id=k.id,
                                          knowledge_version=p.knowledge_version)
        evidence = {"evidence_version": "a" * 64, "candidates": [{"knowledge_id": k.id, "knowledge_state": "snapshot_matches",
                                                                   "knowledge_version": p.knowledge_version}]}
        monkeypatch.setattr(wb, "_review_context", lambda *_a, **_kw: (evidence, review, {}))
        yield db, k, p, review, evidence
    engine.dispose()


def test_preview_atomic_apply_audit_queue_and_idempotence(seeded):
    db, k, p, _, _ = seeded
    expected_old = k.content
    assert wb.apply_approved_correction(db, p, PLAN_DIGEST, apply=False)["status"] == "ready"
    assert k.content == expected_old and db.query(KnowledgeSearchEmbedding).count() == 1
    assert db.query(KnowledgeChangeLog).count() == db.query(KnowledgeVectorTask).count() == 0
    assert wb.apply_approved_correction(db, p, PLAN_DIGEST, apply=True) == {"status": "applied", "vector_task_status": "queued"}
    # The service never commits: caller rollback leaves no partial state.
    db.rollback()
    assert db.get(Knowledge, k.id).content == expected_old
    assert db.query(KnowledgeSearchEmbedding).count() == 1
    assert db.query(KnowledgeChangeLog).count() == db.query(KnowledgeVectorTask).count() == 0
    wb.apply_approved_correction(db, p, PLAN_DIGEST, apply=True)
    db.commit()
    assert k.content["blocks"][0]["value"] == "前。新规则。后。"
    assert k.content["blocks"][1] == expected_old["blocks"][1]
    assert k.status == KnowledgeStatus.PUBLISHED
    assert db.query(KnowledgeSearchEmbedding).count() == 0
    log = db.query(KnowledgeChangeLog).one()
    assert log.changed_fields == ["content"] and log.changed_by == "independent-editor"
    assert log.before_data == {"content": expected_old} and log.after_data == {"content": k.content}
    assert db.query(KnowledgeVectorTask).one().content_hash == wb._knowledge_vector_content_hash(k)
    assert wb.apply_approved_correction(db, p, PLAN_DIGEST, apply=True)["status"] == "already_applied"
    assert db.query(KnowledgeChangeLog).count() == db.query(KnowledgeVectorTask).count() == 1


@pytest.mark.parametrize("failure,reason", [("version", "knowledge_version_changed"), ("case", "review_or_evidence_changed"),
    ("review_target", "review_target_mismatch"), ("review_version", "review_target_mismatch"),
    ("same_actor", "independent_reviewer_required"), ("inactive", "approver_not_authorized"),
    ("target", "knowledge_not_supported_by_frozen_case"), ("rule", "knowledge_not_published_business_article"),
    ("queue", "vector_queue_unavailable"), ("quote", "old_quote_not_found")])
def test_guard_rejects_without_writes(seeded, monkeypatch, failure, reason):
    db, k, p, review, evidence = seeded
    if failure == "version": p.knowledge_version = "0" * 64
    if failure == "case": evidence["evidence_version"] = "0" * 64
    if failure == "review_target": review.knowledge_id = None
    if failure == "review_version": review.knowledge_version = "0" * 64
    if failure == "same_actor": review.reviewer_id = p.approved_by_user_id
    if failure == "inactive":
        db.get(User, p.approved_by_user_id).is_active = False
        db.flush()
    if failure == "target": evidence["candidates"] = []
    if failure == "rule": k.knowledge_origin = "headquarters_standard"
    if failure == "queue": monkeypatch.setattr(wb, "_vector_task_table_available", lambda _: False)
    if failure == "quote": p.before = "未出现。"
    with pytest.raises(wb.CorrectionRefused, match=reason):
        wb.apply_approved_correction(db, p, PLAN_DIGEST, apply=True)
    assert db.query(KnowledgeChangeLog).count() == db.query(KnowledgeVectorTask).count() == 0
    assert db.query(KnowledgeSearchEmbedding).count() == 1


def test_ambiguous_even_when_overlapping_and_not_matching_media_alt():
    content = {"blocks": [{"type": "text", "value": "aaa"}, {"type": "image", "alt": "guard"}]}
    with pytest.raises(wb.CorrectionRefused, match="ambiguous_old_quote"):
        wb._patched_content(content, "aa", "new")
    with pytest.raises(wb.CorrectionRefused, match="old_quote_not_found"):
        wb._patched_content(content, "guard", "new")


def test_official_host_without_isolated_linux_and_named_role_rejected(monkeypatch):
    monkeypatch.setenv("BLIND_WRITEBACK_DATABASE_URL", "postgresql://admin@127.0.0.1:5432/production")
    with pytest.raises(ValueError):
        cli._isolated_database()


@pytest.mark.parametrize("db,role,host,privileged,reason", [
    ("blind_replay_writeback_test", "blind_replay_writeback", "127.0.0.1/32", False, None),
    ("blind_replay_writeback_test", "blind_replay_writeback", "::1/128", True, "database_role_overprivileged"),
    ("production", "blind_replay_writeback", "127.0.0.1/32", False, "database_identity_mismatch"),
    ("blind_replay_writeback_test", "postgres", "127.0.0.1/32", False, "database_identity_mismatch"),
    ("blind_replay_writeback_test", "blind_replay_writeback", "172.20.0.1/32", False, "database_identity_mismatch"),
])
def test_connected_identity_and_role_must_be_isolated(db, role, host, privileged, reason):
    conn = SimpleNamespace(execute=lambda _: SimpleNamespace(one=lambda: (db, role, host, privileged)))
    url = make_url("postgresql://blind_replay_writeback@127.0.0.1:5432/blind_replay_writeback_test")
    if reason:
        with pytest.raises(wb.CorrectionRefused, match=reason):
            cli._verify_connection(conn, url)
    else:
        cli._verify_connection(conn, url)


def test_cli_refuses_proof_that_confirms_different_change_even_if_hashes_match(tmp_path, monkeypatch, capsys):
    plan = _plan(_knowledge())
    proof = {**plan.model_dump(exclude={"proof_sha256"}), "after": "另一项变化。",
             "reviewed_rationale": "合成证明", "reviewed_source_reference": "fixture"}
    proof_path, plan_path = tmp_path / "proof.json", tmp_path / "plan.json"
    proof_path.write_text(json.dumps(proof), encoding="utf8")
    plan.proof_sha256 = hashlib.sha256(proof_path.read_bytes()).hexdigest()
    plan_path.write_text(plan.model_dump_json(), encoding="utf8")
    monkeypatch.setattr(sys, "argv", ["apply", "--plan", str(plan_path), "--proof", str(proof_path), "--approved-plan-sha256",
        hashlib.sha256(plan_path.read_bytes()).hexdigest(), "--confirm-disconnected-clone", "--apply"])
    monkeypatch.setattr(cli, "_isolated_database", lambda: None)
    monkeypatch.setattr(cli, "create_engine", lambda *a, **kw: pytest.fail("proof verification must precede connecting"))
    with pytest.raises(SystemExit) as e:
        cli.main()
    assert e.value.code == 2 and "未确认" in capsys.readouterr().err
