import importlib.util
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('production', Path(__file__).parents[1] / 'production.py')
production = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(production)
SHA = 'a' * 40
OLD = 'sha256:' + 'b' * 64
NEW = 'sha256:' + 'c' * 64
DIGEST = production.IMAGE + '@sha256:' + 'd' * 64


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.state = Path(self.temporary.name)
        self.events = []
        self.addCleanup(patch.stopall)
        patch.object(production, 'STATE', self.state).start()
        patch.object(production, 'ROOT', self.state).start()
        patch.object(production, 'CONTROL', self.state).start()
        patch.object(production, 'atomic', side_effect=lambda path, value, *args: path.write_text(value)).start()
        patch.object(production, 'output', side_effect=self.output).start()
        patch.object(production, 'retain_assets').start()
        patch.object(production, 'run', side_effect=lambda args, **kwargs: self.events.append(args)).start()
        patch.object(production, 'start', side_effect=lambda image: self.events.append(['start', image])).start()
        patch.object(production, 'cleanup', side_effect=lambda: self.events.append(['cleanup'])).start()
        patch.object(production, 'discard', side_effect=lambda image: self.events.append(['discard', image])).start()

    def output(self, args):
        labels = {'org.anylist.slot_protocol': '1'}
        if '--status' in args:
            return ''
        if args[0] == 'git':
            return SHA + '\trefs/heads/main'
        if args[:3] == ['docker', 'image', 'inspect']:
            return json.dumps([{'Id': NEW, 'Config': {'Env': ['APP_VERSION=' + SHA], 'Labels': labels}, 'RepoDigests': [DIGEST]}])
        if args[:2] == ['docker', 'inspect']:
            return json.dumps([{'Image': OLD, 'Config': {'Labels': labels}}])
        return 'database-id'

    def test_success_pins_digest_and_discards_old_only_after_health(self):
        production.deploy(SHA)
        self.assertLess(next(i for i, e in enumerate(self.events) if 'pg_dump' in ' '.join(e)),
                        self.events.index(['start', DIGEST]))
        self.assertEqual(self.events[-3:], [['start', DIGEST], ['cleanup'], ['discard', OLD]])

    def test_matching_heads_recreate_without_stopping_or_dumping(self):
        with patch.object(production, 'candidate_heads', return_value=['head']), \
             patch.object(production, 'current_database_heads', return_value=['head']):
            production.deploy(SHA)
        self.assertFalse(any(e[:3] == production.COMPOSE[:3] and 'stop' in e for e in self.events))
        self.assertFalse(any('pg_dump' in ' '.join(e) for e in self.events))
        self.assertIn(['start', DIGEST], self.events)
        transaction = json.loads((self.state / 'transaction.json').read_text())
        self.assertFalse(transaction['restore_database'])

    def test_matching_heads_failure_rolls_back_without_database_restore(self):
        def start(image):
            self.events.append(['start', image])
            if image == DIGEST:
                raise RuntimeError('unhealthy')
        production.start.side_effect = start
        with patch.object(production, 'candidate_heads', return_value=['head']), \
             patch.object(production, 'current_database_heads', return_value=['head']), \
             self.assertRaisesRegex(production.DeploymentError, 'restored and healthy'):
            production.deploy(SHA)
        self.assertIn(['start', OLD], self.events)
        self.assertFalse(any('pg_restore' in ' '.join(e) for e in self.events))

    def test_candidate_heads_reads_oci_label(self):
        with patch.object(production, 'output') as output:
            self.assertEqual(production.candidate_heads({'Config': {'Labels': {
                'org.anylist.alembic_heads': 'z_head,a_head'}}}, 'candidate'), ['a_head', 'z_head'])
            output.assert_not_called()

    def test_failed_candidate_restores_database_before_starting_previous(self):
        def start(image):
            self.events.append(['start', image])
            if image == DIGEST:
                raise RuntimeError('unhealthy')
        production.start.side_effect = start
        with self.assertRaisesRegex(production.DeploymentError, 'restored and healthy'):
            production.deploy(SHA)
        restore = next(i for i, e in enumerate(self.events) if 'pg_restore' in ' '.join(e))
        self.assertLess(restore, self.events.index(['start', OLD]))
        self.assertNotIn(['discard', OLD], self.events)

    def test_backup_failure_restarts_old_without_restoring_incomplete_dump(self):
        def run(args, **kwargs):
            self.events.append(args)
            if 'pg_dump' in ' '.join(args):
                raise RuntimeError('backup failed')
        production.run.side_effect = run
        with self.assertRaisesRegex(production.DeploymentError, 'restored and healthy'):
            production.deploy(SHA)
        self.assertIn(['start', OLD], self.events)
        self.assertFalse(any('pg_restore' in ' '.join(e) for e in self.events))

    def test_detection_errors_and_invalid_partial_heads_are_unknown(self):
        for value in ('', 'valid,broken!', 'valid,', 'valid\ninvalid value'):
            self.assertIsNone(production._heads(value))
        with patch.object(production, 'output', side_effect=OSError('unavailable')):
            self.assertIsNone(production.candidate_heads({}, 'candidate'))
            self.assertIsNone(production.current_database_heads())
        with patch.object(production, 'output', return_value='b\na'):
            self.assertEqual(production.candidate_heads({}, 'candidate'), ['a', 'b'])

    def slots(self, live='head', wanted='head', active='blue'):
        (self.state / 'compose.slots.yaml').touch()
        (self.state / 'active').write_text(active)
        for name, head in [('candidate_heads', wanted), ('current_database_heads', live)]:
            patch.object(production, name, return_value=[head] if head else None).start()
        patch.object(production, 'validate_slots').start()
        patch.object(production, 'check_slot').start()
        patch.object(production, 'online_migration_safe', return_value=False).start()
        for name in ('route', 'wait_owner', 'verify_public', 'healthy', 'retire'):
            patch.object(production, name, side_effect=lambda *args, name=name:
                         self.events.append([name, *args])).start()
        production.start.side_effect = lambda image, slot, standby=False: self.events.append(
            ['start', image, slot, standby])
        patch.object(production.time, 'sleep').start()

    def test_both_slot_directions_drain_only_after_verification(self):
        for old, new in [('blue', 'green'), ('green', 'blue')]:
            with self.subTest(old=old):
                self.events.clear()
                (self.state / 'transaction.json').unlink(missing_ok=True)
                self.slots(active=old)
                production.deploy(SHA)
                self.assertEqual(self.events[2:], [
                    ['start', DIGEST, new, True], ['route', new], ['wait_owner', new],
                    ['verify_public', new, SHA], ['wait_owner', new], ['verify_public', new, SHA],
                    ['retire', old], ['cleanup'], ['discard', OLD]])
                self.assertEqual((self.state / 'active').read_text(), new)
                self.assertFalse((self.state / 'handover').exists())
                self.assertEqual([call.args[0] for call in production.retain_assets.call_args_list], [old, new])
                production.retain_assets.reset_mock()

    def test_failed_asset_retention_preserves_serving_slot(self):
        self.slots()
        production.retain_assets.side_effect = production.DeploymentError('archive unavailable')
        with self.assertRaises(production.DeploymentError):
            production.deploy(SHA)
        production.start.assert_not_called()
        production.route.assert_not_called()
        self.assertFalse((self.state / 'transaction.json').exists())

    def test_standby_failure_leaves_old_owner_and_gateway_untouched(self):
        self.slots()
        production.start.side_effect = RuntimeError('not ready')
        with self.assertRaises(production.DeploymentError):
            production.deploy(SHA)
        production.route.assert_not_called()
        production.wait_owner.assert_not_called()
        production.retire.assert_called_once_with('green')
        self.assertEqual((self.state / 'active').read_text(), 'blue')

    def test_failed_public_check_retires_candidate_before_waiting_for_old_owner(self):
        self.slots()
        production.verify_public.side_effect = [RuntimeError('wrong version'), None]
        with self.assertRaises(production.DeploymentError):
            production.deploy(SHA)
        self.assertEqual((self.state / 'active').read_text(), 'blue')
        self.assertEqual(self.events[-4:], [['route', 'blue'], ['retire', 'green'],
                                            ['wait_owner', 'blue'], ['cleanup']])
        self.assertFalse(any('pg_restore' in ' '.join(event) for event in self.events if event[0] != 'start'))

    def test_interrupted_switch_recovers_from_journal(self):
        self.slots(active='green')
        production.recover({'slot': 'blue', 'standby': 'green', 'switching': True})
        production.route.assert_called_once_with('blue')
        production.wait_owner.assert_called_once_with('blue')
        self.assertEqual((self.state / 'active').read_text(), 'blue')

    def test_mismatch_and_unknown_use_offline_active_service(self):
        for live, wanted in [('old', 'new'), (None, 'new'), ('old', None), (None, None)]:
            with self.subTest(live=live, wanted=wanted):
                self.events.clear()
                (self.state / 'transaction.json').unlink(missing_ok=True)
                self.slots(live, wanted, active='green')
                production.deploy(SHA)
                self.assertEqual(self.events[2][-4:], ['stop', '-t', '5', 'green'])
                self.assertIn('pg_dump -Fc -Z 0', self.events[3][-1])
                self.assertEqual(self.events[4], ['start', DIGEST, 'green', False])
                production.route.assert_not_called()
                self.assertTrue(json.loads((self.state / 'transaction.json').read_text())['restore_database'])

    def test_marked_online_migration_keeps_old_slot_serving_until_cutover(self):
        self.slots(live='old', wanted='new', active='blue')
        production.online_migration_safe.return_value = True
        production.deploy(SHA)
        self.assertIn(['start', DIGEST, 'green', True], self.events)
        self.assertFalse(any('pg_dump' in ' '.join(map(str, event)) for event in self.events))
        self.assertFalse(any('stop' in event for event in self.events))
        self.assertEqual((self.state / 'active').read_text(), 'green')
        self.assertFalse((self.state / 'online-migration').exists())

    def test_slot_validation_requires_shared_read_only_control(self):
        services = {name: {'environment': {'ANYLIST_SLOT': slot}, 'volumes': [
            {'target': '/run/anylist', 'source': str(self.state), 'read_only': True}]}
                    for slot, name in production.SLOTS.items()}
        with patch.object(production, 'output', side_effect=lambda _: json.dumps({'services': services})):
            production.validate_slots()
            services['green']['volumes'][0]['read_only'] = False
            with self.assertRaises(production.DeploymentError):
                production.validate_slots()

    def test_public_check_identifies_deploy_probe(self):
        with patch.object(production.urllib.request, 'urlopen') as fetch:
            response = fetch.return_value.__enter__.return_value
            response.status = 200
            response.headers = {'X-AnyList-Slot': 'blue', 'X-AnyList-Version': SHA}
            production.verify_public('blue', SHA)
        self.assertEqual(fetch.call_args.args[0].get_header('User-agent'), 'AnyList-Deploy-Check/1.0')

    def test_bad_slot_config_fails_before_pull_or_backup(self):
        self.slots()
        production.validate_slots.side_effect = production.DeploymentError('unsafe')
        with self.assertRaises(production.DeploymentError):
            production.deploy(SHA)
        self.assertEqual(self.events, [])

    def test_pins_are_independent_and_override_inheritance(self):
        pins = self.state / 'compose.override.yaml'
        pins.write_text(json.dumps({'services': {'app': {'image': OLD}}}))
        production.select(DIGEST, 'green')
        self.assertEqual(json.loads(pins.read_text())['services'],
                         {'app': {'image': OLD}, 'green': {'image': DIGEST}})
        self.assertEqual(production.compose('blue')[-1], production.COMPOSE[-1])

    def test_superseded_commit_never_pulls_or_stops_container(self):
        production.deploy('e' * 40)
        self.assertEqual(self.events, [])

    def test_invalid_commit_never_reaches_docker(self):
        with self.assertRaises(ValueError):
            production.deploy('--privileged')
        self.assertEqual(self.events, [])

    def test_controller_serializes_with_catalogue_writer_before_recovery(self):
        (self.state / 'compose.override.yaml').touch()
        (self.state / 'transaction.json').write_text('{}')
        locked = []
        with patch.object(production, 'fcntl') as locks, \
             patch.object(production.sys, 'argv', ['production.py', '--recover']), \
             patch.object(production.os, 'umask'), patch.object(production, 'notify'), \
             patch.object(production, 'recover') as recover:
            locks.flock.side_effect = lambda handle, mode: locked.append(Path(handle.name).name)
            recover.side_effect = lambda transaction: self.assertEqual(locked, ['deploy.lock', 'catalogue-sync.lock'])
            production.main()
            recover.assert_called_once_with({})

    def test_failed_rollback_preserves_recovery_files(self):
        (self.state / 'database.dump').write_bytes(b'backup')
        transaction = {'previous': OLD, 'restore_database': True}
        (self.state / 'transaction.json').write_text(json.dumps(transaction))
        production.start.side_effect = RuntimeError('old unhealthy')
        with self.assertRaisesRegex(RuntimeError, 'old unhealthy'):
            production.recover(transaction)
        self.assertTrue((self.state / 'transaction.json').exists())
        self.assertTrue((self.state / 'database.dump').exists())
        self.assertNotIn(['cleanup'], self.events)


