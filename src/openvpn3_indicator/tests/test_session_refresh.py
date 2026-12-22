#!/usr/bin/env python3

import unittest
from functools import partial
from unittest.mock import Mock, patch

from dbus.exceptions import DBusException
from gi.repository import GLib
from openvpn3 import ClientAttentionGroup, ClientAttentionType, StatusMajor, StatusMinor
from openvpn3_indicator.application import APPLICATION_TITLE, Application, CredentialsUserInput


AUTH_URL = 'https://vpn.example/auth'
WEB_AUTH = {
    'major': StatusMajor.SESSION,
    'minor': StatusMinor.SESS_AUTH_URL,
    'message': AUTH_URL,
}


def make_config(path, name='Work', timestamp=0):
    config = Mock()
    config.GetPath.return_value = path
    config.GetConfigName.return_value = name
    config.GetProperty.return_value = timestamp
    return config


def make_session(path):
    session = Mock()
    session.GetPath.return_value = path
    session.GetProperty.return_value = '/profile'
    session.GetStatus.return_value = {
        'major': StatusMajor.CONNECTION,
        'minor': StatusMinor.CONN_CONNECTED,
        'message': '',
    }
    return session


class SessionTestCase(unittest.TestCase):
    def setUp(self):
        self.app = Mock(
            sessions={}, session_statuses={}, session_dialogs={}, sessions_connected=set(),
            session_subscriptions={},
            configs={}, config_labels={}, unique_config_ids={}, config_sessions={}, session_configs={},
            invalid_ui=False, invalid_sessions=True, last_invalid=0, failed_authentications=set(),
            startup_config_id=None, startup_config_name=None,
        )
        self.app.refresh_sessions = partial(Application.refresh_sessions, self.app)
        self.app.on_session_event = partial(Application.on_session_event, self.app)
        self.sessions = self.app.session_manager.FetchAvailableSessions
        self.configs = self.app.config_manager.FetchAvailableConfigs
        self.session = make_session('/live')
        self.sessions.return_value = [self.session]
        self.config = make_config('/profile', timestamp=200)
        self.configs.return_value = [self.config]

    def refresh(self):
        self.app.invalid_sessions = True
        self.app.refresh_sessions()


