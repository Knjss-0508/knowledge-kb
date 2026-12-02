from collections import Counter
from unittest.mock import patch

from app.services import replay_scope_pilot_diagnostics as diagnostics
from app.services.replay_scope_pilot_diagnostics import ReplayScopeOutcome


def test_pilot_outcomes_are_logged_only_as_bounded_batches():
    with (
        patch.object(diagnostics, "_counts", Counter()),
        patch.object(diagnostics, "_next_flush", None),
        patch.object(diagnostics, "monotonic", side_effect=[0, 59, 60, 61, 120]),
        patch.object(diagnostics.logger, "warning") as warning,
    ):
        record = diagnostics.record_replay_scope_outcome
        record(ReplayScopeOutcome.UNTRUSTED_CATEGORY)
        record(ReplayScopeOutcome.TELEMETRY_FAILED)
        warning.assert_not_called()
        record(ReplayScopeOutcome.UNTRUSTED_CATEGORY)
        warning.assert_called_once()
        pattern, counts = warning.call_args.args
        assert pattern == "blind_replay_pilot_outcomes %s"
        expected = {item.value: 0 for item in ReplayScopeOutcome}
        expected.update(untrusted_category=2, telemetry_failed=1)
        assert dict(item.split("=") for item in counts.split()) == {
            reason: str(count) for reason, count in expected.items()
        }
        record(ReplayScopeOutcome.STORED)
        assert warning.call_count == 1
        record(ReplayScopeOutcome.REUSED)
        assert warning.call_count == 2
        second = dict(item.split("=") for item in warning.call_args.args[1].split())
        assert second["untrusted_category"] == "0"
        assert second["stored"] == second["reused"] == "1"
