"""本机 Trae 客户端登录态的导入 / 回写（离线）。

加密实现是纯 Python 的，**必须**用官方测试向量钉住：算法写错时解出来的只是
乱码，而「乱码」在导入流程里很容易被当成「客户端没登录」而误判。
"""
from __future__ import annotations

import base64
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from server import config
from server.platforms.trae import desktop, icube, store
from server.platforms.trae.adapter import adapter as trae_adapter


def _body(**kw) -> dict:
    body = {
        'userId': '1839902393428953',
        'token': 'access-token-1',
        'refreshToken': 'refresh-token-1',
        'expiredAt': '2030-01-01T00:00:00.000Z',
        'refreshExpiredAt': '2030-02-01T00:00:00.000Z',
        'userRegion': {'region': 'CN', '_aiRegion': 'CN'},
        'host': 'https://api.trae.cn',
        'account': {'username': '阿黎', 'email': 'a@example.com',
                    'storeCountryCode': 'cn'},
    }
    body.update(kw)
    return body


class IcubeCryptoTest(unittest.TestCase):
    def test_fips_197_aes128_vector(self) -> None:
        key = bytes(range(16))
        plain = bytes.fromhex('00112233445566778899aabbccddeeff')
        cipher = bytes.fromhex('69c4e0d86a7b0430d8cdb78070b4c55a')
        round_keys = icube._expand_key(key)
        self.assertEqual(icube.encrypt_block(plain, round_keys), cipher)
        self.assertEqual(icube.decrypt_block(cipher, round_keys), plain)

    def test_blob_round_trip(self) -> None:
        payload = _body()
        key_material = bytes(range(32))
        blob = icube.encode(payload, key_material)
        decoded, material = icube.decode(blob)
        self.assertEqual(decoded, payload)
        self.assertEqual(material, key_material)

    def test_blob_round_trip_with_unicode(self) -> None:
        payload = {'note': '中文' * 500}
        self.assertEqual(icube.decode(icube.encode(payload))[0], payload)

    def test_rejects_bad_envelope(self) -> None:
        with self.assertRaises(ValueError):
            icube.decode('')
        with self.assertRaises(ValueError):
            icube.decode('!!!not-base64!!!')
        with self.assertRaises(ValueError):
            icube.decode('dGM=')  # 只有 magic

    def test_rejects_tampered_ciphertext(self) -> None:
        blob = icube.encode(_body())
        raw = bytearray(__import__('base64').b64decode(blob))
        raw[-1] ^= 0xFF
        with self.assertRaises(ValueError):
            icube.decode(__import__('base64').b64encode(bytes(raw)).decode('ascii'))


class DesktopTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / 'Trae CN'
        self.home = Path(self.tmp.name) / 'home'
        self.home.mkdir()
        self.storage = self.root / 'User' / 'globalStorage' / 'storage.json'
        self.storage.parent.mkdir(parents=True)
        self._write_storage({'iCubeAuthInfo://icube.cloudide': icube.encode(_body()),
                             'other.setting': 1})
        patch = mock.patch.dict(os.environ, {'TRAE_DESKTOP_DIRS': str(self.root),
                                             'TRAE_USER_HOME': str(self.home)})
        patch.start()
        self.addCleanup(patch.stop)

    def _write_storage(self, data: dict) -> None:
        self.storage.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')

    def _storage(self) -> dict:
        return json.loads(self.storage.read_text(encoding='utf-8'))

    def test_storage_paths_respect_override(self) -> None:
        paths = desktop.storage_paths()
        self.assertEqual([p['path'] for p in paths], [self.storage])
        self.assertEqual(paths[0]['realm'], 'cn')

    def test_read_accounts(self) -> None:
        accounts = desktop.read_accounts()
        self.assertEqual(len(accounts), 1)
        account = accounts[0]
        self.assertEqual(account['uid'], '1839902393428953')
        self.assertEqual(account['realm'], 'cn')
        self.assertEqual(account['token'], 'access-token-1')
        self.assertEqual(account['refreshToken'], 'refresh-token-1')
        self.assertEqual(account['nickname'], '阿黎')
        self.assertEqual(account['email'], 'a@example.com')
        self.assertEqual(account['desktopPath'], str(self.storage))

    def test_read_accounts_captures_uid_fusion(self) -> None:
        # 字节账号融合信息：oldUid 是 JWT 里的老 uid，newUid == Coze 的
        # user_id_str；留给面板识别 Coze / Trae 同一账号、同一积分池。
        self._write_storage({
            'iCubeAuthInfo://icube.cloudide': icube.encode(_body(
                uidFusionInfo={
                    'businessUid': '1607956949108364',
                    'oldUid': '1839902393428953',
                    'newUid': '1607956949108364',
                    'businessStatus': 3,
                }))})
        account = desktop.read_accounts()[0]
        self.assertEqual(account['businessUid'], '1607956949108364')
        self.assertEqual(account['oldUid'], '1839902393428953')
        public = store.public_account(account)
        self.assertEqual(public['shared_uid'], '1607956949108364')
        self.assertEqual(public['business_uid'], '1607956949108364')
        self.assertEqual(public['old_uid'], '1839902393428953')

    def test_read_devices_include_storage_uid(self) -> None:
        self._write_storage({
            'iCubeAuthInfo://icube.cloudide': icube.encode(_body(
                userId='362158766174009')),
            'iCubeAuthInfo://icube-dc:520526416612811': icube.encode({
                'privateKeyPEM': '-----BEGIN PRIVATE KEY-----\ncn\n'
                                 '-----END PRIVATE KEY-----',
                'publicKeyPEM': '-----BEGIN PUBLIC KEY-----\npub\n'
                                '-----END PUBLIC KEY-----',
            }),
            'telemetry.machineId': 'b' * 64,
        })
        devices = desktop.read_devices()
        self.assertEqual(len(devices), 1)
        device = devices[0]
        self.assertEqual(device['realm'], 'cn')
        self.assertEqual(device['holderId'], '520526416612811')
        self.assertEqual(device['uid'], '362158766174009')
        self.assertEqual(device['machineId'], 'b' * 64)
        self.assertIn('BEGIN PRIVATE KEY', device['privateKeyPEM'])
        self.assertIn('BEGIN PUBLIC KEY', device['publicKeyPEM'])

    def test_read_accounts_skips_broken_blob(self) -> None:
        self._write_storage({'iCubeAuthInfo://icube.cloudide': 'broken',
                             'other.setting': 1})
        self.assertEqual(desktop.read_accounts(), [])

    def test_read_accounts_skips_non_auth_keys(self) -> None:
        self._write_storage({
            'iCubeAuthInfo://icube.cloudide': icube.encode(_body()),
            'iCubeAuthInfo://usertag': icube.encode({'tag': 'x'}),
        })
        self.assertEqual(len(desktop.read_accounts()), 1)

    def test_sync_writes_back_rotated_credentials(self) -> None:
        account = desktop.read_accounts()[0]
        result = desktop.sync({**account, 'token': 'access-token-2',
                               'refreshToken': 'refresh-token-2'})
        self.assertTrue(result['ok'], result)
        storage = self._storage()
        body, _ = icube.decode(storage['iCubeAuthInfo://icube.cloudide'])
        self.assertEqual(body['token'], 'access-token-2')
        self.assertEqual(body['refreshToken'], 'refresh-token-2')
        # 其他键与无关设置保持原样
        self.assertEqual(storage['other.setting'], 1)
        self.assertEqual(body['userId'], '1839902393428953')
        self.assertTrue(self.storage.with_name(self.storage.name
                                                + desktop.BACKUP_SUFFIX).is_file())
        # 内存里不该残留临时文件
        leftovers = [p.name for p in self.storage.parent.iterdir()
                     if p.name.startswith('.trae-storage-')]
        self.assertEqual(leftovers, [])

    def test_fresher_only_returns_changed_token(self) -> None:
        account = desktop.read_accounts()[0]
        self.assertIsNone(desktop.fresher(account), '内容一致时不该覆盖')
        self._write_storage({'iCubeAuthInfo://icube.cloudide':
                             icube.encode(_body(token='access-token-9'))})
        fresh = desktop.fresher(account)
        self.assertIsNotNone(fresh)
        self.assertEqual(fresh['token'], 'access-token-9')

    def test_sync_without_storage_is_reported_not_raised(self) -> None:
        result = desktop.sync({'uid': 'nobody', 'token': 't'})
        self.assertFalse(result['ok'])
        self.assertEqual(result['reason'], 'no_desktop_storage')


