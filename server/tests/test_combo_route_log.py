"""组合选路现场（`request_logs.combo_route`）的写库链路。

组合适配器负责生成现场（`platforms/combo/adapter.py::_route_snapshot`，见
`test_combo.py`），这里锁住**网关 → 数据库**这一段：

  1. `_record(combo_route=...)` 必须序列化成 JSON 写进 `add_request_log`；
     非组合请求留空（NULL），不能凭空造一个 `{}`；
  2. 新库建表就有这一列，老库靠 `_MIGRATIONS` 补列，旧行保持 NULL；
  3. 序列化失败（坏数据）只影响这一条展示字段，不影响请求记账。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config, db  # noqa: E402
from server.platforms.base import PlatformChat  # noqa: E402
from server.routers import gateway as G  # noqa: E402
from server.services.platformcall import PlatformCall  # noqa: E402

SNAPSHOT = {
    'v': 1,
    'reason': 'weighted',
    'chosen': 'p1/m1',
    'switched': True,
    'attempts': ['p1/m1', 'p2/m2'],
    'failures': ['p1/m1: 限流'],
    'cooling': ['p3/m3'],
}


_ABSENT = object()


class RecordWiringTest(unittest.TestCase):
    """`_record` 是四条协议路径共用的记账入口，序列化只在这里做一次。"""

    def _capture(self, combo_route: object = _ABSENT) -> dict:
        captured: dict = {}

        def fake_add(**kw):
            captured.update(kw)

        extra = {} if combo_route is _ABSENT else {'combo_route': combo_route}
        with mock.patch.object(db, 'add_request_log', side_effect=fake_add), \
                mock.patch.object(db, 'realm_of_model', return_value='cn'):
            G._record(None, '1.2.3.4', 'combo/fast', 'p2/m2', 200, 10, 5,
                      9000, 'UA', None, False, **extra)
        return captured

    def test_snapshot_is_serialized_as_json(self) -> None:
        captured = self._capture(combo_route=SNAPSHOT)
        raw = captured.get('combo_route')
        self.assertIsInstance(raw, str)
        self.assertEqual(json.loads(raw), SNAPSHOT)
        # 中文原因不能转成 \uXXXX：日志页直接展示，读库的人也要看得懂。
        self.assertIn('限流', raw)

    def test_absent_snapshot_stays_null(self) -> None:
        captured = self._capture()
        self.assertIsNone(captured.get('combo_route'))

    def test_broken_snapshot_does_not_block_recording(self) -> None:
        """不可序列化的值不能让整条日志丢掉（旁路字段坏掉只影响自己）。"""
        captured = self._capture(combo_route={'reason': object()})
        self.assertIsNone(captured.get('combo_route'))
        self.assertEqual(captured.get('mapped_model'), 'p2/m2')


class PlatformCallRouteTest(unittest.TestCase):
    def test_platform_call_exposes_combo_route(self) -> None:
        """Responses / Anthropic 通过 PlatformCall 取到同一份组合选路现场。"""
        class _Adapter:
            def record_name(self, model: str) -> str:
                return f'x/{model}'

        snapshot = dict(SNAPSHOT)
        chat = PlatformChat(payload={'ok': True}, combo_route=snapshot)
        call = PlatformCall(chat, _Adapter(), 'fast', None)
        self.assertIs(call.combo_route, snapshot)
        self.assertIsNone(PlatformCall(
            PlatformChat(payload={'ok': True}), _Adapter(), 'fast', None
        ).combo_route)


class _DbCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._orig = config.DB_PATH
        config.DB_PATH = Path(self._tmp.name) / 'combo-route.db'
        db._conn = None
        db.connect()

    def tearDown(self) -> None:
        try:
            if db._conn is not None:
                db._conn.close()
        except Exception:  # noqa: BLE001
            pass
        db._conn = None
        config.DB_PATH = self._orig
        self._tmp.cleanup()

    def _row(self) -> dict:
        return db.query_one('SELECT * FROM request_logs ORDER BY id DESC LIMIT 1')


class ComboRouteColumnTest(_DbCase):
    def _log(self, **over) -> None:
        base = dict(
            ts=1, key_id=None, ip='1.2.3.4', model='combo/fast',
            mapped_model='p2/m2', status=200, prompt_tokens=1,
            completion_tokens=1, latency_ms=100, ua='UA', error=None,
            stream=0, realm='cn', platform='',
        )
        base.update(over)
        db.add_request_log(**base)

    def test_column_exists_and_roundtrips(self) -> None:
        cols = {r['name'] for r in db.query('PRAGMA table_info(request_logs)')}
        self.assertIn('combo_route', cols)
        self._log(combo_route=json.dumps(SNAPSHOT, ensure_ascii=False))
        self.assertEqual(json.loads(self._row()['combo_route']), SNAPSHOT)
        # 非组合请求不写：NULL，不是 '{}'。
        self._log(model='trae/x', mapped_model='trae/x')
        self.assertIsNone(self._row()['combo_route'])

    def test_old_database_gets_column_on_connect(self) -> None:
        """升级路径：老库缺列 → connect() 补列，旧行保持 NULL。"""
        db._conn.execute('ALTER TABLE request_logs DROP COLUMN combo_route')
        db._conn.commit()
        cols = {r['name'] for r in db.query('PRAGMA table_info(request_logs)')}
        self.assertNotIn('combo_route', cols, 'DROP COLUMN 未生效，用例前提不成立')
        db._conn.execute(
            'INSERT INTO request_logs(ts, status) VALUES(1, 200)')
        db._conn.commit()
        db._conn.close()
        db._conn = None
        db.connect()
        cols = {r['name'] for r in db.query('PRAGMA table_info(request_logs)')}
        self.assertIn('combo_route', cols)
        old = db.query_one('SELECT combo_route FROM request_logs WHERE ts = 1')
        self.assertIsNone(old['combo_route'], '旧行不能凭空长出值')


if __name__ == '__main__':
    unittest.main()