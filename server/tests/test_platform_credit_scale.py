"""平台积分倍率：把各平台的原生积分换算成面板统一积分。

## 钉住的行为

不同平台签到发多少分、一次对话扣多少分完全不在一个量级。密钥的积分总额度 /
每日限额只能按同一口径判定，所以每个真实平台可以设一个倍率：

    ｜ 统一积分 = 本平台原生积分 × 倍率

网关记账（请求日志 / 用量统计 / 密钥额度）、灵犀的延迟补记、以及「积分收支」
里的平台签到收入都必须在**写库 / 聚合时**完成换算。任何一处漏掉，都会表现成
「配额到了、日志里却还没花完」这种对不上的账。

默认倍率 1 = 不换算，升级与未设置过的平台行为不变。
"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, db, keysvc  # noqa: E402
from server.platforms import settings as runtime_settings  # noqa: E402
from server.platforms.lingxi import settle as lingxi_settle  # noqa: E402
from server.routers import gateway, stats  # noqa: E402


class _DbCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = config.DB_PATH
        self._orig_users = config.USERS_FILE
        config.DB_PATH = Path(self._tmp.name) / 'scale.db'
        config.USERS_FILE = Path(self._tmp.name) / 'users.json'
        db._conn = None
        db.connect()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db
        config.USERS_FILE = self._orig_users
        try:
            self._tmp.cleanup()
        except PermissionError:
            pass

    def _key(self, **kw) -> dict:
        created = keysvc.create_key(name='k', realm='cn', **kw)
        return keysvc.resolve(created['key'])

    def _fresh(self, key: dict) -> dict:
        return next(x for x in keysvc.list_keys() if x['id'] == key['id'])

    def _record(self, key: dict, model: str, credit: float | None) -> None:
        gateway._record(key, '1.2.3.4', model, model, 200, 100, 50, 120,
                        'ua', None, True, credit=credit)


class GatewayScalingTest(_DbCase):
    def test_scaled_credit_reaches_log_usage_and_key(self) -> None:
        runtime_settings.save('trae', {'credit_scale': 2.5})
        key = self._key()

        self._record(key, 'trae/glm-5.2', 10.0)

        log = db.query_one('SELECT credit, platform FROM request_logs')
        self.assertAlmostEqual(float(log['credit']), 25.0, places=6)
        self.assertEqual(log['platform'], 'trae')
        usage = db.query_one('SELECT credit FROM usage_daily')
        self.assertAlmostEqual(float(usage['credit']), 25.0, places=6)
        fresh = self._fresh(key)
        self.assertAlmostEqual(fresh['used_credit'], 25.0, places=6)
        self.assertAlmostEqual(fresh['daily_used_credit'], 25.0, places=6)

    def test_default_scale_keeps_the_raw_credit(self) -> None:
        key = self._key()
        self._record(key, 'qoder/glm-5.2', 10.0)
        log = db.query_one('SELECT credit FROM request_logs')
        self.assertAlmostEqual(float(log['credit']), 10.0, places=6)
        self.assertAlmostEqual(self._fresh(key)['used_credit'], 10.0, places=6)

    def test_scale_is_per_platform(self) -> None:
        runtime_settings.save('trae', {'credit_scale': 3})
        runtime_settings.save('qoder', {'credit_scale': 0.5})
        key = self._key()
        self._record(key, 'trae/glm-5.2', 10.0)
        self._record(key, 'qoder/glm-5.2', 10.0)
        # 30 + 5 = 35：同一把密钥跨平台调用时仍然是一个统一口径。
        self.assertAlmostEqual(self._fresh(key)['used_credit'], 35.0, places=6)

    def test_modelscope_credits_can_be_scaled(self) -> None:
        """魔搭的扣费是魔粒 / 次，走同一条记账路径，倍率必须生效。

        ModelScope 是后补进能力表的平台：这条断言防止它再次落回 `_GENERIC`
        —— 那样「积分换算」不会出现，倍率永远读成默认 1。
        """
        runtime_settings.save('modelscope', {'credit_scale': 2})
        key = self._key()
        self._record(key, 'modelscopecn/Qwen/Qwen3.5-27B', 10.0)
        log = db.query_one('SELECT credit, platform FROM request_logs')
        self.assertAlmostEqual(float(log['credit']), 20.0, places=6)
        self.assertEqual(log['platform'], 'modelscope')

    def test_missing_credit_stays_none(self) -> None:
        runtime_settings.save('trae', {'credit_scale': 100})
        key = self._key()
        self._record(key, 'trae/glm-5.2', None)
        self.assertIsNone(db.query_one('SELECT credit FROM request_logs')['credit'])
        self.assertEqual(self._fresh(key)['used_credit'], 0.0)

    def test_scaled_usage_triggers_the_key_quota(self) -> None:
        """额度按换算后的统一积分判定：原生 10 × 3 会超过 20 的上限。"""
        runtime_settings.save('trae', {'credit_scale': 3})
        key = self._key(quota_credit=20)

        self._record(key, 'trae/glm-5.2', 10.0)

        rej = keysvc.validate(self._fresh(key), {'id': key['id'], 'ip': '1.2.3.4'},
                              model='glm-5.2', is_model_list=False)
        self.assertIsNotNone(rej)
        self.assertEqual(rej.code, 'credit_quota_exhausted')


class DeferredScalingTest(_DbCase):
    """灵犀延迟归账走的是另一条写库路径，倍率同样要在补记前生效。"""

    def test_deferred_credit_is_scaled_once(self) -> None:
        runtime_settings.save('lingxi', {'credit_scale': 4})
        key = self._key()
        db.add_request_log(ts=int(time.time()), key_id=key['id'], model='lingxi/m',
                           mapped_model='lingxi/m', status=200, platform='lingxi',
                           realm='cn', request_id='req-1')

        self.assertTrue(lingxi_settle._write('req-1', 2.5))

        log = db.query_one('SELECT credit FROM request_logs WHERE request_id = ?',
                           ('req-1',))
        self.assertAlmostEqual(float(log['credit']), 10.0, places=6)
        self.assertAlmostEqual(self._fresh(key)['used_credit'], 10.0, places=6)


class IncomeScalingTest(_DbCase):
    """积分收支里的平台签到收入也按倍率折成统一积分。"""

    def test_platform_income_is_scaled(self) -> None:
        runtime_settings.save('trae', {'credit_scale': 4})
        db.add_checkin_log('u1', 'nick', 'auto', True, platform='trae',
                           realm='cn', credits=100)
        day = db.day_of()
        income = stats._platform_income_by_day(day, None, 'trae')
        self.assertAlmostEqual(income[day], 400.0, places=6)
        hourly = stats._platform_income_by_hour(day, None, 'trae')
        self.assertAlmostEqual(sum(hourly.values()), 400.0, places=6)


if __name__ == '__main__':
    unittest.main()