class SessionRefreshTest(SessionTestCase):
    def test_failed_listing_preserves_state_but_empty_listing_removes_sessions(self):
        self.refresh()
        dialog = Mock()
        self.app.session_dialogs['/live'] = dialog
        self.app.sessions_connected.add('/live')
        self.sessions.side_effect = RuntimeError('manager unavailable')
        self.refresh()
        self.assertTrue(self.app.invalid_sessions)
        self.assertIs(self.app.sessions['/live'], self.session)
        self.session.StatusChangeCallback.assert_called_once()
        dialog.destroy.assert_not_called()

        self.sessions.side_effect = None
        self.sessions.return_value = []
        self.configs.side_effect = DBusException('unavailable')
        self.refresh()
        self.assertEqual(self.app.sessions, {})
        self.assertEqual(self.app.sessions_connected, set())
        self.assertEqual(self.app.session_statuses, {})
        self.assertEqual(self.app.config_sessions, {'/profile': []})
        self.session.StatusChangeCallback.assert_called_with(None)
        dialog.destroy.assert_called_once_with()
        self.assertEqual(self.app.session_dialogs, {})

    def test_configuration_failure_keeps_profiles_and_updates_sessions(self):
        self.refresh()
        self.configs.side_effect = DBusException('unavailable')
        new = make_session('/new')
        new.GetStatus.return_value = WEB_AUTH
        self.sessions.return_value = [new]
        self.refresh()
        self.assertTrue(self.app.invalid_sessions)
        self.assertEqual(self.app.config_labels, {'/profile': 'Work'})
        self.assertEqual(self.app.sessions, {'/new': new})
        self.app.action_auth_url.assert_called_once_with(None, '/new', AUTH_URL)
        self.configs.side_effect = None
        self.app.refresh_sessions()
        self.assertFalse(self.app.invalid_sessions)
        self.app.action_auth_url.assert_called_once()

    def test_existing_tray_item_gets_its_name_when_profiles_recover(self):
        self.app.indicators = {}
        self.app.notifiers = {}
        self.app.get_config_name = partial(Application.get_config_name, self.app)
        self.app.get_session_name = partial(Application.get_session_name, self.app)
        self.configs.side_effect = [RuntimeError('unavailable'), [self.config]]
        self.refresh()
        Application.refresh_ui(self.app)
        indicator = self.app.indicators['/live']
        self.app.refresh_sessions()
        Application.refresh_ui(self.app)
        self.assertIs(self.app.indicators['/live'], indicator)
        self.assertEqual(indicator.title, f'{APPLICATION_TITLE}: Work')
        self.assertEqual(self.app.notifiers['/live'].title, indicator.title)

    def test_failed_path_read_keeps_session_visible_until_retry(self):
        self.session.GetProperty.side_effect = [DBusException('unavailable'), '/profile']
        self.session.GetStatus.return_value = WEB_AUTH
        self.refresh()
        self.assertTrue(self.app.invalid_sessions)
        self.assertIn('/live', self.app.sessions)
        self.assertEqual(self.app.session_configs, {})
        self.assertEqual(self.app.config_sessions, {'/profile': []})
        self.app.refresh_sessions()
        self.assertFalse(self.app.invalid_sessions)
        self.assertEqual(self.app.session_configs, {'/live': '/profile'})
        self.app.action_auth_url.assert_called_once_with(None, '/live', AUTH_URL)
        self.session.StatusChangeCallback.assert_called_once()

    def test_failed_disconnect_renews_only_the_failed_proxy(self):
        other = make_session('/other')
        self.sessions.return_value = [self.session, other]
        self.refresh()
        self.session.Disconnect.side_effect = DBusException('method failed')
        self.session.GetStatus.side_effect = RuntimeError('object unavailable')
        Application.action_session_disconnect(self.app, None, '/live')
        self.assertTrue(self.app.invalid_sessions)
        self.app.warning.assert_called_once()
        self.assertTrue(self.app.warning.call_args.kwargs['notify'])
        self.session.StatusChangeCallback.assert_called_with(None)
        replacement = make_session('/live')
        self.sessions.return_value = [replacement, other]
        self.app.refresh_sessions()
        self.assertFalse(self.app.invalid_sessions)
        self.assertIs(self.app.sessions['/live'], replacement)
        replacement.GetStatus.assert_called_once_with()
        replacement.GetProperty.assert_called_once_with('config_path')
        replacement.StatusChangeCallback.assert_called_once()
        replacement.Disconnect.assert_not_called()
        other.StatusChangeCallback.assert_called_once()

    def test_failed_disconnect_accepts_a_later_empty_listing(self):
        self.refresh()
        self.session.Disconnect.side_effect = RuntimeError('object unavailable')
        Application.action_session_disconnect(self.app, None, '/live')
        self.sessions.return_value = []
        self.app.refresh_sessions()
        self.assertEqual(self.app.sessions, {})
        self.assertEqual(self.app.session_subscriptions, {})
        self.session.Disconnect.assert_called_once_with()
        self.assertEqual(self.session.StatusChangeCallback.call_count, 2)

    def test_replaced_proxy_cannot_inherit_a_cached_profile(self):
        self.refresh()
        Application.on_session_manager_owner_changed(self.app, ':1.42')
        replacement = make_session('/live')
        replacement.GetProperty.side_effect = RuntimeError('unavailable')
        self.sessions.return_value = [replacement]
        self.app.refresh_sessions()
        self.assertTrue(self.app.invalid_sessions)
        self.assertEqual(self.app.session_configs, {})
        self.assertEqual(self.app.config_sessions, {'/profile': []})

    def test_multiple_sessions_can_use_one_profile(self):
        self.sessions.return_value = [self.session, make_session('/second')]
        self.refresh()
        self.assertEqual(self.app.config_sessions, {'/profile': ['/live', '/second']})
        self.sessions.return_value = [self.session]
        self.refresh()
        self.assertEqual(self.app.config_sessions, {'/profile': ['/live']})
        self.assertEqual(self.app.session_configs, {'/live': '/profile'})

    def test_vanished_session_does_not_hide_others(self):
        gone = make_session('/gone')
        gone.GetStatus.side_effect = DBusException('gone', name='org.freedesktop.DBus.Error.UnknownObject')
        self.sessions.return_value = [gone, self.session]
        self.refresh()
        self.assertEqual(self.app.sessions, {'/live': self.session})
        self.assertEqual(self.app.config_sessions, {'/profile': ['/live']})
        self.assertTrue(self.app.invalid_sessions)

    def test_transient_status_failure_keeps_previous_status(self):
        self.refresh()
        self.session.GetStatus.side_effect = DBusException('unavailable')
        with self.assertLogs(level='WARNING'):
            self.refresh()
        self.assertEqual(self.app.session_statuses['/live']['minor'], StatusMinor.CONN_CONNECTED)
        self.assertTrue(self.app.invalid_sessions)
        self.session.StatusChangeCallback.assert_called_once()

    def test_first_status_delivered_once_after_retry(self):
        self.session.GetStatus.side_effect = [DBusException('unavailable'), WEB_AUTH, WEB_AUTH]
        with self.assertLogs(level='WARNING'):
            self.refresh()
        self.assertIn('/live', self.app.sessions)
        self.assertTrue(self.app.invalid_sessions)
        self.app.notify_session_change.assert_not_called()
        self.app.refresh_sessions()
        self.assertFalse(self.app.invalid_sessions)
        self.refresh()
        self.app.action_auth_url.assert_called_once_with(None, '/live', AUTH_URL)
        self.session.StatusChangeCallback.assert_called_once()

    def test_signal_before_retry_satisfies_initial_status(self):
        self.session.GetStatus.side_effect = [RuntimeError('unavailable'), WEB_AUTH]
        with self.assertLogs(level='WARNING'):
            self.refresh()
        callback = self.session.StatusChangeCallback.call_args.args[0]
        callback(StatusMajor.SESSION, StatusMinor.SESS_AUTH_URL, AUTH_URL)
        self.app.refresh_sessions()
        self.app.action_auth_url.assert_called_once_with(None, '/live', AUTH_URL)

    def test_unset_is_not_a_valid_initial_status(self):
        unknown = {'major': StatusMajor.UNSET, 'minor': StatusMinor.UNSET, 'message': ''}
        self.session.GetStatus.side_effect = [unknown, WEB_AUTH]
        self.refresh()
        self.app.notify_session_change.assert_not_called()
        self.assertTrue(self.app.invalid_sessions)
        self.app.refresh_sessions()
        self.app.action_auth_url.assert_called_once_with(None, '/live', AUTH_URL)

    def test_manager_restart_renews_subscription_without_replaying_web_auth(self):
        self.session.GetStatus.return_value = WEB_AUTH
        self.refresh()
        Application.on_session_manager_owner_changed(self.app, '')
        self.session.StatusChangeCallback.assert_called_once()

        replacement = make_session('/live')
        replacement.GetStatus.return_value = WEB_AUTH
        self.sessions.return_value = [replacement]
        Application.on_session_manager_owner_changed(self.app, ':1.42')
        self.session.StatusChangeCallback.assert_called_with(None)
        self.assertTrue(self.app.invalid_sessions)
        self.app.refresh_sessions()
        self.refresh()
        self.assertIs(self.app.sessions['/live'], replacement)
        replacement.StatusChangeCallback.assert_called_once()
        self.app.action_auth_url.assert_called_once_with(None, '/live', AUTH_URL)

    def test_failed_subscription_is_cleaned_up_and_retried_without_replay(self):
        self.session.StatusChangeCallback.side_effect = [DBusException('log unavailable'), None, None]
        self.session.GetStatus.return_value = WEB_AUTH
        with self.assertLogs(level='WARNING'):
            self.refresh()
        self.assertTrue(self.app.invalid_sessions)
        self.session.StatusChangeCallback.assert_called_with(None)
        callback = self.session.StatusChangeCallback.call_args_list[0].args[0]
        self.app.dbus.remove_signal_receiver.assert_called_once_with(
            callback, signal_name='StatusChange', dbus_interface='net.openvpn.v3.backends',
            bus_name='net.openvpn.v3.log', path='/live',
        )
        self.app.refresh_sessions()
        self.assertFalse(self.app.invalid_sessions)
        self.refresh()
        self.assertEqual(self.session.StatusChangeCallback.call_count, 3)
        self.app.action_auth_url.assert_called_once_with(None, '/live', AUTH_URL)

    def test_poll_delivers_status_change_missed_during_subscription_failure(self):
        self.session.StatusChangeCallback.side_effect = [RuntimeError('unavailable'), None, None]
        with self.assertLogs(level='WARNING'):
            self.refresh()
        self.session.GetStatus.return_value = WEB_AUTH
        self.app.refresh_sessions()
        self.app.action_auth_url.assert_called_once_with(None, '/live', AUTH_URL)

    def test_manager_restart_catches_changed_auth_url_once(self):
        self.session.GetStatus.return_value = WEB_AUTH
        self.refresh()
        self.app.action_auth_url.reset_mock()
        replacement = make_session('/live')
        new_url = 'https://vpn.example/second'
        replacement.GetStatus.return_value = dict(WEB_AUTH, message=new_url)
        self.sessions.return_value = [replacement]
        Application.on_session_manager_owner_changed(self.app, ':1.23')
        self.app.refresh_sessions()
        self.refresh()
        self.app.action_auth_url.assert_called_once_with(None, '/live', new_url)

    @patch('openvpn3_indicator.application.time')
    def test_periodic_poll_catches_pause_without_repeating_actions(self, clock):
        clock.monotonic.return_value = 100
        Application.refresh_scheduled_state(self.app)
        self.session.GetStatus.return_value = dict(
            major=StatusMajor.CONNECTION, minor=StatusMinor.CONN_PAUSED, message='')
        clock.monotonic.return_value = 129
        Application.refresh_scheduled_state(self.app)
        self.sessions.assert_called_once()
        self.app.refresh_ui.reset_mock()
        clock.monotonic.return_value = 131
        Application.refresh_scheduled_state(self.app)
        self.app.refresh_ui.assert_called_once_with()
        self.assertEqual(self.app.session_statuses['/live']['minor'], StatusMinor.CONN_PAUSED)
        self.assertEqual(self.sessions.call_count, 2)
        self.session.Pause.assert_not_called()
        self.session.Connect.assert_not_called()
        self.session.StatusChangeCallback.assert_called_once()

    def test_refresh_timer_retries_on_same_source_until_shutdown(self):
        loop = GLib.MainLoop()
        ticks = []
        self.app.invalid_sessions = False

        def refresh():
            ticks.append((GLib.main_current_source().get_id(), self.app.invalid_sessions, self.app.invalid_ui))
            if len(ticks) == 1:
                raise RuntimeError('transient refresh failure')
            loop.quit()

        self.app.refresh_scheduled_state.side_effect = refresh
        self.app.on_schedule = partial(Application.on_schedule, self.app)
        source = self.app.schedule_source = GLib.timeout_add(10, self.app.on_schedule)
        guard = GLib.timeout_add(2000, loop.quit)
        try:
            loop.run()
            self.assertEqual(ticks, [(source, False, False), (source, True, True)])
            self.app.warning.assert_called_once()
            self.assertTrue(self.app.warning.call_args.kwargs['exc_info'])
            self.assertIsNotNone(loop.get_context().find_source_by_id(source))
            Application.on_shutdown(self.app, self.app)
            self.assertIsNone(self.app.schedule_source)
            self.assertIsNone(loop.get_context().find_source_by_id(source))
        finally:
            for source_id in (source, guard):
                if loop.get_context().find_source_by_id(source_id) is not None:
                    GLib.source_remove(source_id)


