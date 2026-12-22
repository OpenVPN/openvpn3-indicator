import io
import logging
from contextlib import redirect_stdout
from unittest import TestCase
from unittest.mock import Mock, patch

from gi.repository import GLib
from openvpn3_indicator.application import APPLICATION_NAME, APPLICATION_VERSION, Application


def options(*flags):
    values = GLib.VariantDict.new(None)
    for flag in flags:
        values.insert_value(flag, GLib.Variant('b', True))
    return values


class CommandLineTest(TestCase):
    def test_logging_levels(self):
        for flags, level in [
            ((), logging.WARNING),
            (('silent',), logging.ERROR),
            (('verbose',), logging.INFO),
            (('debug',), logging.DEBUG),
            (('verbose', 'debug'), logging.DEBUG),
        ]:
            with self.subTest(flags=flags), patch('logging.basicConfig') as configure:
                result = Application.on_handle_local_options(Mock(), None, options(*flags))
                self.assertEqual(result, -1)
                configure.assert_called_once_with(level=level)

    def test_version_exits_without_processing_other_options(self):
        app = Mock(clear_secret_storage=False)
        with redirect_stdout(io.StringIO()) as output:
            result = Application.on_handle_local_options(app, None, options('version', 'clear-secret-storage'))
        self.assertEqual(result, 0)
        self.assertEqual(output.getvalue().strip(), f'{APPLICATION_NAME} {APPLICATION_VERSION}')
        self.assertFalse(app.clear_secret_storage)
