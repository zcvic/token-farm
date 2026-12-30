"""WorkBuddy 在**本地登录器**里的支持（扫码登录 + 粘贴导入 + 本机导入）。

## 为什么单独一条测试

WorkBuddy 的适配器是为「模型组合成员」加的：`ui_visible=False`（面板没有账号
页）、`routable=False`（不参与 `workbuddy/<model>` 前缀路由）。但账号必须有
人加：面板走 `routers/accounts.py` 的 `/auth/start`（直连 `tencent`，带签到 /
trial 等副作用），登录器这边走**适配器自己**的最小闭环。

于是「登录器可见」被拆成独立能力位 `login_client_visible`：既不把 WorkBuddy
塞进面板平台列表（`test_combo_workbuddy_member.py` 锁着这一点），又让
`GET /api/login-client/manifest` 能列出它。这里的用例钉住：

  · manifest 里出现、形态是 `qr`、分区是 cn/global、能粘贴导入；
  · manifest 给出本机导入清单（桌面端登录文件 + 本机客户端取密钥）；
  · `login_start` / `login_poll` / `login_cancel` 真的转发 `tencent`；
  · token 落盘（嵌套结构）→ 记账 → 触发热加载；
  · **落盘失败不丢 state**（与面板 `_save_and_finish` 同一条 issue #26）；
  · 粘贴导入的嵌套 / 扁平两种形状、毫秒 expiresAt、脱敏返回。
"""
from __future__ import annotations

import importlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, loginclient, upstreamsvc  # noqa: E402
from server.platforms import PlatformError  # noqa: E402
from server.services import tencent  # noqa: E402

# 包的 `__init__.py` 把 `adapter` 重导出成**实例**，所以 `from ... import adapter`
# 拿到的是实例而不是模块；这里按模块名取真正的模块，才能 patch 它的依赖。
wb_adapter = importlib.import_module('server.platforms.workbuddy.adapter')

ADAPTER = wb_adapter.adapter

_UID = '9b212d8c-f5f7-4a1b-9d0e-3c2f8a1b5e6d'
_CN_AUTH_URL = 'https://copilot.tencent.com/login?state=abc&platform=CLI'


def _ready(**overrides) -> dict:
    base = {
        'status': 'ready',
        'uid': _UID,
        'nickname': '测试号',
        'enterprise_id': 'ent-1',
        'access_token': 'AT-1',
        'refresh_token': 'RT-1',
        'expires_at': 1893456000,
        'domain': 'codebuddy.cn',
        'realm': 'cn',
        'proxy': '',
    }
    base.update(overrides)
    return base


class _AuthDirCase(unittest.TestCase):
    """把 `config.AUTH_DIR` 指到临时目录，避免碰开发机上的真实账号。"""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._dir = Path(self._tmp.name)
        self._patch = mock.patch.object(config, 'AUTH_DIR', self._dir)
        self._patch.start()
        # upstreamsvc 每次调用都读 `config.AUTH_DIR`，不必另外打桩。
        self.auth_dir = Path(upstreamsvc.default_upstream()['auth_dir'])
        self.assertEqual(self.auth_dir, self._dir)

        self._reload = mock.patch.object(
            wb_adapter.reload, 'request_reload_or_restart',
            return_value=True)
        self.reload = self._reload.start()
        self._record = mock.patch.object(wb_adapter.db, 'record_account_added')
        self.record = self._record.start()
        self._clear_dead = mock.patch.object(
            wb_adapter.creditsvc, 'clear_session_dead')
        self.clear_dead = self._clear_dead.start()

    def tearDown(self) -> None:
        self._clear_dead.stop()
        self._record.stop()
        self._reload.stop()
        self._patch.stop()
        self._tmp.cleanup()

    def _files(self) -> list[Path]:
        return sorted(self.auth_dir.glob('workbuddy*.json'))

    def _only_payload(self) -> dict:
        files = self._files()
        self.assertEqual(len(files), 1, [p.name for p in files])
        return json.loads(files[0].read_text(encoding='utf-8'))


class ManifestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.item = {p['name']: p for p in loginclient.manifest()['platforms']}['workbuddy']

    def test_visible_to_login_client(self) -> None:
        """面板里看不见（`ui_visible=False`），登录器里必须看得见。"""
        self.assertFalse(getattr(ADAPTER, 'ui_visible', True))
        self.assertTrue(getattr(ADAPTER, 'login_client_visible', False))

    def test_flow_is_scan(self) -> None:
        """授权页自己带二维码：形态是 `qr`，不是兜底的 `server_relay`。"""
        self.assertEqual(self.item['flows'], {'default': loginclient.QR})

    def test_realms_are_cn_and_global(self) -> None:
        """适配器没开 `realm_aware`（不参与模型前缀路由），但登录器要给两个版本。"""
        self.assertEqual([r['value'] for r in self.item['realms']],
                         ['cn', 'global'])
        self.assertFalse(getattr(ADAPTER, 'realm_aware', False))

    def test_can_paste_account_json(self) -> None:
        """客户端「导入凭据」按钮的可见性取决于这三个位。"""
        self.assertTrue(self.item['key_import'])
        self.assertFalse(self.item['cookie_import'])
        self.assertEqual(self.item['import_fields'], [])

    def test_no_callback_or_phone_code(self) -> None:
        self.assertIsNone(self.item['callback'])
        self.assertFalse(self.item['supports_code'])
        self.assertFalse(self.item['supports_send_code'])
        self.assertIsNone(self.item['browser'])
        self.assertTrue(self.item['homepage'].startswith('https://'))

    def test_local_import_reads_desktop_auth_with_app_key(self) -> None:
        """桌面端登录文件是 `$wbEncrypted` 信封：读文件 + 本机客户端取密钥。"""
        spec = self.item['local_import']
        self.assertIsNotNone(spec)
        self.assertEqual(spec['endpoint'],
                         '/api/login-client/accounts/import-local')
        self.assertFalse(spec.get('dpapi'))
        names = {entry['name'] for entry in spec['files']}
        self.assertIn('workbuddy-desktop.info', names)
        self.assertIn('workbuddy-desktop-ai.info', names)
        for entry in spec['files']:
            self.assertTrue(entry.get('path'), entry)
        exe_keys = spec['exe_key']
        self.assertEqual(len(exe_keys), 1)
        self.assertEqual(exe_keys[0]['name'], 'workbuddy-atrest-key.json')
        self.assertEqual(exe_keys[0]['binding'],
                         'electron_browser_workbuddy_storage')
        self.assertTrue(exe_keys[0]['paths'])


class LoginStartTest(unittest.TestCase):
    def test_returns_auth_url_and_state(self) -> None:
        seen: list[str] = []

        async def fake_start(realm: str = 'cn', proxy_name: str = '') -> dict:
            seen.append(realm)
            return {'state': 'st-1', 'authUrl': _CN_AUTH_URL,
                    'realm': realm, 'proxy': ''}

        with mock.patch.object(wb_adapter.tencent, 'start_login', fake_start):
            out = ADAPTER.login_start(realm='cn')

        self.assertEqual(seen, ['cn'])
        self.assertEqual(out['login_id'], 'st-1')
        self.assertEqual(out['status'], 'pending')
        self.assertEqual(out['url'], _CN_AUTH_URL)
        # 客户端见到空 qr + 非空 url 就直接打开浏览器；渲染空图和等回调都不对。
        self.assertEqual(out['qr'], '')
        self.assertEqual(out['realm'], 'cn')
        self.assertEqual(out['expires_in'], tencent.STATE_TTL)
        self.assertIsNone(out['account'])

    def test_global_realm_is_forwarded(self) -> None:
        seen: list[str] = []

        async def fake_start(realm: str = 'cn', proxy_name: str = '') -> dict:
            seen.append(realm)
            return {'state': 'st-2', 'authUrl': 'https://x/login',
                    'realm': realm, 'proxy': ''}

        with mock.patch.object(wb_adapter.tencent, 'start_login', fake_start):
            out = ADAPTER.login_start(realm='GLOBAL')

        self.assertEqual(seen, ['global'])
        self.assertEqual(out['realm'], 'global')

    def test_unknown_realm_falls_back_to_cn(self) -> None:
        seen: list[str] = []

        async def fake_start(realm: str = 'cn', proxy_name: str = '') -> dict:
            seen.append(realm)
            return {'state': 'st-3', 'authUrl': _CN_AUTH_URL,
                    'realm': realm, 'proxy': ''}

        with mock.patch.object(wb_adapter.tencent, 'start_login', fake_start):
            ADAPTER.login_start(realm='intl')

        self.assertEqual(seen, ['cn'])

    def test_network_failure_becomes_platform_error(self) -> None:
        """`tencent` 抛 RuntimeError（中文网络提示）→ 502，而不是英文 500。"""

        async def boom(realm: str = 'cn', proxy_name: str = '') -> dict:
            raise RuntimeError('连不上腾讯登录接口：timed out')

        with mock.patch.object(wb_adapter.tencent, 'start_login', boom):
            with self.assertRaises(PlatformError) as ctx:
                ADAPTER.login_start(realm='cn')

        self.assertEqual(ctx.exception.status, 502)
        self.assertIn('连不上', ctx.exception.message)

    def test_mode_is_accepted_and_ignored(self) -> None:
        """路由统一按 `mode=` 调；WorkBuddy 只有一种形态，不能因此报错。"""

        async def fake_start(realm: str = 'cn', proxy_name: str = '') -> dict:
            return {'state': 'st-4', 'authUrl': _CN_AUTH_URL,
                    'realm': realm, 'proxy': ''}

        with mock.patch.object(wb_adapter.tencent, 'start_login', fake_start):
            out = ADAPTER.login_start(realm='cn', mode='qr')

        self.assertEqual(out['login_id'], 'st-4')


