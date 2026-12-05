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

    def test_finished_check_is_not_claimed_again(self) -> None:
        self.assertTrue(self.repository.claim_check(1, "100:5"))
        self.assertTrue(self.repository.claim_check(1, "100:5"))
        self.repository.finish_check(1, "100:5")
        self.assertFalse(self.repository.claim_check(1, "100:5"))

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

    def test_tariffs_bind_to_one_id_and_do_not_reset_old_access(self) -> None:
        self._prepare_user(7101, "+79990007101")
        self._prepare_user(7102, "+79990007102")
        self.repository.set_role(7101, "model")
        self.repository.set_role(7102, "agency")
        self.assertTrue(
            self.repository.add_key(
                "OLD-50",
                created_by=1,
                assigned_to=7101,
                amount=50,
                duration_days=30,
                quota=300,
            )
        )
        self.assertTrue(self.repository.activate_key(7101, "OLD-50").ok)
        old = self.repository.get_user(7101)
        self.assertEqual(old.quota_remaining, 300)
        self.assertEqual(old.revenue, 50)
        self.assertTrue(old.access_until)
        self.assertEqual(old.plan, "")

        self.assertTrue(
            self.repository.add_key(
                "PROMO-ONCE",
                created_by=1,
                assigned_to=7102,
                amount=0,
                duration_days=0,
                quota=25,
                plan="PROMO",
            )
        )
        promo = self.repository.activate_key(7102, "PROMO-ONCE")
        self.assertTrue(promo.ok)
        self.assertEqual(promo.quota, 25)
        self.assertIsNone(self.repository.get_user(7102).access_until)
        self.assertFalse(self.repository.promo_allowed(7102))
        self.repository.add_key(
            "PROMO-AGAIN",
            created_by=1,
            assigned_to=7102,
            duration_days=0,
            quota=25,
            amount=0,
            plan="PROMO",
        )
        self.assertFalse(self.repository.activate_key(7102, "PROMO-AGAIN").ok)
        self.assertEqual(self.repository.get_user(7101).quota_remaining, 300)
        self.assertEqual(self.repository.get_user(7101).revenue, 50)

    def test_business_pool_is_shared_and_capped(self) -> None:
        self._prepare_user(7200, "+79990007200")
        self.repository.set_role(7200, "agency")
        self.repository.add_key(
            "BIZ-OWNER",
            created_by=1,
            assigned_to=7200,
            amount=0,
            duration_days=0,
            quota=2000,
            plan="BUSINESS",
        )
        self.assertTrue(self.repository.activate_key(7200, "BIZ-OWNER").ok)

        self._prepare_user(7299, "+79990007299")
        self.repository.set_role(7299, "model")
        self.repository.add_key(
            "BIZ-MODEL",
            created_by=1,
            assigned_to=7299,
            amount=0,
            duration_days=0,
            quota=2000,
            plan="BUSINESS",
        )
        denied = self.repository.activate_key(7299, "BIZ-MODEL")
        self.assertFalse(denied.ok)
        self.assertIn("агент", denied.message)

        for offset in range(1, 11):
            member_id = 7200 + offset
            self._prepare_user(member_id, f"+79990007{member_id}")
            self.repository.set_role(member_id, "agency")
            self.repository.add_key(
                f"SEAT-{offset}",
                created_by=1,
                assigned_to=member_id,
                amount=0,
                duration_days=0,
                quota=0,
                plan="BUSINESS",
                pool_owner=7200,
            )
            result = self.repository.activate_key(member_id, f"SEAT-{offset}")
            if offset < 10:
                self.assertTrue(result.ok, result.message)
            else:
                self.assertFalse(result.ok)

        self.assertTrue(self.repository.consume_request(7201))
        self.assertEqual(self.repository.get_user(7200).quota_remaining, 1999)
        self.assertEqual(self.repository.billing_account(7201).telegram_id, 7200)
        self.assertEqual(self.repository.get_user(7201).quota_used, 0)
        self.assertEqual(self.repository.business_member_count(7200), 10)

    def test_has_request_does_not_spend_a_check(self) -> None:
        self._prepare_user(7301, "+79990007301")
        self.repository.set_role(7301, "model")
        self.repository.add_key(
            "LITE-ONE",
            created_by=1,
            assigned_to=7301,
            amount=0,
            duration_days=0,
            quota=150,
            plan="LITE",
        )
        self.repository.activate_key(7301, "LITE-ONE")
        self.assertTrue(self.repository.has_request(7301))
        self.assertEqual(self.repository.get_user(7301).quota_remaining, 150)
        self.assertTrue(self.repository.consume_request(7301))
        self.assertEqual(self.repository.get_user(7301).quota_remaining, 149)



if __name__ == "__main__":
    unittest.main()