class DesktopTempTokenTest(unittest.TestCase):
    """CLI 临时 token 兜底：只有 access token，没有 userId / refreshToken。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / 'home'
        self.home.mkdir()
        self.empty_desktop = Path(self.tmp.name) / 'desktop'
        self.empty_desktop.mkdir()
        patch = mock.patch.dict(os.environ, {
            'TRAE_DESKTOP_DIRS': str(self.empty_desktop),
            'TRAE_USER_HOME': str(self.home),
        })
        patch.start()
        self.addCleanup(patch.stop)
        self.token_path = self.home / '.trae-cn' / 'trae-jwt-token'

    def _write_token(self, text: str) -> None:
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        self.token_path.write_text(text, encoding='utf-8')

    def test_plain_token_becomes_synthetic_account(self) -> None:
        self._write_token('temp-access-token\n')
        accounts = desktop.read_accounts()
        self.assertEqual(len(accounts), 1)
        account = accounts[0]
        self.assertEqual(account['realm'], 'cn')
        self.assertEqual(account['token'], 'temp-access-token')
        self.assertEqual(account['refreshToken'], '')
        self.assertTrue(account['uid'].startswith('tok-'))
        self.assertEqual(account['tokenSource'], 'desktop-temp-token')
        self.assertNotIn('desktopPath', account)

    def test_json_token_form_is_read(self) -> None:
        self._write_token(json.dumps({'accessToken': 'json-token'}))
        accounts = desktop.read_accounts()
        self.assertEqual([a['token'] for a in accounts], ['json-token'])

    def test_synthetic_uid_is_stable_for_same_file(self) -> None:
        self._write_token('same-token')
        first = desktop.read_accounts()[0]['uid']
        second = desktop.read_accounts()[0]['uid']
        self.assertEqual(first, second)

    def test_storage_account_wins_over_temp_token(self) -> None:
        root = Path(self.tmp.name) / 'Trae CN'
        storage = root / 'User' / 'globalStorage' / 'storage.json'
        storage.parent.mkdir(parents=True)
        storage.write_text(json.dumps({
            'iCubeAuthInfo://icube.cloudide': icube.encode(_body())}),
            encoding='utf-8')
        self._write_token('older-temp-token')
        with mock.patch.dict(os.environ, {'TRAE_DESKTOP_DIRS': str(root)}):
            accounts = desktop.read_accounts()
        self.assertEqual([a['uid'] for a in accounts], ['1839902393428953'])

    def test_empty_token_file_is_skipped(self) -> None:
        self._write_token('   ')
        self.assertEqual(desktop.read_accounts(), [])


def _jwt(payload: dict) -> str:
    """构造仅载荷可读的假 JWT（签名段随便给）。"""
    def part(obj: dict) -> str:
        raw = json.dumps(obj, separators=(',', ':')).encode('utf-8')
        return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')

    return part({'alg': 'HS256', 'typ': 'JWT'}) + '.' + part(payload) + '.sig'


class TempTokenUidTest(unittest.TestCase):
    """临时 token 文件：能从 JWT 载荷读出账号 ID 时用它，别自己编。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / 'home'
        self.home.mkdir()
        self.empty_desktop = Path(self.tmp.name) / 'no-desktop'
        patch = mock.patch.dict(os.environ, {
            'TRAE_DESKTOP_DIRS': str(self.empty_desktop),
            'TRAE_USER_HOME': str(self.home),
        })
        patch.start()
        self.addCleanup(patch.stop)
        self.token_path = self.home / '.trae-cn' / 'trae-jwt-token'

    def _write_token(self, text: str) -> None:
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        self.token_path.write_text(text, encoding='utf-8')

    def test_account_id_from_token_reads_real_id(self) -> None:
        for payload in ({'data': {'id': '2811869198562643'}},
                        {'uid': 'u-77'}, {'userId': 'u-88'}):
            with self.subTest(payload=payload):
                self.assertEqual(
                    desktop.account_id_from_token(_jwt(payload)),
                    next(iter(payload.values())) if 'data' not in payload
                    else '2811869198562643')

    def test_odd_values_fall_back_to_empty(self) -> None:
        for payload in ({'data': {}}, {'data': {'id': '../../escape'}},
                        {'uid': ' '}, {'data': {'id': 'a' * 65}}):
            with self.subTest(payload=payload):
                self.assertEqual(desktop.account_id_from_token(_jwt(payload)), '')
        for token in ('opaque-token', 'a.@@@.c', '', '..'):
            with self.subTest(token=token):
                self.assertEqual(desktop.account_id_from_token(token), '')

    def test_temp_token_uses_the_jwt_account_id(self) -> None:
        self._write_token(_jwt({'data': {'id': '2811869198562643'}}))
        account = desktop.read_accounts()[0]
        self.assertEqual(account['uid'], '2811869198562643')

    def test_temp_token_without_readable_id_keeps_synthetic_uid(self) -> None:
        self._write_token('temp-access-token')
        self.assertTrue(desktop.read_accounts()[0]['uid'].startswith('tok-'))


