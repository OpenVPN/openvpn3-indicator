"""Exercise GTK widget defaults and signal wiring without a live VPN or tray."""

from functools import partial
from gettext import gettext
from unittest import TestCase, skipUnless
from unittest.mock import Mock, call, patch

from openvpn3 import StatusMajor, StatusMinor
from openvpn3_indicator.application import Application, Gtk
from openvpn3_indicator.dialogs.configuration import construct_configuration_remove_dialog
from openvpn3_indicator.dialogs.credentials import CredentialsUserInput, construct_credentials_dialog
from openvpn3_indicator.dialogs.system_checks import construct_tray_missing_dialog


def widgets(container, kind):
    for child in container.get_children():
        if isinstance(child, kind):
            yield child
        if isinstance(child, Gtk.Container):
            yield from widgets(child, kind)


@skipUnless(Gtk.init_check()[0], 'GTK display required')
class DialogTest(TestCase):
    def test_removal_defaults_to_cancel(self):
        remove, cancel = Mock(), Mock()
        dialog = construct_configuration_remove_dialog('Work', on_remove=remove, on_cancel=cancel)
        self.addCleanup(dialog.destroy)
        default = dialog.get_default_widget()
        self.assertEqual(dialog.get_response_for_widget(default), Gtk.ResponseType.CANCEL)
        default.clicked()
        cancel.assert_called_once_with()
        remove.assert_not_called()

    def test_explicit_removal_does_not_also_cancel(self):
        remove, cancel = Mock(), Mock()
        dialog = construct_configuration_remove_dialog('Work', on_remove=remove, on_cancel=cancel)
        self.addCleanup(dialog.destroy)
        dialog.response(Gtk.ResponseType.OK)
        remove.assert_called_once_with()
        cancel.assert_not_called()

    def test_tray_warning_defaults_to_keep_running(self):
        dialog = construct_tray_missing_dialog()
        self.addCleanup(dialog.destroy)
        self.assertEqual(dialog.get_response_for_widget(dialog.get_default_widget()), Gtk.ResponseType.CLOSE)
        self.assertIsNotNone(dialog.get_widget_for_response(Gtk.ResponseType.REJECT))

    def test_challenge_is_masked_and_cannot_be_saved(self):
        connect, cancel = Mock(), Mock()
        challenge = CredentialsUserInput('One-time code', True, None, False)
        dialog = construct_credentials_dialog('Work', [challenge], on_connect=connect, on_cancel=cancel)
        self.addCleanup(dialog.destroy)
        self.assertEqual(list(widgets(dialog, Gtk.CheckButton)), [])
        entry, = widgets(dialog, Gtk.Entry)
        self.assertFalse(entry.get_visibility())
        entry.set_text('123456')
        dialog.response(Gtk.ResponseType.OK)
        connect.assert_called_once_with(user_inputs=[challenge._replace(value='123456')], store=None)
        cancel.assert_not_called()

    def test_user_can_opt_out_of_storing_an_updated_password(self):
        connect = Mock()
        password = CredentialsUserInput('Password', True, 'old', True)
        dialog = construct_credentials_dialog('Work', [password], on_connect=connect)
        self.addCleanup(dialog.destroy)
        store, = widgets(dialog, Gtk.CheckButton)
        self.assertTrue(store.get_active())
        store.set_active(False)
        entry, = widgets(dialog, Gtk.Entry)
        self.assertEqual(entry.get_text(), 'old')
        entry.set_text('new')
        dialog.response(Gtk.ResponseType.OK)
        connect.assert_called_once_with(user_inputs=[password._replace(value='new')], store=False)

    @patch('openvpn3_indicator.dialogs.credentials.GLib.timeout_add')
    def test_dialog_dismissed_by_cli_completion_does_not_cancel(self, timeout):
        connect, cancel = Mock(), Mock()
        password = CredentialsUserInput('Password', True, None, True)
        dialog = construct_credentials_dialog('Work', [password], on_connect=connect,
                                              on_cancel=cancel, remain_active=lambda: False)
        self.addCleanup(dialog.destroy)
        check = timeout.call_args.args[1]
        check()
        self.assertFalse(dialog.get_visible())
        timeout.assert_called_once()
        cancel.assert_not_called()
        connect.assert_not_called()


@skipUnless(Gtk.init_check()[0], 'GTK display required')
class MenuActionsTest(TestCase):
    def setUp(self):
        self.app = app = Mock(
            configs={'/a': Mock(), '/b': Mock()},
            config_labels={'/a': 'Work (1)', '/b': 'Work (2)'},
            config_sessions={'/a': [], '/b': []}, unique_config_ids={},
            sessions={'/first': Mock(), '/second': Mock()},
            session_configs={'/first': '/a', '/second': '/b'}, session_statuses={},
        )
        app.settings.get_string.return_value = ''
        for method in (
            'get_config_name', 'get_session_name', 'session_menu_actions', 'construct_menu_session',
            'construct_menu_config', 'construct_menu_settings_startup', 'action_config_connect',
            'action_session_pause', 'action_session_resume', 'action_session_restart', 'action_session_disconnect',
        ):
            setattr(app, method, partial(getattr(Application, method), app))

    def item(self, menu, label):
        matches = [item for item in menu.get_children() if item.get_label() == label]
        self.assertEqual(len(matches), 1, label)
        return matches[0]

    def test_idle_menu_connects_the_selected_duplicate_and_remembers_its_path(self):
        menu = Application.construct_idle_menu(self.app)
        self.addCleanup(menu.destroy)
        submenu = self.item(menu, 'Work (2)').get_submenu()
        self.item(submenu, gettext('Connect')).activate()
        self.app.session_manager.NewTunnel.assert_called_once_with(self.app.configs['/b'])
        self.app.settings.set_string.assert_called_once_with('most-recent-configuration-id', '/b')

    def test_session_menu_routes_actions_to_its_own_tunnel(self):
        self.app.config_sessions = {'/a': ['/first'], '/b': ['/second']}
        for minor, action, absent in [
            (StatusMinor.CONN_CONNECTED, 'Pause', 'Resume'),
            (StatusMinor.CONN_PAUSED, 'Resume', 'Pause'),
        ]:
            with self.subTest(state=minor):
                self.app.session_statuses['/second'] = dict(major=StatusMajor.CONNECTION, minor=minor)
                menu = Application.construct_session_menu(self.app, '/second')
                self.addCleanup(menu.destroy)
                labels = [item.get_label() for item in menu.get_children()]
                self.assertNotIn(gettext(absent), labels)
                self.assertNotIn('Work (1)', labels)
                for label in (action, 'Restart', 'Disconnect'):
                    self.item(menu, gettext(label)).activate()
        self.assertEqual(self.app.sessions['/first'].method_calls, [])
        self.assertEqual(self.app.sessions['/second'].method_calls, [
            call.Pause(), call.Restart(), call.Disconnect(),
            call.Resume(), call.Restart(), call.Disconnect(),
        ])