class InstallerTests(unittest.TestCase):
    def test_gateway_edit_preserves_other_sites_and_rejects_custom_blocks(self):
        import sys
        spec = importlib.util.spec_from_file_location('install_slots', Path(__file__).parents[2] /
                                                     'production' / 'enable-slots.py')
        installer = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, fcntl=object(), production=production, public_beta=object()), \
             patch.object(sys, 'path', sys.path.copy()):
            spec.loader.exec_module(installer)
        beta = 'beta.anylist.win {\n    reverse_proxy app:7330\n}\n'
        site = 'anylist.win {\n    reverse_proxy anylist-app:7330\n}\n'
        self.assertEqual(installer.gateway_config(site + beta),
                         'anylist.win {\n    import /config/anylist-production.caddy\n}\n' + beta)
        for config in (beta, site * 2, site.replace(':7330', ':7330 {')):
            with self.assertRaises(RuntimeError):
                installer.gateway_config(config)


class AvailabilityTests(unittest.TestCase):
    def test_multiple_public_outages_include_unrecovered_tail(self):
        spec = importlib.util.spec_from_file_location('availability', Path(__file__).parents[2] /
                                                     'production' / 'availability.py')
        monitor = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(monitor)
        from io import BytesIO
        from unittest.mock import Mock
        response = BytesIO(b'ok')
        response.status = 200
        fetch = Mock(side_effect=[OSError(), OSError(), response, TimeoutError()])
        with patch('builtins.print') as report:
            monitor.monitor(lambda: fetch.call_count == 4, clock=iter([0, .1, .5, .6, 1, 1.1, 1.5, 2]).__next__,
                            sleep=lambda _: None, fetch=fetch)
        self.assertEqual(fetch.call_args.args[0].get_header('User-agent'), 'AnyList-Deploy-Check/1.0')
        self.assertIn('estimated outage 1.50s, longest 1.00s (still down', report.call_args.args[0])


