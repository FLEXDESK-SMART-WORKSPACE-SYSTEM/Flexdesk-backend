import sys
import unittest
from datetime import date, timedelta
from pathlib import Path


BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from evaluation.build_dataset import build_artifact


class EvaluationDatasetTests(unittest.TestCase):
    def test_builds_pseudonymized_temporal_holdouts_without_raw_ids(self):
        rows = []
        start = date(2026, 1, 1)
        cutoff = date(2026, 2, 1)
        for user_id in (101, 202):
            for offset, workspace_id in enumerate((7, 7, 9)):
                rows.append((
                    user_id,
                    start + timedelta(days=offset),
                    workspace_id,
                    "desk",
                    offset,
                ))
            rows.append((user_id, cutoff, 11, "focus room", 10))

        artifact = build_artifact(
            rows,
            cutoff=cutoff,
            start_date=start,
            end_date=cutoff,
            pseudonym_key=b"unit-test-pseudonym-key-is-long-enough",
            minimum_train_events=3,
            minimum_recommendation_users=2,
            minimum_holdout_dates=1,
        )

        self.assertTrue(artifact["evaluation_ready"])
        self.assertEqual(artifact["coverage"]["eligible_recommendation_users"], 2)
        self.assertEqual(artifact["coverage"]["training_event_count"], 6)
        self.assertEqual(artifact["coverage"]["holdout_event_count"], 2)
        self.assertEqual(len(artifact["recommendation_cases"]), 2)
        self.assertTrue(any(
            row["confirmed_bookings"] == 0
            for row in artifact["daily_demand_counts"]
        ))
        self.assertEqual(
            artifact["coverage"]["holdout_calendar_dates"],
            (date(2026, 2, 1) - cutoff).days + 1,
        )
        serialized = str(artifact)
        self.assertNotIn("user_id", serialized)
        self.assertNotIn("workspace_id", serialized)
        self.assertNotEqual(
            artifact["recommendation_cases"][0]["user_key"], "101"
        )
        self.assertEqual(
            artifact["recommendation_cases"][0]["held_out_workspace_key"],
            artifact["recommendation_cases"][1]["held_out_workspace_key"],
        )

    def test_marks_small_dataset_not_ready_and_reports_coverage(self):
        artifact = build_artifact(
            [
                (1, date(2026, 1, 1), 2, "desk", 1),
                (1, date(2026, 1, 2), 3, "desk", 2),
                (1, date(2026, 2, 1), 4, "desk", 3),
            ],
            cutoff=date(2026, 2, 1),
            start_date=date(2026, 1, 1),
            end_date=date(2026, 2, 1),
            pseudonym_key=b"unit-test-pseudonym-key-is-long-enough",
        )

        self.assertFalse(artifact["evaluation_ready"])
        self.assertFalse(artifact["synthetic_data_included"])
        self.assertTrue(artifact["coverage"]["warnings"])
        self.assertEqual(artifact["coverage"]["eligible_recommendation_users"], 0)

    def test_rejects_bad_cutoff_range_and_short_pseudonym_key(self):
        with self.assertRaisesRegex(ValueError, "start_date < cutoff"):
            build_artifact(
                [(1, date(2026, 1, 1), 1, "desk", 1)],
                cutoff=date(2026, 1, 1),
                start_date=date(2026, 1, 1),
                end_date=date(2026, 1, 2),
                pseudonym_key=b"x" * 32,
            )
        with self.assertRaisesRegex(ValueError, "at least 32 bytes"):
            build_artifact(
                [(1, date(2026, 1, 1), 1, "desk", 1)],
                cutoff=date(2026, 1, 2),
                start_date=date(2026, 1, 1),
                end_date=date(2026, 1, 2),
                pseudonym_key=b"short",
            )

    def test_refuses_rows_outside_requested_range(self):
        with self.assertRaisesRegex(ValueError, "inside the requested date range"):
            build_artifact(
                [(1, date(2026, 1, 3), 1, "desk", 1)],
                cutoff=date(2026, 1, 2),
                start_date=date(2026, 1, 1),
                end_date=date(2026, 1, 2),
                pseudonym_key=b"unit-test-pseudonym-key-is-long-enough",
            )


if __name__ == "__main__":
    unittest.main()
