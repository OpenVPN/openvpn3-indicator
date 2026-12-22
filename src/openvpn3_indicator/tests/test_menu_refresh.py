#!/usr/bin/env python3

import unittest
from functools import partial
from unittest.mock import Mock, call, patch

from gi.repository import GLib
from openvpn3 import StatusMajor, StatusMinor
from openvpn3_indicator.application import Application
from openvpn3_indicator.multi_indicator import AppIndicator3, MultiIndicator, WATCHER
from openvpn3_indicator.multi_notifier import MultiNotifier


class MenuRefreshTest(unittest.TestCase):
    def setUp(self):
        tray = MultiIndicator('test')
        self.target = Mock(spec_set=['get_menu', 'set_menu', 'set_icon_full', 'set_title', 'set_status'])
        self.target.set_menu.side_effect = self.attach
        tray._sub_indicators.append(self.target)
        app = self.app = Mock(
            multi_indicator=tray, default_indicator=tray.new_indicator(), indicators={}, notifiers={},
            sessions={}, session_statuses={}, session_configs={}, config_sessions={'/profile': []},
            config_labels={'/profile': 'Work'}, unique_config_ids={'Work': '/profile'},
        )
        app.settings.get_string.return_value = ''
        app.construct_idle_menu.side_effect = Mock
        app.construct_session_menu.side_effect = lambda path: Mock()
        for name in ('get_config_name', 'get_session_name', 'session_icon', 'session_menu_actions'):
            setattr(app, name, partial(getattr(Application, name), app))

    def attach(self, menu):
        self.target.get_menu.return_value = menu

    def refresh(self):
        self.app.invalid_ui = True
        Application.refresh_ui(self.app)

    def session(self, path, minor):
        self.app.sessions = {path: Mock()}
        self.app.session_configs = {path: '/profile'}
        self.app.config_sessions = {'/profile': [path]}
        self.app.session_statuses = {path: {'major': StatusMajor.CONNECTION, 'minor': minor}}
        self.refresh()

    def test_idle_menu_survives_polls_but_tracks_startup_and_profile_ids(self):
        self.refresh()
        self.refresh()
        self.app.construct_idle_menu.assert_called_once_with()
        self.target.set_menu.assert_called_once()
        self.app.settings.get_string.return_value = 'STARTID:/profile'
        self.refresh()
        self.app.config_labels = {'/other': 'Work'}
        self.app.config_sessions = {'/other': []}
        self.app.unique_config_ids = {'Work': '/other'}
        self.refresh()
        self.assertEqual(self.target.set_menu.call_count, 3)

    def test_icon_change_keeps_menu_until_actions_change(self):
        self.session('/one', StatusMinor.CONN_CONNECTING)
        original = self.target.set_icon_full.call_args
        self.session('/one', StatusMinor.CONN_DISCONNECTED)
        self.assertNotEqual(self.target.set_icon_full.call_args, original)
        self.app.construct_session_menu.assert_called_once_with('/one')
        self.target.set_menu.assert_called_once()
        self.session('/one', StatusMinor.CONN_CONNECTED)
        self.session('/one', StatusMinor.CONN_PAUSED)
        self.assertEqual(self.target.set_menu.call_count, 3)

    def test_legacy_selection_changes_when_duplicate_labels_become_real_names(self):
        app = self.app
        app.settings.get_string.return_value = 'STARTNAME:Work (1)'
        app.config_labels = {'/a': 'Work (1)', '/b': 'Work (2)'}
        app.config_sessions = {'/a': [], '/b': []}
        app.unique_config_ids = {}
        self.refresh()
        # Both profiles were originally named Work. Renaming them to their
        # generated labels changes only the legacy startup check mark.
        app.unique_config_ids = {'Work (1)': '/a', 'Work (2)': '/b'}
        self.refresh()
        self.refresh()
        self.assertEqual(app.construct_idle_menu.call_count, 2)

    def test_replacement_session_with_identical_label_gets_new_callbacks(self):
        self.session('/one', StatusMinor.CONN_CONNECTED)
        self.session('/two', StatusMinor.CONN_CONNECTED)
        self.assertEqual(self.app.construct_session_menu.call_args_list, [call('/one'), call('/two')])
        self.assertEqual(self.target.set_menu.call_count, 2)

    @patch('openvpn3_indicator.multi_notifier.time')
    def test_final_disconnect_expires_even_if_menu_returns_to_idle_before_delivery(self, clock):
        clock.monotonic.return_value = 100
        app = self.app
        app.multi_notifier = MultiNotifier(app, 'test')
        app.session_description = partial(Application.session_description, app)
        self.session('/one', StatusMinor.CONN_CONNECTED)
        app.session_statuses['/one']['minor'] = StatusMinor.CONN_DISCONNECTED
        Application.notify_session_change(app, '/one')
        notice = app.notifiers['/one']
        app.sessions.clear()
        app.session_statuses.clear()
        app.session_configs.clear()
        app.config_sessions['/profile'].clear()
        self.refresh()
        self.assertTrue(app.default_indicator.active)
        self.assertEqual(app.notifiers, {})
        app.multi_notifier.update()
        app.send_notification.assert_called_once()
        self.assertEqual(notice.body, 'Disconnected')
        app.withdraw_notification.assert_not_called()
        clock.monotonic.return_value = 103
        app.multi_notifier.update()
        app.withdraw_notification.assert_called_once_with(notice.identifier)

    def test_fresh_tray_item_gets_the_existing_menu(self):
        self.refresh()
        tray = self.app.multi_indicator
        replacement = Mock()
        tray._sub_indicators[0] = replacement
        tray.invalidate()
        self.refresh()
        self.app.construct_idle_menu.assert_called_once_with()
        replacement.set_menu.assert_called_once_with(self.app.default_indicator.menu)


