"""watchdog 新增的两项常驻监控：

- G-P2-8 上游模型目录指纹监控（catalog_watch）：排序后 sha256、首轮只建基线、
  变化只列前若干个新增/下线模型；
- M-P2-4 池健康告警（pool_watch）：healthy==0 立即告警，低于阈值需持续 N 分钟；
- 两者与页面改版告警共用「同一目标静默 N 分钟」的抑制逻辑，默认关。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server.services import watchdog  # noqa: E402


def mk_model(model_id: str, **extra) -> dict:
    return {'id': model_id, 'object': 'model', **extra}


def mk_cfg(**overrides) -> dict:
    cfg = watchdog._default_config()  # noqa: SLF001
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(cfg.get(key), dict):
            cfg[key].update(value)
        else:
            cfg[key] = value
    return cfg


class _StateMixin:
    """用内存字典替代 db.get_setting / set_setting，让状态真的跨轮保存。"""

    def _install_state(self) -> None:
        self.settings: dict = {}
        for patcher in (
            mock.patch.object(watchdog.db, 'get_setting',
                              side_effect=lambda key: self.settings.get(key)),
            mock.patch.object(watchdog.db, 'set_setting',
                              side_effect=lambda key, val: self.settings.__setitem__(key, val)),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    @property
    def state(self) -> dict:
        return self.settings.get(watchdog.STATE_KEY) or {}


class CatalogFingerprintTest(unittest.TestCase):
    def test_order_independent(self) -> None:
        a = [mk_model('cn:a'), mk_model('cn:b')]
        b = [mk_model('cn:b'), mk_model('cn:a')]
        fa, ids_a = watchdog.catalog_fingerprint(a)
        fb, ids_b = watchdog.catalog_fingerprint(b)
        self.assertEqual(fa, fb)
        self.assertEqual(ids_a, ['cn:a', 'cn:b'])
        self.assertEqual(ids_b, ['cn:a', 'cn:b'])

    def test_field_change_changes_fingerprint(self) -> None:
        base = [mk_model('cn:a', can_disable_thinking=True)]
        changed = [mk_model('cn:a', can_disable_thinking=False)]
        self.assertNotEqual(watchdog.catalog_fingerprint(base)[0],
                            watchdog.catalog_fingerprint(changed)[0])

    def test_ignores_non_dict_entries(self) -> None:
        fp, ids = watchdog.catalog_fingerprint([mk_model('cn:a'), 'oops', None])
        self.assertEqual(ids, ['cn:a'])
        self.assertEqual(len(fp), 64)

    def test_diff_messages(self) -> None:
        self.assertIn('新增 cn:b', watchdog.catalog_diff(['cn:a'], ['cn:a', 'cn:b']))
        self.assertIn('下线 cn:b', watchdog.catalog_diff(['cn:a', 'cn:b'], ['cn:a']))
        self.assertIn('字段有改动', watchdog.catalog_diff(['cn:a'], ['cn:a']))
        self.assertIn('新增 cn:a, cn:b', watchdog.catalog_diff([], ['cn:a', 'cn:b']))

    def test_diff_truncates_long_lists(self) -> None:
        cur = [f'cn:m{i}' for i in range(20)]
        got = watchdog.catalog_diff([], cur)
        self.assertIn('等 20 个', got)


class CatalogConfigTest(unittest.IsolatedAsyncioTestCase, _StateMixin):
    def setUp(self) -> None:
        self._install_state()

    async def test_defaults_are_off(self) -> None:
        cfg = watchdog._default_config()  # noqa: SLF001
        self.assertFalse(cfg['catalog_watch']['enabled'])
        self.assertFalse(cfg['pool_watch']['enabled'])
        self.assertGreaterEqual(cfg['catalog_watch']['interval_seconds'], 30)
        self.assertGreaterEqual(cfg['pool_watch']['interval_seconds'], 30)
        self.assertEqual(cfg['alert_silence_minutes'], 30)

    async def test_save_validates_new_sections(self) -> None:
        bad_payloads = [
            {'catalog_watch': {'interval_seconds': 10}},
            {'pool_watch': {'interval_seconds': -1}},
            {'pool_watch': {'min_healthy': -1}},
            {'pool_watch': {'sustain_minutes': -1}},
            {'alert_silence_minutes': -1},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    await watchdog.save_config(payload)

    async def test_partial_save_preserves_and_exposes(self) -> None:
        await watchdog.save_config({
            'catalog_watch': {'enabled': True, 'interval_seconds': 120},
            'pool_watch': {'enabled': True, 'interval_seconds': 60,
                           'min_healthy': 2, 'sustain_minutes': 3},
            'alert_silence_minutes': 10,
        })
        saved = self.settings[watchdog.CONFIG_KEY]
        self.assertTrue(saved['catalog_watch']['enabled'])
        self.assertEqual(saved['catalog_watch']['interval_seconds'], 120)
        self.assertEqual(saved['pool_watch']['min_healthy'], 2)
        self.assertEqual(saved['alert_silence_minutes'], 10)
        out = watchdog.public_config(saved)
        self.assertTrue(out['pool_watch']['enabled'])
        # 只改目录间隔时池健康配置不能被重置
        await watchdog.save_config({'catalog_watch': {'interval_seconds': 300}})
        saved = self.settings[watchdog.CONFIG_KEY]
        self.assertEqual(saved['catalog_watch']['interval_seconds'], 300)
        self.assertEqual(saved['pool_watch']['min_healthy'], 2)


class CatalogMonitorTest(unittest.IsolatedAsyncioTestCase, _StateMixin):
    def setUp(self) -> None:
        self._install_state()

    def _cfg(self, **webhook) -> dict:
        cfg = mk_cfg(
            catalog_watch={'enabled': True, 'interval_seconds': 60},
            webhook={'enabled': True, 'url': 'https://hook.example/wd', **webhook},
        )
        return cfg

    async def test_baseline_then_unchanged_then_changed_then_suppressed(self) -> None:
        cfg = self._cfg()
        sent: list[tuple] = []

        async def fake_webhook(subject, body, *, cfg=None, event='', extra=None):
            sent.append((subject, body, event, extra))
            return {'ok': True}

        models = [
            (True, [mk_model('cn:a')]),
            (True, [mk_model('cn:a')]),
        ]
        with mock.patch.object(watchdog.wb2api, 'get_models',
                               new=mock.AsyncMock(side_effect=models)), \
             mock.patch.object(watchdog, 'send_webhook',
                               new=mock.AsyncMock(side_effect=fake_webhook)):
            first = await watchdog._catalog_step(cfg)  # noqa: SLF001
            second = await watchdog._catalog_step(cfg)  # noqa: SLF001
        self.assertEqual(first['status'], 'baseline_created')
        self.assertEqual(second['status'], 'unchanged')
        self.assertEqual(len(sent), 0, '首轮只建基线、不变不告警')

        models = [
            (True, [mk_model('cn:a'), mk_model('cn:b')]),
            (True, [mk_model('cn:b')]),
        ]
        with mock.patch.object(watchdog.wb2api, 'get_models',
                               new=mock.AsyncMock(side_effect=models)), \
             mock.patch.object(watchdog, 'send_webhook',
                               new=mock.AsyncMock(side_effect=fake_webhook)):
            third = await watchdog._catalog_step(cfg)  # noqa: SLF001
            fourth = await watchdog._catalog_step(cfg)  # noqa: SLF001

        self.assertEqual(third['status'], 'changed')
        self.assertIn('新增', third['diff'])
        self.assertIn('cn:b', third['diff'])
        self.assertEqual(len(sent), 1)
        subject, body, event, extra = sent[0]
        self.assertIn('模型目录变化', subject)
        self.assertIn('新增 cn:b', body)
        self.assertIn('模型数: 1 -> 2', body)
        self.assertEqual(event, 'watchdog.catalog')
        self.assertEqual(extra['kind'], 'catalog')

        self.assertEqual(fourth['status'], 'changed')
        self.assertTrue(fourth.get('suppressed'))
        self.assertEqual(len(sent), 1, '静默期内同一目标不重复推送')
        # 被抑制的那次也更新了基线，不会下一轮再报同一变化
        baseline = self.state['catalog_baseline']
        self.assertEqual(baseline['ids'], ['cn:b'])

        # 静默期过后同一目标可再次告警
        self.state['alert_marks']['catalog'] = int(watchdog.time.time()) - 31 * 60
        with mock.patch.object(watchdog.wb2api, 'get_models',
                               new=mock.AsyncMock(return_value=(
                                   True, [mk_model('cn:b'), mk_model('cn:c')]))), \
             mock.patch.object(watchdog, 'send_webhook',
                               new=mock.AsyncMock(side_effect=fake_webhook)):
            fifth = await watchdog._catalog_step(cfg)  # noqa: SLF001
        self.assertEqual(fifth['status'], 'changed')
        self.assertEqual(len(sent), 2)

    async def test_logs_only_when_no_channel_configured(self) -> None:
        cfg = mk_cfg(catalog_watch={'enabled': True, 'interval_seconds': 60})
        with mock.patch.object(watchdog.wb2api, 'get_models',
                               new=mock.AsyncMock(side_effect=[
                                   (True, [mk_model('cn:a')]),
                                   (True, [mk_model('cn:a'), mk_model('cn:b')]),
                               ])), \
             mock.patch.object(watchdog, 'send_mail', new=mock.AsyncMock()) as mail, \
             mock.patch.object(watchdog, 'send_qq', new=mock.AsyncMock()) as qq, \
             mock.patch.object(watchdog, 'send_webhook', new=mock.AsyncMock()) as wh:
            await watchdog._catalog_step(cfg)  # noqa: SLF001
            changed = await watchdog._catalog_step(cfg)  # noqa: SLF001
        self.assertEqual(changed['status'], 'changed')
        self.assertTrue(changed['notify']['logged_only'])
        mail.assert_not_awaited()
        qq.assert_not_awaited()
        wh.assert_not_awaited()

    async def test_fetch_error_keeps_baseline(self) -> None:
        cfg = self._cfg()
        with mock.patch.object(watchdog.wb2api, 'get_models',
                               new=mock.AsyncMock(side_effect=[
                                   (True, [mk_model('cn:a')]),
                                   (False, {'error': 'upstream 502'}),
                                   (True, [mk_model('cn:a')]),
                               ])), \
             mock.patch.object(watchdog, 'send_webhook', new=mock.AsyncMock()) as wh:
            await watchdog._catalog_step(cfg)  # noqa: SLF001
            err = await watchdog._catalog_step(cfg)  # noqa: SLF001
            again = await watchdog._catalog_step(cfg)  # noqa: SLF001
        self.assertEqual(err['status'], 'error')
        self.assertIn('502', err['error'])
        self.assertEqual(again['status'], 'unchanged')
        wh.assert_not_awaited()


class PoolHealthTest(unittest.IsolatedAsyncioTestCase, _StateMixin):
    def setUp(self) -> None:
        self._install_state()

    def _cfg(self, **pool) -> dict:
        return mk_cfg(
            pool_watch={'enabled': True, 'interval_seconds': 60,
                        'min_healthy': 1, 'sustain_minutes': 5, **pool},
            webhook={'enabled': True, 'url': 'https://hook.example/wd'},
        )

    def _patch_groups(self):
        groups = [{'id': None, 'name': '默认上游', 'base_url': 'http://up',
                   'api_key': '', 'enabled': True, 'is_default': True}]
        return [
            mock.patch.object(watchdog, '_pool_groups', return_value=groups),
            mock.patch.object(watchdog.upstreamsvc, 'forward_api_key',
                              return_value=''),
        ]

    async def _run(self, cfg: dict, status: dict, sent: list):
        async def fake_webhook(subject, body, *, cfg=None, event='', extra=None):
            sent.append((subject, body, event, extra))
            return {'ok': True}

        patches = self._patch_groups() + [
            mock.patch.object(watchdog.wb2api, 'get_status',
                              new=mock.AsyncMock(return_value=status)),
            mock.patch.object(watchdog, 'send_webhook',
                              new=mock.AsyncMock(side_effect=fake_webhook)),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return await watchdog._pool_step(cfg)  # noqa: SLF001

    async def test_zero_healthy_alerts_immediately_and_suppresses(self) -> None:
        cfg = self._cfg()
        sent: list = []
        status = {'connected': True, 'healthy': 0, 'total': 3,
                  'cooling': 2, 'disabled': 1, 'in_flight_full': 0,
                  'realm_totals': {'cn': {'healthy': 0, 'total': 3}}}
        res = await self._run(cfg, status, sent)
        self.assertEqual(res['status'], 'alerted')
        group = res['groups'][0]
        self.assertEqual(group['status'], 'alerted')
        self.assertEqual(group['healthy'], 0)
        self.assertEqual(len(sent), 1)
        subject, body, event, extra = sent[0]
        self.assertIn('池健康告警', subject)
        self.assertIn('健康账号: 0/3', body)
        self.assertIn('冷却 2 / 禁用 1', body)
        self.assertIn('cn: 0/3', body)
        self.assertEqual(event, 'watchdog.pool_health')
        self.assertEqual(extra['kind'], 'pool_health')
        self.assertEqual(self.state['pool_state']['pool:default']['since'] > 0, True)

        # 同一目标在静默期内不重复推送
        again = await self._run(cfg, status, sent)
        self.assertEqual(again['groups'][0]['status'], 'suppressed')
        self.assertEqual(len(sent), 1)

        # 静默期过后仍不可服务 → 再次告警
        self.state['alert_marks']['pool:default'] = (
            int(watchdog.time.time()) - 31 * 60)
        third = await self._run(cfg, status, sent)
        self.assertEqual(third['groups'][0]['status'], 'alerted')
        self.assertEqual(len(sent), 2)

    async def test_below_threshold_needs_sustain(self) -> None:
        cfg = self._cfg(min_healthy=3, sustain_minutes=5)
        sent: list = []
        status = {'connected': True, 'healthy': 2, 'total': 5,
                  'cooling': 3, 'disabled': 0, 'in_flight_full': 0}
        first = await self._run(cfg, status, sent)
        self.assertEqual(first['status'], 'degraded')
        self.assertEqual(first['groups'][0]['status'], 'sustaining')
        self.assertEqual(len(sent), 0)
        since = self.state['pool_state']['pool:default']['since']
        self.assertGreater(since, 0)

        # 模拟持续了 5 分钟以上（把起始时刻往前挪）
        self.state['pool_state']['pool:default']['since'] = since - 5 * 60 - 1
        second = await self._run(cfg, status, sent)
        self.assertEqual(second['status'], 'alerted')
        self.assertEqual(second['groups'][0]['status'], 'alerted')
        self.assertEqual(len(sent), 1)
        self.assertIn('低于阈值 3', sent[0][1])

    async def test_recovery_resets_sustain_timer(self) -> None:
        cfg = self._cfg(min_healthy=3, sustain_minutes=5)
        sent: list = []
        bad = {'connected': True, 'healthy': 2, 'total': 5}
        good = {'connected': True, 'healthy': 5, 'total': 5}
        await self._run(cfg, bad, sent)
        self.assertGreater(self.state['pool_state']['pool:default']['since'], 0)
        rec = await self._run(cfg, good, sent)
        self.assertEqual(rec['status'], 'ok')
        self.assertTrue(rec['groups'][0].get('recovered'))
        self.assertEqual(self.state['pool_state'], {})

        again = await self._run(cfg, bad, sent)
        self.assertEqual(again['groups'][0]['status'], 'sustaining')
        self.assertEqual(len(sent), 0)

    async def test_disconnected_status_alerts_immediately(self) -> None:
        cfg = self._cfg(min_healthy=3, sustain_minutes=10)
        sent: list = []
        res = await self._run(cfg, {'connected': False, 'error': 'refused'},
                              sent)
        self.assertEqual(res['status'], 'alerted')
        self.assertEqual(len(sent), 1)
        self.assertIn('上游状态接口不可用', sent[0][1])

    async def test_legacy_status_without_healthy_field_falls_back(self) -> None:
        cfg = self._cfg()
        sent: list = []
        status = {'connected': True, 'accounts': [
            {'uid': 'u1'},
            {'uid': 'u2', 'cooling': True},
            {'uid': 'u3', 'disabled': True},
        ]}
        res = await self._run(cfg, status, sent)
        self.assertEqual(res['status'], 'ok')
        group = res['groups'][0]
        self.assertEqual((group['healthy'], group['total'],
                          group['cooling'], group['disabled']), (1, 3, 1, 1))

    async def test_mark_is_per_target(self) -> None:
        """目录变化的静默记录不能把池健康告警一并吞掉。"""
        self._install_state()
        self.settings[watchdog.STATE_KEY] = {
            'alert_marks': {'catalog': int(watchdog.time.time())}
        }
        cfg = self._cfg()
        sent: list = []
        res = await self._run(cfg, {'connected': True, 'healthy': 0,
                                    'total': 1}, sent)
        self.assertEqual(res['status'], 'alerted')
        self.assertEqual(len(sent), 1)


class MonitorScheduleTest(unittest.TestCase):
    def test_due_respects_enabled_and_interval(self) -> None:
        section = {'enabled': False, 'interval_seconds': 60}
        self.assertFalse(watchdog._monitor_due(  # noqa: SLF001
            section, {}, 'last_catalog_at', now=1000))
        section['enabled'] = True
        self.assertTrue(watchdog._monitor_due(  # noqa: SLF001
            section, {}, 'last_catalog_at', now=1000))
        self.assertFalse(watchdog._monitor_due(  # noqa: SLF001
            section, {'last_catalog_at': 1000}, 'last_catalog_at', now=1030))
        self.assertTrue(watchdog._monitor_due(  # noqa: SLF001
            section, {'last_catalog_at': 1000}, 'last_catalog_at', now=1060))

    def test_due_ignores_missing_section(self) -> None:
        self.assertFalse(watchdog._monitor_due(  # noqa: SLF001
            None, {}, 'last_pool_at', now=1000))


class RunOnceIntegrationTest(unittest.IsolatedAsyncioTestCase, _StateMixin):
    def setUp(self) -> None:
        self._install_state()

    async def test_manual_run_includes_enabled_monitors(self) -> None:
        cfg = mk_cfg(
            targets=[],
            catalog_watch={'enabled': True, 'interval_seconds': 60},
            pool_watch={'enabled': False, 'interval_seconds': 60},
        )
        with mock.patch.object(watchdog, 'load_config', return_value=cfg), \
             mock.patch.object(watchdog.wb2api, 'get_models',
                               new=mock.AsyncMock(return_value=(
                                   True, [mk_model('cn:a')]))), \
             mock.patch.object(watchdog.wb2api, 'get_status',
                               new=mock.AsyncMock()) as get_status:
            result = await watchdog.run_once('test')
        self.assertEqual(result['catalog']['status'], 'baseline_created')
        self.assertIsNone(result['pool'])
        get_status.assert_not_awaited()
        self.assertEqual(self.state['last_catalog']['status'], 'baseline_created')

    async def test_default_config_runs_no_monitors(self) -> None:
        cfg = mk_cfg(targets=[])
        with mock.patch.object(watchdog, 'load_config', return_value=cfg), \
             mock.patch.object(watchdog.wb2api, 'get_models',
                               new=mock.AsyncMock()) as get_models, \
             mock.patch.object(watchdog.wb2api, 'get_status',
                               new=mock.AsyncMock()) as get_status:
            result = await watchdog.run_once('test')
        self.assertIsNone(result['catalog'])
        self.assertIsNone(result['pool'])
        get_models.assert_not_awaited()
        get_status.assert_not_awaited()


if __name__ == '__main__':
    unittest.main()