class AssetTests(unittest.TestCase):
    def test_repack_only_regular_hashed_public_files(self):
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode='w') as archive:
            for name in ['_astro/Auth.Ab-c_123.css', '_astro/page.Ab-c_123.js', '_astro/site.js',
                         '_astro/../../config.Ab-c_123.js', '_astro/private.Ab-c_123.json', 'server/app.Ab-c_123.js']:
                entry = tarfile.TarInfo(name)
                entry.size = 3
                archive.addfile(entry, io.BytesIO(b'abc'))
            link = tarfile.TarInfo('_astro/link.Ab-c_123.js')
            link.type = tarfile.SYMTYPE
            link.linkname = '/etc/passwd'
            archive.addfile(link)
        data.seek(0)
        with tarfile.open(fileobj=io.BytesIO(production.public_bundle(data))) as archive:
            self.assertEqual(archive.getnames(), ['_astro/Auth.Ab-c_123.css', '_astro/page.Ab-c_123.js'])
            self.assertEqual(archive.extractfile(archive.getnames()[0]).read(), b'abc')

    def test_fallback_is_limited_to_missing_built_assets(self):
        route = production.gateway_route('blue')
        self.assertIn('reverse_proxy /_astro/* anylist-app-1:7330 {', route)
        self.assertIn('@missing status 404', route)
        self.assertIn('root /config/anylist-public', route)
        self.assertTrue(route.endswith('reverse_proxy anylist-app-1:7330\n'))