class ClientModelTest(unittest.TestCase):
    """客户端模型条目 → 目录形状（含「积分消耗速度」）。"""

    def test_consumption_rate_variants(self) -> None:
        def rate(node):  # noqa: ANN001, ANN202
            return desktop._consumption_rate({'features': {'consumption_rate': node}})

        self.assertEqual(rate({'enable': True, 'data': {'rate': 0.06}}), 0.06)
        self.assertEqual(rate({'data': {'rate': 2}}), 2.0)
        # 明确关闭 / 缺字段 / 类型不对一律「未知」，不能返回 0（0 = 免费）
        self.assertIsNone(rate({'enable': False, 'data': {'rate': 0.06}}))
        self.assertIsNone(rate({'enable': True}))
        self.assertIsNone(rate({'enable': True, 'data': {'rate': 'x'}}))
        self.assertIsNone(rate({'enable': True, 'data': {'rate': True}}))
        self.assertIsNone(desktop._consumption_rate({}))
        self.assertIsNone(desktop._consumption_rate({'features': None}))

    def test_client_model_keeps_ratio_and_channel(self) -> None:
        model = desktop._client_model({
            'name': 'deepseek-v4.1-flash', 'display_name': 'DeepSeek V4.1 Flash',
            'context_window_size': {'default': 128000}, 'max_tokens': 8192,
            'model_type': 'reasoning_model',
            'features': {'consumption_rate': {'enable': True,
                                              'data': {'rate': 0.06}}},
        }, 'cn')
        self.assertEqual(model['id'], 'deepseek-v4.1-flash')
        self.assertEqual(model['credit_ratio'], 0.06)
        self.assertTrue(model['thinking'])
        self.assertEqual(model['channel'], 'solo')

    def test_read_models_merges_ratio_from_other_groups(self) -> None:
        """倍率要跨分组汇总，且 `solo_coder` 等其它分组的模型也要列出来。

        主分组（`chat_v3` / `solo_agent`）优先；`solo_coder` 里主分组没有的模型
        追加在后面，并带上自己的 `group`，这样网关能按分组选 `function`。
        """
        db = Path(self._tmp()) / 'state.vscdb'
        con = sqlite3.connect(db)
        con.execute('create table ItemTable(key text, value text)')
        con.execute('insert into ItemTable values (?, ?)', (
            'u1_AI.agent.model.model_list_map',
            json.dumps({
                'chat_v3': [
                    {'name': 'a', 'display_name': 'A', 'status': True},
                    {'name': 'b', 'display_name': 'B', 'status': True},
                ],
                'solo_coder': [
                    {'name': 'a', 'display_name': 'A', 'status': True,
                     'features': {'consumption_rate': {'enable': True,
                                                       'data': {'rate': 0.5}}}},
                    {'name': 'c', 'display_name': 'C', 'status': True,
                     'features': {'consumption_rate': {'enable': True,
                                                       'data': {'rate': 0.2}}}},
                ],
            })))
        con.commit()
        con.close()
        with mock.patch.object(desktop, '_state_db', return_value=db):
            models = desktop.read_models('cn')
        self.assertEqual([m['id'] for m in models], ['a', 'b', 'c'])
        ratios = {m['id']: m['credit_ratio'] for m in models}
        self.assertEqual(ratios['a'], 0.5)
        self.assertIsNone(ratios['b'])
        self.assertEqual(ratios['c'], 0.2)
        by_id = {m['id']: m for m in models}
        self.assertNotIn('group', by_id['a'])
        self.assertEqual(by_id['c'].get('group'), 'solo_coder')

    def test_read_models_prefers_solo_agent_when_chat_v3_empty(self) -> None:
        """3.4.46 起客户端不再写 chat_v3：主分组回退到 solo_agent，其它分组补齐。"""
        db = Path(self._tmp()) / 'state.vscdb'
        con = sqlite3.connect(db)
        con.execute('create table ItemTable(key text, value text)')
        con.execute('insert into ItemTable values (?, ?)', (
            'u1_AI.agent.model.model_list_map',
            json.dumps({
                'chat_v3': [],
                'solo_agent': [
                    {'name': 'glm-5.4', 'display_name': 'GLM-5.4', 'status': True},
                    {'name': 'qwen4-max', 'display_name': 'Qwen4-Max',
                     'status': True},
                ],
                'solo_coder': [
                    {'name': 'glm-5', 'display_name': 'GLM-5', 'status': True},
                ],
            })))
        con.commit()
        con.close()
        with mock.patch.object(desktop, '_state_db', return_value=db):
            models = desktop.read_models('cn')
        # 主分组的顺序与优先级不变；solo_coder 的模型追加在后并带 group。
        self.assertEqual([m['id'] for m in models], ['glm-5.4', 'qwen4-max', 'glm-5'])
        self.assertEqual(models[-1].get('group'), 'solo_coder')

    def _tmp(self) -> str:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return tmp.name


class AdapterDesktopImportTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.root = root / 'Trae CN'
        storage = self.root / 'User' / 'globalStorage' / 'storage.json'
        storage.parent.mkdir(parents=True)
        storage.write_text(json.dumps({
            'iCubeAuthInfo://icube.cloudide': icube.encode(_body())}),
            encoding='utf-8')
        for patch in (mock.patch.dict(os.environ,
                                      {'TRAE_DESKTOP_DIRS': str(self.root),
                                       'TRAE_USER_HOME': str(root / 'home')}),
                      mock.patch.object(config, 'DATA_DIR', root / 'data')):
            patch.start()
            self.addCleanup(patch.stop)

    def test_import_from_desktop_then_list(self) -> None:
        result = trae_adapter.import_from_desktop()
        self.assertEqual(len(result['imported']), 1)
        self.assertEqual(result['failed'], [])
        self.assertEqual(result['imported'][0]['source'], 'desktop')
        listed = trae_adapter.list_accounts()
        self.assertEqual([a['uid'] for a in listed], ['1839902393428953'])
        self.assertEqual(listed[0]['realm_label'], '国内版')

    def test_import_sets_desktop_path_for_sync(self) -> None:
        trae_adapter.import_from_desktop()
        saved = store.read_account('1839902393428953')
        self.assertTrue(saved['desktopPath'].endswith('storage.json'))
        self.assertIn('desktopPath', saved)

    def test_import_filters_by_realm(self) -> None:
        result = trae_adapter.import_from_desktop(realm='intl')
        self.assertEqual(result['imported'], [])

    def test_import_temp_token_as_intl_account(self) -> None:
        token_dir = Path(self.tmp.name) / 'home' / '.trae'
        token_dir.mkdir(parents=True)
        (token_dir / 'trae-jwt-token').write_text('cli-token', encoding='utf-8')
        result = trae_adapter.import_from_desktop(realm='intl')
        self.assertEqual(len(result['imported']), 1, result)
        account = result['imported'][0]
        self.assertEqual(account['realm'], 'intl')
        self.assertFalse(account['has_refresh_token'])
        self.assertTrue(account['uid'].startswith('tok-'))
        self.assertEqual(account['source'], 'desktop')


