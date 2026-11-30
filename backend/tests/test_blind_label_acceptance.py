import hashlib
import json
import sys
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.services import blind_label_acceptance as gate
from app.services import blind_label_cycle as cycle
from app.services.blind_label_replay import ReplayManifest
from scripts import accept_blind_reranker as cli


def _manifest(start, n, *, proof="server_capture"):
    return ReplayManifest.model_validate({"cases": [{
        "work_order_id": f"w{i}", "review_id": i + 1, "scope_evidence": proof,
        "request": {"businessType": "self_operated", "normalizedQuestion": f"probe{i:04}"},
    } for i in range(start, start + n)]})


def _frozen(weight=0.05):
    return gate.FrozenReranker.model_validate({
        "schema_version": 1, "type": "semantic_title_overlap_reranker", "similarity_weight": 1.0,
        "title_bigram_overlap_weight": weight, "scope": "returned_candidates_within_knowledge_origin",
        "production_approved": False,
    })


def _review(db, order):
    i = int(order[1:])
    return {"replay_eligible": True, "review": {"id": i + 1, "issue_type": "ranking", "knowledge_id": f"k{i}"},
            "sample": {"candidates": [{"knowledge_id": "n1", "verdict": "not_referable",
                                       "knowledge_state": "snapshot_matches"}]}}


def _patch(monkeypatch, *, mode="pass"):
    monkeypatch.setattr(gate, "load_learning_review", _review)
    monkeypatch.setattr(cycle, "load_learning_review", _review)
    monkeypatch.setattr(cycle.integration, "get_active_runtime_values", lambda _: {})
    monkeypatch.setattr(cycle, "expected_replay_scope", lambda db, case: (
        (None, "original_scope_mismatch") if mode == "bad_scope" and case.work_order_id == "w39" else ({}, None)
    ))
    calls = []

    def rank(db, body, **kwargs):
        calls.append(body.normalized_question)
        i = int(body.normalized_question[-4:])
        if mode == "regression" and i == 39:
            group = [("k39", "unrelated", 0.83), ("n1", body.normalized_question, 0.82)]
        else:
            group = [("n1", "unrelated", 0.82), ("n2", "unrelated", 0.81), ("n3", "unrelated", 0.80),
                     (f"k{i}", body.normalized_question, 0.79)]
        ranked = {"reply": [(SimpleNamespace(id=key, title=title), score) for key, title, score in group]}
        return ranked, ranked, 0.7

    monkeypatch.setattr(cycle.integration, "rank_standard_semantic_request", rank)
    monkeypatch.setattr(cycle, "_train", lambda *_: pytest.fail("independent evaluation must never fit"))
    return calls


def test_independent_gate_evaluates_frozen_weight_only_and_reports_aggregates(monkeypatch):
    calls = _patch(monkeypatch)
    report = gate.accept_candidate(None, _frozen(), _manifest(0, 30), _manifest(30, 10))
    assert len(calls) == 10
    assert report["status"] == "accepted_offline" and report["accepted"] is True and report["published"] is False
    assert (report["baseline_top3"], report["candidate_top3"], report["regressed"]) == (0, 10, 0)
    assert all(s not in json.dumps(report) for s in ("w39", "k39", "probe", "weight"))


@pytest.mark.parametrize("mode,status,evaluated", [("bad_scope", "independent_replay_incomplete", 9),
                                                   ("regression", "independent_gate_failed", 10)])
def test_scope_failure_or_regression_prevents_acceptance(monkeypatch, mode, status, evaluated):
    _patch(monkeypatch, mode=mode)
    report = gate.accept_candidate(None, _frozen(), _manifest(0, 30), _manifest(30, 10))
    assert report["accepted"] is False and report["status"] == status
    assert report["independent_evaluated"] == evaluated


@pytest.mark.parametrize("kind,status", [("order", "development_overlap"), ("query", "development_overlap"),
                                            ("target", "development_target_overlap"),
                                            ("stale", "independent_review_changed"),
                                            ("duplicate", "duplicate_independent_questions"),
                                            ("old_proof", "server_capture_required"),
                                            ("small", "insufficient_independent_evidence")])
def test_independence_checked_before_ranking(monkeypatch, kind, status):
    calls = _patch(monkeypatch)
    dev, test = _manifest(0, 30), _manifest(30, 9 if kind == "small" else 10)
    first = test.cases[0]
    if kind == "order":
        first.work_order_id = dev.cases[0].work_order_id
    if kind == "query":
        first.request.normalized_question = "ＰＲＯＢＥ００００"
    if kind == "target":
        def reused_target(db, order):
            row = _review(db, order)
            if order == first.work_order_id:
                row["review"]["knowledge_id"] = "k0"
            return row
        monkeypatch.setattr(gate, "load_learning_review", reused_target)
    if kind == "stale":
        first.review_id = 500
    if kind == "duplicate":
        first.request.normalized_question = test.cases[1].request.normalized_question
    if kind == "old_proof":
        first.scope_evidence = "reviewed_manifest"
    assert gate.accept_candidate(None, _frozen(), dev, test)["status"] == status
    assert not calls


def test_refuses_weight_outside_fitted_grid():
    with pytest.raises(ValidationError):
        _frozen(0.011)


@pytest.mark.parametrize("which", ["training", "development", "independent"])
def test_cli_stops_before_db_on_digest_drift(monkeypatch, tmp_path, capsys, which):
    paths = {key: tmp_path / f"{key}.json" for key in ("training", "development", "independent", "out")}
    for key, manifest in (("development", _manifest(0, 30)), ("independent", _manifest(30, 10))):
        paths[key].write_text(manifest.model_dump_json(by_alias=True), encoding="utf-8")
    def digest(key):
        return hashlib.sha256(paths[key].read_bytes()).hexdigest()
    paths["training"].write_text(json.dumps({
        "schema_version": 1, "scope": "offline_only", "published": False, "training": {"status": "offline_candidate"},
        "candidate": _frozen().model_dump(), "inputs": {"retrieval_manifest_sha256": digest("development"),
                                                          "embedding_model": cli.settings.EMBEDDING_MODEL},
    }), encoding="utf-8")
    report_digest, test_digest = digest("training"), digest("independent")
    with paths[which].open("a", encoding="utf-8") as f:
        f.write(" ")  # same parsed artifact, different frozen bytes
    monkeypatch.setattr(sys, "argv", ["accept", "--confirm-isolated-sanitized",
        "--training-report", str(paths["training"]), "--development-manifest", str(paths["development"]),
        "--independent-manifest", str(paths["independent"]), "--sealed-sha256", test_digest,
        "--frozen-report-sha256", report_digest, "--out", str(paths["out"])])
    monkeypatch.setattr(cli, "_local_endpoints", lambda: (None, "http://127.0.0.1:8082"))
    monkeypatch.setattr(cli, "readonly_engine", lambda _: pytest.fail("digest drift must stop before DB"))
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2 and not paths["out"].exists()
    assert "不匹配" in capsys.readouterr().err