class HealthTests(unittest.TestCase):
    def test_only_the_entrypoint_upgrade_extends_startup(self):
        for command, expected in [
                ('.venv/bin/python -m alembic upgrade head', True),
                ('.venv/bin/python check_migrations.py', False),
                ('echo .venv/bin/python -m alembic upgrade head', False)]:
            with self.subTest(command=command), patch.object(
                    production, 'output', return_value='PID COMMAND\n  42  ' + command):
                self.assertEqual(production.migrating('candidate'), expected)

    def test_long_upgrade_gets_a_fresh_bounded_http_readiness_window(self):
        def state(health):
            return json.dumps([{'State': {'Status': 'running', 'Health': {'Status': health}}}])
        with patch.object(production, 'output', side_effect=[
                state('starting'), state('unhealthy'), state('unhealthy'), state('healthy'), state('healthy')]), \
             patch.object(production, 'migrating', side_effect=[True, True, False]), \
             patch.object(production.time, 'monotonic', side_effect=[0, 35, 250, 300, 310, 310, 310, 316, 316]), \
             patch.object(production.time, 'sleep'), patch.object(production.subprocess, 'run') as execute:
            execute.return_value.returncode = 0
            production.healthy('candidate', new_container=True)
            self.assertEqual(execute.call_count, 2)

    def test_stalled_upgrade_times_out_and_restart_is_not_success(self):
        for restarts, error in [(0, 'migration timed out'), (1, 'failed its health')]:
            state = [{'State': {'Status': 'running', 'Health': {'Status': 'starting'}},
                      'RestartCount': restarts}]
            with self.subTest(restarts=restarts), patch.object(production, 'output', return_value=json.dumps(state)), \
                 patch.object(production, 'migrating', return_value=True), \
                 patch.object(production.time, 'monotonic', side_effect=[0, 35, 300]), \
                 patch.object(production.time, 'sleep'), self.assertRaisesRegex(RuntimeError, error):
                production.healthy('candidate', new_container=True, migration_timeout=240)

    def test_slow_boot_without_upgrade_retains_normal_timeout(self):
        state = [{'State': {'Status': 'running', 'Health': {'Status': 'starting'}}}]
        with patch.object(production, 'output', return_value=json.dumps(state)), \
             patch.object(production, 'migrating', return_value=False), \
             patch.object(production.time, 'monotonic', side_effect=[0, 35, 181]), \
             patch.object(production.time, 'sleep'), self.assertRaisesRegex(RuntimeError, 'health check timed out'):
            production.healthy('candidate', new_container=True)

    def test_exited_or_unhealthy_candidate_fails_immediately(self):
        for state in [{'Status': 'exited'}, {'Status': 'running', 'Health': {'Status': 'unhealthy'}}]:
            with self.subTest(state=state), patch.object(production, 'output', return_value=json.dumps([{'State': state}])):
                with self.assertRaisesRegex(RuntimeError, 'failed its health'):
                    production.healthy('candidate')

    def test_backend_health_without_frontend_never_passes(self):
        state = [{'State': {'Status': 'running', 'Health': {'Status': 'healthy'}}}]
        with patch.object(production, 'output', return_value=json.dumps(state)), \
             patch.object(production.subprocess, 'run') as execute, \
             patch.object(production.time, 'monotonic', side_effect=[0, 1, 200]), \
             patch.object(production.time, 'sleep'):
            execute.return_value.returncode = 1
            with self.assertRaisesRegex(RuntimeError, 'timed out'):
                production.healthy('candidate')

    def test_both_health_checks_must_stay_good_for_five_seconds(self):
        state = [{'State': {'Status': 'running', 'Health': {'Status': 'healthy'}}}]
        with patch.object(production, 'output', return_value=json.dumps(state)), \
             patch.object(production.subprocess, 'run') as execute, \
             patch.object(production.time, 'monotonic', side_effect=[0, 1, 1, 1, 6, 6]), \
             patch.object(production.time, 'sleep'):
            execute.return_value.returncode = 0
            production.healthy('candidate')
            self.assertEqual(execute.call_count, 2)


