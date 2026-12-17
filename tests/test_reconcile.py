"""Reconciliation state-machine checks without a cluster or a Stalwart server."""
import base64
import copy
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

spec = importlib.util.spec_from_file_location('reconcile', Path(__file__).resolve().parents[1] / 'files/reconcile.py')
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)


class ReconcileChecks(unittest.TestCase):
    def setUp(self):
        self.config = {'release': 'mail', 'lockTimeoutSeconds': 300,
                       'restart': {'namespace': 'mail', 'statefulset': 'mail', 'settingsHash': 'hash', 'timeoutSeconds': 30}}
        self.account = {'id': 'mailer', 'name': 'mailer', 'address': 'mailer@example.org',
                        'secret': {'namespace': 'mail', 'name': 'smtp', 'keys': ['password', 'smtpPassword']},
                        'appPassword': {'allowedIps': ['10.0.0.0/8'], 'permissions': ['authenticate', 'emailSend']}}
        self.secret = {'metadata': {'namespace': 'mail', 'name': 'smtp', 'resourceVersion': '1',
                                    'annotations': {r.CREDENTIAL: 'ref'}},
                       'data': {'password': base64.b64encode(b'old').decode(), 'unrelated': 'a2VlcA=='}}
        self.kube = Mock()
        self.kube.get_secret.side_effect = lambda *a: copy.deepcopy(self.secret)
        def replace(secret):
            self.secret = copy.deepcopy(secret)
            return copy.deepcopy(secret)
        self.kube.replace_secret.side_effect = replace
        self.stalwart = Mock()
        self.stalwart.account_id.return_value = 'account'
        self.password = {'id': 'old-id', 'description': 'managed:mail/mailer #ref',
                         'allowedIps': {'10.0.0.0/8': True}, 'permissions': ['authenticate', 'emailSend']}
        self.stalwart.app_passwords.return_value = [self.password]
        self.stalwart.create_app_password.return_value = ('new-id', 'new-password')
        self.stalwart.set_settings_marker.return_value = 'role'
        self.ss = {'metadata': {'generation': 2}, 'spec': {'replicas': 1, 'template': {'metadata': {'annotations': {r.SETTINGS: 'hash@1'}}}},
                   'status': {'observedGeneration': 2, 'updatedReplicas': 1, 'readyReplicas': 1, 'currentRevision': 'v2', 'updateRevision': 'v2'}}
        self.kube.get_statefulset.return_value = self.ss

    def reconcile(self):
        r.reconcile_account(self.config, self.account, self.kube, self.stalwart)

    def test_existing_password_syncs_keys_without_rotation(self):
        self.reconcile()
        self.assertEqual(self.secret['data']['smtpPassword'], self.secret['data']['password'])
        self.assertEqual(self.secret['data']['unrelated'], 'a2VlcA==')
        self.assertNotIn(r.LOCK, self.secret['metadata']['annotations'])
        self.stalwart.create_app_password.assert_not_called()
        self.stalwart.update_app_password.assert_not_called()
        self.stalwart.destroy_app_passwords.assert_not_called()

    def test_restrictions_change_without_rotation(self):
        self.account['appPassword']['allowedIps'] = ['fd00::/8']
        self.reconcile()
        self.stalwart.update_app_password.assert_called_once_with('account', 'old-id', {'allowedIps': {'fd00::/8': True}, 'permissions': ['authenticate', 'emailSend']})
        self.stalwart.create_app_password.assert_not_called()

    def test_database_reset_creates_and_publishes_password(self):
        self.stalwart.app_passwords.return_value = []
        self.reconcile()
        self.stalwart.create_app_password.assert_called_once()
        self.assertEqual(base64.b64decode(self.secret['data']['password']), b'new-password')
        self.assertNotEqual(self.secret['metadata']['annotations'][r.CREDENTIAL], 'ref')

    def test_lost_secret_data_revokes_unrecoverable_password(self):
        self.secret['data'] = {}
        self.reconcile()
        self.stalwart.destroy_app_passwords.assert_called_once_with('account', ['old-id'])
        self.stalwart.create_app_password.assert_called_once()

    def test_orphans_are_revoked_but_foreign_credentials_are_preserved(self):
        self.stalwart.app_passwords.return_value += [
            {'id': 'orphan', 'description': 'managed:mail/mailer #lost'},
            {'id': 'legacy', 'description': 'managed:mail/mailer'},
            {'id': 'foreign', 'description': 'managed:other/mailer #foreign'}]
        self.reconcile()
        self.stalwart.destroy_app_passwords.assert_called_once_with('account', ['legacy', 'orphan'])
        self.stalwart.create_app_password.assert_not_called()

    def test_admin_api_failure_does_not_rotate(self):
        self.stalwart.app_passwords.side_effect = r.Failure('unreachable')
        with self.assertRaises(r.Failure):
            self.reconcile()
        self.stalwart.create_app_password.assert_not_called()
        self.stalwart.destroy_app_passwords.assert_not_called()
        self.assertNotIn(r.LOCK, self.secret['metadata']['annotations'])

    def test_failed_smtp_check_does_not_replace_existing_password(self):
        self.config['smtpCheck'] = {'host': 'smtp', 'port': 2525}
        with patch.object(r, 'smtp_check', side_effect=r.Failure('login failed')), self.assertRaises(r.Failure):
            self.reconcile()
        self.stalwart.create_app_password.assert_not_called()
        self.stalwart.destroy_app_passwords.assert_not_called()
        self.assertEqual(self.secret['metadata']['annotations'][r.CREDENTIAL], 'ref')

    def test_failed_new_password_check_revokes_without_publishing(self):
        self.stalwart.app_passwords.return_value = []
        self.config['smtpCheck'] = {'host': 'smtp', 'port': 2525}
        with patch.object(r, 'smtp_check', side_effect=r.Failure('login failed')), self.assertRaises(r.Failure):
            self.reconcile()
        self.stalwart.destroy_app_passwords.assert_called_once_with('account', ['new-id'])
        self.assertEqual(base64.b64decode(self.secret['data']['password']), b'old')

    def test_failed_publication_is_recovered_as_an_orphan(self):
        self.stalwart.app_passwords.return_value = []
        replace = self.kube.replace_secret.side_effect
        writes = 0
        def fail_publication(secret):
            nonlocal writes
            writes += 1
            if writes == 2:
                raise r.Failure('conflict during publication')
            return replace(secret)
        self.kube.replace_secret.side_effect = fail_publication
        with self.assertRaises(r.Failure):
            self.reconcile()
        created = self.stalwart.create_app_password.call_args.args[1]
        self.assertEqual(self.secret['metadata']['annotations'][r.CREDENTIAL], 'ref')
        self.stalwart.app_passwords.return_value = [{'id': 'new-id', **created}]
        self.stalwart.create_app_password.return_value = ('replacement-id', 'replacement-password')
        self.reconcile()
        self.stalwart.destroy_app_passwords.assert_called_once_with('account', ['new-id'])
        self.assertEqual(base64.b64decode(self.secret['data']['password']), b'replacement-password')

    def test_active_lock_blocks_another_job(self):
        self.secret['metadata']['annotations'][r.LOCK] = 'other@100'
        with patch.dict(os.environ, {'JOB_UID': 'this'}), patch.object(r.time, 'time', return_value=101), self.assertRaises(r.Failure):
            self.reconcile()
        self.kube.replace_secret.assert_not_called()
        self.stalwart.account_id.assert_not_called()

    def test_conflict_on_lock_does_not_change_stalwart(self):
        self.kube.replace_secret.side_effect = r.Failure('conflict')
        with self.assertRaises(r.Failure):
            self.reconcile()
        self.stalwart.create_app_password.assert_not_called()
        self.stalwart.update_app_password.assert_not_called()
        self.stalwart.destroy_app_passwords.assert_not_called()

    def test_nothing_to_change_writes_nothing(self):
        self.secret['data']['smtpPassword'] = self.secret['data']['password']
        self.config['smtpCheck'] = {'host': 'smtp', 'port': 2525}
        with patch.object(r, 'smtp_check') as check:
            self.reconcile()
        check.assert_called_once_with(self.config['smtpCheck'], 'mailer@example.org', 'old')
        self.kube.replace_secret.assert_not_called()
        self.stalwart.create_app_password.assert_not_called()
        self.stalwart.update_app_password.assert_not_called()
        self.stalwart.destroy_app_passwords.assert_not_called()

    def test_any_change_or_held_lock_takes_the_lock(self):
        self.secret['data']['smtpPassword'] = self.secret['data']['password']
        cases = {
            'orphan': lambda: self.stalwart.app_passwords.return_value.append({'id': 'orphan', 'description': 'managed:mail/mailer #lost'}),
            'restrictions': lambda: self.account['appPassword'].update(permissions=['authenticate']),
            'key differs': lambda: self.secret['data'].update(smtpPassword='b3RoZXI='),
            'own lock of a failed pod': lambda: self.secret['metadata']['annotations'].update({r.LOCK: 'this@100'}),
            'expired lock': lambda: self.secret['metadata']['annotations'].update({r.LOCK: 'other@1'}),
        }
        for case, change in cases.items():
            with self.subTest(case):
                self.setUp()
                self.secret['data']['smtpPassword'] = self.secret['data']['password']
                change()
                with patch.dict(os.environ, {'JOB_UID': 'this'}), patch.object(r.time, 'time', return_value=1000):
                    self.reconcile()
                self.assertGreaterEqual(self.kube.replace_secret.call_count, 2, case)
                self.assertTrue(self.kube.replace_secret.call_args_list[0].args[0]['metadata']['annotations'][r.LOCK].startswith('this@'))
                self.assertNotIn(r.LOCK, self.secret['metadata']['annotations'])

    def test_kubernetes_conflict_is_reported(self):
        kube = r.Kubernetes.__new__(r.Kubernetes)
        kube.request = Mock(return_value=(409, {}))
        with self.assertRaisesRegex(r.Failure, 'changed concurrently'):
            kube.replace_secret(self.secret)

    def test_unchanged_settings_skip_restart(self):
        self.stalwart.settings_marker.return_value = ('role', 'done', 'hash@1')
        r.restart(self.config, self.kube, self.stalwart)
        self.kube.patch_statefulset.assert_not_called()
        self.stalwart.set_settings_marker.assert_not_called()

    def test_pending_restart_resumes_same_stamp(self):
        for applied in ('hash@1', 'old@0'):
            with self.subTest(applied=applied):
                self.kube.reset_mock()
                self.ss['spec']['template']['metadata']['annotations'][r.SETTINGS] = applied
                self.stalwart.settings_marker.return_value = ('role', 'pending', 'hash@1')
                r.restart(self.config, self.kube, self.stalwart)
                self.assertEqual(self.kube.patch_statefulset.call_count, int(applied != 'hash@1'))
                self.stalwart.set_settings_marker.assert_called_with('mail', 'role', 'done', 'hash@1')

    def test_database_reset_restarts_unchanged_settings(self):
        self.stalwart.settings_marker.return_value = (None, None, None)
        with patch.object(r.time, 'time', return_value=100):
            r.restart(self.config, self.kube, self.stalwart)
        self.kube.patch_statefulset.assert_called_once()
        self.assertEqual([c.args[2:] for c in self.stalwart.set_settings_marker.call_args_list], [('pending', 'hash@100'), ('done', 'hash@100')])

    def test_rollout_timeout_does_not_mark_done(self):
        self.ss['status']['readyReplicas'] = 0
        self.stalwart.settings_marker.return_value = ('role', 'pending', 'hash@1')
        with patch.object(r.time, 'time', side_effect=[0, 31]), self.assertRaises(r.Failure):
            r.restart(self.config, self.kube, self.stalwart)
        self.stalwart.set_settings_marker.assert_not_called()

    def test_rollout_requires_observed_generation_and_matching_revisions(self):
        self.assertTrue(r.rolled_out(self.ss))
        for key, value in [('observedGeneration', 1), ('updatedReplicas', 0), ('readyReplicas', 0), ('currentRevision', 'old')]:
            ss = copy.deepcopy(self.ss)
            ss['status'][key] = value
            self.assertFalse(r.rolled_out(ss), key)

    def test_ipv6_api_url(self):
        with patch.dict(os.environ, {'KUBERNETES_SERVICE_HOST': 'fd00::1', 'KUBERNETES_SERVICE_PORT': '443', 'KUBERNETES_API': ''}), patch.object(r.ssl, 'create_default_context'):
            self.assertEqual(r.Kubernetes().base, 'https://[fd00::1]:443')


