"""双平台串行登录编排（一次验证码登录两个平台）的状态机测试。

覆盖两个方向、第二个平台失败 / 超时 / 已存在不覆盖、第一个平台失败、
取消清理与回调转发；全部用假适配器，不联网。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server.platforms import dual_login  # noqa: E402
from server.platforms.base import PlatformError  # noqa: E402


class FakeAdapter:
    def __init__(self, name: str, label: str) -> None:
        self.name = name
        self.label = label
        self.starts: list[dict] = []
        self.polls: list[dict] = []
        self.results: list[dict] = []
        self.cancels: list[str] = []
        self.callbacks: list[tuple[str, str]] = []
        self.start_error: PlatformError | None = None
        self.poll_error: PlatformError | None = None
        self.submit_result: dict | None = None
        self.submit_error: PlatformError | None = None

    def login_start(self, **kwargs):
        self.starts.append(dict(kwargs))
        if self.start_error is not None:
            raise self.start_error
        return {
            'login_id': f'{self.name}-{len(self.starts)}',
            'url': f'https://auth.example/{self.name}',
            'callback_url': (f'http://127.0.0.1:54321/oauth/callback'
                             if self.name == 'codearts' else ''),
            'expires_in': 600,
        }

    def login_poll(self, login_id: str):
        self.polls.append({'login_id': login_id})
        if self.poll_error is not None:
            raise self.poll_error
        if not self.results:
            return {'status': 'pending', 'message': ''}
        return self.results.pop(0)

    def login_cancel(self, login_id: str) -> bool:
        self.cancels.append(login_id)
        return True

    def login_submit_callback(self, login_id: str, callback: str):
        self.callbacks.append((login_id, callback))
        if self.submit_error is not None:
            raise self.submit_error
        if self.submit_result is not None:
            return self.submit_result
        return {'status': 'success', 'account': {'uid': f'{self.name}-uid'}}


class DualLoginTest(unittest.TestCase):
    def setUp(self) -> None:
        self.office = FakeAdapter('officeace', 'OfficeAce')
        self.code = FakeAdapter('codearts', 'CodeArts 码道')
        self.adapters = {'officeace': self.office, 'codearts': self.code}
        dual_login._sessions.clear()
        self._patch = mock.patch.object(
            dual_login.registry, 'get',
            side_effect=lambda name: self.adapters.get(name))
        self._patch.start()

    def tearDown(self) -> None:
        self._patch.stop()
        dual_login._sessions.clear()

    # ── 入口顺序 ──────────────────────────────────────────
    def test_officeace_entry_runs_officeace_then_codearts(self) -> None:
        view = dual_login.start('officeace')
        self.assertEqual(view['order'], ['officeace', 'codearts'])
        self.assertEqual(view['stage'], 'first')
        self.assertEqual(view['status'], 'pending')
        self.assertEqual(view['current']['platform'], 'officeace')
        self.assertEqual(view['current']['url'], 'https://auth.example/officeace')
        self.assertEqual(len(self.office.starts), 1)
        self.assertFalse(self.office.starts[0].get('skip_existing'))
        self.assertEqual(len(self.code.starts), 0)

        dual_login.poll(view['dual_id'])
        self.office.results.append({
            'status': 'success', 'account': {'uid': 'oa-1'}})
        view = dual_login.poll(view['dual_id'])
        self.assertEqual(view['stage'], 'second')
        self.assertEqual(view['current']['platform'], 'codearts')
        self.assertEqual(view['current']['callback_url'],
                         'http://127.0.0.1:54321/oauth/callback')
        self.assertEqual(len(self.code.starts), 1)
        self.assertTrue(self.code.starts[0].get('skip_existing'))

        self.code.results.append({
            'status': 'success', 'account': {'uid': 'ca-1'}})
        view = dual_login.poll(view['dual_id'])
        self.assertEqual(view['status'], 'success')
        self.assertEqual(view['stage'], 'done')
        self.assertTrue(view['done'])
        self.assertIsNone(view['current'])
        self.assertEqual(view['platforms'][0]['account'], {'uid': 'oa-1'})
        self.assertEqual(view['platforms'][1]['account'], {'uid': 'ca-1'})
        # 结束时释放两个平台的登录会话。
        self.assertEqual(self.office.cancels, ['officeace-1'])
        self.assertEqual(self.code.cancels, ['codearts-1'])

    def test_codearts_entry_runs_codearts_then_officeace(self) -> None:
        view = dual_login.start('codearts')
        self.assertEqual(view['order'], ['codearts', 'officeace'])
        self.assertEqual(view['current']['platform'], 'codearts')
        self.assertEqual(len(self.code.starts), 1)
        self.assertEqual(len(self.office.starts), 0)

        self.code.results.append({
            'status': 'success', 'account': {'uid': 'ca-1'}})
        view = dual_login.poll(view['dual_id'])
        self.assertEqual(view['stage'], 'second')
        self.assertEqual(view['current']['platform'], 'officeace')
        self.assertEqual(len(self.office.starts), 1)
        self.assertTrue(self.office.starts[0].get('skip_existing'))

        self.office.results.append({
            'status': 'success', 'account': {'uid': 'oa-1'}})
        view = dual_login.poll(view['dual_id'])
        self.assertEqual(view['status'], 'success')
        self.assertEqual(view['platforms'][0]['platform'], 'codearts')
        self.assertEqual(view['platforms'][1]['platform'], 'officeace')

    # ── 第二个平台失败 / 超时 / 已存在不推翻第一个 ────────
    def test_second_platform_failure_keeps_first_success(self) -> None:
        view = dual_login.start('officeace')
        self.office.results.append({
            'status': 'success', 'account': {'uid': 'oa-1'}})
        view = dual_login.poll(view['dual_id'])
        self.code.results.append({'status': 'error', 'message': '码道页面报错'})
        view = dual_login.poll(view['dual_id'])
        self.assertEqual(view['status'], 'partial')
        self.assertEqual(view['platforms'][0]['status'], 'success')
        self.assertEqual(view['platforms'][1]['status'], 'failed')
        self.assertIn('可单独登录', view['message'])
        self.assertIn('OfficeAce 登录已成功', view['message'])

    def test_second_platform_timeout_keeps_first_success(self) -> None:
        view = dual_login.start('codearts')
        self.code.results.append({
            'status': 'success', 'account': {'uid': 'ca-1'}})
        view = dual_login.poll(view['dual_id'])
        self.office.results.append({'status': 'expired', 'message': '超时'})
        view = dual_login.poll(view['dual_id'])
        self.assertEqual(view['status'], 'partial')
        self.assertEqual(view['platforms'][0]['status'], 'success')
        self.assertEqual(view['platforms'][1]['status'], 'timeout')
        self.assertIn('授权超时', view['message'])

    def test_second_platform_existing_is_reported_not_overwritten(self) -> None:
        view = dual_login.start('officeace')
        self.office.results.append({
            'status': 'success', 'account': {'uid': 'oa-1'}})
        view = dual_login.poll(view['dual_id'])
        self.code.results.append({
            'status': 'success', 'existing': True,
            'account': {'uid': 'ca-old'},
            'message': '已有同身份账号记录，未覆盖已存在账号'})
        view = dual_login.poll(view['dual_id'])
        self.assertEqual(view['status'], 'partial')
        self.assertEqual(view['platforms'][0]['status'], 'success')
        self.assertEqual(view['platforms'][1]['status'], 'exists')
        self.assertIn('未覆盖已存在账号', view['message'])
        self.assertIn('OfficeAce 登录已成功', view['message'])

    # ── 第一个平台失败 / 启动失败 ──────────────────────────
    def test_first_platform_failure_never_starts_second(self) -> None:
        view = dual_login.start('officeace')
        self.office.results.append({'status': 'error', 'message': '果办登录已取消'})
        view = dual_login.poll(view['dual_id'])
        self.assertEqual(view['status'], 'failed')
        self.assertEqual(len(self.code.starts), 0)
        self.assertIn('果办登录已取消', view['message'])
        self.assertEqual(self.office.cancels, ['officeace-1'])

    def test_first_platform_start_failure_releases_session(self) -> None:
        self.office.start_error = PlatformError('果办登录启动失败', status=502)
        view = dual_login.start('officeace')
        self.assertEqual(view['status'], 'failed')
        self.assertEqual(view['stage'], 'done')
        self.assertEqual(len(self.code.starts), 0)
        self.assertTrue(view['done'])

    def test_second_platform_start_failure_keeps_first_success(self) -> None:
        view = dual_login.start('officeace')
        self.office.results.append({
            'status': 'success', 'account': {'uid': 'oa-1'}})
        view = dual_login.poll(view['dual_id'])
        self.code.start_error = PlatformError('码道启动失败', status=502)
        self.code.starts.clear()  # 让下一次 _start_platform 触发失败
        # 直接让第二次启动抛错：把 start_error 放在进入第二阶段前已生效，
        # 但上面 poll 已经启动了码道，所以这里重新走一遍更清晰的状态。
        dual_login._sessions.clear()
        self.code.start_error = PlatformError('码道启动失败', status=502)
        self.code.starts.clear()
        view = dual_login.start('officeace')
        # 要触发第二阶段，必须让第二阶段的启动失败。
        dual_login._sessions[view['dual_id']]['platforms']['officeace'][
            'status'] = 'success'
        dual_login._sessions[view['dual_id']]['platforms']['officeace'][
            'account'] = {'uid': 'oa-1'}
        # 当前是第一阶段刚结束的状态：直接调用内部推进
        session = dual_login._sessions[view['dual_id']]
        session['stage'] = 'first'
        result = dual_login._advance(session)
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['platforms'][0]['status'], 'success')
        self.assertEqual(result['platforms'][1]['status'], 'failed')
        self.assertIn('可单独登录', result['message'])

    # ── 取消 / 回调 / 参数校验 ────────────────────────────
    def test_cancel_cancels_active_sessions(self) -> None:
        view = dual_login.start('officeace')
        cancelled = dual_login.cancel(view['dual_id'])
        self.assertEqual(cancelled['status'], 'cancelled')
        self.assertEqual(cancelled['stage'], 'done')
        self.assertEqual(self.office.cancels, ['officeace-1'])
        # 终态后再轮询仍然能看到结果，不再触发平台查询。
        self.office.polls.clear()
        again = dual_login.poll(view['dual_id'])
        self.assertEqual(again['status'], 'cancelled')
        self.assertEqual(self.office.polls, [])

    def test_callback_is_forwarded_and_advances(self) -> None:
        view = dual_login.start('codearts')
        self.code.results.append({
            'status': 'success', 'account': {'uid': 'ca-1'}})
        self.code.submit_result = {
            'status': 'success', 'account': {'uid': 'ca-1'}}
        out = dual_login.submit_callback(
            view['dual_id'], 'codearts', 'codearts-1',
            'http://127.0.0.1:54321/oauth/callback?code=abc')
        self.assertEqual(self.code.callbacks,
                         [('codearts-1',
                           'http://127.0.0.1:54321/oauth/callback?code=abc')])
        self.assertEqual(out['stage'], 'second')
        self.assertEqual(out['current']['platform'], 'officeace')

    def test_codearts_intermediate_callback_returns_browser_redirect(self) -> None:
        """CodeArts 第一次回调只有 secret + redirect：不判失败，交回 302 目标并继续等。"""
        view = dual_login.start('codearts')
        self.code.submit_error = PlatformError(
            '回调地址里没有 code', status=400, code='login_no_credential')
        out = dual_login.submit_callback(
            view['dual_id'], 'codearts', 'codearts-1',
            'http://127.0.0.1:54321/oauth/callback?secret=abc'
            '&redirect=https%3A%2F%2Fauth.huaweicloud.com%2Flogin')
        self.assertEqual(out['status'], 'pending')
        self.assertEqual(out['current']['platform'], 'codearts')
        self.assertEqual(out['browser_redirect'],
                         'https://auth.huaweicloud.com/login')
        # 第二次回调带 code 时正常推进。
        self.code.submit_error = None
        self.code.submit_result = {
            'status': 'success', 'account': {'uid': 'ca-1'}}
        self.code.results.append({
            'status': 'success', 'account': {'uid': 'ca-1'}})
        out = dual_login.submit_callback(
            view['dual_id'], 'codearts', 'codearts-1',
            'http://127.0.0.1:54321/oauth/callback?code=the-code')
        self.assertEqual(out['stage'], 'second')
        self.assertNotIn('browser_redirect', out)

    def test_codearts_intermediate_callback_rejects_unsafe_redirect(self) -> None:
        view = dual_login.start('codearts')
        self.code.submit_error = PlatformError(
            '回调地址里没有 code', status=400, code='login_no_credential')
        with self.assertRaises(PlatformError) as ctx:
            dual_login.submit_callback(
                view['dual_id'], 'codearts', 'codearts-1',
                'http://127.0.0.1:54321/oauth/callback?secret=abc&redirect=javascript%3Aalert(1)')
        self.assertEqual(ctx.exception.code, 'login_no_credential')

    def test_out_of_order_callback_rejected(self) -> None:
        view = dual_login.start('officeace')
        with self.assertRaises(PlatformError) as ctx:
            dual_login.submit_callback(
                view['dual_id'], 'codearts', 'codearts-1',
                'http://127.0.0.1:54321/oauth/callback?code=abc')
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(self.code.callbacks, [])

    def test_unknown_session_and_invalid_entry(self) -> None:
        with self.assertRaises(PlatformError) as ctx:
            dual_login.poll('nope')
        self.assertEqual(ctx.exception.status, 404)
        with self.assertRaises(PlatformError) as ctx:
            dual_login.start('trae')
        self.assertEqual(ctx.exception.status, 400)

    def test_transient_poll_error_keeps_session_pending(self) -> None:
        view = dual_login.start('officeace')
        self.office.poll_error = PlatformError('upstream busy', status=502)
        again = dual_login.poll(view['dual_id'])
        self.assertEqual(again['status'], 'pending')
        self.assertEqual(again['current']['platform'], 'officeace')
        self.office.poll_error = None
        self.office.results.append({
            'status': 'success', 'account': {'uid': 'oa-1'}})
        again = dual_login.poll(view['dual_id'])
        self.assertEqual(again['stage'], 'second')


class DualLoginManifestTest(unittest.TestCase):
    def test_manifest_declares_dual_login_only_for_pair(self) -> None:
        from server import loginclient
        from server.platforms import registry  # noqa: F401

        items = {p['name']: p for p in loginclient.manifest()['platforms']}
        self.assertEqual(items['officeace']['dual_login']['label'],
                         '一次验证码登录两个平台')
        self.assertEqual(items['officeace']['dual_login']['order'],
                         ['officeace', 'codearts'])
        self.assertEqual(items['codearts']['dual_login']['order'],
                         ['codearts', 'officeace'])
        self.assertIsNone(items['trae'].get('dual_login'))


if __name__ == '__main__':
    unittest.main()