class NotificationTests(unittest.TestCase):
    def test_success_and_failure_publish_to_requested_topic(self):
        for success in (True, False):
            with self.subTest(success=success), \
                 patch.dict(production.os.environ, {'ANYLIST_NTFY_URL': 'https://ntfy.example.test/private-topic'}, clear=False), \
                 patch.object(production.urllib.request, 'urlopen') as publish:
                production.notify(success, 'Deployment outcome')
                request = publish.call_args.args[0]
                self.assertEqual(request.full_url, 'https://ntfy.example.test/private-topic')
                self.assertEqual(request.data, b'Deployment outcome')
                self.assertEqual(request.get_header('Title'),
                                 'AnyList deployed' if success else 'AnyList deployment failed')
                self.assertEqual(request.get_header('Priority'), 'default' if success else 'high')

    def test_notification_is_a_noop_when_private_topic_is_unconfigured(self):
        with patch.dict(production.os.environ, {}, clear=True), \
             patch.object(production.urllib.request, 'urlopen') as publish:
            production.notify(True, 'Healthy')
            publish.assert_not_called()

    def test_private_topic_token_is_sent_as_bearer_authentication(self):
        with patch.dict(production.os.environ, {
            'ANYLIST_NTFY_URL': 'https://ntfy.example.test/private-topic',
            'ANYLIST_NTFY_TOKEN': 'secret-token',
        }, clear=False), patch.object(production.urllib.request, 'urlopen') as publish:
            production.notify(True, 'Healthy')
            request = publish.call_args.args[0]
            self.assertEqual(request.get_header('Authorization'), 'Bearer secret-token')

    def test_notification_outage_retries_without_failing_healthy_deployment(self):
        with patch.dict(production.os.environ, {'ANYLIST_NTFY_URL': 'https://ntfy.example.test/private-topic'}, clear=False), \
             patch.object(production.urllib.request, 'urlopen', side_effect=OSError('offline')) as publish, \
             patch.object(production.time, 'sleep'), patch.object(production.sys, 'stderr'):
            production.notify(True, 'Healthy')
            self.assertEqual(publish.call_count, 3)


if __name__ == '__main__':
    unittest.main()