def b64(value):
    return base64.b64encode(value.encode()).decode()


class WebUIChecks(unittest.TestCase):
    NEW = 'ghcr.io/s7n-systems/stalwart-webui:2.3.1@sha256:' + 'b' * 64
    OLD = 'ghcr.io/s7n-systems/stalwart-webui:2.1.1@sha256:' + 'a' * 64
    NEW_URL = 'file:///opt/stalwart/webui/webui-2.3.1.zip'
    OLD_URL = 'file:///opt/stalwart/webui/webui-2.1.1.zip'
    UPDATE_APPS = {'create': {'webui': {'@type': 'UpdateApps'}}}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bundles = {}
        for version, asset, number in (('new', 'index-NEW.js', '2.3.1'), ('old', 'index-OLD.js', '2.1.1'), ('up', 'index-UP.js', '2.9.9')):
            path = os.path.join(self.tmp.name, f'{version}.zip')
            with zipfile.ZipFile(path, 'w') as z:
                z.writestr('index.html', f'<script src="./assets/{asset}"></script><link href="./assets/style-{version}.css">')
                z.writestr('stalwart-app.json', json.dumps({'id': 'webui', 'version': number}))
            self.bundles[version] = path
        self.config = {'statefulset': {'namespace': 'mail', 'name': 'mail', 'timeoutSeconds': 30},
                       'webui': {'mode': 'pin', 'version': '2.3.1', 'resourceUrl': self.NEW_URL, 'image': self.NEW, 'bundle': self.bundles['new'],
                                 'replicaUrl': 'http://mail-{ordinal}.mail-headless:8080', 'podName': 'mail-{ordinal}'}}
        self.apps = [{'id': 'app', 'description': r.WEBUI_DESCRIPTION, 'enable': True, 'resourceUrl': self.OLD_URL}]
        self.writes = []
        # What each pod serves: the bundle of the URL Stalwart last loaded with UpdateApps.
        self.serving = {0: 'old', 1: 'old'}
        self.unreadable = set()  # pods without the file the URL names
        self.github_down = False  # Stalwart's own download of the upstream bundle fails, silently
        with open(self.bundles['up'], 'rb') as f:
            self.upstream = f.read()

        def call(method, args):
            if method == 'x:Application/get':
                return {'list': copy.deepcopy(self.apps)}
            self.writes.append(args)
            if method == 'x:Action/set':
                url = self.apps[0]['resourceUrl'] if self.apps else ''
                for pod in self.serving:
                    if pod not in self.unreadable:
                        if url in (r.WEBUI_UPSTREAM_URL, r.WEBUI_RESTORING_URL):
                            self.serving[pod] = self.serving[pod] if self.github_down else 'up'
                        else:
                            self.serving[pod] = 'new' if url == self.NEW_URL else 'old' if url == self.OLD_URL else self.serving[pod]
                return {'created': {'webui': {}}}
            if method == 'x:Application/set':
                if 'update' in args:
                    for app in self.apps:
                        app.update(args['update'].get(app['id'], {}))
                    return {'updated': {k: None for k in args['update']}}
                self.apps.append({'id': 'new', **args['create']['webui']})
                return {'created': {'webui': {'id': 'new'}}}
            raise AssertionError(method)
        self.stalwart = Mock()
        self.stalwart.call.side_effect = call

        def page(url):
            pod = int(url.split('mail-')[1].split('.')[0])
            asset = {'new': 'index-NEW.js', 'old': 'index-OLD.js', 'up': 'index-UP.js'}[self.serving[pod]]
            return f'<script src="/admin/assets/{asset}"></script><link href="/admin/assets/style-{self.serving[pod]}.css">'
        self.kube = Mock()
        self.states = [self.statefulset(self.NEW, updated=2)]
        self.kube.get_statefulset.side_effect = lambda *a: self.states.pop(0) if len(self.states) > 1 else self.states[0]
        self.clock = [0]
        def sleep(seconds):
            self.clock[0] += seconds
        self.patches = [patch.object(r.time, 'sleep', side_effect=sleep), patch.object(r.time, 'time', side_effect=lambda: self.clock[0]),
                        patch.object(r, 'fetch_page', side_effect=page),
                        patch.object(r, 'fetch_bundle', side_effect=self.download)]
        for p in self.patches:
            p.start()

    def download(self, url):
        # The Job's own download of the upstream bundle, which restoring checks the pods against.
        self.downloads = getattr(self, 'downloads', []) + [url]
        if self.upstream is None:
            raise r.Failure(f'cannot download {url}')
        return self.upstream

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    @staticmethod
    def statefulset(image, updated, replicas=2, ready=None):
        return {'metadata': {'generation': 3},
                'spec': {'replicas': replicas, 'template': {'spec': {'initContainers': [{'name': 'webui', 'image': image}]}}},
                'status': {'observedGeneration': 3, 'updatedReplicas': updated, 'readyReplicas': replicas if ready is None else ready,
                           'currentRevision': 'v3' if updated == replicas else 'v2', 'updateRevision': 'v3'}}

    def test_switches_after_every_replica_has_the_bundle_and_checks_each(self):
        # Two replicas: one updated, then both; the URL changes only after both have the file.
        self.states = [self.statefulset(self.NEW, updated=1), self.statefulset(self.NEW, updated=1), self.statefulset(self.NEW, updated=2)]
        r.webui(self.config, self.kube, self.stalwart)
        self.assertEqual(self.kube.get_statefulset.call_count, 3)
        # A new URL alone keeps the unpacked bundle in service: UpdateApps makes the pods load it.
        self.assertEqual(self.writes, [{'update': {'app': {'resourceUrl': self.NEW_URL, 'enable': True}}}, self.UPDATE_APPS])
        self.assertEqual(self.serving, {0: 'new', 1: 'new'})

    def test_unready_replica_is_awaited(self):
        self.states = [self.statefulset(self.NEW, updated=2, ready=1), self.statefulset(self.NEW, updated=2)]
        r.webui(self.config, self.kube, self.stalwart)
        self.assertEqual(len(self.writes), 2)

    def test_pod_that_keeps_the_old_bundle_fails_the_run(self):
        # Stalwart reports UpdateApps as done even when a pod cannot read the file.
        self.unreadable = {1}
        with self.assertRaisesRegex(r.Failure, r'not serving .* mail-1/admin/, mail-1/account/'):
            r.webui(self.config, self.kube, self.stalwart)

    def test_template_with_another_image_is_never_written_for(self):
        # A later upgrade or a rollback changed the template: this Job must not name its bundle.
        self.states = [self.statefulset(self.OLD, updated=2)]
        with self.assertRaisesRegex(r.Failure, 'expects'):
            r.webui(self.config, self.kube, self.stalwart)
        self.assertEqual(self.writes, [])

    def test_unfinished_rollout_times_out_without_writing(self):
        self.states = [self.statefulset(self.NEW, updated=1)]
        with self.assertRaisesRegex(r.Failure, 'did not roll out'):
            r.webui(self.config, self.kube, self.stalwart)
        self.assertEqual(self.writes, [])

    def test_rollback_points_back_at_the_older_bundle(self):
        # post-rollback runs the target revision's Job: it expects the old image and waits for it.
        self.apps[0]['resourceUrl'] = self.NEW_URL
        self.serving = {0: 'new', 1: 'new'}
        self.config['webui'].update(version='2.1.1', resourceUrl=self.OLD_URL, image=self.OLD, bundle=self.bundles['old'])
        self.states = [self.statefulset(self.NEW, updated=2), self.statefulset(self.OLD, updated=1), self.statefulset(self.OLD, updated=2)]
        r.webui(self.config, self.kube, self.stalwart)
        self.assertEqual(self.writes, [{'update': {'app': {'resourceUrl': self.OLD_URL, 'enable': True}}}, self.UPDATE_APPS])
        self.assertEqual(self.serving, {0: 'old', 1: 'old'})

    def test_current_url_served_everywhere_needs_nothing(self):
        self.apps[0]['resourceUrl'] = self.NEW_URL
        self.serving = {0: 'new', 1: 'new'}
        r.webui(self.config, self.kube, self.stalwart)
        self.assertEqual(self.writes, [])

    def test_current_url_not_yet_loaded_runs_update_apps_only(self):
        # An earlier run set the URL but stopped before UpdateApps.
        self.apps[0]['resourceUrl'] = self.NEW_URL
        r.webui(self.config, self.kube, self.stalwart)
        self.assertEqual(self.writes, [self.UPDATE_APPS])
        self.assertEqual(self.serving, {0: 'new', 1: 'new'})

    def test_missing_application_is_created(self):
        self.apps = []
        r.webui(self.config, self.kube, self.stalwart)
        self.assertEqual(self.writes, [{'create': {'webui': {'description': r.WEBUI_DESCRIPTION, 'enable': True,
                                                             'resourceUrl': self.NEW_URL, 'urlPrefix': {'/admin': True, '/account': True}}}},
                                       self.UPDATE_APPS])

    def test_ambiguous_applications_fail(self):
        self.apps.append({'id': 'other', 'description': 'Copy', 'resourceUrl': 'file:///opt/stalwart/webui/webui-2.0.0.zip'})
        with self.assertRaisesRegex(r.Failure, 'look like the WebUI'):
            r.webui(self.config, self.kube, self.stalwart)
        self.assertEqual(self.writes, [])

    def test_tag_without_its_digest_fails_before_any_write(self):
        # webui.image.tag changed, webui.image.digest not: the image still holds 2.3.1, which the
        # pods would copy as webui-2.4.0.zip.
        self.config['webui'].update(version='2.4.0', resourceUrl='file:///opt/stalwart/webui/webui-2.4.0.zip')
        with self.assertRaisesRegex(r.Failure, 'webui.image.tag is 2.4.0, but the image .* holds WebUI 2.3.1'):
            r.webui(self.config, self.kube, self.stalwart)
        self.assertEqual(self.writes, [])
        self.kube.get_statefulset.assert_not_called()
        # A leading v on either side is the same version.
        self.config['webui'].update(version='v2.3.1', resourceUrl=self.NEW_URL)
        r.webui(self.config, self.kube, self.stalwart)

    def test_scale_down_while_checking_the_pods_does_not_fail(self):
        # The autoscaler removes mail-1 after UpdateApps: its address no longer serves anything.
        self.unreadable = {1}
        self.states = [self.statefulset(self.NEW, updated=2), self.statefulset(self.NEW, updated=1, replicas=1)]
        r.webui(self.config, self.kube, self.stalwart)
        self.assertEqual(self.writes, [{'update': {'app': {'resourceUrl': self.NEW_URL, 'enable': True}}}, self.UPDATE_APPS])

    def test_restore_scale_down_while_checking_the_pods_does_not_fail(self):
        self.unreadable = {1}
        self.states = [self.statefulset(self.NEW, updated=2), self.statefulset(self.NEW, updated=1, replicas=1)]
        self.restore()
        self.assertEqual(self.apps[0]['resourceUrl'], r.WEBUI_UPSTREAM_URL)

    def test_bundle_assets_are_read_from_index_html(self):
        self.assertEqual(r.bundle_assets(self.bundles['new']), ['assets/index-NEW.js', 'assets/style-new.css'])

    def restore(self):
        self.config['webui']['mode'] = 'restore'
        r.webui(self.config, self.kube, self.stalwart)

    def test_restore_replaces_only_the_charts_url(self):
        self.restore()
        # The fragment marks the restore as unfinished until every pod serves the upstream bundle.
        self.assertEqual(self.writes, [{'update': {'app': {'resourceUrl': r.WEBUI_RESTORING_URL}}}, self.UPDATE_APPS,
                                       {'update': {'app': {'resourceUrl': r.WEBUI_UPSTREAM_URL}}}])
        self.assertEqual(self.serving, {0: 'up', 1: 'up'})
        self.assertEqual(self.downloads, [r.WEBUI_UPSTREAM_URL])

        # Done: a rerun changes nothing and downloads nothing.
        self.writes.clear()
        self.downloads.clear()
        self.restore()
        self.assertEqual((self.writes, self.downloads), ([], []))

        self.apps[0]['resourceUrl'] = 'https://mirror.example.org/webui.zip'
        self.restore()
        self.assertEqual((self.writes, self.downloads), ([], []))
        self.apps = []
        self.restore()
        self.assertEqual(self.writes, [])

    def test_restore_never_fails_on_a_server_the_chart_never_pinned(self):
        # The default (webui.pinned false) runs the restore on every upgrade: applications the
        # chart did not pin, however many, are left alone and nothing is downloaded.
        self.apps = [{'id': 'a', 'description': r.WEBUI_DESCRIPTION, 'resourceUrl': r.WEBUI_UPSTREAM_URL},
                     {'id': 'b', 'description': r.WEBUI_DESCRIPTION, 'resourceUrl': 'https://mirror.example.org/webui.zip'}]
        self.restore()
        self.assertEqual((self.writes, getattr(self, 'downloads', [])), ([], []))
        # Pinning still refuses to guess between them.
        self.config['webui']['mode'] = 'pin'
        with self.assertRaisesRegex(r.Failure, 'look like the WebUI'):
            r.webui(self.config, self.kube, self.stalwart)

    def test_restore_resumes_after_the_url_was_written(self):
        # An earlier run wrote the URL, then died or UpdateApps failed: the retry still reloads.
        self.apps[0]['resourceUrl'] = r.WEBUI_RESTORING_URL
        self.restore()
        self.assertEqual(self.writes, [self.UPDATE_APPS, {'update': {'app': {'resourceUrl': r.WEBUI_UPSTREAM_URL}}}])
        self.assertEqual(self.serving, {0: 'up', 1: 'up'})

    def test_restore_finds_a_renamed_application_by_its_marker(self):
        self.apps[0].update(description='Our WebUI', resourceUrl=r.WEBUI_RESTORING_URL)
        self.restore()
        self.assertEqual(self.apps[0]['resourceUrl'], r.WEBUI_UPSTREAM_URL)

    def test_restore_keeps_the_marker_until_every_pod_serves_upstream(self):
        # Stalwart takes UpdateApps but cannot download the bundle: the pods keep the pinned one.
        self.github_down = True
        with self.assertRaisesRegex(r.Failure, r'not serving the upstream WebUI .* mail-0/admin/.*reach GitHub'):
            self.restore()
        self.assertEqual(self.apps[0]['resourceUrl'], r.WEBUI_RESTORING_URL)
        # Once Stalwart can download it, the retry finishes.
        self.github_down = False
        self.writes.clear()
        self.restore()
        self.assertEqual(self.writes, [self.UPDATE_APPS, {'update': {'app': {'resourceUrl': r.WEBUI_UPSTREAM_URL}}}])

    def test_restore_without_the_upstream_bundle_writes_nothing(self):
        self.upstream = None
        with self.assertRaisesRegex(r.Failure, 'cannot download'):
            self.restore()
        self.assertEqual(self.writes, [])

    def test_restore_keeps_the_marker_when_update_apps_fails(self):
        self.config['webui']['mode'] = 'restore'
        call = self.stalwart.call.side_effect
        self.stalwart.call.side_effect = lambda method, args: ({'notCreated': {'webui': {'type': 'serverFail'}}}
                                                               if method == 'x:Action/set' else call(method, args))
        with self.assertRaisesRegex(r.Failure, 'UpdateApps'):
            r.webui(self.config, self.kube, self.stalwart)
        self.assertEqual(self.apps[0]['resourceUrl'], r.WEBUI_RESTORING_URL)


