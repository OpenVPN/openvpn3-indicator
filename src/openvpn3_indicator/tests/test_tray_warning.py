from functools import partial
from unittest import TestCase
from unittest.mock import Mock, patch

from openvpn3_indicator.application import Application, Gtk


class TrayWarningTest(TestCase):
    def setUp(self):
        self.app = Mock(tray_warning_at=10, tray_dialog=None)
        self.app.check_tray = partial(Application.check_tray, self.app)
        self.app.multi_indicator.ready = False
        dialog = patch('openvpn3_indicator.application.construct_tray_missing_dialog', side_effect=Mock)
        self.dialog = dialog.start()
        self.addCleanup(dialog.stop)
        clock = patch('openvpn3_indicator.application.time')
        self.now = clock.start().monotonic
        self.now.return_value = 0
        self.addCleanup(clock.stop)

    def test_login_grace_and_late_host(self):
        Application.on_activate(self.app, None)
        self.now.return_value = 9
        Application.on_schedule(self.app)
        self.dialog.assert_not_called()
        self.app.refresh_scheduled_state.assert_called_once()
        self.now.return_value = 10
        Application.on_schedule(self.app)
        warning = self.app.tray_dialog
        Application.on_schedule(self.app)
        warning.present.assert_called_once()
        self.app.multi_indicator.ready = True
        Application.on_schedule(self.app)
        warning.destroy.assert_called_once()
        self.assertIsNone(self.app.tray_dialog)

    def test_only_explicit_relaunch_warns_after_host_loss(self):
        self.app.multi_indicator.ready = True
        Application.on_schedule(self.app)
        self.app.multi_indicator.ready = False
        self.now.return_value = 60
        Application.on_schedule(self.app)
        self.dialog.assert_not_called()
        Application.on_activate(self.app, None)
        Application.on_activate(self.app, None)
        self.dialog.assert_called_once()
        self.assertEqual(self.app.tray_dialog.present.call_count, 2)

    def test_dismiss_then_relaunch_and_quit(self):
        self.now.return_value = 11
        Application.on_schedule(self.app)
        warning = self.app.tray_dialog
        warning.connect.call_args.args[1](warning, Gtk.ResponseType.CLOSE)
        self.app.action_quit.assert_not_called()
        Application.on_schedule(self.app)
        self.assertIsNone(self.app.tray_dialog)
        Application.on_activate(self.app, None)
        warning = self.app.tray_dialog
        warning.connect.call_args.args[1](warning, Gtk.ResponseType.REJECT)
        self.app.action_quit.assert_called_once_with(None)
        self.assertIsNone(self.app.tray_dialog)
