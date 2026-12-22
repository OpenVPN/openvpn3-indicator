from unittest import TestCase
from unittest.mock import Mock, patch

from openvpn3_indicator.multi_notifier import MultiNotifier


class NotificationLifetime(TestCase):
    def setUp(self):
        self.app = Mock()
        self.manager = MultiNotifier(self.app, 'test')
        timer = patch('openvpn3_indicator.multi_notifier.time')
        self.now = timer.start().monotonic
        self.now.return_value = 100
        self.addCleanup(timer.stop)

    def status(self):
        return self.manager.new_notifier('status', body='Disconnected', active=True, timespan=3)

    def check_expiry(self, status):
        self.app.send_notification.assert_called_once()
        self.now.return_value = 102
        self.manager.update()
        self.app.withdraw_notification.assert_not_called()
        self.now.return_value = 103
        self.manager.update()
        self.manager.update()
        self.app.withdraw_notification.assert_called_once_with(status.identifier)
        self.assertIsNone(status.parent)

    def test_removed_before_delivery(self):
        status = self.status()
        status.close()
        self.manager.update()
        self.check_expiry(status)

    def test_removed_after_delivery(self):
        status = self.status()
        self.manager.update()
        status.close()
        status.close()
        self.check_expiry(status)

    def test_quit_with_pending_and_live_notifications(self):
        status = self.status()
        self.manager.new_notifier('other', active=True, timespan=2)
        self.manager.update()
        status.close()
        self.manager.close()
        self.manager.close()
        self.manager.update()
        self.assertCountEqual([c.args[0] for c in self.app.withdraw_notification.call_args_list],
                              ['test-status', 'test-other'])
        self.assertEqual(self.app.send_notification.call_count, 2)

    def test_quit_before_delivery(self):
        self.status().close()
        self.manager.close()
        self.manager.update()
        self.app.send_notification.assert_not_called()
        self.app.withdraw_notification.assert_not_called()

    def test_old_expiry_cannot_withdraw_replacement(self):
        old = self.status()
        self.manager.update()
        old.close()
        self.now.return_value = 102
        current = self.status()
        self.manager.update()
        self.app.withdraw_notification.assert_called_once_with(old.identifier)
        self.app.withdraw_notification.reset_mock()
        old.close()
        self.now.return_value = 104
        self.manager.update()
        self.app.withdraw_notification.assert_not_called()
        self.now.return_value = 106
        self.manager.update()
        self.app.withdraw_notification.assert_called_once_with(current.identifier)

    def test_expiring_one_session_keeps_the_other_visible(self):
        first = self.status()
        second = self.manager.new_notifier('other', active=True, timespan=5)
        self.manager.update()
        first.close()
        second.close()
        self.now.return_value = 103
        self.manager.update()
        self.app.withdraw_notification.assert_called_once_with(first.identifier)
        self.assertTrue(second.active)
        self.now.return_value = 105
        self.manager.update()
        self.app.withdraw_notification.assert_called_with(second.identifier)
        self.assertEqual(self.app.withdraw_notification.call_count, 2)
        self.assertIsNone(second.parent)

    def test_mute_repetitions_allows_a_different_status_after_timeout(self):
        notice = self.manager.new_notifier('status', body='Connected', timespan=3,
                                           active=True, mute_repetitions=True)
        self.manager.update()
        self.now.return_value = 103
        self.manager.update()
        self.app.withdraw_notification.assert_called_once_with(notice.identifier)
        notice.active = True
        self.manager.update()
        self.app.send_notification.assert_called_once()
        self.assertFalse(notice.active)
        notice.body = 'Disconnected'
        notice.active = True
        self.manager.update()
        self.assertEqual(self.app.send_notification.call_count, 2)
        self.assertEqual(notice.timeout, 106)

    def test_no_timeout_is_withdrawn_on_close(self):
        status = self.manager.new_notifier('status', active=True)
        self.manager.update()
        status.close()
        self.app.withdraw_notification.assert_called_once_with(status.identifier)