class AdminBootstrapChecks(unittest.TestCase):
    """The administrator account's bootstrap: a temporary recovery administrator only while the
    recorded app password does not work."""

    def setUp(self):
        self.config = {'release': 'mail', 'lockTimeoutSeconds': 300, 'stalwartUrl': 'http://mail-admin:8081', 'smtpCheck': {'host': 'x'},
                       'restart': {'namespace': 'mail', 'statefulset': 'mail', 'settingsHash': 'hash', 'timeoutSeconds': 30},
                       'adminAccount': {'name': 'chart-admin', 'domain': 'stalwart.internal', 'address': 'chart-admin@stalwart.internal',
                                        'allowedIps': ['127.0.0.1', '::1'], 'secret': {'namespace': 'mail', 'name': 'mail-admin-account'},
                                        'clients': []}}
        self.secret = {'metadata': {'namespace': 'mail', 'name': 'mail-admin-account', 'annotations': {}}, 'data': {}}
        self.kube = Mock()
        self.kube.get_secret.side_effect = lambda *a: copy.deepcopy(self.secret)
        def replace(secret):
            self.secret = copy.deepcopy(secret)
            return copy.deepcopy(secret)
        self.kube.replace_secret.side_effect = replace
        self.rolls = []
        # The StatefulSet's bootstrap stamp and whether its rollout finished.
        self.stamp, self.rolled = '', True
        def statefulset(*_):
            return {'metadata': {'generation': 1}, 'spec': {'replicas': 1, 'template': {'metadata': {'annotations': {r.BOOTSTRAP: self.stamp}}}},
                    'status': ({'observedGeneration': 1, 'updatedReplicas': 1, 'readyReplicas': 1, 'currentRevision': 'a', 'updateRevision': 'a'}
                               if self.rolled else {'observedGeneration': 1, 'updatedReplicas': 0, 'readyReplicas': 1, 'currentRevision': 'a', 'updateRevision': 'b'})}
        self.kube.get_statefulset.side_effect = statefulset
        # Stalwart accepts the recovery administrator only while the pods run with it, and the
        # account's app password once the Secret records the created one.
        self.running_recovery = None
        self.created = None
        def roll(config, kube, stamp):
            self.stamp = stamp
            self.rolls.append(stamp.split('@')[0])
            data = self.secret.get('data') or {}
            self.running_recovery = base64.b64decode(data[r.RECOVERY_KEY]).decode() if data.get(r.RECOVERY_KEY) else None
        def accepted(url, user, password, **_):
            if user == 'chart-admin@stalwart.internal':
                return password == self.created
            return self.running_recovery == f'{user}:{password}'
        def reconcile_account(config, account, kube, stalwart):
            self.reconciled = (config, account)
            self.created = 'app-password'
            secret = kube.get_secret('mail', 'mail-admin-account')
            secret['data'] = {**secret['data'], 'password': b64('app-password')}
            kube.replace_secret(secret)
        self.waited = []
        self.patches = [patch.object(r, 'roll', side_effect=roll), patch.object(r, 'login_accepted', side_effect=accepted),
                        patch.object(r, 'wait_rollout', side_effect=lambda *a: self.waited.append(True)),
                        patch.object(r, 'reconcile_account', side_effect=reconcile_account), patch.object(r, 'Stalwart')]
        for p in self.patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patches])

    def test_working_password_needs_nothing(self):
        self.secret['data'] = {'password': b64('app-password')}
        self.created = 'app-password'
        r.bootstrap(self.config, self.kube)
        self.assertEqual(self.rolls, [])
        r.Stalwart.assert_not_called()
        self.kube.replace_secret.assert_not_called()

    def test_first_run_creates_account_and_removes_recovery_admin(self):
        r.bootstrap(self.config, self.kube)
        self.assertEqual(self.rolls, ['recovery', 'done'])
        self.assertEqual(self.secret['data'], {'password': b64('app-password')})
        user, password = r.Stalwart.call_args.args[1:]
        self.assertTrue(user.startswith('bootstrap-'))
        self.assertGreaterEqual(len(password), 32)
        r.Stalwart.return_value.ensure_admin_account.assert_called_once_with('mail', 'chart-admin', 'stalwart.internal')
        config, account = self.reconciled
        self.assertIsNone(config['smtpCheck'])
        self.assertEqual(account['appPassword'], {'allowedIps': ['127.0.0.1', '::1'], 'permissions': {'@type': 'Inherit'}})
        self.assertEqual(account['secret'], {'namespace': 'mail', 'name': 'mail-admin-account', 'keys': ['password']})
        self.assertIsNone(self.running_recovery)

    def test_retry_reuses_the_running_recovery_admin(self):
        self.secret['data'] = {r.RECOVERY_KEY: b64('bootstrap-1:secret')}
        self.running_recovery = 'bootstrap-1:secret'
        r.bootstrap(self.config, self.kube)
        self.assertEqual(self.rolls, ['done'])
        self.assertEqual(r.Stalwart.call_args.args[1:], ('bootstrap-1', 'secret'))

    def test_leftover_recovery_admin_is_removed(self):
        self.secret['data'] = {'password': b64('app-password'), r.RECOVERY_KEY: b64('bootstrap-1:secret')}
        self.created = 'app-password'
        self.running_recovery = 'bootstrap-1:secret'
        r.bootstrap(self.config, self.kube)
        self.assertEqual(self.rolls, ['done'])
        self.assertNotIn(r.RECOVERY_KEY, self.secret['data'])
        r.Stalwart.assert_not_called()

    def test_interrupted_cleanup_restarts_without_recovery_admin(self):
        # The key is gone from the Secret, but the run died before the restart: the pods still run
        # with the recovery administrator (stamp "recovery@...").
        self.secret['data'] = {'password': b64('app-password')}
        self.created = 'app-password'
        self.stamp, self.running_recovery = 'recovery@1', 'bootstrap-1:secret'
        r.bootstrap(self.config, self.kube)
        self.assertEqual(self.rolls, ['done'])
        self.assertIsNone(self.running_recovery)
        r.Stalwart.assert_not_called()

    def test_unfinished_rollout_without_recovery_admin_is_awaited(self):
        self.secret['data'] = {'password': b64('app-password')}
        self.created = 'app-password'
        self.stamp, self.rolled = 'done@2', False
        r.bootstrap(self.config, self.kube)
        self.assertEqual((self.rolls, self.waited), ([], [True]))

    def test_finished_bootstrap_needs_nothing(self):
        self.secret['data'] = {'password': b64('app-password')}
        self.created = 'app-password'
        self.stamp = 'done@2'
        r.bootstrap(self.config, self.kube)
        self.assertEqual((self.rolls, self.waited), ([], []))

    def test_refused_password_is_replaced(self):
        self.secret['data'] = {'password': b64('revoked')}
        seen = []
        original = r.reconcile_account.side_effect
        def reconcile_account(config, account, kube, stalwart):
            seen.append(dict(kube.get_secret('mail', 'mail-admin-account')['data']))
            original(config, account, kube, stalwart)
        r.reconcile_account.side_effect = reconcile_account
        r.bootstrap(self.config, self.kube)
        # reconcile_account sees no password, so it revokes the recorded credential and creates one.
        self.assertNotIn('password', seen[0])
        self.assertEqual(self.secret['data'], {'password': b64('app-password')})

    def test_refused_new_password_keeps_recovery_admin_for_the_retry(self):
        r.login_accepted.side_effect = lambda url, user, password, **_: user != 'chart-admin@stalwart.internal' and self.running_recovery == f'{user}:{password}'
        with self.assertRaises(r.Failure):
            r.bootstrap(self.config, self.kube)
        self.assertIn(r.RECOVERY_KEY, self.secret['data'])
        self.assertEqual(self.rolls, ['recovery'])

    def test_recovery_admin_refused_after_restart_fails(self):
        r.roll.side_effect = lambda config, kube, stamp: self.rolls.append(stamp)
        with self.assertRaises(r.Failure):
            r.bootstrap(self.config, self.kube)
        r.Stalwart.assert_not_called()

    def test_recovery_admin_still_accepted_fails(self):
        r.roll.side_effect = lambda config, kube, stamp: (self.rolls.append(stamp), setattr(self, 'running_recovery', self.running_recovery or base64.b64decode(self.secret['data'][r.RECOVERY_KEY]).decode()))
        with self.assertRaises(r.Failure):
            r.bootstrap(self.config, self.kube)

    def test_regular_run_publishes_client_passwords_without_smtp_check(self):
        client = {'id': 'admin-connector', 'name': 'chart-admin', 'address': 'chart-admin@stalwart.internal',
                  'appPassword': {'allowedIps': ['127.0.0.1', '::1'], 'permissions': {'@type': 'Inherit'}},
                  'secret': {'create': True, 'name': 'connector', 'namespace': 'mail', 'keys': ['password']}}
        self.config['adminAccount']['clients'] = [client]
        self.config['accounts'] = []
        calls = []
        r.reconcile_account.side_effect = lambda config, account, kube, stalwart: calls.append((config['smtpCheck'], account['id']))
        with patch.object(r, 'Kubernetes', return_value=self.kube), \
                patch.object(r, 'restart'), patch.object(r.sys, 'argv', ['reconcile.py']), \
                patch.dict(os.environ, {'STALWART_USER': 'chart-admin@stalwart.internal', 'STALWART_PASSWORD': 'x', 'CONFIG_FILE': '/dev/null'}), \
                patch.object(r.json, 'load', return_value=self.config), patch('builtins.open'):
            with self.assertRaises(SystemExit) as exit:
                r.main()
        self.assertEqual(exit.exception.code, 0)
        self.assertEqual(calls, [(None, 'admin-connector')])


if __name__ == '__main__':
    unittest.main()
