#!/usr/bin/env python3

import unittest
from functools import partial
from unittest.mock import Mock, call, patch

from openvpn3 import SessionManagerEventType, StatusMajor, StatusMinor
from openvpn3_indicator.application import Application, FollowingBus


def make_session(path):
    session = Mock()
    session.GetPath.return_value = path
    session.GetStatus.return_value = {
        'major': StatusMajor.CONNECTION,
        'minor': StatusMinor.CONN_CONNECTED,
        'message': '',
    }
    return session


class FollowingBusTest(unittest.TestCase):
    def test_only_managers_and_profiles_follow_owner_changes(self):
        bus = Mock()
        following = FollowingBus(bus)
        sessions = 'net.openvpn.v3.sessions'
        configs = 'net.openvpn.v3.configuration'
        following.get_object(sessions, '/net/openvpn/v3/sessions')
        following.get_object(sessions, '/net/openvpn/v3/sessions/a')
        following.get_object(configs, '/net/openvpn/v3/configuration')
        following.get_object(configs, '/net/openvpn/v3/configuration/a')
        self.assertEqual(bus.get_object.call_args_list, [
            call(sessions, '/net/openvpn/v3/sessions', follow_name_owner_changes=True),
            call(sessions, '/net/openvpn/v3/sessions/a'),
            call(configs, '/net/openvpn/v3/configuration', follow_name_owner_changes=True),
            call(configs, '/net/openvpn/v3/configuration/a', follow_name_owner_changes=True),
        ])


class SessionManagerCallbackTest(unittest.TestCase):
    def test_subscription_lasts_until_shutdown(self):
        app = Mock(clear_secret_storage=False)
        app.settings.get_string.return_value = ''
        with patch.multiple(
            'openvpn3_indicator.application',
            dbus=Mock(), openvpn3=Mock(), DBusGMainLoop=Mock(), GLib=Mock(),
            MultiIndicator=Mock(), MultiNotifier=Mock(), CredentialStore=Mock(),
        ):
            Application.on_startup(app, None)
            app.session_manager.SessionManagerCallback.assert_not_called()
            app.dbus.add_signal_receiver.assert_called_once_with(
                app.on_session_manager_event,
                signal_name='SessionManagerEvent',
                dbus_interface='net.openvpn.v3.sessions',
                bus_name='net.openvpn.v3.sessions',
                path='/net/openvpn/v3/sessions',
            )
            match = app.dbus.add_signal_receiver.return_value
            match.remove.assert_not_called()
            app.dbus.watch_name_owner.assert_called_once_with(
                'net.openvpn.v3.sessions', app.on_session_manager_owner_changed,
            )
            watch = app.dbus.watch_name_owner.return_value
            watch.cancel.assert_not_called()
            app.session_manager = Mock()
            Application.on_shutdown(app, None)
            match.remove.assert_called_once_with()
            watch.cancel.assert_called_once_with()
            self.assertIsNone(app.session_manager_match)
            self.assertIsNone(app.session_manager_watch)

    def test_unknown_manager_event_still_requests_a_refresh(self):
        app = Mock(invalid_sessions=False)
        Application.on_session_manager_event(app, '/sessions/a', 65535, 1000)
        self.assertTrue(app.invalid_sessions)
        app.info.assert_called_once_with('Session Manager Event 65535 for /sessions/a, owner 1000')

    def test_creation_and_destruction_request_a_refresh(self):
        for event in (SessionManagerEventType.SESS_CREATED, SessionManagerEventType.SESS_DESTROYED):
            with self.subTest(event=event):
                app = Mock(invalid_sessions=False)
                Application.on_session_manager_event(app, '/sessions/a', event.value, 1000)
                self.assertTrue(app.invalid_sessions)


class SessionCallbackTest(unittest.TestCase):
    def refresh(self, *sessions):
        self.app.invalid_sessions = True
        self.app.session_manager.FetchAvailableSessions.return_value = sessions
        Application.refresh_sessions(self.app)

    def setUp(self):
        self.app = Mock(
            sessions={}, configs={}, session_dialogs={}, session_subscriptions={},
            sessions_connected=set(), session_configs={}, failed_authentications=set(),
        )
        self.app.config_manager.FetchAvailableConfigs.return_value = []
        self.app.on_session_event = partial(Application.on_session_event, self.app)
        self.a = make_session('/sessions/a')
        self.b = make_session('/sessions/b')
        self.refresh(self.a, self.b)

    def test_auth_failure_disconnects_only_the_reporting_session(self):
        for session in (self.a, self.b):
            callback = session.StatusChangeCallback.call_args.args[0]
            callback(StatusMajor.CONNECTION, StatusMinor.CONN_AUTH_FAILED, '')
        self.assertEqual(self.app.action_session_disconnect.call_args_list, [
            call(None, '/sessions/a'),
            call(None, '/sessions/b'),
        ])

    @patch('openvpn3_indicator.application.webbrowser.open')
    def check_web_auth(self, remaining, open_url):
        url = 'https://vpn.example/auth/opaque?code=private'
        self.app.action_auth_url = partial(Application.action_auth_url, self.app)
        self.app.info = partial(Application.info, self.app)
        callback = remaining.StatusChangeCallback.call_args.args[0]
        self.refresh(remaining)
        with self.assertLogs(level='INFO') as logs:
            callback(StatusMajor.SESSION, StatusMinor.SESS_AUTH_URL, url)
        open_url.assert_called_once_with(url)
        self.assertEqual(self.app.session_statuses[remaining.GetPath()]['message'], url)
        self.assertNotIn('vpn.example', str(logs.output))
        self.assertNotIn('private', str(logs.output))

    def test_late_event_for_removed_session_has_no_effect(self):
        callback = self.a.StatusChangeCallback.call_args.args[0]
        self.refresh(self.b)
        callback(StatusMajor.SESSION, StatusMinor.SESS_AUTH_URL, 'https://vpn.example/auth')
        callback(StatusMajor.CONNECTION, StatusMinor.CONN_AUTH_FAILED, '')
        self.app.action_auth_url.assert_not_called()
        self.app.action_session_disconnect.assert_not_called()
        self.assertEqual(set(self.app.session_statuses), {'/sessions/b'})

    def test_repeated_config_ready_connects_once_per_session(self):
        # A session may report CFG_OK again after the first successful Connect.
        for session in (self.a, self.b):
            callback = session.StatusChangeCallback.call_args.args[0]
            for _ in range(2):
                callback(StatusMajor.CONNECTION, StatusMinor.CFG_OK, '')
            session.Ready.assert_called_once_with()
            session.Connect.assert_called_once_with()

    def test_session_removal_releases_only_its_receiver(self):
        callback = self.a.StatusChangeCallback.call_args.args[0]
        self.refresh(self.b)
        self.refresh(self.b)
        self.a.StatusChangeCallback.assert_called_with(None)
        self.b.StatusChangeCallback.assert_called_once()
        self.app.dbus.remove_signal_receiver.assert_called_once_with(
            callback, signal_name='StatusChange', dbus_interface='net.openvpn.v3.backends',
            bus_name='net.openvpn.v3.log', path='/sessions/a',
        )

    def test_web_auth_after_first_session_disappears(self):
        self.check_web_auth(self.b)

    def test_web_auth_after_second_session_disappears(self):
        self.check_web_auth(self.a)


if __name__ == '__main__':
    unittest.main()
