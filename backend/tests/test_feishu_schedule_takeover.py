"""共享计划与已排自动任务只处理完成基线的接管来源。"""

import unittest
from datetime import datetime, timedelta
from itertools import count
from unittest.mock import patch

from backend.tests import test_feishu_safety as safety
from app.models.feishu_knowledge import (
    FeishuKnowledgeSource, FeishuSyncSchedule, FeishuSyncTask,
)
from app.services.feishu_schedule import schedule_due
from app.services.feishu_tasks import enqueue_task, process_next_task


READY_CONFIG = {
    "enabled": True,
    "verified_at": "checked",
    "takeover_enabled": True,
    "baseline_status": "complete",
    "baseline_confirmed_at": "confirmed",
}
INELIGIBLE_CONFIGS = (
    {"enabled": False},
    {"verified_at": None},
    {"takeover_enabled": False},
    {"baseline_status": "queued"},
    {"baseline_status": "waiting_index"},
    {"baseline_status": None},
    {"baseline_confirmed_at": None},
)


class FeishuScheduleTakeoverTests(unittest.TestCase):
    def setUp(self):
        self.fixture = safety.FeishuSafetyTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.db, self.source, self.fake = (
            self.fixture.db, self.fixture.source, self.fixture.fake,
        )
        self.ready_config = {**self.source.config, **READY_CONFIG}
        self.source.config = dict(self.ready_config)
        self.identities = count(1)

    def enqueue(self, task_type, *, identity=None, payload=None, draft_id=None):
        return enqueue_task(
            self.db, self.source.id, task_type,
            identity or f"request-{next(self.identities)}",
            payload, draft_id=draft_id,
        )

    def run_one(self):
        return process_next_task(
            session_factory=self.fixture.fixture.Session, client=self.fake,
        )

    def test_shared_schedule_only_enqueues_verified_enabled_completed_takeovers(self):
        now = datetime(2026, 12, 8, 14)
        for index, changes in enumerate(INELIGIBLE_CONFIGS):
            self.db.add(FeishuKnowledgeSource(
                id=f"ineligible-{index}", name="尚未满足自动同步条件",
                business_type=self.source.business_type,
                product_name=self.source.product_name,
                config={**self.ready_config, **changes}, updated_by="tester",
            ))
        self.db.add(FeishuSyncSchedule(
            id="shared", config={"enabled": True, "frequency": "daily", "time": "22:00"},
            next_run_at=now - timedelta(days=5), updated_by="tester",
        ))
        self.db.flush()

        schedule_due(self.db, now=now)
        schedule_due(self.db, now=now)

        tasks = self.db.query(FeishuSyncTask).all()
        self.assertEqual(
            {(task.source_id, task.task_type) for task in tasks},
            {(self.source.id, "poll"), (self.source.id, "pull")},
        )
        self.assertEqual(len(tasks), 2)
        self.assertTrue(all(task.payload["trigger"] == "automatic" for task in tasks))
        self.assertGreater(self.db.get(FeishuSyncSchedule, "shared").next_run_at, now)

    def test_poll_without_a_formal_pull_schedule_still_requires_takeover(self):
        self.source.config = {**self.ready_config, "takeover_enabled": False}
        self.db.flush()
        schedule_due(self.db, now=datetime(2026, 12, 8, 14))
        self.assertEqual(self.db.query(FeishuSyncTask).count(), 0)

    def test_queued_automatic_tasks_are_superseded_when_any_gate_is_revoked(self):
        for task_type in ("poll", "pull"):
            for changes in INELIGIBLE_CONFIGS:
                with self.subTest(task_type=task_type, changes=changes):
                    self.source.config = dict(self.ready_config)
                    task = self.enqueue(task_type, payload={"trigger": "automatic"})
                    self.db.commit()
                    self.source.config = {**self.ready_config, **changes}
                    self.db.commit()

                    with patch(
                        "app.services.feishu_sync.poll_reviews",
                        return_value={"counts": {"blocked": 0}, "errors": []},
                    ) as poll, patch(
                        "app.services.feishu_sync.sync_source", return_value={"errors": []},
                    ) as pull, patch(
                        "app.services.feishu_tasks.get_feishu_client",
                    ) as client_factory:
                        self.assertTrue(self.run_one())
                        poll.assert_not_called()
                        pull.assert_not_called()
                        client_factory.assert_not_called()

                    self.db.refresh(task)
                    self.assertEqual(task.status, "superseded")
                    self.assertEqual(task.attempt_count, 0)
                    self.assertIsNone(task.lease_expires_at)
                    self.assertTrue(task.last_error)
                    self.assertFalse(self.run_one())

    def test_legacy_schedule_keys_are_guarded_without_payload_markers(self):
        for task_type, identity in (
            ("poll", "29945640"),
            ("pull", "schedule:2026-12-08T14:00:00"),
        ):
            with self.subTest(task_type=task_type):
                task = self.enqueue(task_type, identity=identity)
                task.payload = {"actor": "legacy-worker"}
                self.source.config = {**self.ready_config, "takeover_enabled": False}
                self.db.commit()
                with patch("app.services.feishu_sync.poll_reviews") as poll, patch(
                    "app.services.feishu_sync.sync_source",
                ) as pull:
                    self.assertTrue(self.run_one())
                    poll.assert_not_called()
                    pull.assert_not_called()
                self.db.refresh(task)
                self.assertEqual(task.status, "superseded")

    def test_manual_label_cannot_bypass_a_legacy_schedule_key(self):
        task = self.enqueue("pull", identity="schedule:2026-12-08T14:00:00")
        task.payload = {"trigger": "manual"}
        self.source.config = {**self.ready_config, "takeover_enabled": False}
        self.db.commit()
        with patch("app.services.feishu_sync.sync_source") as pull:
            self.assertTrue(self.run_one())
            pull.assert_not_called()
        self.db.refresh(task)
        self.assertEqual(task.status, "superseded")

    def test_eligible_automatic_tasks_still_execute(self):
        for task_type in ("poll", "pull"):
            with self.subTest(task_type=task_type):
                task = self.enqueue(task_type, payload={"trigger": "automatic"})
                self.db.commit()
                with patch(
                    "app.services.feishu_sync.poll_reviews",
                    return_value={"counts": {"blocked": 0}, "errors": []},
                ) as poll, patch(
                    "app.services.feishu_sync.sync_source", return_value={"errors": []},
                ) as pull:
                    self.assertTrue(self.run_one())
                    (poll if task_type == "poll" else pull).assert_called_once()
                self.db.refresh(task)
                self.assertEqual(task.status, "success")

    def test_manual_requests_are_marked_and_work_without_takeover_or_baseline(self):
        self.source.config = {
            **self.source.config, "takeover_enabled": False,
            "baseline_status": "queued", "baseline_confirmed_at": None,
            "verified_at": None,
        }
        for task_type in ("poll", "pull"):
            with self.subTest(task_type=task_type):
                payload = {"actor": "tester"}
                identity = f"manual:{next(self.identities)}"
                task = self.enqueue(task_type, identity=identity, payload=payload)
                self.assertEqual(task.payload["trigger"], "manual")
                self.assertEqual(payload, {"actor": "tester"})
                self.assertEqual(
                    self.enqueue(task_type, identity=identity, payload=payload).id, task.id,
                )
                self.db.commit()
                with patch(
                    "app.services.feishu_sync.poll_reviews",
                    return_value={"counts": {"blocked": 0}, "errors": []},
                ) as poll, patch(
                    "app.services.feishu_sync.sync_source", return_value={"errors": []},
                ) as pull:
                    self.assertTrue(self.run_one())
                    (poll if task_type == "poll" else pull).assert_called_once()
                self.db.refresh(task)
                self.assertEqual(task.status, "success")

    def test_legacy_manual_sync_is_not_treated_as_automatic(self):
        task = self.enqueue("pull", identity="manual:legacy")
        task.payload = {"actor": "tester"}
        self.source.config = {**self.ready_config, "takeover_enabled": False}
        self.db.commit()
        with patch(
            "app.services.feishu_sync.sync_source", return_value={"errors": []},
        ) as pull:
            self.assertTrue(self.run_one())
            pull.assert_called_once()
        self.db.refresh(task)
        self.assertEqual(task.status, "success")

    def test_publication_pull_keeps_running_after_takeover_is_closed(self):
        self.source.config = {
            **self.ready_config, "takeover_enabled": False,
            "baseline_status": "waiting_index",
        }
        draft = self.fixture.create()
        task = self.enqueue(
            "pull", identity=draft.id + ":approval-hash", draft_id=draft.id,
        )
        self.assertEqual(task.payload["trigger"], "publication")
        self.db.commit()
        with patch(
            "app.services.feishu_sync.sync_source", return_value={"errors": []},
        ) as pull:
            self.assertTrue(self.run_one())
            pull.assert_called_once()
        self.db.refresh(task)
        self.assertEqual(task.status, "success")
        finalize = self.db.query(FeishuSyncTask).filter_by(task_type="finalize").one()
        self.assertEqual(finalize.draft_id, draft.id)


if __name__ == "__main__":
    unittest.main()
