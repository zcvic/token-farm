"""WorkBuddy 5.13.2 签到活动状态与权威签到事实。

契约来源：2026-12-16 打包的 WorkBuddy 5.13.2 `main/account.js`

  · checkinStatus()   POST {billing}/v2/billing/meter/checkin-activity-status
      读取 active / today_checked_in / streak_days / cumulative_days /
      daily_credit / today_credit / bonus_credit / tomorrow_credit /
      is_streak_day / next_streak_day / streak_bonus_days / streak_bonus_credit /
      milestones[] / tier_info / season / theme_name / start_time / end_time；
  · claimDailyCheckin() POST .../daily-checkin
      成功回执除 credit 外还带 daily_credit / bonus_credit / cumulative_days /
      is_streak_day / credit_delayed；
  · DesktopAccountRepo.checkin() 以桌面端 billingPrefix=`/v2` 拼路径；
    国际版沿用「先无前缀、404 再回落 /v2」的既有口径（同 Go checkinMeterPaths）。

这些测试钉住三件事：
  1. 请求形状与 5.13.2 客户端一致（路径 / 空 body / 签到头）；
  2. 里程碑与档位被原样归一，缺失字段不编造；
  3. 单号签到先看 today_checked_in —— 上游说已签时不发写请求、不记失败。
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, db, security  # noqa: E402
from server.services import tencent  # noqa: E402

UID = 'aaaa1111-0000-0000-0000-000000000001'

ACTIVITY_5132 = {
    'active': True,
    'today_checked_in': True,
    'streak_days': 6,
    'cumulative_days': 9,
    'daily_credit': 100,
    'today_credit': 150,
    'bonus_credit': 50,
    'tomorrow_credit': 350,
    'is_streak_day': False,
    'next_streak_day': 7,
    'streak_bonus_days': 7,
    'streak_bonus_credit': 1000,
    'total_credits': 900,
    'checkin_dates': ['2026-12-20', '2026-12-21'],
    'milestones': [
        {'days': 7, 'type': 'streak', 'credit': 1000, 'claimed': False},
        {'days': 3, 'type': 'cumulative', 'credit': 50, 'claimed': True},
    ],
    'tier_info': {
        'current': {'daily_credit': 100, 'max_credits': 200},
        'upgrades': [{'daily_credit': 150, 'max_credits': 300,
                      'max_credits_diff': 100}],
    },
    'start_time': '2026-12-01 00:00:00',
    'end_time': '2026-12-31 23:59:59',
    'theme_name': '冬日签到',
    'season': '2026冬',
    'activity_name': '每日签到领积分',
    'claim_button_text': '签到',
}


class _Resp:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self) -> dict:
        return self._payload


class _Client:
    def __init__(self, payload: dict, status_code: int = 200) -> None:
        self.payload = payload
        self.status_code = status_code
        self.calls: list[tuple[str, dict]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url: str, **kw) -> _Resp:
        self.calls.append((url, kw))
        return _Resp(self.payload, self.status_code)


class CheckinActivityRequestTest(unittest.TestCase):
    def _run(self, realm: str = 'cn', payload: dict | None = None,
             status_code: int = 200) -> tuple[bool, dict, str, _Client]:
        client = _Client(payload or {'code': 0, 'msg': 'OK', 'data': dict(ACTIVITY_5132)},
                         status_code)
        with mock.patch.object(tencent, '_account_http_client', return_value=client):
            ok, activity, message = asyncio.run(
                tencent.fetch_checkin_activity({'access_token': 'AT', 'uid': UID,
                                                'realm': realm}, realm))
        return ok, activity, message, client

    def test_cn_request_matches_5132_client(self) -> None:
        ok, activity, message, client = self._run()
        self.assertTrue(ok, message)
        self.assertEqual(len(client.calls), 1)
        url, kw = client.calls[0]
        self.assertEqual(url, 'https://www.codebuddy.cn/v2/billing/meter/checkin-activity-status')
        self.assertEqual(kw['json'], {})
        # 与签到同域同头：CN 走 billing_headers，带身份头与桌面端三头。
        self.assertEqual(kw['headers'].get('Authorization'), 'Bearer AT')
        self.assertEqual(kw['headers'].get('X-User-Id'), UID)
        self.assertEqual(kw['headers'].get('X-Client-Version'), '5.14.2')

    def test_global_falls_back_after_404(self) -> None:
        class _FallbackClient(_Client):
            async def post(self, url: str, **kw) -> _Resp:
                self.calls.append((url, kw))
                if url.endswith('/billing/meter/checkin-activity-status') \
                        and '/v2/' not in url:
                    return _Resp({}, 404)
                return _Resp({'code': 0, 'data': dict(ACTIVITY_5132)})

        client = _FallbackClient({})
        with mock.patch.object(tencent, '_account_http_client', return_value=client):
            ok, activity, message = asyncio.run(
                tencent.fetch_checkin_activity(
                    {'access_token': 'AT', 'uid': UID, 'realm': 'global'}, 'global'))
        self.assertTrue(ok, message)
        self.assertEqual([u for u, _ in client.calls], [
            'https://www.workbuddy.ai/billing/meter/checkin-activity-status',
            'https://www.workbuddy.ai/v2/billing/meter/checkin-activity-status',
        ])
        self.assertFalse(any('Origin' in kw['headers'] for _, kw in client.calls),
                         '国际版签到头不带 Origin/Referer')

    def test_milestones_and_tier_are_normalised(self) -> None:
        ok, activity, message, _ = self._run()
        self.assertTrue(ok, message)
        self.assertEqual(activity['milestones'], [
            {'days': 3, 'type': 'cumulative', 'credit': 50, 'claimed': True},
            {'days': 7, 'type': 'streak', 'credit': 1000, 'claimed': False},
        ])
        self.assertEqual(activity['tier_info'], {
            'current': {'daily_credit': 100, 'max_credits': 200},
            'upgrades': [{'daily_credit': 150, 'max_credits': 300,
                          'max_credits_diff': 100}],
        })
        self.assertEqual(activity['season'], '2026冬')
        self.assertEqual(activity['theme_name'], '冬日签到')
        self.assertEqual(activity['bonus_credit'], 50)
        self.assertEqual(activity['tomorrow_credit'], 350)
        # 逐日网格不收：面板按里程碑展示，不复制客户端日历。
        self.assertNotIn('checkin_dates', activity)

    def test_missing_optional_fields_do_not_invent_values(self) -> None:
        ok, activity, message, _ = self._run(
            payload={'code': 0, 'data': {'active': True, 'today_checked_in': False}})
        self.assertTrue(ok, message)
        self.assertFalse(activity['today_checked_in'])
        self.assertEqual(activity['milestones'], [])
        self.assertIsNone(activity['tier_info'])
        self.assertEqual(activity['daily_credit'], 0)


class CheckinResponseDetailTest(unittest.TestCase):
    def test_flat_success_is_not_code_200(self) -> None:
        """平铺成功回执（无 code 字段）必须判成功，而不是 `code=200`。"""
        client = _Client({'credit': 100, 'streak_days': 3})
        with mock.patch.object(tencent, '_account_http_client', return_value=client):
            code, message, detail = asyncio.run(tencent.checkin_response('tok', 'cn'))
        self.assertEqual((code, message), (0, '签到成功'))
        self.assertEqual(detail.get('credit'), 100)
        self.assertEqual(detail.get('streak_days'), 3)

    def test_delayed_credit_is_kept(self) -> None:
        client = _Client({'code': 0, 'msg': 'ok', 'data': {
            'credit_delayed': True, 'daily_credit': 100,
            'streak_days': 4, 'cumulative_days': 8, 'is_streak_day': False,
        }})
        with mock.patch.object(tencent, '_account_http_client', return_value=client):
            code, message, detail = asyncio.run(tencent.checkin_response('tok', 'cn'))
        self.assertEqual((code, message), (0, '签到成功'))
        self.assertTrue(detail['credit_delayed'])
        self.assertEqual(detail['daily_credit'], 100)
        self.assertEqual(detail['cumulative_days'], 8)


class SingleCheckinAuthorityTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = (config.AUTH_DIR, config.DB_PATH, config.USERS_FILE)
        root = Path(self._tmp.name)
        config.AUTH_DIR = root / 'auths'
        config.AUTH_DIR.mkdir(parents=True, exist_ok=True)
        config.DB_PATH = root / 'm.db'
        config.USERS_FILE = root / 'users.json'
        db._conn = None
        db.connect()
        security.save_users({'secret': 'S', 'users': [
            {'username': 'admin', 'role': 'admin', 'pwd_hash': security.make_hash('p')}],
            'api_keys': []})
        self.payload = {
            'uid': UID, 'nickname': 'n', 'access_token': 'AT', 'refresh_token': 'RT',
            'expires_at': 9999999999, 'domain': 'www.codebuddy.cn', 'realm': 'cn',
            'enterprise_id': '', 'proxy': '', 'device_token': '',
        }
        self.raw = {'auth': {'accessToken': 'AT', 'realm': 'cn'},
                    'account': {'uid': UID, 'nickname': 'n'}}

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.AUTH_DIR, config.DB_PATH, config.USERS_FILE = self._orig
        self._tmp.cleanup()

    def _call(self, activity: dict, checkin_result: tuple, *,
              activity_ok: bool = True):
        from server.routers import accounts as accounts_mod
        checkin = mock.AsyncMock(return_value=checkin_result)
        act = mock.AsyncMock(return_value=(activity_ok, activity, ''))
        with mock.patch.object(accounts_mod, '_load', return_value=self.raw), \
             mock.patch.object(accounts_mod, '_auth_dict', return_value=dict(self.payload)), \
             mock.patch.object(accounts_mod, '_require_dir', return_value=config.AUTH_DIR), \
             mock.patch.object(tencent, 'fetch_checkin_activity', act), \
             mock.patch.object(tencent, 'checkin_response', checkin):
            out = asyncio.run(accounts_mod.account_checkin('workbuddy-x.json', None, user={}))
        return out, checkin, act

    def test_upstream_today_checked_in_skips_write(self) -> None:
        out, checkin, _ = self._call(dict(ACTIVITY_5132), (0, '签到成功', {}))
        self.assertTrue(out['ok'])
        self.assertTrue(out['already'])
        self.assertTrue(out['upstream_today_checked_in'])
        self.assertEqual(out['activity']['streak_days'], 6)
        self.assertEqual(checkin.call_count, 0, '上游已签时不该再发 daily-checkin')
        self.assertIn(UID, db.checkin_done_since(0))

    def test_inactive_activity_is_skipped_not_failed(self) -> None:
        out, checkin, _ = self._call(
            {'active': False, 'today_checked_in': False}, (0, '签到成功', {}))
        self.assertFalse(out['ok'])
        self.assertTrue(out['skipped'])
        self.assertEqual(out['code'], -2)
        self.assertEqual(checkin.call_count, 0)
        self.assertEqual(db.checkin_done_since(0), {})

    def test_activity_query_failure_fails_open(self) -> None:
        out, checkin, _ = self._call({}, (0, '签到成功', {}), activity_ok=False)
        self.assertTrue(out['ok'])
        self.assertEqual(out['code'], 0)
        self.assertEqual(checkin.call_count, 1, '只读查询失败仍要正常签到')

    def test_post_checkin_activity_attached(self) -> None:
        later = dict(ACTIVITY_5132, today_checked_in=True, today_credit=100,
                     milestones=[{'days': 7, 'type': 'streak', 'credit': 1000,
                                  'claimed': True}])
        from server.routers import accounts as accounts_mod
        checkin = mock.AsyncMock(return_value=(0, '签到成功', {'credit_delayed': True}))
        act = mock.AsyncMock(side_effect=[
            (True, {'active': True, 'today_checked_in': False}, ''),
            (True, later, ''),
        ])
        with mock.patch.object(accounts_mod, '_load', return_value=self.raw), \
             mock.patch.object(accounts_mod, '_auth_dict', return_value=dict(self.payload)), \
             mock.patch.object(accounts_mod, '_require_dir', return_value=config.AUTH_DIR), \
             mock.patch.object(accounts_mod.creditsvc, 'get_credits',
                               mock.AsyncMock(return_value=(True, 100, 'ok', False, 0, []))), \
             mock.patch.object(tencent, 'fetch_checkin_activity', act), \
             mock.patch.object(tencent, 'checkin_response', checkin):
            out = asyncio.run(accounts_mod.account_checkin('workbuddy-x.json', None, user={}))
        self.assertTrue(out['ok'])
        self.assertTrue(out['credit_delayed'])
        self.assertEqual(out['message'], '签到成功（积分延迟到账）')
        self.assertTrue(out['activity']['today_checked_in'])
        self.assertEqual(act.await_count, 2, '签到后应再读一次活动状态（里程碑会变）')


if __name__ == '__main__':
    unittest.main()