class LoginPollTest(_AuthDirCase):
    def test_waiting_is_pending(self) -> None:
        async def waiting(state: str) -> dict:
            return {'status': 'waiting'}

        with mock.patch.object(wb_adapter.tencent, 'poll_login', waiting):
            out = ADAPTER.login_poll('st-1')

        self.assertEqual(out['status'], 'pending')
        self.assertEqual(out['login_id'], 'st-1')
        self.assertEqual(self._files(), [])

    def test_missing_state_is_expired(self) -> None:
        async def invalid(state: str) -> dict:
            return {'status': 'invalid'}

        with mock.patch.object(wb_adapter.tencent, 'poll_login', invalid):
            out = ADAPTER.login_poll('gone')

        self.assertEqual(out['status'], 'expired')

    def test_realm_mismatch_is_a_terminal_error(self) -> None:
        """发码用的是国内版、轮询却声明国际版时不能把凭证混进来。"""

        async def mismatch(state: str) -> dict:
            return {'status': 'realm_mismatch', 'expected': 'cn', 'got': 'global'}

        with mock.patch.object(wb_adapter.tencent, 'poll_login', mismatch):
            out = ADAPTER.login_poll('st-1')

        self.assertEqual(out['status'], 'error')
        self.assertIn('版本', out['message'])

    def test_empty_login_id_is_expired_without_calling_upstream(self) -> None:
        async def boom(state: str) -> dict:  # pragma: no cover —— 不该被调用
            raise AssertionError('空 login_id 不该打到腾讯')

        with mock.patch.object(wb_adapter.tencent, 'poll_login', boom):
            out = ADAPTER.login_poll('')

        self.assertEqual(out['status'], 'expired')

    def test_ready_writes_nested_auth_file(self) -> None:
        async def ready(state: str) -> dict:
            return _ready()

        with mock.patch.object(wb_adapter.tencent, 'poll_login', ready):
            out = ADAPTER.login_poll('st-1')

        self.assertEqual(out['status'], 'success')
        self.assertEqual(out['account']['uid'], _UID)
        self.assertEqual(out['account']['label'], '测试号')
        # 脱敏：返回值里不能有明文 token。
        blob = json.dumps(out, ensure_ascii=False)
        self.assertNotIn('AT-1', blob)
        self.assertNotIn('RT-1', blob)

        payload = self._only_payload()
        self.assertEqual(payload['account']['uid'], _UID)
        self.assertEqual(payload['account']['enterpriseId'], 'ent-1')
        self.assertEqual(payload['account']['nickname'], '测试号')
        self.assertEqual(payload['auth']['accessToken'], 'AT-1')
        self.assertEqual(payload['auth']['refreshToken'], 'RT-1')
        self.assertEqual(payload['auth']['realm'], 'cn')
        self.assertEqual(payload['auth']['domain'], 'codebuddy.cn')

        self.record.assert_called_once_with(_UID, self.auth_dir)
        self.clear_dead.assert_called_once_with(_UID)
        self.reload.assert_called_once_with(_UID)

    def test_ready_drops_state(self) -> None:
        tencent._state_cache['st-live'] = (time.time(), 'cn', '')
        try:
            async def ready(state: str) -> dict:
                return _ready()

            with mock.patch.object(wb_adapter.tencent, 'poll_login', ready):
                ADAPTER.login_poll('st-live')

            self.assertFalse(tencent.is_pending('st-live'))
        finally:
            tencent._state_cache.pop('st-live', None)

    def test_write_failure_keeps_state(self) -> None:
        """落盘失败（目录权限）不该让用户被引导去重新扫码（issue #26）。"""
        tencent._state_cache['st-retry'] = (time.time(), 'cn', '')
        try:
            async def ready(state: str) -> dict:
                return _ready()

            with mock.patch.object(wb_adapter.tencent, 'poll_login', ready), \
                    mock.patch.object(wb_adapter.tencent, 'write_auth_file',
                                      side_effect=OSError('Permission denied')):
                with self.assertRaises(PlatformError) as ctx:
                    ADAPTER.login_poll('st-retry')

            self.assertEqual(ctx.exception.status, 500)
            self.assertIn('Permission denied', ctx.exception.message)
            self.assertTrue(tencent.is_pending('st-retry'))
            self.reload.assert_not_called()
        finally:
            tencent._state_cache.pop('st-retry', None)

    def test_bad_uid_is_refused(self) -> None:
        async def ready(state: str) -> dict:
            return _ready(uid='../escape')

        with mock.patch.object(wb_adapter.tencent, 'poll_login', ready):
            with self.assertRaises(PlatformError):
                ADAPTER.login_poll('st-1')

        self.assertEqual(self._files(), [])

    def test_network_failure_becomes_platform_error(self) -> None:
        async def boom(state: str) -> dict:
            raise RuntimeError('连不上腾讯登录接口：timed out')

        with mock.patch.object(wb_adapter.tencent, 'poll_login', boom):
            with self.assertRaises(PlatformError) as ctx:
                ADAPTER.login_poll('st-1')

        self.assertEqual(ctx.exception.status, 502)