def tray_item(path, active=True):
    item = Mock()
    status = AppIndicator3.IndicatorStatus
    item.get_status.return_value = status.ACTIVE if active else status.PASSIVE
    server = Mock()
    server.get_property.return_value = path + '/Menu'
    item.get_property.side_effect = {'dbus-menu-server': server, 'icon-name': 'vpn'}.get
    return item


class RegistrationTest(unittest.TestCase):
    def setUp(self):
        self.tray = MultiIndicator('test')
        self.bus = Mock()
        self.bus.get_unique_name.return_value = ':1.23'

    def test_exact_matches_and_missing_items(self):
        first = tray_item('/vpn')
        second = tray_item('/vpn_1')
        hidden = tray_item('/hidden', active=False)
        self.tray._sub_indicators = [first, second, hidden]
        for prefix in ('', ':1.23', ':1.23@'):
            with self.subTest(prefix=prefix):
                registered = {prefix + '/vpn_1', ':1.230/vpn', ':1.230@/vpn'}
                self.tray._verify_registration(':1.23', registered)
                first.set_property.assert_called_once_with('icon-name', 'vpn')
                first.set_property.reset_mock()
                second.set_property.assert_not_called()
                hidden.set_property.assert_not_called()
                first.set_menu.assert_not_called()

    def reply(self, request, ready=True):
        self.bus.call_finish.return_value.unpack.return_value = ({
            'IsStatusNotifierHostRegistered': ready,
            'RegisteredStatusNotifierItems': [],
        },)
        self.tray._registration_received(self.bus, Mock(), request)

    @patch('openvpn3_indicator.multi_indicator.GLib.source_remove')
    @patch('openvpn3_indicator.multi_indicator.GLib.timeout_add')
    def test_late_host_publishes_once_before_verifying(self, timer, remove):
        self.tray._watcher_changed(self.bus, WATCHER, ':1.9')
        item = tray_item('/vpn')
        self.tray._sub_indicators.append(item)
        self.tray.new_indicator(active=True, menu=Mock())
        self.reply(self.tray._pending, ready=False)
        item.set_menu.assert_not_called()
        self.tray._check_registration()
        self.reply(self.tray._pending)
        item.set_menu.assert_called_once()
        item.set_property.assert_not_called()
        self.tray._check_registration()
        self.reply(self.tray._pending)
        item.set_property.assert_called_once_with('icon-name', 'vpn')
        timer.assert_called_with(30000, self.tray._check_registration)

    @patch('openvpn3_indicator.multi_indicator.GLib.source_remove')
    @patch('openvpn3_indicator.multi_indicator.GLib.timeout_add', return_value=8)
    def test_only_current_host_changes_trigger_an_immediate_check(self, timer, remove):
        self.tray._watcher_changed(self.bus, WATCHER, ':1.9')
        self.reply(self.tray._pending)
        callback = self.bus.signal_subscribe.call_args.args[-1]
        callback(self.bus, ':1.8', '/', WATCHER, 'StatusNotifierHostUnregistered', None)
        callback(self.bus, ':1.9', '/', WATCHER, 'StatusNotifierItemRegistered', None)
        self.assertTrue(self.tray.ready)
        remove.assert_not_called()
        callback(self.bus, ':1.9', '/', WATCHER, 'StatusNotifierHostUnregistered', None)
        self.assertFalse(self.tray.ready)
        remove.assert_called_once_with(8)
        timer.assert_called_with(0, self.tray._check_registration)

    @patch('openvpn3_indicator.multi_indicator.GLib.timeout_add')
    def test_watcher_without_optional_properties_does_not_force_reregistration(self, timer):
        self.tray._watcher_changed(self.bus, WATCHER, ':1.9')
        self.bus.call_finish.return_value.unpack.return_value = ({},)
        self.tray._registration_received(self.bus, Mock(), self.tray._pending)
        self.assertTrue(self.tray.ready)
        item = tray_item('/vpn')
        self.tray._sub_indicators.append(item)
        self.tray._check_registration()
        self.tray._registration_received(self.bus, Mock(), self.tray._pending)
        item.set_property.assert_not_called()
        timer.assert_called_with(30000, self.tray._check_registration)

    @patch('openvpn3_indicator.multi_indicator.GLib.source_remove')
    @patch('openvpn3_indicator.multi_indicator.GLib.timeout_add', return_value=8)
    def test_timeout_retries_until_watcher_disappears(self, timer, remove):
        self.tray._watcher_changed(self.bus, WATCHER, ':1.9')
        self.bus.call_finish.side_effect = GLib.Error('timeout')
        self.tray._registration_received(self.bus, Mock(), self.tray._pending)
        timer.assert_called_once_with(2000, self.tray._check_registration)
        self.tray._watcher_changed(self.bus, WATCHER)
        remove.assert_called_once_with(8)
        self.assertIsNone(self.tray._check_source)

    @patch('openvpn3_indicator.multi_indicator.GLib.timeout_add')
    def test_new_menu_invalidates_an_older_registration_list(self, timer):
        self.tray._owner = ':1.9'
        self.tray._bus = self.bus
        self.tray._check_registration()
        request = self.tray._pending
        item = tray_item('/vpn')
        self.tray._sub_indicators.append(item)
        self.tray.new_indicator(active=True, menu=Mock())
        self.tray.update()
        self.reply(request)
        self.assertTrue(request.is_cancelled())
        item.set_property.assert_not_called()
        timer.assert_called_once_with(1000, self.tray._check_registration)

    @patch('openvpn3_indicator.multi_indicator.Gio.bus_unwatch_name')
    @patch('openvpn3_indicator.multi_indicator.Gio.bus_watch_name', return_value=7)
    def test_ignore_late_replies_after_owner_change_and_shutdown(self, watch, unwatch):
        self.tray.watch()
        self.tray._watcher_changed(self.bus, WATCHER, ':1.9')
        first = self.tray._pending
        self.tray._watcher_changed(self.bus, WATCHER, ':1.10')
        second = self.tray._pending
        self.reply(first)
        self.assertTrue(first.is_cancelled())
        self.assertIs(self.tray._pending, second)
        self.tray.close()
        self.reply(second)
        self.assertTrue(second.is_cancelled())
        self.bus.call_finish.assert_not_called()
        unwatch.assert_called_once_with(7)
        self.assertEqual(self.bus.signal_unsubscribe.call_count, 2)
        self.assertIsNone(self.tray._check_source)