class StartupProfilesTest(SessionTestCase):
    def duplicate_profiles(self):
        other = make_config('/second', timestamp=100)
        self.configs.return_value = [other, self.config]
        self.sessions.return_value = []
        return other

    def test_duplicate_labels_follow_import_time_across_refreshes(self):
        other = self.duplicate_profiles()
        expected = [('/second', 'Work (1)'), ('/profile', 'Work (2)')]
        for profiles in ([other, self.config], [self.config, other]):
            self.configs.return_value = profiles
            self.refresh()
            self.assertEqual(list(self.app.config_labels.items()), expected)
            self.assertNotIn('Work', self.app.unique_config_ids)
        self.config.GetProperty.assert_called_with('import_timestamp')
        other.GetProperty.assert_called_with('import_timestamp')

    def test_same_second_imports_use_path_order(self):
        other = self.duplicate_profiles()
        other.GetProperty.return_value = self.config.GetProperty.return_value
        self.refresh()
        self.assertEqual(list(self.app.config_labels), ['/profile', '/second'])

    def test_unknown_import_times_sort_first(self):
        other = self.duplicate_profiles()
        self.config.GetProperty.side_effect = DBusException('unavailable')
        other.GetProperty.return_value = 0
        self.refresh()
        expected = [('/profile', 'Work (1)'), ('/second', 'Work (2)')]
        self.assertEqual(list(self.app.config_labels.items()), expected)
        self.configs.return_value.insert(0, make_config('/new', timestamp=300))
        self.refresh()
        self.assertFalse(self.app.invalid_sessions)
        self.assertEqual(list(self.app.config_labels.items()), expected + [('/new', 'Work (3)')])

    def test_unique_names_do_not_require_import_times(self):
        self.refresh()
        self.config.GetProperty.assert_not_called()

    def test_generated_labels_do_not_shadow_real_names(self):
        other = self.duplicate_profiles()
        literal = make_config('/literal', 'Work (1)')
        self.configs.return_value = [self.config, other, literal]
        self.refresh()
        self.assertEqual(self.app.config_labels['/literal'], 'Work (1)')
        self.assertEqual(len(set(self.app.config_labels.values())), 3)
        self.assertEqual(self.app.unique_config_ids, {'Work (1)': '/literal'})

    def test_startup_by_id_survives_rename(self):
        other = self.duplicate_profiles()
        self.app.startup_config_id = '/second'
        other.GetConfigName.return_value = 'Renamed'
        Application.refresh_scheduled_state(self.app)
        self.app.action_config_connect.assert_called_once_with(None, '/second')

    def test_ambiguous_startup_name_is_skipped_once(self):
        self.duplicate_profiles()
        self.app.startup_config_name = 'Work'
        Application.refresh_scheduled_state(self.app)
        self.app.warning.assert_called_once()
        self.assertIsNone(self.app.startup_config_name)
        self.configs.return_value = [self.config]
        self.app.invalid_sessions = True
        Application.refresh_scheduled_state(self.app)
        self.app.action_config_connect.assert_not_called()

    def test_legacy_startup_name_is_read_in_full(self):
        app = Mock(clear_secret_storage=False)
        app.settings.get_string.return_value = 'STARTNAME:Work:EU\nBackup'
        with patch.multiple(
            'openvpn3_indicator.application',
            dbus=Mock(), openvpn3=Mock(), DBusGMainLoop=Mock(), GLib=Mock(),
            MultiIndicator=Mock(), MultiNotifier=Mock(), CredentialStore=Mock(),
        ):
            Application.on_startup(app, None)
        self.assertEqual(app.startup_config_name, 'Work:EU\nBackup')

    def test_unique_legacy_name_still_starts(self):
        self.sessions.return_value = []
        self.app.startup_config_name = 'Work'
        Application.refresh_scheduled_state(self.app)
        self.app.action_config_connect.assert_called_once_with(None, '/profile')

    def test_startup_does_not_duplicate_a_live_session(self):
        self.app.startup_config_id = '/profile'
        Application.refresh_scheduled_state(self.app)
        self.app.action_config_connect.assert_not_called()
        self.app.warning.assert_not_called()

    @patch('openvpn3_indicator.application.Gtk')
    def test_startup_entries_save_ids_and_mark_the_selected_profile(self, gtk):
        self.duplicate_profiles()
        self.refresh()
        self.app.settings.get_string.return_value = 'STARTID:/second'
        gtk.MenuItem.new_with_label.side_effect = lambda text: Mock(label=text)
        menu = Application.construct_menu_settings_startup(self.app)
        items = [args.args[0] for args in menu.append.call_args_list]
        self.assertEqual([item.label for item in items[2:]], ['Start Work (1) ✓', 'Start Work (2)'])
        for item, path in zip(items[2:], ('/second', '/profile')):
            item.connect.assert_called_once_with('activate', self.app.action_settings_startup, f'STARTID:{path}')

    @patch('openvpn3_indicator.application.GLib.timeout_add')
    def test_startup_waits_for_discovery(self, timeout):
        self.app.startup_config_id = '/profile'
        self.sessions.return_value = []
        self.configs.side_effect = [RuntimeError('unavailable'), [self.config]]
        Application.refresh_scheduled_state(self.app)
        self.app.action_config_connect.assert_not_called()
        self.assertEqual(self.app.startup_config_id, '/profile')
        Application.refresh_scheduled_state(self.app)
        self.app.action_config_connect.assert_called_once_with(None, '/profile')
        self.assertIsNone(self.app.startup_config_id)
        timeout.assert_not_called()

    def test_removed_startup_profile_is_skipped(self):
        self.app.startup_config_id = '/removed'
        Application.refresh_scheduled_state(self.app)
        self.app.action_config_connect.assert_not_called()
        self.assertIsNone(self.app.startup_config_id)


