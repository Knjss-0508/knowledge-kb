import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from app.core.config import settings
from app.models.integration import RetrievalQualityEvent
from app.routes.integration import (
    _SERVER_REPLAY_SCOPE_KEY,
    _build_server_replay_scope,
    _capture_blind_replay_scope_for,
    _retrieval_candidate_snapshot,
    _retrieval_event_sort_key,
    _retrieval_feedback_dimensions,
    _retrieval_request_group_key,
    _retrieval_request_payload,
    _retrieval_request_payload_pages,
    _retrieval_summary_events_stmt,
    _record_standard_search_events,
    get_retrieval_analytics,
    search_standard_provider_knowledge,
    submit_retrieval_quality_events,
)
from app.schemas.integration import (
    IntegrationStandardSearchRequest,
    RetrievalQualityEventBatch,
    RetrievalQualityEventPayload,
)
from app.services.embedding import EmbeddingServiceUnavailable
from app.services.replay_scope_pilot_diagnostics import ReplayScopeOutcome
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import sessionmaker


_PILOT_START = datetime(2026, 12, 2, 8, tzinfo=timezone.utc)
_PILOT_END = _PILOT_START + timedelta(hours=1)
_PILOT_CONVERSATION = "202612020119"  # bucket 73
_OUTSIDE_PILOT_CONVERSATION = "202611300001"  # bucket 6787
_PILOT_CONFIG = {
    "BLIND_REPLAY_SCOPE_CAPTURE_ENABLED": True,
    "BLIND_REPLAY_SCOPE_CAPTURE_PILOT_BPS": "100",
    "BLIND_REPLAY_SCOPE_CAPTURE_PILOT_START_UTC": _PILOT_START.isoformat(),
    "BLIND_REPLAY_SCOPE_CAPTURE_PILOT_END_UTC": _PILOT_END.isoformat(),
}


class RetrievalQualityFeedbackTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite+pysqlite:///:memory:")
        RetrievalQualityEvent.__table__.create(self.engine)
        self.session_factory = sessionmaker(bind=self.engine, autoflush=False)
        self.db = self.session_factory()

    def tearDown(self):
        self.db.close()
        self.engine.dispose()

    @staticmethod
    def _payload(key: str, **overrides) -> RetrievalQualityEventPayload:
        default_conversation_id = str(
            202608100000
            + sum(
                (index + 1) * ord(character)
                for index, character in enumerate(key)
            )
        )
        data = {
            "schema_version": 2,
            "idempotency_key": key,
            "source_system": "qa-recommendation-plugin",
            "conversation_id": default_conversation_id,
            "request_id": f"request-{key}",
            "query": f"问题 {key}",
            "request_status": "success",
            "candidate_count": 2,
            "top_knowledge_id": "A-00001",
            "top_rerank_score": 0.92,
            "score_threshold": 0.8,
            "selected": True,
            "selected_knowledge_id": "A-00001",
            "selected_candidate_rank": 1,
            "candidates": [
                {
                    "knowledge_id": "A-00001",
                    "rank": 1,
                    "title": "第一条",
                    "embedding_score": 0.91,
                    "rerank_score": 0.92,
                    "final_score": 0.92,
                    "selected": True,
                },
                {
                    "knowledge_id": "A-00002",
                    "rank": 2,
                    "title": "第二条",
                    "embedding_score": 0.88,
                    "rerank_score": 0.89,
                    "final_score": 0.89,
                    "selected": False,
                },
            ],
            "embedding_model": "Qwen/Qwen3-Embedding-0.6B",
            "reranker_model": "Qwen/Qwen3-Reranker-0.6B",
            "prompt_version": "retrieval-v2",
            "total_latency_ms": 10,
        }
        data.update(overrides)
        metadata = {"source_kind": "reply"}
        metadata.update(data.get("metadata") or {})
        data["metadata"] = metadata
        return RetrievalQualityEventPayload.model_validate(data)

    def test_v2_dimensions_distinguish_top_alternative_threshold_and_failure(self):
        alternative = self._payload(
            "alternative",
            selected=False,
            selected_knowledge_id="A-00002",
            selected_candidate_rank=2,
            candidates=[
                {
                    "knowledge_id": "A-00001",
                    "rank": 1,
                    "title": "第一条",
                    "final_score": 0.92,
                    "selected": False,
                },
                {
                    "knowledge_id": "A-00002",
                    "rank": 2,
                    "title": "第二条",
                    "final_score": 0.89,
                    "selected": True,
                },
            ],
        )
        dimensions = _retrieval_feedback_dimensions(alternative)
        snapshot = _retrieval_candidate_snapshot(alternative)

        self.assertEqual(dimensions["threshold_status"], "passed")
        self.assertEqual(dimensions["selection_status"], "alternative_selected")
        self.assertEqual(dimensions["outcome"], "accepted_alternative")
        self.assertFalse(snapshot[0]["selected"])
        self.assertTrue(snapshot[1]["selected"])

        low_score = self._payload(
            "low-score",
            top_rerank_score=0.5,
            selected=False,
            selected_knowledge_id=None,
            selected_candidate_rank=None,
            candidates=[
                {
                    "knowledge_id": "A-00001",
                    "rank": 1,
                    "final_score": 0.5,
                    "selected": False,
                },
                {
                    "knowledge_id": "A-00002",
                    "rank": 2,
                    "final_score": 0.4,
                    "selected": False,
                },
            ],
        )
        self.assertEqual(
            _retrieval_feedback_dimensions(low_score),
            {
                "selected_knowledge_id": None,
                "selected_candidate_rank": None,
                "threshold_status": "below",
                "selection_status": "none_selected",
                "outcome": "low_score",
            },
        )

        technical = self._payload(
            "technical",
            request_status="timeout",
            candidate_count=0,
            top_knowledge_id=None,
            top_rerank_score=None,
            selected=False,
            selected_knowledge_id=None,
            selected_candidate_rank=None,
            candidates=[],
            failure_reason="technical_failure",
        )
        self.assertEqual(
            _retrieval_feedback_dimensions(technical)["outcome"],
            "technical_failure",
        )

    def test_pilot_sampling_fails_closed_and_expires(self):
        with patch.multiple(settings, **_PILOT_CONFIG):
            self.assertTrue(_capture_blind_replay_scope_for(_PILOT_CONVERSATION, now=_PILOT_START))
            self.assertFalse(_capture_blind_replay_scope_for(_PILOT_CONVERSATION, now=_PILOT_START - timedelta(seconds=1)))
            self.assertFalse(_capture_blind_replay_scope_for(_PILOT_CONVERSATION, now=_PILOT_END))
            self.assertFalse(_capture_blind_replay_scope_for(_OUTSIDE_PILOT_CONVERSATION, now=_PILOT_START))
        for overrides in (
            {"BLIND_REPLAY_SCOPE_CAPTURE_ENABLED": False},
            {"BLIND_REPLAY_SCOPE_CAPTURE_PILOT_BPS": "0"},
            {"BLIND_REPLAY_SCOPE_CAPTURE_PILOT_BPS": "73"},
            {"BLIND_REPLAY_SCOPE_CAPTURE_PILOT_BPS": "101"},
            {"BLIND_REPLAY_SCOPE_CAPTURE_PILOT_BPS": "1%"},
            {"BLIND_REPLAY_SCOPE_CAPTURE_PILOT_START_UTC": ""},
            {"BLIND_REPLAY_SCOPE_CAPTURE_PILOT_END_UTC": ".invalid"},
            {"BLIND_REPLAY_SCOPE_CAPTURE_PILOT_END_UTC": "2026-12-03T09:00:00+00:00"},
            {"BLIND_REPLAY_SCOPE_CAPTURE_PILOT_END_UTC": "2026-12-02T09:00:00"},
            {"BLIND_REPLAY_SCOPE_CAPTURE_PILOT_END_UTC": "2026-12-02T17:00:00+08:00"},
        ):
            with self.subTest(**overrides), patch.multiple(settings, **(_PILOT_CONFIG | overrides)):
                self.assertFalse(_capture_blind_replay_scope_for(_PILOT_CONVERSATION, now=_PILOT_START))

    def test_replay_scope_is_opt_in_and_only_captures_actual_catalogue_filters(self):
        cache = {"options_by_business_type": {"self_operated": {
            "applicable_categories": [{"id": "101", "name": "手机"}],
            "brands_by_category": {"101": [{"id": "1", "name": "苹果"}]},
            "models": [
                {"id": "17", "name": "iPhone 17e", "categoryId": "101", "brandId": "1"},
                {"id": "99", "name": "Other Model", "categoryId": "109", "brandId": "3"},
            ],
        }}}
        base = {
            "conversationId": _PILOT_CONVERSATION,
            "questionFormId": "202611300002",
            "normalizedQuestion": "屏幕漏光如何判断",
            "productType": "手机",
            "orderInfo": {"brandId": "1", "model": "iPhone 17e", "notes": "private transcript"},
            "limit": 5,
            "candidatePoolLimit": 12,
        }
        cases = {
            "enabled": (True, {}, ReplayScopeOutcome.STORED),
            "same-conversation-new-request": (True, {}, ReplayScopeOutcome.STORED),
            "disabled": (False, {}, None),
            "outside-pilot": (True, {"conversationId": _OUTSIDE_PILOT_CONVERSATION}, None),
            "crossed-deadline": (True, {}, ReplayScopeOutcome.WINDOW_CLOSED),
            "untrusted-category": (True, {"categoryId": "unknown-category"}, ReplayScopeOutcome.UNTRUSTED_CATEGORY),
            "untrusted-brand": (True, {"brandId": "unknown-brand"}, ReplayScopeOutcome.UNTRUSTED_BRAND),
            "untrusted-input": (True, {"modelId": "13800138000"}, ReplayScopeOutcome.UNTRUSTED_MODEL),
            "other-category": (True, {"modelId": "99"}, ReplayScopeOutcome.UNTRUSTED_MODEL),
            "long-question": (True, {"normalizedQuestion": "原" * 1001}, ReplayScopeOutcome.QUESTION_LENGTH),
        }
        for request_id, (enabled, overrides, outcome) in cases.items():
            with (
                self.subTest(request=request_id),
                patch.multiple(settings, **(_PILOT_CONFIG | {"BLIND_REPLAY_SCOPE_CAPTURE_ENABLED": enabled})),
                patch("app.routes.integration.datetime", wraps=datetime) as clock,
                patch("app.routes.integration._read_manhattan_cache", return_value=cache),
                patch("app.routes.integration.search_embeddings", return_value=[]) as search,
                patch("app.routes.integration.get_active_runtime_values", return_value={}),
                patch("app.routes.integration.record_replay_scope_outcome") as diagnostic,
            ):
                clock.now.return_value = _PILOT_START
                if request_id == "crossed-deadline":
                    clock.now.side_effect = [_PILOT_START, _PILOT_END]
                body = IntegrationStandardSearchRequest.model_validate({
                    **base, "requestId": request_id, **overrides,
                })
                response = search_standard_provider_knowledge(
                    body, body.conversation_id, body.request_id, self.db, None,
                )
                self.assertEqual(response.status, "no_match")
                if outcome is None:
                    diagnostic.assert_not_called()
                else:
                    diagnostic.assert_called_once_with(outcome)
                events = self.db.query(RetrievalQualityEvent).filter_by(request_id=request_id).all()
                self.assertEqual(len(events), 2)
                for event in events:
                    captured = event.event_metadata.get(_SERVER_REPLAY_SCOPE_KEY)
                    if outcome != ReplayScopeOutcome.STORED:
                        self.assertIsNone(captured)
                        continue
                    first_search = search.call_args_list[0].kwargs
                    self.assertEqual(captured, {
                        "business_type": first_search["business_type"],
                        "applicability": {
                            "categories": sorted(first_search["applicable_category_keys"]),
                            "brands": sorted(first_search["applicable_brand_keys"]),
                            "models": sorted(first_search["applicable_model_keys"]),
                        },
                        "top_k_by_origin": {
                            call.kwargs["knowledge_origin"]: call.kwargs["top_k"]
                            for call in search.call_args_list
                        },
                        "score_threshold": response.score_threshold,
                    })
                    self.assertEqual(captured["applicability"]["models"], ["17", "iphone17e"])
                    self.assertNotIn(_SERVER_REPLAY_SCOPE_KEY, _retrieval_request_payload([event])["event_metadata"])

    def test_capture_reports_bounds_without_serializing_untrusted_fields(self):
        body = IntegrationStandardSearchRequest.model_validate({
            "conversationId": _PILOT_CONVERSATION, "requestId": "scope-bounds",
            "normalizedQuestion": "问" * 1000,
        })
        for layer_keys, threshold, expected in (
            (set(), float("nan"), ReplayScopeOutcome.NONFINITE_THRESHOLD),
            ({"x" * 129}, 0.7, ReplayScopeOutcome.KEY_LIMIT),
            ({str(i) for i in range(65)}, 0.7, ReplayScopeOutcome.KEY_LIMIT),
            ({"x" * 128}, 0.7, None),
        ):
            with self.subTest(expected=expected):
                applicability = {"categories": layer_keys, "brands": set(), "models": set()}
                attempt = _build_server_replay_scope(body, "self_operated", applicability, applicability, {}, threshold)
                self.assertEqual(attempt.rejection, expected)
                self.assertEqual(attempt.scope is not None, expected is None)

    def test_sampled_capture_diagnostics_distinguish_reuse_and_storage_failure(self):
        body = IntegrationStandardSearchRequest.model_validate({
            "conversationId": _PILOT_CONVERSATION, "requestId": "idempotent-pilot",
            "normalizedQuestion": "问题",
        })
        def search():
            return search_standard_provider_knowledge(body, body.conversation_id, body.request_id, self.db, None)

        with (
            patch("app.routes.integration._capture_blind_replay_scope_for", return_value=False),
            patch("app.routes.integration._read_manhattan_cache", return_value={}),
            patch("app.routes.integration.search_embeddings", return_value=[]),
            patch("app.routes.integration.get_active_runtime_values", return_value={}),
        ):
            self.assertEqual(search().status, "no_match")
            # Keep one previously stored row to simulate partial idempotency.
            self.db.delete(self.db.query(RetrievalQualityEvent).filter_by(source_kind="standard").one())
            self.db.commit()
            with (
                patch("app.routes.integration._capture_blind_replay_scope_for", return_value=True),
                patch("app.routes.integration.record_replay_scope_outcome") as diagnostic,
            ):
                self.assertEqual(search().status, "no_match")
                diagnostic.assert_called_once_with(ReplayScopeOutcome.PARTIALLY_REUSED)
                diagnostic.reset_mock()
                self.assertEqual(search().status, "no_match")
                diagnostic.assert_called_once_with(ReplayScopeOutcome.REUSED)
                events = self.db.query(RetrievalQualityEvent).all()
                self.assertEqual(sum(_SERVER_REPLAY_SCOPE_KEY in row.event_metadata for row in events), 1)
                diagnostic.reset_mock()
                with patch("app.routes.integration._store_retrieval_quality_events", side_effect=RuntimeError):
                    self.assertEqual(search().status, "no_match")
                diagnostic.assert_called_once_with(ReplayScopeOutcome.TELEMETRY_FAILED)

    def test_capture_key_is_reserved_and_failed_requests_have_no_scope(self):
        injected = self._payload(
            "client-scope-injection",
            source_system="knowledge-kb-standard-search",
            metadata={_SERVER_REPLAY_SCOPE_KEY: {"business_type": "aggregated"}},
        )
        submit_retrieval_quality_events(RetrievalQualityEventBatch(items=[injected]), self.db, None)
        event = self.db.query(RetrievalQualityEvent).filter_by(request_id=injected.request_id).one()
        self.assertNotIn(_SERVER_REPLAY_SCOPE_KEY, event.event_metadata)
        self.assertEqual(event.event_metadata["source_kind"], "reply")

        body = IntegrationStandardSearchRequest.model_validate({
            "conversationId": "202611300001", "requestId": "offline-failure",
            "normalizedQuestion": "屏幕漏光如何判断",
        })
        with (
            patch("app.routes.integration._capture_blind_replay_scope_for", return_value=True),
            patch("app.routes.integration._read_manhattan_cache", return_value={}),
            patch("app.routes.integration.search_embeddings", side_effect=EmbeddingServiceUnavailable("test")),
            patch("app.routes.integration.get_active_runtime_values", return_value={}),
            patch("app.routes.integration.record_replay_scope_outcome") as diagnostic,
        ):
            response = search_standard_provider_knowledge(
                body, body.conversation_id, body.request_id, self.db, None,
            )
        self.assertEqual(response.status_code, 503)
        diagnostic.assert_called_once_with(ReplayScopeOutcome.EMBEDDING_UNAVAILABLE)
        events = self.db.query(RetrievalQualityEvent).filter_by(request_id=body.request_id).all()
        self.assertEqual(len(events), 2)
        self.assertTrue(all(_SERVER_REPLAY_SCOPE_KEY not in event.event_metadata for event in events))

    def test_capture_verifies_root_catalogue_without_widening_search(self):
        cache = {
            "options_by_business_type": {"self_operated": {
                "applicable_categories": [{"id": "101", "name": "手机"}],
                "brands_by_category": {"101": [{"id": "1", "name": "苹果"}]},
                "models": [],
            }},
            "models": [
                {"modelId": "17", "modelName": "iPhone 17e", "categoryId": "101", "brandId": "1"},
                {"modelId": "99", "modelName": "Other Model", "categoryId": "101", "brandId": "3"},
                {"modelId": "88", "modelName": "Other Category", "categoryId": "109", "brandId": "1"},
                {"modelId": "77", "modelName": "Unscoped Model", "brandId": "1"},
            ],
        }
        with (
            patch("app.routes.integration._capture_blind_replay_scope_for", return_value=True),
            patch("app.routes.integration._read_manhattan_cache", return_value=cache),
            patch("app.routes.integration.search_embeddings", return_value=[]) as search,
            patch("app.routes.integration.get_active_runtime_values", return_value={}),
        ):
            for request_id, model_id, brand_id, captured in [
                ("root-verified", "17", "1", True),
                ("wrong-brand", "99", "1", False),
                ("wrong-category", "88", "1", False),
                ("unscoped-catalogue-model", "77", "1", False),
                ("missing-request-brand", "17", "", False),
            ]:
                body = IntegrationStandardSearchRequest.model_validate({
                    "conversationId": "202611300002", "requestId": request_id,
                    "normalizedQuestion": "屏幕漏光如何判断", "categoryId": "101",
                    "brandId": brand_id, "modelId": model_id,
                })
                response = search_standard_provider_knowledge(
                    body, body.conversation_id, body.request_id, self.db, None,
                )
                self.assertEqual(response.status, "no_match")
                self.assertEqual(search.call_args.kwargs["applicable_model_keys"], {model_id})
                events = self.db.query(RetrievalQualityEvent).filter_by(request_id=request_id).all()
                self.assertEqual(len(events), 2)
                for event in events:
                    scope = event.event_metadata.get(_SERVER_REPLAY_SCOPE_KEY)
                    self.assertEqual(scope is not None, captured)
                    if captured:
                        self.assertEqual(scope["applicability"]["models"], [model_id])

    def test_standard_search_events_are_split_by_pool_and_idempotent(self):
        from types import SimpleNamespace

        body = IntegrationStandardSearchRequest.model_validate(
            {
                "conversationId": "202609240001",
                "requestId": "standard-search-idempotency-1",
                "normalizedQuestion": "手机屏幕漏光如何判断",
            }
        )
        headquarters = SimpleNamespace(
            id="HQ-1",
            title="总部标准一",
            status="published",
        )
        business = SimpleNamespace(
            id="BA-1",
            title="业务沉淀一",
            status="published",
        )
        candidates_by_origin = {
            "headquarters_standard": [(headquarters, 0.91)],
            "business_accumulation": [(business, 0.88)],
        }

        _record_standard_search_events(
            self.db,
            body=body,
            candidates_by_origin=candidates_by_origin,
            score_threshold=0.42,
        )
        first_events = self.db.query(RetrievalQualityEvent).all()
        self.assertEqual(len(first_events), 2)
        self.assertEqual(
            {event.source_kind for event in first_events},
            {"standard", "reply"},
        )
        self.assertEqual(
            {event.candidate_snapshot[0]["knowledge_origin"] for event in first_events},
            {"headquarters_standard", "business_accumulation"},
        )

        _record_standard_search_events(
            self.db,
            body=body,
            candidates_by_origin=candidates_by_origin,
            score_threshold=0.42,
        )
        self.assertEqual(self.db.query(RetrievalQualityEvent).count(), 2)
        analytics = get_retrieval_analytics(self.db, None)
        self.assertEqual(analytics["summary"]["total"], 1)
        self.assertEqual(analytics["summary"]["candidate_requests"], 1)
        self.assertEqual(analytics["risks"][0]["candidate_count"], 2)

        plugin_feedback = self._payload(
            "plugin-selection",
            conversation_id="202609240001",
            request_id="standard-search-idempotency-1",
            candidate_count=1,
            top_knowledge_id="BA-1",
            top_rerank_score=0.88,
            selected=True,
            selected_knowledge_id="BA-1",
            selected_candidate_rank=1,
            candidates=[
                {
                    "knowledge_id": "BA-1",
                    "rank": 1,
                    "title": "业务沉淀一",
                    "final_score": 0.88,
                    "selected": True,
                }
            ],
            metadata={
                "source_kind": "reply",
                "candidate_origins": ["business_accumulation"],
            },
        )
        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=[plugin_feedback]),
            self.db,
            None,
        )
        analytics = get_retrieval_analytics(self.db, None)
        self.assertEqual(analytics["summary"]["total"], 1)
        self.assertEqual(analytics["summary"]["top_selected"], 1)
        self.assertEqual(analytics["summary"]["candidate_requests"], 1)
        self.assertEqual(analytics["risks"][0]["candidate_count"], 2)

    def test_auto_telemetry_is_pending_and_excluded_from_selection_rates(self):
        from types import SimpleNamespace

        body = IntegrationStandardSearchRequest.model_validate(
            {
                "conversationId": "202609240002",
                "requestId": "standard-search-pending-1",
                "normalizedQuestion": "手机屏幕漏光如何判断",
            }
        )
        candidates_by_origin = {
            "headquarters_standard": [
                (
                    SimpleNamespace(
                        id="HQ-PENDING",
                        title="总部标准",
                        status="published",
                    ),
                    0.91,
                )
            ],
            "business_accumulation": [],
        }

        _record_standard_search_events(
            self.db,
            body=body,
            candidates_by_origin=candidates_by_origin,
            score_threshold=0.42,
        )

        events = {
            event.source_kind: event
            for event in self.db.query(RetrievalQualityEvent).all()
        }
        self.assertEqual(events["standard"].selection_status, "not_evaluated")
        self.assertEqual(events["standard"].outcome, "selection_pending")
        self.assertEqual(events["reply"].outcome, "no_candidates")

        analytics = get_retrieval_analytics(self.db, None)
        self.assertEqual(analytics["summary"]["total"], 1)
        self.assertEqual(analytics["summary"]["candidate_requests"], 1)
        self.assertEqual(analytics["summary"]["selection_observed_requests"], 0)
        self.assertEqual(analytics["summary"]["selection_pending_requests"], 1)
        self.assertEqual(analytics["summary"]["selection_pending"], 1)
        self.assertEqual(analytics["summary"]["none_selected"], 0)
        self.assertEqual(analytics["rates"]["selection_observation_rate"], 0.0)
        self.assertEqual(analytics["rates"]["no_selection_rate"], 0.0)
        self.assertEqual(
            analytics["risks"][0]["selection_status"],
            "not_evaluated",
        )
        self.assertEqual(analytics["risks"][0]["outcome"], "selection_pending")

    def test_plugin_event_without_candidates_inherits_auto_snapshot_and_wins_selection(self):
        from types import SimpleNamespace

        body = IntegrationStandardSearchRequest.model_validate(
            {
                "conversationId": "202609240003",
                "requestId": "standard-search-inherit-1",
                "normalizedQuestion": "手机屏幕漏光如何判断",
            }
        )
        candidates_by_origin = {
            "headquarters_standard": [
                (
                    SimpleNamespace(
                        id="HQ-INHERIT",
                        title="总部标准",
                        status="published",
                    ),
                    0.91,
                )
            ],
            "business_accumulation": [
                (
                    SimpleNamespace(
                        id="BA-INHERIT",
                        title="业务沉淀",
                        status="published",
                    ),
                    0.88,
                )
            ],
        }
        _record_standard_search_events(
            self.db,
            body=body,
            candidates_by_origin=candidates_by_origin,
            score_threshold=0.42,
        )

        plugin_feedback = self._payload(
            "plugin-empty-candidates",
            conversation_id=body.conversation_id,
            request_id=body.request_id,
            candidate_count=0,
            top_knowledge_id=None,
            top_rerank_score=None,
            selected=True,
            selected_knowledge_id="BA-INHERIT",
            selected_candidate_rank=None,
            candidates=[],
            metadata={"source_kind": "reply"},
        )
        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=[plugin_feedback]),
            self.db,
            None,
        )

        plugin_event = (
            self.db.query(RetrievalQualityEvent)
            .filter(
                RetrievalQualityEvent.idempotency_key == "plugin-empty-candidates"
            )
            .one()
        )
        self.assertEqual(plugin_event.candidate_count, 1)
        self.assertEqual(plugin_event.top_knowledge_id, "BA-INHERIT")
        self.assertEqual(
            [item["knowledge_id"] for item in plugin_event.candidate_snapshot],
            ["BA-INHERIT"],
        )
        self.assertTrue(plugin_event.event_metadata["candidate_snapshot_inherited"])
        self.assertEqual(plugin_event.selection_status, "top_selected")

        analytics = get_retrieval_analytics(self.db, None)
        self.assertEqual(analytics["summary"]["total"], 1)
        self.assertEqual(analytics["summary"]["candidate_requests"], 1)
        self.assertEqual(analytics["summary"]["selection_observed_requests"], 1)
        self.assertEqual(analytics["summary"]["selection_pending_requests"], 0)
        self.assertEqual(analytics["summary"]["top_selected"], 1)
        self.assertEqual(analytics["rates"]["selection_observation_rate"], 1.0)
        self.assertEqual(analytics["rates"]["top1_selection_rate"], 1.0)
        self.assertEqual(analytics["risks"][0]["candidate_count"], 2)
        self.assertEqual(
            {candidate["knowledge_origin"] for candidate in analytics["risks"][0]["candidates"]},
            {"headquarters_standard", "business_accumulation"},
        )

    def test_auto_low_score_keeps_low_score_outcome_without_pending_selection(self):
        payload = self._payload(
            "auto-low-score",
            conversation_id="202609240004",
            request_id="standard-search-low-score-1",
            candidate_count=1,
            top_knowledge_id="HQ-LOW",
            top_rerank_score=0.2,
            score_threshold=0.42,
            selected=False,
            selected_knowledge_id=None,
            selected_candidate_rank=None,
            candidates=[
                {
                    "knowledge_id": "HQ-LOW",
                    "rank": 1,
                    "title": "低分总部标准",
                    "final_score": 0.2,
                    "selected": False,
                }
            ],
            metadata={
                "source_kind": "standard",
                "selection_observed": False,
                "telemetry_only": True,
            },
        )
        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=[payload]),
            self.db,
            None,
        )

        analytics = get_retrieval_analytics(self.db, None)
        self.assertEqual(analytics["summary"]["low_score"], 1)
        self.assertEqual(analytics["summary"]["selection_pending"], 0)
        self.assertEqual(analytics["summary"]["selection_pending_requests"], 0)
        self.assertEqual(analytics["rates"]["no_selection_rate"], 0.0)

    def test_selection_rank_is_calculated_within_each_knowledge_origin_pool(self):
        business_top = self._payload(
            "business-top",
            selected=False,
            selected_knowledge_id="A-00002",
            selected_candidate_rank=2,
            metadata={
                "candidate_origins": [
                    "headquarters_standard",
                    "business_accumulation",
                ]
            },
            candidates=[
                {
                    "knowledge_id": "A-00001",
                    "rank": 1,
                    "title": "总部标准第一名",
                    "final_score": 0.92,
                    "selected": False,
                },
                {
                    "knowledge_id": "A-00002",
                    "rank": 2,
                    "title": "业务沉淀第一名",
                    "final_score": 0.89,
                    "selected": True,
                },
            ],
        )

        dimensions = _retrieval_feedback_dimensions(business_top)
        snapshot = _retrieval_candidate_snapshot(business_top)

        self.assertEqual(dimensions["selected_candidate_rank"], 2)
        self.assertEqual(dimensions["selection_status"], "top_selected")
        self.assertEqual(dimensions["outcome"], "accepted")
        self.assertEqual(
            [candidate["knowledge_origin"] for candidate in snapshot],
            ["headquarters_standard", "business_accumulation"],
        )

    def test_analytics_reclassifies_legacy_cross_origin_first_candidate(self):
        payload = self._payload(
            "legacy-business-top",
            selected=False,
            selected_knowledge_id="A-00002",
            selected_candidate_rank=2,
            metadata={
                "candidate_origins": [
                    "headquarters_standard",
                    "business_accumulation",
                ]
            },
            candidates=[
                {
                    "knowledge_id": "A-00001",
                    "rank": 1,
                    "final_score": 0.92,
                    "selected": False,
                },
                {
                    "knowledge_id": "A-00002",
                    "rank": 2,
                    "final_score": 0.89,
                    "selected": True,
                },
            ],
        )
        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=[payload]),
            self.db,
            None,
        )
        event = (
            self.db.query(RetrievalQualityEvent)
            .filter(
                RetrievalQualityEvent.idempotency_key
                == "legacy-business-top"
            )
            .one()
        )
        event.selection_status = "alternative_selected"
        event.outcome = "accepted_alternative"
        self.db.commit()

        analytics = get_retrieval_analytics(self.db, None)

        self.assertEqual(analytics["summary"]["accepted"], 1)
        self.assertEqual(analytics["summary"]["accepted_alternative"], 0)
        self.assertEqual(analytics["summary"]["top_selected"], 1)
        self.assertEqual(analytics["summary"]["alternative_selected"], 0)
        self.assertEqual(analytics["rates"]["top1_selection_rate"], 1.0)
        self.assertEqual(analytics["risks"][0]["selection_status"], "top_selected")
        self.assertEqual(analytics["risks"][0]["outcome"], "accepted")

    def test_batch_persists_v2_fields_and_analytics_rates(self):
        items = [
            self._payload("accepted", total_latency_ms=10),
            self._payload(
                "alternative",
                selected=False,
                selected_knowledge_id="A-00002",
                selected_candidate_rank=2,
                total_latency_ms=20,
                metadata={
                    "candidate_origins": [
                        "headquarters_standard",
                        "headquarters_standard",
                    ]
                },
                candidates=[
                    {
                        "knowledge_id": "A-00001",
                        "rank": 1,
                        "final_score": 0.92,
                        "selected": False,
                    },
                    {
                        "knowledge_id": "A-00002",
                        "rank": 2,
                        "final_score": 0.89,
                        "selected": True,
                    },
                ],
            ),
            self._payload(
                "low-score",
                top_rerank_score=0.4,
                selected=False,
                selected_knowledge_id=None,
                selected_candidate_rank=None,
                total_latency_ms=30,
                candidates=[
                    {
                        "knowledge_id": "A-00001",
                        "rank": 1,
                        "final_score": 0.4,
                        "selected": False,
                    },
                    {
                        "knowledge_id": "A-00002",
                        "rank": 2,
                        "final_score": 0.3,
                        "selected": False,
                    },
                ],
            ),
            self._payload(
                "no-match",
                request_status="no_match",
                candidate_count=0,
                top_knowledge_id=None,
                top_rerank_score=None,
                selected=False,
                selected_knowledge_id=None,
                selected_candidate_rank=None,
                candidates=[],
                total_latency_ms=40,
            ),
            self._payload(
                "technical",
                request_status="timeout",
                candidate_count=0,
                top_knowledge_id=None,
                top_rerank_score=None,
                selected=False,
                selected_knowledge_id=None,
                selected_candidate_rank=None,
                candidates=[],
                failure_reason="technical_failure",
                total_latency_ms=50,
            ),
            self._payload(
                "near-threshold",
                candidate_count=1,
                top_rerank_score=0.45,
                selected=False,
                selected_knowledge_id=None,
                selected_candidate_rank=None,
                candidates=[
                    {
                        "knowledge_id": "A-00001",
                        "rank": 1,
                        "final_score": 0.45,
                        "selected": False,
                    }
                ],
                total_latency_ms=25,
            ),
        ]

        response = submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=items),
            self.db,
            None,
        )
        self.assertEqual(response.recorded, 6)
        self.assertEqual(response.reused, 0)
        self.assertEqual(
            response.results[0].conversation_id,
            items[0].conversation_id,
        )
        self.assertEqual(response.results[0].request_id, "request-accepted")

        alternative = (
            self.db.query(RetrievalQualityEvent)
            .filter(RetrievalQualityEvent.idempotency_key == "alternative")
            .one()
        )
        self.assertEqual(alternative.schema_version, 2)
        self.assertEqual(alternative.selection_status, "alternative_selected")
        self.assertEqual(alternative.selected_candidate_rank, 2)
        self.assertEqual(alternative.conversation_id, items[1].conversation_id)
        self.assertEqual(alternative.request_id, "request-alternative")
        self.assertEqual(alternative.source_kind, "reply")
        self.assertEqual(alternative.candidate_snapshot[1]["knowledge_id"], "A-00002")
        self.assertTrue(alternative.candidate_snapshot[1]["selected"])
        self.assertEqual(alternative.embedding_model, "Qwen/Qwen3-Embedding-0.6B")

        accepted = (
            self.db.query(RetrievalQualityEvent)
            .filter(RetrievalQualityEvent.idempotency_key == "accepted")
            .one()
        )
        accepted.review_status = "confirmed"
        accepted.training_eligible = True
        self.db.commit()

        analytics = get_retrieval_analytics(self.db, None)
        self.assertEqual(analytics["summary"]["total"], 6)
        self.assertEqual(analytics["summary"]["accepted"], 1)
        self.assertEqual(analytics["summary"]["accepted_alternative"], 1)
        self.assertEqual(analytics["summary"]["low_score"], 1)
        self.assertEqual(analytics["summary"]["no_candidates"], 1)
        self.assertEqual(analytics["summary"]["technical_failure"], 1)
        self.assertEqual(analytics["summary"]["reviewed"], 1)
        self.assertEqual(analytics["summary"]["training_eligible"], 1)
        self.assertEqual(analytics["summary"]["candidate_requests"], 4)
        self.assertEqual(analytics["summary"]["candidate_queries"], 4)
        self.assertEqual(analytics["summary"]["near_threshold"], 1)
        self.assertEqual(analytics["summary"]["clear_threshold"], 2)
        self.assertEqual(analytics["summary"]["threshold_below"], 1)
        self.assertEqual(analytics["rates"]["candidate_coverage_rate"], 0.8)
        self.assertEqual(analytics["rates"]["near_threshold_rate"], 0.25)
        self.assertEqual(analytics["rates"]["top1_selection_rate"], 0.25)
        self.assertEqual(analytics["rates"]["alternative_selection_rate"], 0.25)
        self.assertEqual(analytics["rates"]["no_selection_rate"], 0.5)
        self.assertEqual(analytics["latency"]["p50_ms"], 25.0)
        self.assertEqual(analytics["latency"]["p95_ms"], 50.0)
        self.assertNotIn("threshold_passed", analytics["summary"])
        self.assertNotIn("threshold_pass_rate", analytics["rates"])
        alternative_risk = next(
            item
            for item in analytics["risks"]
            if item["id"] == alternative.id
        )
        self.assertEqual(
            [
                candidate["knowledge_origin"]
                for candidate in alternative_risk["candidates"]
            ],
            ["headquarters_standard", "headquarters_standard"],
        )

    @patch(
        "app.routes.integration.get_active_runtime_values",
        return_value={"retrieval_score_threshold": 0.42},
    )
    def test_analytics_near_threshold_margin_has_stable_upper_boundary(
        self,
        _runtime_config,
    ):
        items = []
        for key, score in (
            ("threshold-below", 0.419),
            ("threshold-exact", 0.42),
            ("threshold-near", 0.469),
            ("threshold-clear", 0.47),
        ):
            items.append(
                self._payload(
                    key,
                    candidate_count=1,
                    top_rerank_score=score,
                    score_threshold=0.42,
                    selected=False,
                    selected_knowledge_id=None,
                    selected_candidate_rank=None,
                    candidates=[
                        {
                            "knowledge_id": "A-00001",
                            "rank": 1,
                            "final_score": score,
                            "selected": False,
                        }
                    ],
                )
            )

        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=items),
            self.db,
            None,
        )

        analytics = get_retrieval_analytics(self.db, None)
        self.assertEqual(analytics["summary"]["candidate_requests"], 4)
        self.assertEqual(analytics["summary"]["near_threshold"], 2)
        self.assertEqual(analytics["summary"]["clear_threshold"], 1)
        self.assertEqual(analytics["summary"]["threshold_below"], 1)
        self.assertEqual(analytics["rates"]["near_threshold_rate"], 0.5)

    @patch(
        "app.routes.integration.get_active_runtime_values",
        return_value={"retrieval_score_threshold": 0.8},
    )
    def test_analytics_uses_event_top_score_when_candidate_scores_are_missing(
        self,
        _runtime_config,
    ):
        payload = self._payload(
            "event-score-fallback",
            candidate_count=1,
            top_rerank_score=0.83,
            score_threshold=0.8,
            selected=False,
            selected_knowledge_id=None,
            selected_candidate_rank=None,
            candidates=[
                {
                    "knowledge_id": "A-00001",
                    "rank": 1,
                    "selected": False,
                }
            ],
        )

        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=[payload]),
            self.db,
            None,
        )

        analytics = get_retrieval_analytics(self.db, None)
        self.assertEqual(analytics["summary"]["candidate_requests"], 1)
        self.assertEqual(analytics["summary"]["near_threshold"], 1)
        self.assertEqual(analytics["summary"]["clear_threshold"], 0)
        self.assertEqual(analytics["summary"]["threshold_below"], 0)
        self.assertEqual(analytics["rates"]["near_threshold_rate"], 1.0)

    def test_analytics_excludes_failed_requests_with_historical_candidates(self):
        payload = self._payload(
            "historical-timeout-with-candidate",
            conversation_id="202608130001",
            request_status="timeout",
            candidate_count=1,
            top_rerank_score=0.43,
            score_threshold=0.42,
            selected=False,
            selected_knowledge_id=None,
            selected_candidate_rank=None,
            failure_reason="technical_failure",
            candidates=[
                {
                    "knowledge_id": "A-00001",
                    "rank": 1,
                    "final_score": 0.43,
                    "selected": False,
                }
            ],
        )
        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=[payload]),
            self.db,
            None,
        )

        analytics = get_retrieval_analytics(self.db, None)
        self.assertEqual(analytics["summary"]["total"], 1)
        self.assertEqual(analytics["summary"]["candidate_requests"], 0)
        self.assertEqual(analytics["summary"]["near_threshold"], 0)
        self.assertEqual(analytics["summary"]["clear_threshold"], 0)
        self.assertEqual(analytics["summary"]["threshold_below"], 0)
        self.assertEqual(analytics["rates"]["near_threshold_rate"], 0.0)

    @patch(
        "app.routes.integration.get_active_runtime_values",
        return_value={"retrieval_score_threshold": 0.75},
    )
    def test_batch_uses_server_retrieval_threshold_as_authoritative_value(
        self,
        _runtime_config,
    ):
        payload = self._payload(
            "server-threshold",
            candidate_count=1,
            top_rerank_score=0.70,
            score_threshold=0.10,
            selected=False,
            selected_knowledge_id=None,
            selected_candidate_rank=None,
            candidates=[
                {
                    "knowledge_id": "A-00001",
                    "rank": 1,
                    "final_score": 0.70,
                    "selected": False,
                }
            ],
        )

        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=[payload]),
            self.db,
            None,
        )
        event = (
            self.db.query(RetrievalQualityEvent)
            .filter(RetrievalQualityEvent.idempotency_key == "server-threshold")
            .one()
        )

        self.assertEqual(event.score_threshold, 0.75)
        self.assertEqual(event.threshold_status, "below")
        self.assertEqual(event.outcome, "low_score")

    def test_analytics_keeps_only_latest_event_per_work_order(self):
        items = [
            self._payload(
                "ticket-old",
                conversation_id="202608100001",
                top_rerank_score=0.4,
                selected=False,
                selected_knowledge_id=None,
                selected_candidate_rank=None,
                candidates=[
                    {
                        "knowledge_id": "A-00001",
                        "rank": 1,
                        "final_score": 0.4,
                        "selected": False,
                    },
                    {
                        "knowledge_id": "A-00002",
                        "rank": 2,
                        "final_score": 0.3,
                        "selected": False,
                    },
                ],
            ),
            self._payload(
                "ticket-new",
                conversation_id="202608100001",
            ),
            self._payload(
                "other-ticket",
                conversation_id="202608100002",
                request_status="no_match",
                candidate_count=0,
                top_knowledge_id=None,
                top_rerank_score=None,
                selected=False,
                selected_knowledge_id=None,
                selected_candidate_rank=None,
                candidates=[],
            ),
        ]
        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=items),
            self.db,
            None,
        )
        events = {
            event.idempotency_key: event
            for event in self.db.query(RetrievalQualityEvent).all()
        }
        events["ticket-old"].created_at = datetime(2026, 8, 7, 10, 0, 0)
        events["ticket-new"].created_at = datetime(2026, 8, 7, 11, 0, 0)
        events["ticket-old"].review_status = "confirmed"
        events["ticket-old"].training_eligible = True
        self.db.commit()

        analytics = get_retrieval_analytics(self.db, None)

        self.assertEqual(analytics["summary"]["total"], 2)
        self.assertEqual(analytics["summary"]["accepted"], 1)
        self.assertEqual(analytics["summary"]["low_score"], 0)
        self.assertEqual(analytics["summary"]["no_candidates"], 1)
        self.assertEqual(analytics["summary"]["candidate_requests"], 1)
        self.assertEqual(analytics["summary"]["candidate_queries"], 1)
        self.assertEqual(analytics["summary"]["reviewed"], 0)
        self.assertEqual(analytics["summary"]["training_eligible"], 0)
        self.assertEqual(analytics["pagination"]["total"], 2)
        self.assertEqual(analytics["pagination"]["page"], 1)
        self.assertEqual(analytics["pagination"]["page_size"], 20)
        risk_ids = {risk["id"] for risk in analytics["risks"]}
        self.assertNotIn(events["ticket-old"].id, risk_ids)
        self.assertIn(events["ticket-new"].id, risk_ids)

    def test_analytics_filters_before_selecting_latest_request_per_work_order(self):
        items = [
            self._payload(
                "ticket-range-old",
                conversation_id="202608130001",
                request_id="request-range-old",
                request_status="no_match",
                candidate_count=0,
                top_knowledge_id=None,
                top_rerank_score=None,
                selected=False,
                selected_knowledge_id=None,
                selected_candidate_rank=None,
                candidates=[],
            ),
            self._payload(
                "ticket-range-new",
                conversation_id="202608130001",
                request_id="request-range-new",
            ),
            self._payload(
                "ticket-range-other",
                conversation_id="202608130002",
                request_id="request-range-other",
            ),
        ]
        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=items),
            self.db,
            None,
        )
        events = {
            event.idempotency_key: event
            for event in self.db.query(RetrievalQualityEvent).all()
        }
        events["ticket-range-old"].created_at = datetime(2026, 8, 12, 10, 0, 0)
        events["ticket-range-new"].created_at = datetime(2026, 8, 13, 10, 0, 0)
        events["ticket-range-other"].created_at = datetime(2026, 8, 12, 11, 0, 0)
        self.db.commit()

        analytics = get_retrieval_analytics(
            self.db,
            None,
            start_at=datetime(2026, 8, 12),
            end_at=datetime(2026, 8, 13),
        )

        self.assertEqual(analytics["summary"]["total"], 2)
        self.assertEqual(analytics["summary"]["no_candidates"], 1)
        self.assertEqual(analytics["summary"]["accepted"], 1)
        self.assertEqual(analytics["pagination"]["total"], 2)
        risk_ids = {risk["id"] for risk in analytics["risks"]}
        self.assertIn(events["ticket-range-old"].id, risk_ids)
        self.assertIn(events["ticket-range-other"].id, risk_ids)
        self.assertNotIn(events["ticket-range-new"].id, risk_ids)
        self.assertEqual(
            analytics["time_range"],
            {
                "start_at": datetime(2026, 8, 12),
                "end_at": datetime(2026, 8, 13),
            },
        )

    def test_analytics_time_range_end_is_exclusive_and_updates_all_metrics(self):
        items = [
            self._payload("before-range", total_latency_ms=10),
            self._payload("inside-range", total_latency_ms=20),
            self._payload("at-exclusive-end", total_latency_ms=30),
        ]
        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=items),
            self.db,
            None,
        )
        events = {
            event.idempotency_key: event
            for event in self.db.query(RetrievalQualityEvent).all()
        }
        start_at = datetime(2026, 8, 13, 0, 0, 0)
        end_at = start_at + timedelta(days=1)
        events["before-range"].created_at = start_at - timedelta(seconds=1)
        events["inside-range"].created_at = start_at
        events["at-exclusive-end"].created_at = end_at
        self.db.commit()

        analytics = get_retrieval_analytics(
            self.db,
            None,
            start_at=start_at,
            end_at=end_at,
        )

        self.assertEqual(analytics["summary"]["total"], 1)
        self.assertEqual(analytics["summary"]["candidate_requests"], 1)
        self.assertEqual(analytics["rates"]["candidate_coverage_rate"], 1.0)
        self.assertEqual(analytics["latency"]["count"], 1)
        self.assertEqual(analytics["latency"]["average_ms"], 20.0)
        self.assertEqual(analytics["pagination"]["total"], 1)
        self.assertEqual(
            [risk["id"] for risk in analytics["risks"]],
            [events["inside-range"].id],
        )

    def test_analytics_time_range_keeps_all_source_pools_for_selected_request(self):
        items = [
            self._payload(
                "standard-before-range",
                conversation_id="202608130003",
                request_id="request-cross-boundary",
                candidate_count=1,
                top_knowledge_id="A-STANDARD",
                top_rerank_score=0.93,
                selected=False,
                selected_knowledge_id=None,
                selected_candidate_rank=None,
                metadata={
                    "source_kind": "standard",
                    "candidate_origins": ["headquarters_standard"],
                },
                candidates=[
                    {
                        "knowledge_id": "A-STANDARD",
                        "rank": 1,
                        "title": "总部标准",
                        "final_score": 0.93,
                        "selected": False,
                    }
                ],
            ),
            self._payload(
                "reply-inside-range",
                conversation_id="202608130003",
                request_id="request-cross-boundary",
                candidate_count=1,
                top_knowledge_id="A-REPLY",
                top_rerank_score=0.91,
                selected=False,
                selected_knowledge_id=None,
                selected_candidate_rank=None,
                metadata={
                    "source_kind": "reply",
                    "candidate_origins": ["business_accumulation"],
                },
                candidates=[
                    {
                        "knowledge_id": "A-REPLY",
                        "rank": 1,
                        "title": "业务沉淀",
                        "final_score": 0.91,
                        "selected": False,
                    }
                ],
            ),
        ]
        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=items),
            self.db,
            None,
        )
        events = {
            event.idempotency_key: event
            for event in self.db.query(RetrievalQualityEvent).all()
        }
        events["standard-before-range"].created_at = datetime(
            2026,
            8,
            12,
            23,
            59,
            59,
        )
        events["reply-inside-range"].created_at = datetime(
            2026,
            8,
            13,
            0,
            0,
            1,
        )
        self.db.commit()

        analytics = get_retrieval_analytics(
            self.db,
            None,
            start_at=datetime(2026, 8, 13),
            end_at=datetime(2026, 8, 14),
        )

        self.assertEqual(analytics["summary"]["total"], 1)
        self.assertEqual(analytics["risks"][0]["candidate_count"], 2)
        self.assertEqual(
            [
                candidate["knowledge_id"]
                for candidate in analytics["risks"][0]["candidates"]
            ],
            ["A-STANDARD", "A-REPLY"],
        )

    def test_analytics_assigns_cross_end_request_to_latest_event_window(self):
        items = [
            self._payload(
                "standard-inside-range",
                conversation_id="202608130004",
                request_id="request-cross-end-boundary",
                candidate_count=1,
                top_knowledge_id="B-STANDARD",
                top_rerank_score=0.94,
                selected=False,
                selected_knowledge_id=None,
                selected_candidate_rank=None,
                metadata={
                    "source_kind": "standard",
                    "candidate_origins": ["headquarters_standard"],
                },
                candidates=[
                    {
                        "knowledge_id": "B-STANDARD",
                        "rank": 1,
                        "title": "范围内总部标准",
                        "final_score": 0.94,
                        "selected": False,
                    }
                ],
            ),
            self._payload(
                "reply-after-range",
                conversation_id="202608130004",
                request_id="request-cross-end-boundary",
                candidate_count=1,
                top_knowledge_id="B-REPLY",
                top_rerank_score=0.92,
                selected=False,
                selected_knowledge_id=None,
                selected_candidate_rank=None,
                metadata={
                    "source_kind": "reply",
                    "candidate_origins": ["business_accumulation"],
                },
                candidates=[
                    {
                        "knowledge_id": "B-REPLY",
                        "rank": 1,
                        "title": "结束边界后的业务沉淀",
                        "final_score": 0.92,
                        "selected": False,
                    }
                ],
            ),
        ]
        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=items),
            self.db,
            None,
        )
        events = {
            event.idempotency_key: event
            for event in self.db.query(RetrievalQualityEvent).all()
        }
        events["standard-inside-range"].created_at = datetime(
            2026,
            8,
            13,
            23,
            59,
            59,
        )
        events["reply-after-range"].created_at = datetime(
            2026,
            8,
            14,
            0,
            0,
            1,
        )
        self.db.commit()

        first_window = get_retrieval_analytics(
            self.db,
            None,
            start_at=datetime(2026, 8, 13),
            end_at=datetime(2026, 8, 14),
        )
        second_window = get_retrieval_analytics(
            self.db,
            None,
            start_at=datetime(2026, 8, 14),
            end_at=datetime(2026, 8, 15),
        )

        self.assertEqual(first_window["summary"]["total"], 0)
        self.assertEqual(first_window["pagination"]["total"], 0)
        self.assertEqual(first_window["risks"], [])
        self.assertEqual(second_window["summary"]["total"], 1)
        self.assertEqual(second_window["risks"][0]["candidate_count"], 2)
        self.assertEqual(
            second_window["risks"][0]["created_at"],
            datetime(2026, 8, 14, 0, 0, 1),
        )
        self.assertEqual(
            [
                candidate["knowledge_id"]
                for candidate in second_window["risks"][0]["candidates"]
            ],
            ["B-STANDARD", "B-REPLY"],
        )

    def test_analytics_rejects_invalid_time_range(self):
        with self.assertRaises(HTTPException) as context:
            get_retrieval_analytics(
                self.db,
                None,
                start_at=datetime(2026, 8, 13, 12, 0, 0),
                end_at=datetime(2026, 8, 13, 12, 0, 0),
            )

        self.assertEqual(context.exception.status_code, 422)

    def test_analytics_normalizes_aware_time_range_to_utc(self):
        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(
                items=[self._payload("aware-time-range")]
            ),
            self.db,
            None,
        )
        event = (
            self.db.query(RetrievalQualityEvent)
            .filter(
                RetrievalQualityEvent.idempotency_key
                == "aware-time-range"
            )
            .one()
        )
        event.created_at = datetime(2026, 8, 12, 16, 30, 0)
        self.db.commit()

        china_timezone = timezone(timedelta(hours=8))
        analytics = get_retrieval_analytics(
            self.db,
            None,
            start_at=datetime(
                2026,
                8,
                13,
                0,
                0,
                0,
                tzinfo=china_timezone,
            ),
            end_at=datetime(
                2026,
                8,
                14,
                0,
                0,
                0,
                tzinfo=china_timezone,
            ),
        )

        self.assertEqual(analytics["summary"]["total"], 1)
        self.assertEqual(
            analytics["time_range"],
            {
                "start_at": datetime(2026, 8, 12, 16, 0, 0),
                "end_at": datetime(2026, 8, 13, 16, 0, 0),
            },
        )

    def test_analytics_keeps_legacy_anonymous_events_separate(self):
        items = [
            self._payload(
                "legacy-anonymous-empty",
                conversation_id="202608100010",
            ),
            self._payload(
                "legacy-anonymous-blank",
                conversation_id="202608100011",
            ),
        ]
        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=items),
            self.db,
            None,
        )
        events = {
            event.idempotency_key: event
            for event in self.db.query(RetrievalQualityEvent).all()
        }
        events["legacy-anonymous-empty"].conversation_id = None
        events["legacy-anonymous-blank"].conversation_id = " "
        self.db.commit()

        analytics = get_retrieval_analytics(self.db, None)

        self.assertEqual(analytics["summary"]["total"], 2)
        self.assertEqual(analytics["summary"]["candidate_requests"], 2)
        self.assertEqual(analytics["pagination"]["total"], 2)
        self.assertEqual(
            {risk["id"] for risk in analytics["risks"]},
            {
                events["legacy-anonymous-empty"].id,
                events["legacy-anonymous-blank"].id,
            },
        )

    def test_analytics_keeps_latest_request_and_merges_source_pools(self):
        items = [
            self._payload(
                "legacy-combined",
                conversation_id="202608100003",
                request_id="request-legacy",
                metadata={"source_kind": "reply"},
            ),
            self._payload(
                "reply-old",
                conversation_id="202608100003",
                request_id="request-old",
                metadata={"source_kind": "reply"},
            ),
            self._payload(
                "standard-current",
                conversation_id="202608100003",
                request_id="request-current",
                candidate_count=1,
                selected=False,
                selected_knowledge_id=None,
                selected_candidate_rank=None,
                metadata={
                    "source_kind": "standard",
                    "candidate_origins": ["headquarters_standard"],
                },
                candidates=[
                    {
                        "knowledge_id": "A-00001",
                        "rank": 1,
                        "title": "总部标准第一名",
                        "final_score": 0.92,
                        "selected": False,
                    },
                ],
            ),
            self._payload(
                "reply-current-old",
                conversation_id="202608100003",
                request_id="request-current",
                candidate_count=1,
                top_knowledge_id="A-00002",
                top_rerank_score=0.84,
                selected=False,
                selected_knowledge_id=None,
                selected_candidate_rank=None,
                metadata={
                    "source_kind": "reply",
                    "candidate_origins": ["business_accumulation"],
                },
                candidates=[
                    {
                        "knowledge_id": "A-00002",
                        "rank": 1,
                        "title": "已被后续反馈替换的业务沉淀",
                        "final_score": 0.84,
                        "selected": False,
                    },
                ],
            ),
            self._payload(
                "reply-current",
                conversation_id="202608100003",
                request_id="request-current",
                candidate_count=1,
                top_knowledge_id="A-00003",
                top_rerank_score=0.89,
                selected=False,
                selected_knowledge_id=None,
                selected_candidate_rank=None,
                metadata={
                    "source_kind": "reply",
                    "candidate_origins": ["business_accumulation"],
                },
                candidates=[
                    {
                        "knowledge_id": "A-00003",
                        "rank": 1,
                        "title": "业务沉淀第一名",
                        "final_score": 0.89,
                        "selected": False,
                    },
                ],
            ),
        ]
        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=items),
            self.db,
            None,
        )
        events = {
            event.idempotency_key: event
            for event in self.db.query(RetrievalQualityEvent).all()
        }
        events["legacy-combined"].source_kind = "combined"
        events["legacy-combined"].created_at = datetime(2026, 8, 7, 9, 0, 0)
        events["reply-old"].created_at = datetime(2026, 8, 7, 10, 0, 0)
        events["standard-current"].created_at = datetime(
            2026,
            8,
            7,
            11,
            0,
            0,
        )
        events["reply-current-old"].created_at = datetime(
            2026,
            8,
            7,
            11,
            0,
            1,
        )
        events["reply-current"].created_at = datetime(
            2026,
            8,
            7,
            11,
            0,
            2,
        )
        self.db.commit()

        analytics = get_retrieval_analytics(self.db, None)

        self.assertEqual(analytics["summary"]["total"], 1)
        self.assertEqual(analytics["summary"]["candidate_requests"], 1)
        self.assertEqual(analytics["pagination"]["total"], 1)
        risk_ids = {risk["id"] for risk in analytics["risks"]}
        self.assertNotIn(events["legacy-combined"].id, risk_ids)
        self.assertNotIn(events["reply-old"].id, risk_ids)
        self.assertNotIn(events["standard-current"].id, risk_ids)
        self.assertNotIn(events["reply-current-old"].id, risk_ids)
        self.assertIn(events["reply-current"].id, risk_ids)
        self.assertEqual(analytics["risks"][0]["conversation_id"], "202608100003")
        self.assertEqual(analytics["risks"][0]["request_id"], "request-current")
        self.assertEqual(analytics["risks"][0]["source_kind"], "combined")
        self.assertEqual(analytics["risks"][0]["candidate_count"], 2)
        self.assertEqual(
            [
                candidate["knowledge_id"]
                for candidate in analytics["risks"][0]["candidates"]
            ],
            ["A-00001", "A-00003"],
        )
        self.assertEqual(
            [
                candidate["knowledge_origin"]
                for candidate in analytics["risks"][0]["candidates"]
            ],
            ["headquarters_standard", "business_accumulation"],
        )

    def test_feedback_requires_plugin_supplied_identity(self):
        base = {
            "schema_version": 2,
            "idempotency_key": "missing-identity",
            "source_system": "qa-recommendation-plugin",
            "query": "屏幕漏光",
            "request_status": "no_match",
            "candidate_count": 0,
            "score_threshold": 0.8,
            "selected": False,
            "candidates": [],
        }
        for identity in (
            {},
            {
                "conversation_id": "work-order-1",
                "request_id": "request-1",
            },
            {
                "conversation_id": "２０２６０８１００００１",
                "request_id": "request-fullwidth",
            },
            {
                "conversation_id": "٢٠٢٦٠٨١٠٠٠٠١",
                "request_id": "request-arabic-indic",
            },
            {
                "conversation_id": "202608100001",
                "request_id": "包含空格",
            },
        ):
            with self.subTest(identity=identity):
                with self.assertRaises(ValidationError):
                    RetrievalQualityEventPayload.model_validate(
                        {**base, **identity}
                    )

    def test_feedback_requires_a_valid_candidate_source_pool(self):
        payload = self._payload("source-kind-required").model_dump()
        without_metadata = {
            key: value
            for key, value in payload.items()
            if key != "metadata"
        }
        with self.assertRaises(ValidationError):
            RetrievalQualityEventPayload.model_validate(without_metadata)

        for metadata in (
            {},
            {"source_kind": "combined"},
            {"source_kind": "unexpected"},
            {"source_kind": 1},
        ):
            with self.subTest(metadata=metadata):
                with self.assertRaises(ValidationError):
                    RetrievalQualityEventPayload.model_validate(
                        {
                            **payload,
                            "metadata": metadata,
                        }
                    )

        normalized = RetrievalQualityEventPayload.model_validate(
            {
                **payload,
                "metadata": {
                    **payload["metadata"],
                    "source_kind": " Reply ",
                },
            }
        )
        self.assertEqual(normalized.metadata["source_kind"], "reply")

    def test_plugin_user_action_failure_reasons_are_accepted(self):
        for feedback_type, failure_reason in (
            ("corrected", "user_correction"),
            ("unhelpful", "user_unhelpful"),
        ):
            with self.subTest(feedback_type=feedback_type):
                payload = self._payload(
                    f"user-action-{feedback_type}",
                    feedback_type=feedback_type,
                    failure_reason=failure_reason,
                )
                validated = RetrievalQualityEventPayload.model_validate(payload)
                self.assertEqual(validated.feedback_type, feedback_type)
                self.assertEqual(validated.failure_reason, failure_reason)

    def test_idempotency_key_cannot_be_reused_for_another_identity(self):
        original = self._payload(
            "identity-conflict",
            conversation_id="202608100001",
            request_id="request-original",
        )
        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=[original]),
            self.db,
            None,
        )

        conflicting = self._payload(
            "identity-conflict",
            conversation_id="202608100002",
            request_id="request-conflicting",
        )
        with self.assertRaises(HTTPException) as raised:
            submit_retrieval_quality_events(
                RetrievalQualityEventBatch(items=[conflicting]),
                self.db,
                None,
            )

        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(
            raised.exception.detail["code"],
            "IDEMPOTENCY_IDENTITY_CONFLICT",
        )

    def test_same_batch_reuses_duplicate_idempotency_key_with_autoflush_disabled(self):
        original = self._payload(
            "same-batch-retry",
            conversation_id="202608100001",
            request_id="request-same-batch",
        )
        duplicate = self._payload(
            "same-batch-retry",
            conversation_id="202608100001",
            request_id="request-same-batch",
        )

        response = submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=[original, duplicate]),
            self.db,
            None,
        )

        self.assertEqual(response.recorded, 1)
        self.assertEqual(response.reused, 1)
        self.assertEqual(
            [item.status for item in response.results],
            ["recorded", "reused"],
        )
        self.assertEqual(
            self.db.query(RetrievalQualityEvent)
            .filter(
                RetrievalQualityEvent.idempotency_key
                == "same-batch-retry"
            )
            .count(),
            1,
        )

    def test_same_batch_rejects_identity_rebinding_before_commit(self):
        original = self._payload(
            "same-batch-conflict",
            conversation_id="202608100001",
            request_id="request-original",
        )
        conflicting = self._payload(
            "same-batch-conflict",
            conversation_id="202608100002",
            request_id="request-conflicting",
        )

        with self.assertRaises(HTTPException) as raised:
            submit_retrieval_quality_events(
                RetrievalQualityEventBatch(items=[original, conflicting]),
                self.db,
                None,
            )

        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(
            raised.exception.detail["code"],
            "IDEMPOTENCY_IDENTITY_CONFLICT",
        )

    def test_idempotency_key_cannot_be_reused_for_another_source_pool(self):
        original = self._payload(
            "source-kind-conflict",
            conversation_id="202608100004",
            request_id="request-shared",
            metadata={"source_kind": "reply"},
        )
        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=[original]),
            self.db,
            None,
        )

        conflicting = self._payload(
            "source-kind-conflict",
            conversation_id="202608100004",
            request_id="request-shared",
            metadata={"source_kind": "standard"},
        )
        with self.assertRaises(HTTPException) as raised:
            submit_retrieval_quality_events(
                RetrievalQualityEventBatch(items=[conflicting]),
                self.db,
                None,
            )

        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(
            raised.exception.detail["code"],
            "IDEMPOTENCY_IDENTITY_CONFLICT",
        )

    def test_analytics_paginates_after_latest_work_order_collapse(
        self,
    ):
        items = [
            self._payload(
                f"page-{index:02d}",
                conversation_id=f"900000000{index:03d}",
            )
            for index in range(22)
        ]
        items.extend(
            [
                self._payload(
                    "ticket-old-page",
                    conversation_id="999999999999",
                    request_id="request-page-old",
                    metadata={"source_kind": "reply"},
                ),
                self._payload(
                    "ticket-new-page",
                    conversation_id="999999999999",
                    request_id="request-page-new",
                    metadata={"source_kind": "reply"},
                ),
            ]
        )
        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=items),
            self.db,
            None,
        )
        events = {
            event.idempotency_key: event
            for event in self.db.query(RetrievalQualityEvent).all()
        }
        events["ticket-old-page"].created_at = datetime(2026, 8, 10, 10, 0, 0)
        events["ticket-new-page"].created_at = datetime(2026, 8, 10, 11, 0, 0)
        self.db.commit()

        pages = [
            get_retrieval_analytics(
                self.db,
                None,
                page=page,
                page_size=10,
            )
            for page in (1, 2, 3)
        ]
        risk_ids = {
            item["id"]
            for response in pages
            for item in response["risks"]
        }

        self.assertEqual(pages[0]["summary"]["candidate_requests"], 23)
        self.assertEqual(pages[0]["summary"]["candidate_queries"], 23)
        self.assertEqual(pages[0]["pagination"]["total"], 23)
        self.assertEqual(pages[0]["pagination"]["total_pages"], 3)
        self.assertEqual(
            [len(response["risks"]) for response in pages],
            [10, 10, 3],
        )
        self.assertNotIn(events["ticket-old-page"].id, risk_ids)
        self.assertIn(events["ticket-new-page"].id, risk_ids)
        self.assertEqual(len(risk_ids), 23)

    def test_analytics_payload_paging_keeps_grouped_requests_together(self):
        """The streaming payload builder must merge a request's events.

        The analytics view walks the event rows in batches instead of loading the
        whole window, so the builder closes a request's group as soon as another
        request shows up.  That is only correct while the rows of one request stay
        together, which is why the summary statement orders by the grouping key: on
        production data an unordered result put no two events of a request next to
        each other, and every request was split into one payload per source pool.
        """

        items = [
            self._payload(
                "page-a1",
                conversation_id="88000000000001",
                request_id="request-page-a",
            ),
            self._payload(
                "page-b1",
                conversation_id="88000000000002",
                request_id="request-page-b",
            ),
            self._payload(
                "page-a2",
                conversation_id="88000000000001",
                request_id="request-page-a",
            ),
            self._payload(
                "page-b2",
                conversation_id="88000000000002",
                request_id="request-page-b",
            ),
        ]
        submit_retrieval_quality_events(
            RetrievalQualityEventBatch(items=items),
            self.db,
            None,
        )
        events = {
            event.idempotency_key: event
            for event in self.db.query(RetrievalQualityEvent).all()
        }
        grouped: dict[tuple[str, str, str], list[RetrievalQualityEvent]] = {}
        for event in events.values():
            grouped.setdefault(_retrieval_request_group_key(event), []).append(
                event
            )
        grouped = {
            key: sorted(group, key=_retrieval_event_sort_key, reverse=True)
            for key, group in grouped.items()
        }

        self.assertEqual(len(grouped), 2)
        for group in grouped.values():
            payload = _retrieval_request_payload(group)
            self.assertEqual(payload["candidate_count"], 2)
            self.assertEqual(payload["request_status"], "success")

        class _Rows:
            def __init__(self, rows):
                self._rows = rows

            def yield_per(self, _batch_size):
                for row in self._rows:
                    yield row

        ordered_rows = [
            events["page-a1"],
            events["page-a2"],
            events["page-b1"],
            events["page-b2"],
        ]
        paged = list(_retrieval_request_payload_pages(_Rows(ordered_rows)))
        # 一个请求一个 payload（两条来源池事件合并），而不是一行一个。
        self.assertEqual(len(paged), 2)
        for payload in paged:
            self.assertEqual(payload["request_status"], "success")

        # 同一请求的两条事件被别的请求隔开时，分页器只能把它拆成两个 payload，
        # 于是接口的 total/风险筛选/比率全部翻倍失真，所以这里必须直接报错。
        interleaved_rows = [
            events["page-a1"],
            events["page-b1"],
            events["page-a2"],
            events["page-b2"],
        ]
        with self.assertRaises(RuntimeError):
            list(_retrieval_request_payload_pages(_Rows(interleaved_rows)))

    def test_summary_events_query_orders_rows_by_request_group_key(self):
        """取行语句必须按分页器的分组键排序（conversation_id、request_id 在前）。"""

        stmt = _retrieval_summary_events_stmt(select(RetrievalQualityEvent.id))
        compiled = str(stmt.compile(dialect=postgresql.dialect()))
        self.assertIn("ORDER BY", compiled.upper())
        order_by = compiled.upper().split("ORDER BY", 1)[1]
        self.assertLess(
            order_by.index("CONVERSATION_ID"),
            order_by.index("REQUEST_ID"),
        )
        self.assertLess(
            order_by.index("REQUEST_ID"),
            order_by.index("CREATED_AT"),
        )


if __name__ == "__main__":
    unittest.main()
