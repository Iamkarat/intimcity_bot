import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from playwright.async_api import Error, TimeoutError
from services.intimcity import IntimCityService, CheckType, IntimCityError, IntimCityTimeoutError


class RecoveryTests(unittest.IsolatedAsyncioTestCase):
    def service(self):
        return IntimCityService(SimpleNamespace(headless=True))

    async def test_tab_recovery_preserves_context(self):
        s = self.service()
        s._browser = MagicMock()
        s._browser.is_connected.return_value = True
        s._context = MagicMock()
        new_page = MagicMock()
        s._context.new_page = AsyncMock(return_value=new_page)
        old = s._page = MagicMock()
        old.close = AsyncMock()
        context = s._context
        await s._recover_check_page_locked()
        self.assertIs(s._context, context)
        self.assertIs(s._page, new_page)
        old.close.assert_awaited_once()

    async def test_disconnected_browser_is_closed(self):
        s = self.service()
        s._browser = MagicMock()
        s._browser.is_connected.return_value = False
        s._close_browser_locked = AsyncMock()
        await s._recover_check_page_locked()
        s._close_browser_locked.assert_awaited_once()

    async def test_pre_submit_error_retries_without_browser_restart(self):
        s = self.service()
        calls = 0
        async def run(**kwargs):
            nonlocal calls
            calls += 1
            s._stage = 'форма проверки'
            if calls == 1:
                raise Error('Execution context was destroyed')
            return ('report', set())
        s._run_check_once_locked = AsyncMock(side_effect=run)
        s._recover_check_page_locked = AsyncMock()
        self.assertEqual(await s.check_fast(CheckType.PHONE, 'test'), ('report', set()))
        s._recover_check_page_locked.assert_awaited_once()
        self.assertFalse(s._lock.locked())

    async def test_no_replay_after_submit(self):
        s = self.service()
        async def run(**kwargs):
            s._stage = 'загрузка результата'
            raise Error('Execution context was destroyed')
        s._run_check_once_locked = AsyncMock(side_effect=run)
        s._recover_check_page_locked = AsyncMock()
        with self.assertRaises(IntimCityError):
            await s.check_fast(CheckType.PHONE, 'test')
        self.assertEqual(s._run_check_once_locked.await_count, 1)
        s._recover_check_page_locked.assert_not_awaited()
        self.assertFalse(s._lock.locked())

    async def test_timeout_preserves_session_no_replay(self):
        s = self.service()
        s._run_check_once_locked = AsyncMock(side_effect=TimeoutError('slow'))
        s._close_browser_locked = AsyncMock()
        with self.assertRaises(IntimCityTimeoutError):
            await s.check_fast(CheckType.PHONE, 'test')
        s._close_browser_locked.assert_not_awaited()
        self.assertEqual(s._run_check_once_locked.await_count, 1)
        self.assertFalse(s._lock.locked())
