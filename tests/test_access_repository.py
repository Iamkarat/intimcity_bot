from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from services.access_repository import AccessRepository


class TestAccessRepository(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.repository = AccessRepository(
            Path(self.tmpdir.name) / "access.sqlite3"
        )

    def tearDown(self) -> None:
        self.repository.close()
        self.tmpdir.cleanup()

    def _prepare_user(self, telegram_id: int, phone: str) -> None:
        self.repository.touch_user(telegram_id, f"user{telegram_id}")
        self.repository.set_membership_verified(telegram_id)
        self.assertTrue(self.repository.set_contact(telegram_id, phone))

    def test_paid_key_is_one_time_and_grants_quota(self) -> None:
        self._prepare_user(1001, "+79990000001")
        self._prepare_user(1002, "+79990000002")
        self.assertTrue(
            self.repository.add_key(
                "PAID-ONE",
                created_by=1,
                amount=50,
                duration_days=30,
                quota=300,
            )
        )

        first = self.repository.activate_key(1001, "PAID-ONE")
        second = self.repository.activate_key(1002, "PAID-ONE")

        self.assertTrue(first.ok)
        self.assertEqual(first.quota, 300)
        self.assertFalse(second.ok)
        access = self.repository.get_user(1001)
        self.assertTrue(access.is_active)
        self.assertEqual(access.quota_remaining, 300)
        self.assertEqual(access.revenue, 50)

    def test_phone_cannot_be_reused_by_another_account(self) -> None:
        self._prepare_user(2001, "+79990000003")
        self.repository.touch_user(2002, "second")

        self.assertFalse(self.repository.set_contact(2002, "+79990000003"))

    def test_individual_key_only_works_for_assigned_user(self) -> None:
        self._prepare_user(2101, "+79990000011")
        self._prepare_user(2102, "+79990000012")
        self.assertTrue(
            self.repository.add_key(
                "SECURE-ONE",
                created_by=1,
                assigned_to=2101,
            )
        )

        wrong_user = self.repository.activate_key(2102, "SECURE-ONE")
        right_user = self.repository.activate_key(2101, "SECURE-ONE")

        self.assertFalse(wrong_user.ok)
        self.assertIn("другого пользователя", wrong_user.message)
        self.assertTrue(right_user.ok)

    def test_reissuing_key_invalidates_previous_unused_key(self) -> None:
        self._prepare_user(2201, "+79990000021")
        self.repository.add_key(
            "OLD-KEY",
            created_by=1,
            assigned_to=2201,
        )

        self.assertEqual(self.repository.remove_unused_keys_for_user(2201), 1)
        self.repository.add_key(
            "NEW-KEY",
            created_by=1,
            assigned_to=2201,
        )

        self.assertFalse(self.repository.activate_key(2201, "OLD-KEY").ok)
        self.assertTrue(self.repository.activate_key(2201, "NEW-KEY").ok)

    def test_quota_is_consumed_and_stops_at_limit(self) -> None:
        self._prepare_user(3001, "+79990000004")
        self.repository.add_key(
            "SMALL",
            created_by=1,
            amount=1,
            duration_days=30,
            quota=2,
        )
        self.repository.activate_key(3001, "SMALL")

        self.assertTrue(self.repository.consume_request(3001))
        self.assertTrue(self.repository.consume_request(3001))
        self.assertFalse(self.repository.consume_request(3001))
        self.assertEqual(self.repository.get_user(3001).quota_remaining, 0)

    def test_legacy_users_are_imported_without_quota(self) -> None:
        legacy_path = Path(self.tmpdir.name) / "verified_users.json"
        legacy_path.write_text(json.dumps([4001, 4002]), encoding="utf-8")

        imported = self.repository.import_legacy(legacy_path)

        self.assertEqual(imported, 2)
        access = self.repository.get_user(4001)
        self.assertTrue(access.is_active)
        self.assertIsNone(access.quota_remaining)
        self.assertTrue(self.repository.consume_request(4001))

    def test_revoke_disables_access(self) -> None:
        self._prepare_user(5001, "+79990000005")
        self.repository.add_key("REVOKE", created_by=1)
        self.repository.activate_key(5001, "REVOKE")

        self.assertTrue(self.repository.revoke(5001))
        self.assertFalse(self.repository.get_user(5001).is_active)


    def test_waiting_list_blocks_only_after_deadline(self) -> None:
        from datetime import datetime, timedelta, timezone

        now = datetime.now(timezone.utc)
        fresh = self.repository.add_waiting_item(
            6001,
            60,
            "свежая карточка",
            "{}",
            remind_at=now + timedelta(hours=3),
        )
        self.assertEqual(self.repository.waiting_blocks(6001), [])
        self.assertEqual(self.repository.due_unreminded_waiting_items(), [])

        overdue = self.repository.add_waiting_item(
            6001,
            60,
            "старая карточка",
            "{}",
            remind_at=now - timedelta(minutes=1),
        )
        blocked = self.repository.waiting_blocks(6001)
        self.assertEqual([item.id for item in blocked], [fresh, overdue])
        due = self.repository.due_unreminded_waiting_items()
        self.assertEqual([item.id for item in due], [overdue])

        self.repository.resolve_waiting_item(overdue)
        self.assertEqual(self.repository.waiting_blocks(6001), [])
        self.assertEqual(self.repository.open_waiting_items(6001)[0].id, fresh)

    def test_queue_sheet_refresh_puts_users_with_phone_back_in_outbox(self) -> None:
        self._prepare_user(1001, "+79990000001")
        self.repository.mark_synced(1001)
        self.assertEqual(self.repository.pending_sync_users(), [])
        self.repository.queue_sheet_refresh()
        pending = self.repository.pending_sync_users()
        self.assertEqual([user.telegram_id for user in pending], [1001])



if __name__ == "__main__":
    unittest.main()
