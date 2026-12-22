"""Configuration lifecycle tests using private settings and a fake Secret Service."""

from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from dbus.exceptions import DBusException
from openvpn3_indicator.application import APPLICATION_NAME, APPLICATION_SYSTEM_TAG, Application
from openvpn3_indicator.credential_store import CredentialStore


class ImportTest(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'work.ovpn'
        self.path.write_text('client\n')
        self.app = Mock(manager_version=22, invalid_sessions=False)
        self.create = self.app.config_manager.Import
        self.config = self.create.return_value

    def import_profile(self):
        Application.on_config_import(self.app, 'Work', str(self.path))

    def test_persistent_import_uses_supported_backend_features(self):
        for version in (20, 21, 22):
            with self.subTest(version=version):
                self.app.reset_mock()
                self.app.manager_version = version
                self.app.invalid_sessions = False
                self.import_profile()
                kwargs = {'system_tag': APPLICATION_SYSTEM_TAG} if version >= 21 else {}
                self.create.assert_called_once_with('Work', 'client\n', single_use=False, persistent=True, **kwargs)
                self.assertEqual(self.config.Validate.call_count, int(version >= 22))
                self.config.Remove.assert_not_called()
                self.app.error.assert_not_called()
                self.assertTrue(self.app.invalid_sessions)

    def test_missing_file_is_reported_before_calling_backend(self):
        self.path.unlink()
        self.import_profile()
        self.create.assert_not_called()
        self.app.error.assert_called_once()
        self.assertTrue(self.app.error.call_args.kwargs['dialog'])
        self.assertIn(str(self.path), self.app.error.call_args.kwargs['msg'])

    def test_rejected_import_shows_backend_reason_without_touching_other_profiles(self):
        self.create.side_effect = DBusException('GDBus.Error:net.openvpn.Error: unsupported option')
        self.import_profile()
        self.app.error.assert_called_once()
        message = self.app.error.call_args.kwargs['msg']
        self.assertIn('unsupported option', message)
        self.assertNotIn('GDBus.Error', message)
        self.config.Validate.assert_not_called()
        self.config.Remove.assert_not_called()
        self.assertFalse(self.app.invalid_sessions)

    def test_failed_validation_removes_the_new_profile(self):
        self.config.Validate.side_effect = DBusException('invalid remote')
        self.import_profile()
        self.app.error.assert_called_once()
        self.assertIn('invalid remote', self.app.error.call_args.kwargs['msg'])
        self.config.Remove.assert_called_once_with()
        self.assertFalse(self.app.invalid_sessions)


class RemovalTest(TestCase):
    def setUp(self):
        self.settings = {'startup-action': 'STARTID:/work', 'most-recent-configuration-id': '/work'}
        self.profile = Mock()
        self.app = app = Mock(
            configs={'/work': self.profile, '/other': Mock()}, invalid_sessions=False,
            unique_config_ids={'Work:EU': '/work', 'Other': '/other'},
            startup_config_id='/work', startup_config_name=None,
        )
        app.settings.get_string.side_effect = self.settings.__getitem__
        app.settings.reset.side_effect = self.settings.pop
        app.forget_config = lambda config_id: Application.forget_config(app, config_id)
        app.store_clear_credentials = partial(Application.store_clear_credentials, app)

        # Exercise CredentialStore's real application, configuration and field filters.
        self.items = []
        app.credential_store = CredentialStore()
        self.collection = collection = Mock()
        collection.is_locked.return_value = False
        collection.search_items.side_effect = self.search
        service = patch('openvpn3_indicator.credential_store.secretstorage')
        service.start().get_default_collection.return_value = collection
        self.addCleanup(service.stop)
        self.username = self.secret('/work', 'Username')
        self.password = self.secret('/work', 'Password')
        self.other = self.secret('/other', 'Password')
        self.foreign = self.secret('/work', 'Password', application='another-app')

    def secret(self, profile, key, application=APPLICATION_NAME):
        item = Mock()
        item.get_attributes.return_value = dict(application=application, config=profile, key=key)
        item.delete.side_effect = lambda: self.items.remove(item)
        self.items.append(item)
        return item

    def search(self, attrs):
        return [item for item in self.items if attrs.items() <= item.get_attributes().items()]

    def request_removal(self):
        with patch('openvpn3_indicator.application.construct_configuration_remove_dialog') as dialog:
            Application.action_config_remove(self.app, None, '/work')
        return dialog.call_args.kwargs['on_remove']

    def remove_profile(self):
        confirm = self.request_removal()
        confirm()

    def test_confirmed_removal_forgets_only_matching_profile(self):
        confirm = self.request_removal()
        self.profile.Remove.assert_not_called()
        self.assertEqual(len(self.items), 4)
        self.assertEqual(len(self.settings), 2)
        confirm()
        self.profile.Remove.assert_called_once_with()
        self.assertTrue(self.app.invalid_sessions)
        self.assertEqual(self.items, [self.other, self.foreign])
        self.assertEqual(self.settings, {})
        self.assertIsNone(self.app.startup_config_id)

    def test_backend_failure_preserves_credentials_and_settings(self):
        self.profile.Remove.side_effect = DBusException('denied')
        self.remove_profile()
        self.app.warning.assert_called_once()
        self.assertTrue(self.app.warning.call_args.kwargs['notify'])
        self.app.settings.reset.assert_not_called()
        self.assertEqual(self.app.startup_config_id, '/work')
        self.assertEqual(len(self.items), 4)

    def test_removed_while_dialog_was_open(self):
        confirm = self.request_removal()
        del self.app.configs['/work']
        confirm()
        self.profile.Remove.assert_not_called()
        self.app.settings.reset.assert_not_called()
        self.assertEqual(len(self.items), 4)

    def test_preserve_other_startup_target_and_pending_request(self):
        self.settings['startup-action'] = 'STARTID:/other'
        self.app.startup_config_id = '/other'
        self.remove_profile()
        self.assertEqual(self.settings, {'startup-action': 'STARTID:/other'})
        self.assertEqual(self.app.startup_config_id, '/other')

    def test_restart_policy_survives_removal_of_last_profile(self):
        self.settings['startup-action'] = 'RESTART'
        self.remove_profile()
        self.assertEqual(self.settings, {'startup-action': 'RESTART'})
        self.assertIsNone(self.app.startup_config_id)

    def test_unique_legacy_name_with_colon(self):
        self.settings.update({'startup-action': 'STARTNAME:Work:EU', 'most-recent-configuration-id': '/other'})
        self.app.startup_config_id = None
        self.app.startup_config_name = 'Work:EU'
        self.remove_profile()
        self.assertEqual(self.settings, {'most-recent-configuration-id': '/other'})
        self.assertIsNone(self.app.startup_config_name)

    def test_ambiguous_legacy_name_is_not_assumed_to_match(self):
        self.settings['startup-action'] = 'STARTNAME:Work'
        self.app.unique_config_ids = {}
        self.remove_profile()
        self.assertEqual(self.settings, {'startup-action': 'STARTNAME:Work'})

    def test_selective_credential_removal_preserves_other_fields(self):
        self.app.store_clear_credentials('/work', {'Password'})
        self.assertEqual(self.items, [self.username, self.other, self.foreign])

    def test_removal_completes_when_keyring_is_unavailable(self):
        self.collection.is_locked.return_value = True
        self.collection.unlock.side_effect = RuntimeError('unavailable')
        with self.assertLogs(level='ERROR'):
            self.remove_profile()
        self.profile.Remove.assert_called_once_with()
        self.assertEqual(self.settings, {})
        self.assertTrue(self.app.invalid_sessions)
        self.assertEqual(len(self.items), 4)

    def test_credential_read_and_write_are_scoped_to_the_profile(self):
        self.username.get_secret.return_value = 'Łukasz'.encode()
        self.password.get_secret.return_value = b'fixture'
        with self.assertLogs(level='INFO') as logs:
            fields = Application.store_get_credentials(self.app, '/work')
            self.assertEqual(fields, {'Username': 'Łukasz', 'Password': 'fixture'})
            Application.store_set_credentials(self.app, '/work', {'Password': 'updated-ą'})
        self.other.get_secret.assert_not_called()
        self.foreign.get_secret.assert_not_called()
        self.collection.create_item.assert_called_once()
        _, attributes, data = self.collection.create_item.call_args.args
        self.assertEqual(attributes, dict(application=APPLICATION_NAME, config='/work', key='Password'))
        self.assertEqual(data, 'updated-ą'.encode())
        self.assertTrue(self.collection.create_item.call_args.kwargs['replace'])
        self.assertNotIn('updated-ą', str(logs.output))
        self.assertNotIn('fixture', str(logs.output))