class BundleImportTest(unittest.TestCase):
    """登录器上传的文件（base64）→ 账号：与读磁盘同源，但路径不能回落。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    @staticmethod
    def _file(name: str, data: object) -> dict:
        raw = data.encode('utf-8') if isinstance(data, str) \
            else json.dumps(data).encode('utf-8')
        return {'name': name,
                'data': base64.b64encode(raw).decode('ascii')}

    def test_decode_bundle_reads_both_realms(self) -> None:
        files = [
            self._file('storage.json', {
                'iCubeAuthInfo://icube.cloudide': icube.encode(_body())}),
            self._file('storage.json', {
                'iCubeAuthInfo://icube.cloudide': icube.encode(_body(
                    userId='u-intl', account={'username': 'i'},
                    userRegion={'region': 'US'},
                    host='https://api-us-east.trae.ai'))}),
        ]
        accounts = desktop.decode_bundle(files)
        self.assertEqual({a['realm'] for a in accounts}, {'cn', 'intl'})
        # 上传路径属于用户电脑：不能写进账号文件，否则刷新会去回写不存在的位置。
        self.assertNotIn('desktopPath', accounts[0])

    def test_decode_bundle_attaches_intl_device_key(self) -> None:
        body = _body(userId='u-intl', account={'username': 'i'},
                     userRegion={'region': 'US'},
                     host='https://api-us-east.trae.ai')
        files = [self._file('storage.json', {
            'iCubeAuthInfo://icube.cloudide': icube.encode(body),
            'iCubeAuthInfo://icube-dc:holder-9': icube.encode({
                'privateKeyPEM': 'PEM-X', 'publicKeyPEM': 'PUB-X'}),
            'telemetry.machineId': 'machine-9',
        })]
        account = desktop.decode_bundle(files)[0]
        self.assertEqual(account['realm'], 'intl')
        self.assertEqual(account['deviceKeyPEM'], 'PEM-X')
        self.assertEqual(account['deviceId'], 'holder-9')
        self.assertEqual(account['machineId'], 'machine-9')

    def test_decode_bundle_attaches_cn_device_key(self) -> None:
        files = [self._file('storage.json', {
            'iCubeAuthInfo://icube.cloudide': icube.encode(_body()),
            'iCubeAuthInfo://icube-dc:520526416612811': icube.encode({
                'privateKeyPEM': 'PEM-CN', 'publicKeyPEM': 'PUB-CN'}),
            'telemetry.machineId': 'b' * 64,
        })]
        account = desktop.decode_bundle(files)[0]
        self.assertEqual(account['realm'], 'cn')
        self.assertEqual(account['deviceKeyPEM'], 'PEM-CN')
        self.assertEqual(account['deviceId'], '520526416612811')
        self.assertEqual(account['machineId'], 'b' * 64)

    def test_decode_bundle_reads_realm_named_temp_token(self) -> None:
        accounts = desktop.decode_bundle([
            self._file('trae-jwt-token-intl', 'cli-token')])
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]['realm'], 'intl')
        self.assertTrue(accounts[0]['uid'].startswith('tok-'))
        self.assertEqual(accounts[0]['token'], 'cli-token')

    def test_adapter_imports_uploaded_bundle_without_desktop_path(self) -> None:
        files = [self._file('storage.json', {
            'iCubeAuthInfo://icube.cloudide': icube.encode(_body())})]
        out = trae_adapter.import_local_bundle(files)
        self.assertEqual(len(out['imported']), 1)
        self.assertEqual(out['failed'], [])
        raw = store.read_account('1839902393428953')
        self.assertEqual(raw['token'], 'access-token-1')
        self.assertEqual(raw['source'], 'desktop')
        # 用户电脑上的路径不回落：存盘里保持空，刷新时才不会去回写服务端路径。
        self.assertEqual(raw.get('desktopPath', ''), '')

    def test_local_import_spec_uses_user_home_templates(self) -> None:
        entries = trae_adapter.local_import_spec()
        names = {item['name'] for item in entries}
        self.assertIn('storage.json', names)
        self.assertIn('trae-jwt-token-cn', names)
        self.assertIn('trae-jwt-token-intl', names)
        for item in entries:
            self.assertTrue(item['path'].startswith('~/'), item)


if __name__ == '__main__':
    unittest.main()