class CredentialsTest(SessionTestCase):
    def waiting_for_password(self, *, with_username=False, saved=None, group=ClientAttentionGroup.USER_PASSWORD):
        self.app.sessions['/live'] = self.session
        self.app.store_get_credentials.return_value = saved or {}
        self.app.can_store_input_slot = partial(Application.can_store_input_slot, self.app)
        self.session.GetStatus.return_value = {
            'major': StatusMajor.CONNECTION, 'minor': StatusMinor.CFG_REQUIRE_USER, 'message': ''}
        request = (ClientAttentionType.CREDENTIALS, group)
        self.session.UserInputQueueGetTypeGroup.return_value = [request]
        self.session.UserInputQueueCheck.return_value = [0, 1] if with_username else [1]
        self.slot = self.session.UserInputQueueFetch.return_value
        self.slot.GetTypeGroup.return_value = request
        self.slot.GetLabel.return_value = 'Password'
        self.slot.GetInputMask.return_value = True
        if with_username:
            self.username = Mock()
            self.username.GetTypeGroup.return_value = request
            self.username.GetLabel.return_value = 'Username'
            self.username.GetInputMask.return_value = False
            slots = [self.username, self.slot]
            self.session.UserInputQueueFetch.side_effect = lambda kind, group, slot_id: slots[slot_id]
        self.inputs = [CredentialsUserInput('Password', True, 'test', True)]
        self.app.on_session_credentials = partial(Application.on_session_credentials, self.app)
        self.app.action_get_credentials = partial(Application.action_get_credentials, self.app)
        self.app.action_get_credentials(None, '/live')

    @patch('openvpn3_indicator.application.construct_credentials_dialog')
    def test_equal_names_use_only_the_starting_profile(self, dialog):
        other = make_config('/other', timestamp=100)
        self.configs.return_value = [self.config, other]
        self.refresh()
        self.assertEqual(self.app.config_sessions, {'/profile': ['/live'], '/other': []})
        self.assertEqual(self.app.session_configs, {'/live': '/profile'})
        self.app.session_manager.LookupConfigName.assert_not_called()
        self.waiting_for_password()
        self.app.store_get_credentials.assert_called_once_with('/profile')
        dialog.call_args.kwargs['on_connect'](self.inputs, True)
        self.app.store_set_credentials.assert_called_once_with('/profile', {'Password': 'test'})
        self.configs.return_value = [other, self.config]
        self.refresh()
        self.session.GetProperty.assert_called_once_with('config_path')
        self.assertEqual(self.app.session_configs, {'/live': '/profile'})

    @patch('openvpn3_indicator.application.construct_credentials_dialog')
    def test_reimport_does_not_inherit_the_original_session(self, dialog):
        self.refresh()
        replacement = make_config('/replacement')
        self.configs.return_value = [replacement]
        self.refresh()
        self.assertIn('/live', self.app.sessions)
        self.assertEqual(self.app.config_sessions, {'/replacement': []})
        self.assertEqual(self.app.session_configs, {})
        self.waiting_for_password()
        dialog.call_args.kwargs['on_connect'](self.inputs, True)
        self.slot.ProvideInput.assert_called_once_with('test')
        self.app.store_get_credentials.assert_not_called()
        self.app.store_set_credentials.assert_not_called()
        self.app.on_session_event('/live', StatusMajor.CONNECTION, StatusMinor.CONN_AUTH_FAILED, '')
        self.app.action_config_connect.assert_not_called()

    @patch('openvpn3_indicator.application.construct_credentials_dialog')
    def test_saved_credentials_connect_once_without_resaving(self, dialog):
        self.app.session_configs['/live'] = '/profile'
        self.waiting_for_password(with_username=True, saved={'Username': 'user', 'Password': 'fixture'})
        dialog.assert_not_called()
        self.username.ProvideInput.assert_called_once_with('user')
        self.slot.ProvideInput.assert_called_once_with('fixture')
        self.session.Ready.assert_called_once_with()
        self.app.on_session_event('/live', StatusMajor.CONNECTION, StatusMinor.CFG_OK, '')
        self.session.Connect.assert_called_once_with()
        self.app.store_set_credentials.assert_not_called()
        self.app.store_clear_credentials.assert_not_called()

    @patch('openvpn3_indicator.application.construct_credentials_dialog')
    def test_rejected_credentials_require_confirmation_until_connected(self, dialog):
        self.app.session_configs['/live'] = '/profile'
        self.app.failed_authentications.add('/profile')
        self.waiting_for_password(saved={'Password': 'rejected'})
        dialog.assert_called_once()
        self.slot.ProvideInput.assert_not_called()
        self.session.Connect.assert_not_called()
        self.app.on_session_event('/live', StatusMajor.CONNECTION, StatusMinor.CONN_CONNECTED, '')
        self.assertNotIn('/profile', self.app.failed_authentications)

    @patch('openvpn3_indicator.application.construct_credentials_dialog')
    def test_challenge_with_password_label_never_reuses_or_saves_secret(self, dialog):
        self.app.session_configs['/live'] = '/profile'
        self.waiting_for_password(group=ClientAttentionGroup.CHALLENGE_DYNAMIC, saved={'Password': 'saved'})
        field, = dialog.call_args.args[1]
        self.assertIsNone(field.value)
        self.assertFalse(field.can_store)
        self.slot.ProvideInput.assert_not_called()
        dialog.call_args.kwargs['on_connect']([field._replace(value='one-time')], True)
        self.slot.ProvideInput.assert_called_once_with('one-time')
        for args in self.app.store_set_credentials.call_args_list:
            self.assertNotIn('Password', args.args[1])

    @patch('openvpn3_indicator.application.construct_credentials_dialog')
    def test_empty_queue_after_cli_input_does_not_connect_or_disconnect(self, dialog):
        self.app.session_configs['/live'] = '/profile'
        self.session.UserInputQueueCheck.side_effect = [[1], []]
        self.waiting_for_password(saved={'Password': 'fixture'})
        dialog.assert_not_called()
        self.slot.ProvideInput.assert_not_called()
        self.session.Ready.assert_not_called()
        self.session.Connect.assert_not_called()
        self.app.action_session_disconnect.assert_not_called()

    @patch('openvpn3_indicator.application.construct_credentials_dialog')
    def test_backend_error_during_submit_preserves_saved_credentials(self, dialog):
        self.app.session_configs['/live'] = '/profile'
        self.app.invalid_sessions = False
        self.waiting_for_password()
        self.session.Connect.side_effect = DBusException('connection failed')
        dialog.call_args.kwargs['on_connect'](self.inputs, False)
        self.assertTrue(self.app.invalid_sessions)
        self.assertNotIn('/live', self.app.sessions_connected)
        self.app.store_set_credentials.assert_not_called()
        self.app.store_clear_credentials.assert_not_called()

    @patch('openvpn3_indicator.application.construct_credentials_dialog')
    def test_submit_without_profile_skips_storage(self, dialog):
        for store in (True, False):
            with self.subTest(store=store):
                self.app.session_configs['/live'] = '/profile'
                self.waiting_for_password()
                self.slot.ProvideInput.reset_mock()
                self.app.session_configs.clear()
                dialog.call_args.kwargs['on_connect'](self.inputs, store)
                self.app.store_set_credentials.assert_not_called()
                self.app.store_clear_credentials.assert_not_called()
                self.slot.ProvideInput.assert_called_once_with('test')

    @patch('openvpn3_indicator.application.construct_credentials_dialog')
    def test_profile_is_resolved_when_credentials_are_submitted(self, dialog):
        self.waiting_for_password()
        self.app.session_configs['/live'] = '/profile'
        dialog.call_args.kwargs['on_connect'](self.inputs, True)
        self.app.store_set_credentials.assert_called_once_with('/profile', {'Password': 'test'})
        self.slot.ProvideInput.assert_called_once_with('test')
        self.session.Connect.assert_called_once_with()

    @patch('openvpn3_indicator.application.construct_credentials_dialog')
    def test_cli_wins_before_status_signal(self, dialog):
        self.waiting_for_password()
        self.app.session_configs['/live'] = '/profile'
        self.session.UserInputQueueCheck.return_value = []
        dialog.call_args.kwargs['on_connect'](self.inputs, True)
        self.slot.ProvideInput.assert_not_called()
        self.session.Connect.assert_not_called()
        self.app.action_session_disconnect.assert_not_called()
        self.app.store_set_credentials.assert_not_called()

    @patch('openvpn3_indicator.application.construct_credentials_dialog')
    def test_gui_finishes_after_cli_supplies_username(self, dialog):
        dialog.side_effect = [Mock(), Mock()]
        self.app.session_configs['/live'] = '/profile'
        self.waiting_for_password(with_username=True)
        self.session.UserInputQueueCheck.return_value = [1]
        self.assertFalse(dialog.call_args.kwargs['remain_active']())
        self.assertEqual([ui.name for ui in dialog.call_args.args[1]], ['Password'])
        dialog.call_args.kwargs['on_connect'](self.inputs, True)
        self.username.ProvideInput.assert_not_called()
        self.slot.ProvideInput.assert_called_once_with('test')
        self.session.Connect.assert_called_once_with()
        self.app.store_set_credentials.assert_called_once_with('/profile', {'Password': 'test'})

    @patch('openvpn3_indicator.application.construct_credentials_dialog')
    def test_new_request_with_same_label_rejects_old_response(self, dialog):
        dialog.side_effect = [Mock(), Mock()]
        self.app.session_configs['/live'] = '/profile'
        self.waiting_for_password()
        self.session.UserInputQueueCheck.return_value = [2]
        dialog.call_args.kwargs['on_connect'](self.inputs, True)
        self.assertEqual(dialog.call_count, 2)
        self.slot.ProvideInput.assert_not_called()
        self.app.store_set_credentials.assert_not_called()
        self.session.Connect.assert_not_called()
        self.app.action_session_disconnect.assert_not_called()

    @patch('openvpn3_indicator.application.construct_credentials_dialog')
    def test_old_dialog_cannot_affect_replacement(self, dialog):
        dialog.side_effect = [Mock(), Mock()]
        self.waiting_for_password()
        old = dialog.call_args.kwargs
        self.app.session_dialogs['/live'].destroy.side_effect = old['on_cancel']
        self.app.action_get_credentials(None, '/live')
        replacement = self.app.session_dialogs['/live']
        old['on_connect'](self.inputs, False)
        old['on_cancel']()
        self.assertFalse(old['remain_active']())
        self.assertIs(self.app.session_dialogs['/live'], replacement)
        self.slot.ProvideInput.assert_not_called()
        self.app.store_clear_credentials.assert_not_called()
        self.app.action_session_disconnect.assert_not_called()
        dialog.call_args.kwargs['on_cancel']()
        self.app.action_session_disconnect.assert_called_once_with(None, '/live')

    @patch('openvpn3_indicator.application.construct_credentials_dialog')
    def test_cli_wins_during_submission(self, dialog):
        self.waiting_for_password()
        self.app.session_configs['/live'] = '/profile'
        self.slot.ProvideInput.side_effect = DBusException('already provided')
        dialog.call_args.kwargs['on_connect'](self.inputs, False)
        self.app.store_clear_credentials.assert_not_called()
        self.session.Connect.assert_not_called()
        self.app.action_session_disconnect.assert_not_called()

    @patch('openvpn3_indicator.application.construct_credentials_dialog')
    def test_unknown_status_does_not_cancel(self, dialog):
        self.waiting_for_password()
        self.session.GetStatus.side_effect = DBusException('unavailable')
        self.assertTrue(dialog.call_args.kwargs['remain_active']())
        dialog.call_args.kwargs['on_cancel']()
        self.app.action_session_disconnect.assert_not_called()

    @patch('openvpn3_indicator.application.construct_credentials_dialog')
    def test_live_status_supersedes_stale_cache(self, dialog):
        self.waiting_for_password()
        self.app.session_statuses['/live'] = self.session.GetStatus.return_value
        self.session.GetStatus.return_value = {
            'major': StatusMajor.CONNECTION, 'minor': StatusMinor.CONN_CONNECTED, 'message': ''}
        dialog.call_args.kwargs['on_cancel']()
        self.app.action_session_disconnect.assert_not_called()

    @patch('openvpn3_indicator.application.construct_credentials_dialog')
    def test_shutdown_disarms_open_dialog(self, dialog):
        self.waiting_for_password()
        self.app.session_dialogs['/live'].destroy.side_effect = dialog.call_args.kwargs['on_cancel']
        self.app.schedule_source = None
        Application.on_shutdown(self.app, self.app)
        self.assertFalse(self.app.session_dialogs)
        self.app.action_session_disconnect.assert_not_called()


if __name__ == '__main__':
    unittest.main()
