"""不同入口同时刷新同一份账号文件时，只允许一轮请求和一次凭证落盘。

本仓没有参考仓的 `grouppool`，这里覆盖能落到本仓的部分：
手动刷新与续期巡检共享「发送前 / 写回前复核凭证」，损坏文件互不影响，
以及调度只认在线文件、同一目录只巡检一次。
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config  # noqa: E402
from server.routers import accounts  # noqa: E402
from server.services import accountrisk, credits, renew, tencent, wb2api  # noqa: E402


class _Resp:
    def __init__(self, status: int, payload: object) -> None:
        self.status_code = status
        self._payload = payload

    def json(self) -> object:
        if isinstance(self._payload, str):
            raise ValueError('not json')
        return self._payload


class _FakeClient:
    def __init__(self, resp: _Resp) -> None:
        self._resp = resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def post(self, url: str, **kw: object) -> _Resp:
        return self._resp


class CoordinatedRefreshTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.name = 'workbuddy-sample.json'
        self.path = self.directory / self.name
        self.write(self.path)
        self.enterContext(mock.patch.object(config, 'AUTH_DIR', self.directory))
        self.enterContext(mock.patch.object(renew.upstreamsvc, 'list_upstreams', return_value=[]))
        self.enterContext(mock.patch.object(renew, '_record'))
        self.enterContext(mock.patch.dict(renew._last_fail_log, {}, clear=True))
        self.note = self.enterContext(mock.patch.object(credits, 'note_session_failure'))
        self.clear = self.enterContext(mock.patch.object(renew.creditsvc, 'clear_session_dead'))
        self.risk = self.enterContext(mock.patch.object(accountrisk, 'note_refresh_success'))
        self.original_refresh = tencent.refresh_token
        self.refresh = self.enterContext(mock.patch.object(tencent, 'refresh_token'))
        self.refresh.side_effect = self.wait_for_reply
        self.sent = asyncio.Event()
        self.finish = asyncio.Event()
        self.reply: tuple = (True, '刷新成功', {'access_token': 'new-at', 'refresh_token': 'new-rt'})

    def write(self, path: Path, uid: str = 'sample', token: str = 'old') -> None:
        path.write_text(json.dumps({
            'account': {'uid': uid, 'nickname': 'Test'},
            'auth': {'accessToken': token + '-at', 'refreshToken': token + '-rt',
                     'realm': 'cn', 'expiresAt': int(time.time()) + 300},
            'weight': 2,
        }), encoding='utf-8')

    async def wait_for_reply(self, _auth: dict) -> tuple:
        self.sent.set()
        await asyncio.wait_for(self.finish.wait(), timeout=5)
        return self.reply

    def manual(self):
        return accounts._refresh_one_token(self.name, self.directory)

    async def test_old_result_cannot_overwrite_new_login_or_another_account(self) -> None:
        for uid in ('sample', 'someone-else'):
            with self.subTest(uid=uid):
                self.sent.clear()
                self.finish.clear()
                self.write(self.path)
                pending = asyncio.create_task(self.manual())
                await asyncio.wait_for(self.sent.wait(), 2)
                self.write(self.path, uid=uid, token='relogin')
                saved = self.path.read_bytes()
                self.finish.set()
                self.assertFalse((await pending)['ok'])
                self.assertEqual(self.path.read_bytes(), saved)
                self.clear.assert_not_called()
                self.risk.assert_not_called()

    async def test_separate_group_files_do_not_share_credentials(self) -> None:
        alt = self.directory / 'other'
        alt.mkdir()
        self.write(alt / self.name, token='second')

        async def run(auth: dict) -> tuple:
            await asyncio.sleep(0)
            return True, '刷新成功', {'access_token': 'new-' + auth['access_token']}

        self.refresh.side_effect = run
        a, b = await asyncio.gather(self.manual(), accounts._refresh_one_token(self.name, alt))
        self.assertTrue(a['ok'] and b['ok'])
        self.assertEqual(self.refresh.await_count, 2)
        self.assertEqual(wb2api.read_account_file(self.name)['auth']['accessToken'], 'new-old-at')
        self.assertEqual(wb2api.read_account_file(self.name, alt)['auth']['accessToken'], 'new-second-at')

    async def test_renamed_file_keeps_its_disabled_state_after_manual_refresh(self) -> None:
        disabled = self.path.with_name(self.name + '.disabled')
        self.path.rename(disabled)
        self.finish.set()
        self.assertTrue((await self.manual())['ok'])
        self.assertEqual(wb2api.read_account_file(disabled.name)['auth']['refreshToken'], 'new-rt')
        self.assertFalse(self.path.exists())

    async def test_scheduler_checks_same_directory_only_once(self) -> None:
        self.finish.set()
        with mock.patch.object(renew.upstreamsvc, 'list_upstreams',
                               return_value=[{'auth_dir': str(self.directory)}]):
            self.assertEqual((await renew.refresh_all(force=True))['renewed'], 1)
        self.refresh.assert_awaited_once()

    async def test_scheduler_does_not_refresh_a_file_disabled_during_wait(self) -> None:
        self.finish.set()

        async def disable() -> None:
            self.path.rename(self.path.with_name(self.name + '.disabled'))

        with mock.patch.object(renew.taskpacing.AccountPacer, 'wait', side_effect=disable):
            stats = await renew.refresh_all(force=True)
        self.assertEqual(stats['skipped'], 1)
        self.refresh.assert_not_called()

    async def test_scheduler_does_not_refresh_a_just_renewed_account(self) -> None:
        self.finish.set()

        async def update() -> None:
            tencent.update_auth_tokens(self.name, {'expires_at': int(time.time()) + 10 * 86400})

        with mock.patch.object(renew.taskpacing.AccountPacer, 'wait', side_effect=update):
            stats = await renew.renew_once()
        self.assertEqual(stats['checked'], 0)
        self.refresh.assert_not_called()

    async def test_malformed_json_never_breaks_other_accounts(self) -> None:
        self.finish.set()
        for i, raw in enumerate(([], {'account': 'bad'}, {'auth': [1]})):
            name = f'workbuddy-bad-{i}.json'
            (self.directory / name).write_text(json.dumps(raw), encoding='utf-8')
            self.assertFalse((await accounts._refresh_one_token(name, self.directory))['ok'])
        for i, exp in enumerate(('unknown', True, 10 ** 400, -1)):
            name = f'workbuddy-odd-{i}.json'
            raw = {'account': {'uid': f'odd-{i}'}, 'auth': {'accessToken': 'at', 'expiresAt': exp}}
            (self.directory / name).write_text(json.dumps(raw), encoding='utf-8')
        items = wb2api.list_auth_accounts()
        self.assertEqual(len(items), 5)
        for item in items:
            if item['uid'].startswith('odd-'):
                self.assertEqual(item['expires_at'], 0)
                self.assertFalse(item['is_expired'])
        self.assertEqual((await renew.renew_once())['renewed'], 1)
        self.refresh.assert_awaited_once()

    async def test_file_replaced_while_waiting_for_risk_check_is_not_submitted(self) -> None:
        async def change_login(*_args):
            self.write(self.path, token='login')
            return False

        self.refresh.side_effect = self.original_refresh
        with mock.patch.object(tencent, '_account_http_client') as client, \
                mock.patch.object(accountrisk, 'paused', side_effect=change_login):
            self.assertFalse((await self.manual())['ok'])
            client.return_value.__aenter__.return_value.post.assert_not_called()

    async def test_risk_notification_failure_does_not_discard_rotated_credentials(self) -> None:
        self.refresh.side_effect = self.original_refresh
        self.finish.set()
        self.risk.side_effect = RuntimeError('unavailable')
        resp = _Resp(200, {'accessToken': 'new-at', 'refreshToken': 'new-rt'})
        with mock.patch.object(config, 'http_client', lambda *a, **kw: _FakeClient(resp)):
            self.assertTrue((await self.manual())['ok'])
        self.risk.assert_awaited_once()
        self.assertEqual(wb2api.read_account_file(self.name)['auth']['refreshToken'], 'new-rt')


if __name__ == '__main__':
    unittest.main()