class LoginCancelTest(unittest.TestCase):
    def test_cancel_drops_state(self) -> None:
        tencent._state_cache['st-cancel'] = (time.time(), 'cn', '')
        try:
            self.assertTrue(ADAPTER.login_cancel('st-cancel'))
            self.assertFalse(tencent.is_pending('st-cancel'))
        finally:
            tencent._state_cache.pop('st-cancel', None)

    def test_cancel_unknown_state_is_false(self) -> None:
        self.assertFalse(ADAPTER.login_cancel('never-existed'))
        self.assertFalse(ADAPTER.login_cancel(''))


class ImportAccountTest(_AuthDirCase):
    def test_nested_shape_is_written_nested(self) -> None:
        public = ADAPTER.import_account({
            'account': {'uid': _UID, 'enterpriseId': 'ent-9',
                        'nickname': '导入号'},
            'auth': {'accessToken': 'AT-9', 'refreshToken': 'RT-9',
                     'expiresAt': 1893456000000, 'domain': 'workbuddy.ai',
                     'realm': 'global'},
        })

        payload = self._only_payload()
        self.assertEqual(payload['account']['uid'], _UID)
        self.assertEqual(payload['account']['enterpriseId'], 'ent-9')
        self.assertEqual(payload['auth']['accessToken'], 'AT-9')
        self.assertEqual(payload['auth']['realm'], 'global')
        # 毫秒入参 → 秒落盘（新文件不是毫秒制）。
        self.assertEqual(payload['auth']['expiresAt'], 1893456000)

        self.assertEqual(public['uid'], _UID)
        self.assertEqual(public['label'], '导入号')
        self.assertEqual(public['realm'], 'global')
        self.assertNotIn('accessToken', public)
        self.record.assert_called_once_with(_UID, self.auth_dir)
        self.reload.assert_called_once_with(_UID)

    def test_flat_shape_is_accepted(self) -> None:
        public = ADAPTER.import_account({
            'uid': _UID,
            'accessToken': 'AT-8',
            'refreshToken': 'RT-8',
            'expiresAt': 1893456000,
            'realm': 'cn',
        })

        payload = self._only_payload()
        self.assertEqual(payload['auth']['accessToken'], 'AT-8')
        self.assertEqual(payload['auth']['expiresAt'], 1893456000)
        self.assertEqual(public['label'], _UID)  # 没昵称时 label 回落到 uid

    def test_expires_in_is_duration(self) -> None:
        before = int(time.time())
        ADAPTER.import_account({'uid': _UID, 'accessToken': 'AT-7',
                                'expiresIn': 3600})
        after = int(time.time())
        payload = self._only_payload()
        self.assertGreaterEqual(payload['auth']['expiresAt'], before + 3600)
        self.assertLessEqual(payload['auth']['expiresAt'], after + 3600)

    def test_missing_expiry_means_unknown_not_expired(self) -> None:
        ADAPTER.import_account({'uid': _UID, 'accessToken': 'AT-6'})
        self.assertEqual(self._only_payload()['auth']['expiresAt'], 0)

    def test_skip_tasks_is_passed_through(self) -> None:
        ADAPTER.import_account({'uid': _UID, 'accessToken': 'AT-5',
                                'skip_tasks': True})
        self.assertIs(self._only_payload().get('skip_tasks'), True)

    def test_skip_tasks_absent_keeps_old_value(self) -> None:
        ADAPTER.import_account({'uid': _UID, 'accessToken': 'AT-4',
                                'skip_tasks': True})
        ADAPTER.import_account({'uid': _UID, 'accessToken': 'AT-4b'})
        self.assertIs(self._only_payload().get('skip_tasks'), True)

    def test_missing_uid_is_rejected(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            ADAPTER.import_account({'accessToken': 'AT-1'})
        self.assertIn('uid', str(ctx.exception))
        self.assertEqual(self._files(), [])

    def test_missing_access_token_is_rejected(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            ADAPTER.import_account({'uid': _UID})
        self.assertIn('accessToken', str(ctx.exception))
        self.assertEqual(self._files(), [])

    def test_non_numeric_expiry_is_rejected(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            ADAPTER.import_account({'uid': _UID, 'accessToken': 'AT-1',
                                    'expiresAt': 'soon'})
        self.assertIn('expiresAt', str(ctx.exception))

    def test_negative_expiry_is_rejected(self) -> None:
        with self.assertRaises(ValueError) as ctx:
            ADAPTER.import_account({'uid': _UID, 'accessToken': 'AT-1',
                                    'expiresAt': -5})
        self.assertIn('非负', str(ctx.exception))

    def test_reimport_overwrites_same_file(self) -> None:
        ADAPTER.import_account({'uid': _UID, 'accessToken': 'AT-old',
                                'nickname': '老号'})
        public = ADAPTER.import_account({'uid': _UID, 'accessToken': 'AT-new',
                                         'nickname': '新号'})

        self.assertEqual(len(self._files()), 1)
        self.assertEqual(self._only_payload()['auth']['accessToken'], 'AT-new')
        self.assertEqual(public['label'], '新号')
        # 覆盖导入不是「新增账号」，不该重复记账。
        self.record.assert_called_once()

    def test_existing_device_token_and_weight_are_preserved(self) -> None:
        """覆盖导入不能把用户手写的 device_token / weight 冲掉。"""
        self.auth_dir.mkdir(parents=True, exist_ok=True)
        target = self.auth_dir / f'workbuddy-{_UID}.json'
        target.write_text(json.dumps({
            'account': {'uid': _UID, 'enterpriseId': '', 'nickname': '老号'},
            'auth': {'accessToken': 'AT-old', 'refreshToken': 'RT-old',
                     'expiresAt': 1893456000, 'domain': '', 'realm': 'cn'},
            'device_token': 'DT-keep',
            'weight': 7,
        }, ensure_ascii=False), encoding='utf-8')

        ADAPTER.import_account({'uid': _UID, 'accessToken': 'AT-new'})

        payload = self._only_payload()
        self.assertEqual(payload['device_token'], 'DT-keep')
        self.assertEqual(payload['weight'], 7)

    def test_non_dict_payload_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            ADAPTER.import_account(['uid', 'token'])


if __name__ == '__main__':  # pragma: no cover
    unittest.main()
