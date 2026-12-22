#!/usr/bin/env python3
# vim:ts=4:sts=4:sw=4:expandtab

#
# openvpn3-indicator - Simple indicator application for OpenVPN3.
# Copyright (C) 2024 Grzegorz Gutowski <grzegorz.gutowski@uj.edu.pl>
#
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License,
# or any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.
# See the GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.
# If not, see <https://www.gnu.org/licenses/>.
#

import gettext
import logging
import pathlib
import re
import time
import traceback
import webbrowser

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import GLib, GObject, Gtk, Gio

import dbus
from dbus.mainloop.glib import DBusGMainLoop
import openvpn3

from openvpn3_indicator.about import APPLICATION_ID, APPLICATION_VERSION, APPLICATION_NAME, APPLICATION_TITLE, APPLICATION_SYSTEM_TAG
from openvpn3_indicator.about import MANAGER_VERSION_MINIMUM, MANAGER_VERSION_RECOMMENDED
from openvpn3_indicator.multi_indicator import MultiIndicator
from openvpn3_indicator.multi_notifier import MultiNotifier
from openvpn3_indicator.credential_store import CredentialStore
from openvpn3_indicator.dialogs.about import construct_about_dialog
from openvpn3_indicator.dialogs.credentials import CredentialsUserInput, construct_credentials_dialog
from openvpn3_indicator.dialogs.configuration import construct_configuration_select_dialog, construct_configuration_import_dialog, construct_configuration_remove_dialog
from openvpn3_indicator.dialogs.notification import show_error_dialog, show_warning_notification, show_info_notification
from openvpn3_indicator.dialogs.system_checks import construct_tray_missing_dialog
from openvpn3_indicator.status import get_status_icon, get_status_description


#TODO: Which input slots should not be stored ? (OTPs, etc.)
#TODO: Understand better the possible session state changes
#TODO: Collect and present session logs and stats
#TODO: Implement other than AppIndicator ways to have system tray icon
#TODO: /usr/share/metainfo ?
#TODO: Understand mimetype icons inheritance
#TODO: Prepare localization

DEFAULT_CONFIG_NAME = gettext.gettext('UNKNOWN')
DEFAULT_SESSION_NAME = gettext.gettext('UNKNOWN')
BACKEND_ERRORS = (dbus.exceptions.DBusException, RuntimeError)
UNKNOWN_STATUS = {
    'major': openvpn3.StatusMajor.UNSET,
    'minor': openvpn3.StatusMinor.UNSET,
    'message': '',
}


class FollowingBus:
    """Let OpenVPN managers and profiles follow their D-Bus service names."""
    def __init__(self, bus):
        self._bus = bus

    def get_object(self, bus_name, object_path, **kwargs):
        # Session proxies must send LogForward(False) only to their original owner.
        if bus_name == 'net.openvpn.v3.configuration' or object_path == '/net/openvpn/v3/sessions':
            kwargs.setdefault('follow_name_owner_changes', True)
        return self._bus.get_object(bus_name, object_path, **kwargs)

    def __getattr__(self, name):
        return getattr(self._bus, name)


def read_session_status(session_id, session):
    """Return None for a vanished session and UNKNOWN_STATUS for a failed read."""
    try:
        status = session.GetStatus()
        return {
            'major': openvpn3.StatusMajor(status['major']),
            'minor': openvpn3.StatusMinor(status['minor']),
            'message': str(status['message']),
        }
    except (dbus.exceptions.DBusException, RuntimeError, ValueError) as exc:
        if isinstance(exc, dbus.exceptions.DBusException) and exc.get_dbus_name() in (
            'org.freedesktop.DBus.Error.UnknownObject', 'org.freedesktop.DBus.Error.UnknownMethod',
        ):
            return None
        logging.warning(f'Cannot read status of session {session_id}', exc_info=True)
        return UNKNOWN_STATUS


def credential_request(session):
    """Identify pending credentials by their backend queue IDs."""
    return [
        (kind, group, slot_id)
        for kind, group in session.UserInputQueueGetTypeGroup()
        if kind == openvpn3.ClientAttentionType.CREDENTIALS
        for slot_id in session.UserInputQueueCheck(kind, group)
    ]


def subscribe_session(bus, session, session_id, callback):
    """Return a cleanup function, or None if the subscription needs a retry."""
    def unsubscribe():
        try:
            session.StatusChangeCallback(None)
        except BACKEND_ERRORS:
            logging.debug(f'Cannot disable status forwarding for {session_id}', exc_info=True)

        # OpenVPN 3 v27.2 omits the path, interface and sender on removal.
        # dbus-python needs the original filters to remove the receiver.
        try:
            bus.remove_signal_receiver(
                callback, signal_name='StatusChange', dbus_interface='net.openvpn.v3.backends',
                bus_name='net.openvpn.v3.log', path=session_id,
            )
        except BACKEND_ERRORS:
            logging.debug(f'Cannot remove status callback for {session_id}', exc_info=True)

    try:
        session.StatusChangeCallback(callback)
    except BACKEND_ERRORS:
        # Log forwarding can fail after the signal handler was installed.
        logging.warning(f'Cannot subscribe to session {session_id}', exc_info=True)
        unsubscribe()
        return None
    return unsubscribe


def index_configurations(configs):
    """Build ordered menu labels and resolve only unambiguous legacy names."""
    by_name = {}
    for config_id, config in configs.items():
        name = str(config.GetConfigName())
        by_name.setdefault(name, []).append(config_id)

    def import_order(config_id):
        try:
            timestamp = configs[config_id].GetProperty('import_timestamp')
        except BACKEND_ERRORS:
            timestamp = 0
        # Unknown times sort first. IDs break ties within the same second.
        return (timestamp, config_id)

    labels = {}
    unique_ids = {}
    for name, ids in sorted(by_name.items()):
        if len(ids) == 1:
            labels[ids[0]] = name
            unique_ids[name] = ids[0]
            continue
        # Reserve literal profile names such as "Work (1)".
        number = 1
        for config_id in sorted(ids, key=import_order):
            while f'{name} ({number})' in by_name:
                number += 1
            labels[config_id] = f'{name} ({number})'
            number += 1
    return labels, unique_ids


###
#
# Application
#
###

class Application(Gtk.Application):
    def __init__(self):
        Gtk.Application.__init__(self,
            application_id=APPLICATION_ID,
            flags=Gio.ApplicationFlags.HANDLES_OPEN,
            )
        self.settings = Gio.Settings.new(APPLICATION_ID)
        self.schedule_source = None
        self.tray_dialog = None
        self.session_manager_match = None
        self.session_manager_watch = None
        self.add_main_option('version', ord('V'), GLib.OptionFlags.NONE, GLib.OptionArg.NONE, "Show version and exit", None)
        self.add_main_option('verbose', ord('v'), GLib.OptionFlags.NONE, GLib.OptionArg.NONE, "Show more info", None)
        self.add_main_option('debug', ord('d'), GLib.OptionFlags.NONE, GLib.OptionArg.NONE, "Show debug info", None)
        self.add_main_option('silent', ord('s'), GLib.OptionFlags.NONE, GLib.OptionArg.NONE, "Show less info", None)
        self.clear_secret_storage = False
        self.add_main_option('clear-secret-storage', ord('c'), GLib.OptionFlags.NONE, GLib.OptionArg.NONE, "Remove all data stored in secret storage", None)
        self.connect('handle-local-options', self.on_handle_local_options)
        self.connect('startup', self.on_startup)
        self.connect('activate', self.on_activate)
        self.connect('open', self.on_open)
        self.connect('shutdown', self.on_shutdown)

    def on_handle_local_options(self, application, options):
        options = options.end().unpack()
        level=logging.WARNING
        if options.get('version', False):
            print(f'{APPLICATION_NAME} {APPLICATION_VERSION}')
            return 0
        if options.get('clear-secret-storage', False):
            self.clear_secret_storage = True
        if options.get('debug', False):
            level = logging.DEBUG
        elif options.get('silent', False):
            level = logging.ERROR
        elif options.get('verbose', False):
            level = logging.INFO
        logging.basicConfig(level = level)
        return -1

    def on_activate(self, data):
        self.info(f'Activate')
        self.check_tray(activate=True)

    def check_tray(self, *, activate=False):
        if self.multi_indicator.ready:
            # Only warn automatically at login, never on a later lock or suspend.
            self.tray_warning_at = None
            if self.tray_dialog is not None:
                self.tray_dialog.destroy()
                self.tray_dialog = None
            return

        if self.tray_warning_at is not None:
            if time.monotonic() < self.tray_warning_at:
                return
            self.tray_warning_at = None
        elif not activate:
            return

        def on_response(dialog, response):
            self.tray_dialog = None
            dialog.destroy()
            if response == Gtk.ResponseType.REJECT:
                self.action_quit(None)

        if self.tray_dialog is None:
            self.warning('No desktop tray available for OpenVPN3 Indicator')
            self.tray_dialog = construct_tray_missing_dialog()
            self.tray_dialog.connect('response', on_response)
        self.tray_dialog.present()

    def on_open(self, application, files, n_files, hint):
        self.info(f'Open {n_files} {hint}')
        for file in files:
            config_path = file.get_path()
            self.action_config_open(config_path)

    def on_shutdown(self, application):
        self.info('Shutdown')
        if self.tray_dialog is not None:
            self.tray_dialog.destroy()
            self.tray_dialog = None
        if self.schedule_source is not None:
            GLib.source_remove(self.schedule_source)
            self.schedule_source = None
        if self.session_manager_watch is not None:
            self.session_manager_watch.cancel()
            self.session_manager_watch = None
        if self.session_manager_match is not None:
            self.session_manager_match.remove()
            self.session_manager_match = None
        for session_id in list(getattr(self, 'session_dialogs', {})):
            self.session_dialogs.pop(session_id).destroy()
        for unsubscribe in getattr(self, 'session_subscriptions', {}).values():
            unsubscribe()
        if hasattr(self, 'multi_indicator'):
            self.multi_indicator.close()
        if hasattr(self, 'multi_notifier'):
            self.multi_notifier.close()

    def on_startup(self, data):
        self.info(f'Startup')
        DBusGMainLoop(set_as_default=True)

        self.multi_notifier = MultiNotifier(self, f'{APPLICATION_NAME}')
        self.notifiers = dict()

        self.dbus = FollowingBus(dbus.SystemBus())
        self.config_manager = openvpn3.ConfigurationManager(self.dbus)
        self.session_manager = openvpn3.SessionManager(self.dbus)
        # Keep one removable subscription across session manager restarts.
        self.session_manager_match = self.dbus.add_signal_receiver(
            self.on_session_manager_event,
            signal_name='SessionManagerEvent',
            dbus_interface='net.openvpn.v3.sessions',
            bus_name='net.openvpn.v3.sessions',
            path='/net/openvpn/v3/sessions',
        )

        # Detect if the config manager version is v21 or newer
        # TODO: This can be simplified once the openvpn3 module provides
        #       a version query API
        self.manager_version = 0
        cmgr_obj = self.dbus.get_object('net.openvpn.v3.configuration','/net/openvpn/v3/configuration')
        cmgr_prop = dbus.Interface(cmgr_obj, dbus_interface='org.freedesktop.DBus.Properties')
        cmgr_peer = dbus.Interface(cmgr_obj, dbus_interface='org.freedesktop.DBus.Peer')
        self.manager_version = 9999
        try:
            cmgr_peer.Ping()
            try:
                cmgr_version = str(cmgr_prop.Get('net.openvpn.v3.configuration','version'))
            except dbus.exceptions.DBusException:
                self.debug(f'Waiting for backend to start')
                time.sleep(0.5)
                cmgr_version = str(cmgr_prop.Get('net.openvpn.v3.configuration','version'))
            if cmgr_version.startswith('git:'):
                # development version: presume all features are available
                # and use a high version number
                pass
            elif cmgr_version.startswith('v'):
                # Version identifiers may cary a "release label",
                # like v19_beta, v22_dev
                self.manager_version = int(re.split(r'[^0-9]', cmgr_version[1:], 1)[0])
        except:
            self.debug(traceback.format_exc())
            self.warning(f'Backend version check failed')
        if self.manager_version < MANAGER_VERSION_MINIMUM:
            self.error(f'You are using version {self.manager_version} of OpenVPN3 software which is not supported. Consider an upgrade to a newer version. We recommend version {MANAGER_VERSION_RECOMMENDED}.', notify=True)
        elif self.manager_version < MANAGER_VERSION_RECOMMENDED:
            self.warning(f'You are using version {self.manager_version} of OpenVPN3 software. Consider an upgrade to a newer version. We recommend version {MANAGER_VERSION_RECOMMENDED}.', notify=True)
        self.debug(f'Running with manager version {self.manager_version}')

        self.credential_store = CredentialStore()
        if self.clear_secret_storage:
            for config in self.credential_store.keys():
                credentials = self.credential_store[config]
                for key in list(credentials.keys()):
                    self.info(f'Removing entry {key} from secret storage')
                    del credentials[key]

        self.configs = dict()
        self.sessions = dict()
        self.session_subscriptions = dict()
        self.sessions_connected = set()
        self.config_labels = dict()
        self.unique_config_ids = dict()
        self.config_sessions = dict()
        self.session_configs = dict()
        self.failed_authentications = set()
        self.session_dialogs = dict()
        self.session_statuses = dict()

        self.multi_indicator = MultiIndicator(APPLICATION_NAME)
        self.multi_indicator.watch()
        self.tray_warning_at = time.monotonic() + 10
        self.default_indicator = self.multi_indicator.new_indicator(icon=f'{APPLICATION_NAME}-idle', order_key='0')
        self.indicators = dict()

        self.last_invalid = time.monotonic()
        self.invalid_sessions = True
        self.invalid_ui = True

        self.startup_config_id = None
        self.startup_config_name = None
        try:
            startup_action = self.settings.get_string('startup-action')
            self.debug(f'Startup action: {startup_action}')
            action, _, value = startup_action.partition(':')
            if startup_action == 'RESTART':
                self.startup_config_id = self.settings.get_string('most-recent-configuration-id')
            elif action == 'STARTID':
                self.startup_config_id = value
            elif action == 'STARTNAME':
                self.startup_config_name = value
        except:
            pass
        if self.startup_config_id or self.startup_config_name:
            self.info(f'Startup configuration set to {self.startup_config_id or self.startup_config_name}')

        self.session_manager_watch = self.dbus.watch_name_owner(
            'net.openvpn.v3.sessions', self.on_session_manager_owner_changed,
        )
        self.schedule_source = GLib.timeout_add(1000, self.on_schedule)
        self.hold()

    def refresh_ui(self):
        if self.invalid_ui:
            new_indicators = dict()
            for session_id in self.sessions:
                session_name = self.get_session_name(session_id)
                indicator = self.indicators.get(session_id, None)
                if indicator is None:
                    indicator = self.multi_indicator.new_indicator()
                    indicator.active = True
                indicator.icon = self.session_icon(session_id)
                indicator.description = f'{APPLICATION_TITLE}: {session_name}'
                indicator.title = f'{APPLICATION_TITLE}: {session_name}'
                indicator.order_key = f'1-{session_name}-{session_id}'
                new_indicators[session_id] = indicator
            new_notifiers = dict()
            for session_id in self.sessions:
                notifier = self.notifiers.get(session_id, None)
                if notifier is None:
                    notifier = self.multi_notifier.new_notifier(f'session-{session_id}-status', mute_repetitions=True)
                    notifier.icon = self.session_icon(session_id)
                    notifier.body = self.session_description(session_id)
                    notifier.active = False
                notifier.title = new_indicators[session_id].title
                new_notifiers[session_id] = notifier
            for session_id, indicator in self.indicators.items():
                if session_id not in new_indicators:
                    indicator.close()
            for session_id, notifier in self.notifiers.items():
                if session_id not in new_notifiers:
                    notifier.close()
            # Startup lists even busy profiles. Legacy selections require a unique name.
            profiles = tuple(
                (path, label, not self.config_sessions[path], label in self.unique_config_ids)
                for path, label in self.config_labels.items()
            )
            menu_key = profiles, self.settings.get_string('startup-action')
            self.default_indicator.active = not new_indicators
            if self.default_indicator.active:
                self.default_indicator.update_menu(menu_key, self.construct_idle_menu)
            self.indicators = new_indicators
            for session_id, indicator in self.indicators.items():
                key = (
                    menu_key, session_id, self.get_session_name(session_id),
                    self.session_menu_actions(session_id),
                )
                indicator.update_menu(key, self.construct_session_menu, session_id)
            self.multi_indicator.update()
            self.notifiers = new_notifiers
            self.invalid_ui = False

    def refresh_sessions(self):
        if not self.invalid_sessions:
            return

        try:
            available = {str(s.GetPath()): s for s in self.session_manager.FetchAvailableSessions()}
        except BACKEND_ERRORS:
            # Only a successful listing can tell us that a session has gone away.
            self.warning('Session list refresh failed', exc_info=True)
            return

        self.invalid_sessions = False
        sessions = {}
        statuses = {}
        subscriptions = {}
        events = []
        for session_id, session in available.items():
            previous = UNKNOWN_STATUS
            unsubscribe = None
            if session_id in self.sessions:
                previous = self.session_statuses[session_id]
                unsubscribe = self.session_subscriptions.get(session_id)
            subscribed = unsubscribe is not None
            if subscribed:
                session = self.sessions[session_id]
            else:
                unsubscribe = subscribe_session(
                    self.dbus, session, session_id,
                    lambda major, minor, message, session_id=session_id: self.on_session_event(session_id, major, minor, message),
                )
                if unsubscribe is None:
                    self.invalid_sessions = True

            status = read_session_status(session_id, session)
            if status is None:
                # The session disappeared between listing and reading its status.
                self.invalid_sessions = True
                if unsubscribe is not None:
                    unsubscribe()
                continue

            if status['minor'] == openvpn3.StatusMinor.UNSET:
                self.invalid_sessions = True
                status = previous
            elif status != previous and (previous['minor'] == openvpn3.StatusMinor.UNSET or not subscribed):
                # Supply the first real status, or a change missed while unsubscribed.
                # A signal received before the retry already updated the cache.
                events.append(session_id)
            sessions[session_id] = session
            statuses[session_id] = status
            if unsubscribe is not None:
                subscriptions[session_id] = unsubscribe

        for session_id in self.sessions.keys() - available.keys():
            unsubscribe = self.session_subscriptions.get(session_id)
            if unsubscribe is not None:
                unsubscribe()

        try:
            configs = {str(c.GetPath()): c for c in self.config_manager.FetchAvailableConfigs()}
            labels, unique_ids = index_configurations(configs)
        except BACKEND_ERRORS:
            self.warning('Configuration list refresh failed', exc_info=True)
            self.invalid_sessions = True
        else:
            self.configs = configs
            self.config_labels = labels
            self.unique_config_ids = unique_ids

        config_sessions = {config_id: [] for config_id in self.configs}
        session_configs = {}
        for session_id, session in sessions.items():
            # The configuration path is fixed for the lifetime of a session.
            config_id = self.session_configs.get(session_id)
            if config_id is None or session is not self.sessions.get(session_id):
                try:
                    config_id = str(session.GetProperty('config_path'))
                except BACKEND_ERRORS:
                    self.warning(f'Cannot read configuration path for session {session_id}', exc_info=True)
                    self.invalid_sessions = True
                    continue
            if config_id in config_sessions:
                session_configs[session_id] = config_id
                config_sessions[config_id].append(session_id)

        self.sessions = sessions
        self.session_statuses = statuses
        self.session_subscriptions = subscriptions
        self.sessions_connected.intersection_update(sessions)
        self.config_sessions = config_sessions
        self.session_configs = session_configs
        self.invalid_ui = True

        for session_id in events:
            self.on_session_event(session_id, **statuses[session_id])
        for session_id in self.session_dialogs.keys() - sessions.keys():
            self.session_dialogs.pop(session_id).destroy()

    def get_config_name(self, config_id):
        return self.config_labels.get(config_id, DEFAULT_CONFIG_NAME)

    def get_session_name(self, session_id):
        return self.get_config_name(self.session_configs.get(session_id, ''))

    def action_settings_startup(self, _object, value):
        self.settings.set_string('startup-action', value)
        self.invalid_ui = True
        self.refresh_ui()

    def construct_menu_settings_startup(self):
        startup_action = self.settings.get_string('startup-action') or ''
        menu = Gtk.Menu()
        menu_action = ''
        menu_title = gettext.gettext('No Connection')
        if startup_action == menu_action:
            menu_title += ' ✓'
        menu_item = Gtk.MenuItem.new_with_label(menu_title)
        menu_item.connect('activate', self.action_settings_startup, menu_action)
        menu.append(menu_item)
        menu_action = 'RESTART'
        menu_title = gettext.gettext('Restart Connection')
        if startup_action == menu_action:
            menu_title += ' ✓'
        menu_item = Gtk.MenuItem.new_with_label(menu_title)
        menu_item.connect('activate', self.action_settings_startup, menu_action)
        menu.append(menu_item)
        for config_id, label in self.config_labels.items():
            menu_action = f'STARTID:{config_id}'
            menu_title = gettext.gettext('Start {name}').format(name=label)
            if startup_action == menu_action or (
                startup_action == f'STARTNAME:{label}' and self.unique_config_ids.get(label) == config_id
            ):
                menu_title += ' ✓'
            menu_item = Gtk.MenuItem.new_with_label(menu_title)
            menu_item.connect('activate', self.action_settings_startup, menu_action)
            menu.append(menu_item)
        return menu

    def construct_menu_config(self, config_id):
        menu = Gtk.Menu()
        menu_item = Gtk.MenuItem.new_with_label(gettext.gettext('Connect'))
        menu_item.connect('activate', self.action_config_connect, config_id)
        menu.append(menu_item)
        menu_item = Gtk.MenuItem.new_with_label(gettext.gettext('Remove'))
        menu_item.connect('activate', self.action_config_remove, config_id)
        menu.append(menu_item)
        return menu

    def session_menu_actions(self, session_id):
        status = self.session_statuses[session_id]
        actions = []
        if status['major'] == openvpn3.StatusMajor.CONNECTION:
            if status['minor'] == openvpn3.StatusMinor.CONN_CONNECTED:
                actions.append((gettext.gettext('Pause'), self.action_session_pause))
            elif status['minor'] == openvpn3.StatusMinor.CONN_PAUSED:
                actions.append((gettext.gettext('Resume'), self.action_session_resume))
        actions.append((gettext.gettext('Restart'), self.action_session_restart))
        actions.append((gettext.gettext('Disconnect'), self.action_session_disconnect))
        return tuple(actions)

    def construct_menu_session(self, session_id):
        menu = Gtk.Menu()
        menu.append(Gtk.MenuItem.new_with_label(self.get_session_name(session_id)))
        for label, callback in self.session_menu_actions(session_id):
            menu_item = Gtk.MenuItem.new_with_label(label)
            menu_item.connect('activate', callback, session_id)
            menu.append(menu_item)
        return menu

    def construct_session_menu(self, session_id):
        menu = self.construct_menu_session(session_id)
        menu.append(Gtk.SeparatorMenuItem())
        add_separator = False
        for config_id, label in self.config_labels.items():
            if len(self.config_sessions[config_id]) == 0:
                config_menu = self.construct_menu_config(config_id)
                menu_item = Gtk.MenuItem.new_with_label(label)
                menu_item.set_submenu(config_menu)
                menu.append(menu_item)
                add_separator = True
        if add_separator:
            menu.append(Gtk.SeparatorMenuItem())
        menu_item = Gtk.MenuItem.new_with_label(gettext.gettext('Import Config'))
        menu_item.connect('activate', self.action_config_import)
        menu.append(menu_item)
        menu_item = Gtk.MenuItem.new_with_label(gettext.gettext('Startup Settings'))
        menu_item.set_submenu(self.construct_menu_settings_startup())
        menu.append(menu_item)
        menu_item = Gtk.MenuItem.new_with_label(gettext.gettext('About'))
        menu_item.connect('activate', self.action_about)
        menu.append(menu_item)
        menu_item = Gtk.MenuItem.new_with_label(gettext.gettext('Quit'))
        menu_item.connect('activate', self.action_quit)
        menu.append(menu_item)
        menu.show_all()
        return menu

    def construct_idle_menu(self):
        menu = Gtk.Menu()
        for config_id, label in self.config_labels.items():
            session_ids = self.config_sessions[config_id]
            if len(session_ids) > 0:
                for session_id in session_ids:
                    #TODO: Add some information on session status to menu items (perhaps in the title?)
                    session = self.sessions[session_id]
                    session_menu = self.construct_menu_session(session_id)
                    menu_item = Gtk.MenuItem.new_with_label(label)
                    menu_item.set_submenu(session_menu)
                    menu.append(menu_item)
            else:
                config_menu = self.construct_menu_config(config_id)
                menu_item = Gtk.MenuItem.new_with_label(label)
                menu_item.set_submenu(config_menu)
                menu.append(menu_item)
        if self.config_labels:
            menu.append(Gtk.SeparatorMenuItem())
        menu_item = Gtk.MenuItem.new_with_label(gettext.gettext('Import Config'))
        menu_item.connect('activate', self.action_config_import)
        menu.append(menu_item)
        menu_item = Gtk.MenuItem.new_with_label(gettext.gettext('Startup Settings'))
        menu_item.set_submenu(self.construct_menu_settings_startup())
        menu.append(menu_item)
        menu_item = Gtk.MenuItem.new_with_label(gettext.gettext('About'))
        menu_item.connect('activate', self.action_about)
        menu.append(menu_item)
        menu_item = Gtk.MenuItem.new_with_label(gettext.gettext('Quit'))
        menu_item.connect('activate', self.action_quit)
        menu.append(menu_item)
        menu.show_all()
        return menu

    def session_icon(self, session_id):
        status = self.session_statuses[session_id]
        major = status['major']
        minor = status['minor']
        return get_status_icon(major, minor)

    def session_description(self, session_id):
        status = self.session_statuses[session_id]
        major = status['major']
        minor = status['minor']
        return get_status_description(major, minor)

    def notify_session_change(self, session_id):
        indicator = self.indicators.get(session_id, None)
        if indicator:
            indicator.icon = self.session_icon(session_id)
        notifier = self.notifiers.get(session_id, None)
        if notifier:
            notifier.active = False
            notifier.icon = self.session_icon(session_id)
            notifier.body = self.session_description(session_id)
            notifier.timespan = 3
            notifier.active = True

    def on_session_manager_owner_changed(self, owner):
        if not owner:
            return
        # A new owner needs fresh status forwarding even for a known path.
        for unsubscribe in self.session_subscriptions.values():
            unsubscribe()
        self.session_subscriptions.clear()
        self.invalid_sessions = True

    def on_session_manager_event(self, path, event_type, owner):
        self.invalid_sessions = True
        self.info(f'Session Manager Event {event_type} for {path}, owner {owner}')

    def on_network_manager_event(self, event):
        self.info(f'Network Manager Event {event}')

    def can_store_input_slot(self, input_slot):
        type, group = input_slot.GetTypeGroup()
        result = type == openvpn3.ClientAttentionType.CREDENTIALS and group in [
                openvpn3.ClientAttentionGroup.UNSET,
                openvpn3.ClientAttentionGroup.USER_PASSWORD,
                openvpn3.ClientAttentionGroup.HTTP_PROXY_CREDS,
                openvpn3.ClientAttentionGroup.PK_PASSPHRASE,
                #openvpn3.ClientAttentionGroup.CHALLENGE_STATIC,
                #openvpn3.ClientAttentionGroup.CHALLENGE_DYNAMIC,
                #openvpn3.ClientAttentionGroup.CHALLENGE_AUTH_PENDING,
            ]
        self.debug(f'Input slot {input_slot.GetLabel()} of type {type}, group {group} is decided {"not " if not result else ""}safe for storage')
        return result
        print(type,group)

    def on_session_event(self, session_id, major, minor, message):
        if session_id not in self.sessions:
            return
        session = self.sessions[session_id]
        major = openvpn3.StatusMajor(major)
        minor = openvpn3.StatusMinor(minor)
        message = str(message)
        log_message = '<redacted>' if minor == openvpn3.StatusMinor.SESS_AUTH_URL else message
        self.info(f'Session Event {major} {minor} {log_message}')
        self.session_statuses[session_id] = {
            'major' : major,
            'minor' : minor,
            'message' : message,
        }
        self.invalid_ui = True

        if openvpn3.StatusMajor.CONNECTION == major and openvpn3.StatusMinor.CFG_OK == minor:
            try:
                if session_id not in self.sessions_connected:
                    session.Ready()
                    session.Connect()
                    self.sessions_connected.add(session_id)
            except: #TODO: Catch only expected exceptions
                self.debug(traceback.format_exc())
        if openvpn3.StatusMajor.SESSION == major and openvpn3.StatusMinor.SESS_AUTH_URL == minor:
            self.action_auth_url(None, session_id, message)
        if openvpn3.StatusMajor.SESSION == major and openvpn3.StatusMinor.PROC_STOPPED == minor:
            pass
        if openvpn3.StatusMajor.CONNECTION == major and openvpn3.StatusMinor.CONN_AUTH_FAILED == minor:
            #TODO: Notify authentication failure
            #TODO: Record authentication failure

            self.action_session_disconnect(None, session_id)
            config_id = self.session_configs.get(session_id, None)
            if config_id is not None:
                self.failed_authentications.add(config_id)
                self.action_config_connect(None, config_id)
        if openvpn3.StatusMajor.CONNECTION == major and openvpn3.StatusMinor.CONN_CONNECTED == minor:
            config_id = self.session_configs.get(session_id, None)
            if config_id is not None and config_id in self.failed_authentications:
                self.failed_authentications.remove(config_id)

        if openvpn3.StatusMajor.CONNECTION == major and openvpn3.StatusMinor.CONN_FAILED == minor:
            #TODO: Notify connection failure
            #TODO: Record connection failure
            self.action_session_disconnect(None, session_id)
        if openvpn3.StatusMajor.CONNECTION == major and openvpn3.StatusMinor.CONN_DISCONNECTED == minor:
            pass
        if openvpn3.StatusMajor.CONNECTION == major and openvpn3.StatusMinor.CONN_DONE == minor:
            pass
        if openvpn3.StatusMajor.CONNECTION == major and openvpn3.StatusMinor.CFG_REQUIRE_USER == minor:
            self.action_get_credentials(None, session_id)
        self.notify_session_change(session_id)

    def action_auth_url(self, _object, session_id, url):
        webbrowser.open(url)

    def store_set_credentials(self, config_id, credentials):
        store = self.credential_store[config_id]
        for key, value in credentials.items():
            store[key] = value

    def store_clear_credentials(self, config_id, credentials_keys=None):
        store = self.credential_store[config_id]
        for key in store.keys():
            if credentials_keys is None or key in credentials_keys:
                del store[key]

    def store_get_credentials(self, config_id):
        credentials = dict()
        store = self.credential_store[config_id]
        for key in store.keys():
            credentials[key] = store[key]
        return credentials

    def action_get_credentials(self, _object, session_id, force_ui=False):
        session = self.sessions.get(session_id)
        if session is None:
            return

        try:
            request = credential_request(session)
            if not request:
                return
            slots = [session.UserInputQueueFetch(*key) for key in request]
        except BACKEND_ERRORS:
            # Another client may already have supplied the credentials.
            self.invalid_sessions = True
            return

        config_id = self.session_configs.get(session_id)
        saved = self.store_get_credentials(config_id) if config_id is not None else {}
        inputs = []
        for slot in slots:
            name = str(slot.GetLabel())
            can_store = self.can_store_input_slot(slot)
            value = saved.get(name) if can_store else None
            inputs.append(CredentialsUserInput(name, bool(slot.GetInputMask()), value, can_store))

        def pending(*, keep_on_error=False):
            current_session = self.sessions.get(session_id)
            if current_session is None:
                return False
            try:
                status = current_session.GetStatus()
                if (status['major'] != openvpn3.StatusMajor.CONNECTION or
                        status['minor'] != openvpn3.StatusMinor.CFG_REQUIRE_USER):
                    return False
                current = credential_request(current_session)
            except (dbus.exceptions.DBusException, RuntimeError, ValueError):
                self.invalid_sessions = True
                return keep_on_error
            if current_session is session and current == request:
                return True
            if current:
                # The CLI may have supplied just the username. Ask for the rest.
                self.action_get_credentials(None, session_id, force_ui=True)
            return False

        previous = self.session_dialogs.pop(session_id, None)
        if previous is not None:
            previous.destroy()
        if (not force_ui and config_id not in self.failed_authentications
                and all(ui.value is not None for ui in inputs)):
            if pending():
                self.on_session_credentials(session_id, slots, inputs)
            return

        def current_dialog(*, close=False):
            if self.session_dialogs.get(session_id) is not dialog:
                return False
            active = pending(keep_on_error=not close)
            if (close or not active) and self.session_dialogs.get(session_id) is dialog:
                del self.session_dialogs[session_id]
            return active

        def on_cancel():
            if current_dialog(close=True):
                self.action_session_disconnect(None, session_id)

        def on_connect(user_inputs, store):
            if current_dialog(close=True):
                self.on_session_credentials(session_id, slots, user_inputs, store)

        dialog = construct_credentials_dialog(
            self.get_session_name(session_id), inputs, on_connect=on_connect,
            on_cancel=on_cancel, remain_active=current_dialog,
        )
        self.session_dialogs[session_id] = dialog

    def on_session_credentials(self, session_id, slots, user_inputs, store=None):
        session = self.sessions.get(session_id)
        if session is None:
            return
        try:
            for slot, ui in zip(slots, user_inputs):
                slot.ProvideInput(ui.value)
            session.Ready()
            session.Connect()
            self.sessions_connected.add(session_id)
        except BACKEND_ERRORS:
            # Losing a race with the CLI must not tear down its connection.
            self.invalid_sessions = True
            return

        config_id = self.session_configs.get(session_id)
        if config_id is not None and store is not None:
            if store:
                credentials = {ui.name: ui.value for ui in user_inputs if ui.can_store and ui.value}
                self.store_set_credentials(config_id, credentials)
            else:
                self.store_clear_credentials(config_id, {ui.name for ui in user_inputs})

    def on_schedule(self):
        try:
            self.check_tray()
            self.refresh_scheduled_state()
        except Exception:
            self.invalid_sessions = True
            self.invalid_ui = True
            self.warning('Scheduled refresh failed, retrying', exc_info=True)
        return GLib.SOURCE_CONTINUE

    def refresh_scheduled_state(self):
        self.debug(f'Schedule')
        if self.last_invalid + 30 < time.monotonic():
            self.debug('Forced refresh of sessions')
            self.invalid_sessions = True
        if self.invalid_sessions:
            self.last_invalid = time.monotonic()
            self.refresh_sessions()
        if self.invalid_ui:
            self.refresh_ui()
        self.multi_notifier.update()
        if not self.invalid_sessions and (self.startup_config_id or self.startup_config_name):
            config_id = self.startup_config_id or self.unique_config_ids.get(self.startup_config_name)
            if config_id not in self.configs:
                target = self.startup_config_id or self.startup_config_name
                self.warning(f'Skipping missing or ambiguous startup configuration {target!r}')
            elif not self.config_sessions[config_id]:
                self.debug(f'Starting config {config_id} as requested in startup settings.')
                self.action_config_connect(None, config_id)
            self.startup_config_id = None
            self.startup_config_name = None

    def action_config_connect(self, _object, config_id):
        self.info(f'Connect Config {config_id}')
        if config_id not in self.configs:
            return
        try:
            session = self.session_manager.NewTunnel(self.configs[config_id])
            self.settings.set_string('most-recent-configuration-id', config_id)
        except: #TODO: Catch only expected exceptions
            self.debug(traceback.format_exc())
            pass

    def forget_config(self, config_id):
        action = self.settings.get_string('startup-action')
        kind, _, name = action.partition(':')
        if action == f'STARTID:{config_id}' or (
                kind == 'STARTNAME' and self.unique_config_ids.get(name) == config_id):
            self.settings.reset('startup-action')
        if self.settings.get_string('most-recent-configuration-id') == config_id:
            self.settings.reset('most-recent-configuration-id')

        if self.startup_config_id == config_id or self.unique_config_ids.get(self.startup_config_name) == config_id:
            self.startup_config_id = None
            self.startup_config_name = None
        self.store_clear_credentials(config_id)

    def action_config_remove(self, _object, config_id):
        self.info(f'Remove Config {config_id}')
        if config_id not in self.configs:
            return
        try:
            def on_remove():
                if config_id not in self.configs:
                    return
                try:
                    self.configs[config_id].Remove()
                except BACKEND_ERRORS:
                    self.warning('Failed to remove configuration', notify=True, exc_info=True)
                    return
                self.invalid_sessions = True
                self.forget_config(config_id)
            dialog = construct_configuration_remove_dialog(name=self.get_config_name(config_id), on_remove=on_remove)
            dialog.set_visible(True)
        except: #TODO: Catch only expected exceptions
            self.debug(traceback.format_exc())
            pass

    def action_session_connect(self, _object, session_id):
        self.info(f'Connect Session {session_id}')
        if session_id not in self.sessions:
            return
        try:
            self.sessions[session_id].Connect()
        except: #TODO: Catch only expected exceptions
            self.debug(traceback.format_exc())
            pass

    def action_session_pause(self, _object, session_id):
        self.info(f'Pause Session {session_id}')
        if session_id not in self.sessions:
            return
        try:
            self.sessions[session_id].Pause()
        except: #TODO: Catch only expected exceptions
            self.debug(traceback.format_exc())
            pass

    def action_session_resume(self, _object, session_id):
        self.info(f'Resume Session {session_id}')
        if session_id not in self.sessions:
            return
        try:
            self.sessions[session_id].Resume()
        except: #TODO: Catch only expected exceptions
            self.debug(traceback.format_exc())
            pass

    def action_session_restart(self, _object, session_id):
        self.info(f'Restart Session {session_id}')
        if session_id not in self.sessions:
            return
        try:
            self.sessions[session_id].Restart()
        except: #TODO: Catch only expected exceptions
            self.debug(traceback.format_exc())
            pass

    def action_session_disconnect(self, _object, session_id):
        self.info(f'Disconnect Session {session_id}')
        if session_id not in self.sessions:
            return
        try:
            self.sessions[session_id].Disconnect()
        except BACKEND_ERRORS:
            # Disconnect invalidates the Python proxy even when D-Bus fails.
            # Without a subscription the next refresh uses the newly listed proxy.
            self.invalid_sessions = True
            unsubscribe = self.session_subscriptions.pop(session_id, None)
            if unsubscribe is not None:
                unsubscribe()
            self.warning('Could not confirm disconnection', notify=True, exc_info=True)

    def on_config_import(self, name, path):
        self.info(f'Import Config {name} {path}')
        try:
            try:
                config_description = pathlib.Path(path).read_text()
            except FileNotFoundError:
                self.error(
                    msg=f"Configuration file not found: {path}",
                    notify=False,
                    dialog=True,
                    title="Configuration Import Failed"
                )
                return
            except PermissionError:
                self.error(
                    msg=f"Permission denied accessing file: {path}",
                    notify=False,
                    dialog=True,
                    title="Configuration Import Failed"
                )
                return
            except UnicodeDecodeError:
                self.error(
                    msg=f"File encoding error: {path}\nUnable to read file as text. Please check if this is a valid OpenVPN configuration file.",
                    notify=False,
                    dialog=True,
                    title="Configuration Import Failed"
                )
                return
            except OSError as e:
                self.error(
                    msg=f"Error reading file: {path}\n{str(e)}",
                    notify=False,
                    dialog=True,
                    title="Configuration Import Failed"
                )
                return
            try:
                import_args = dict()
                if self.manager_version > 20:
                    # system_tag arrived in openvpn3-linux v21
                    import_args['system_tag'] = APPLICATION_SYSTEM_TAG
                config_obj = self.config_manager.Import(name, config_description, single_use=False, persistent=True, **import_args)
            except dbus.exceptions.DBusException as excp:
                msg = excp.get_dbus_message()
                msg = re.sub(r'^.*GDBus.Error:[^\s]*', '', msg).strip()
                self.error(
                    msg=f"Failed to import configuration {name}:\n{msg}",
                    notify=False,
                    dialog=True,
                    title="Configuration Import Failed"
                )
                return
            except Exception as e:
                self.error(
                    msg=f"Unexpected error during configuration import:\n{str(e)}",
                    notify=False,
                    dialog=True,
                    title="Configuration Import Failed"
                )
                return
            if self.manager_version >= 22:
                try:
                    v = config_obj.Validate()
                except dbus.exceptions.DBusException as excp:
                    msg = excp.get_dbus_message()
                    msg = re.sub(r'^.*GDBus.Error:[^\s]*', '', msg).strip()
                    self.error(
                        msg=f"OpenVPN Config {name} imported from {path} failed validation:\n{msg}",
                        notify=False,
                        dialog=True,
                        title="Configuration Import Failed"
                    )
                    self.info(f'Removing Config {name}')
                    config_obj.Remove()
                    return

            self.invalid_sessions = True
            self.info(msg=f'Successfully imported config {name} from {path}', notify=True)
        except:
            self.debug(traceback.format_exc())
            self.error(
                msg=f"Unexpected error importing configuration {name} from {path}",
                notify=False,
                dialog=True,
                title="Configuration Import Failed"
            )

    def action_config_import(self, _object):
        self.info(f'Import Config')
        dialog = construct_configuration_select_dialog(on_import=self.on_config_import)
        dialog.set_visible(True)

    def action_config_open(self, path):
        self.info(f'Import Config {path}')
        dialog = construct_configuration_import_dialog(path=path, on_import=self.on_config_import)
        dialog.set_visible(True)

    def action_about(self, _object):
        self.info(f'About')
        dialog = construct_about_dialog()
        dialog.set_visible(True)

    def action_quit(self, _object):
        self.info(f'Quit')
        self.release()

    def logging_notify(self, msg, title=f'{APPLICATION_NAME}', icon='active'):
        icon = f'{APPLICATION_NAME}-{icon}'
        self.multi_notifier.new_notifier(
            identifier = 'logging',
            title = title,
            body = msg,
            icon = icon,
            active = True,
            timespan = 2,
            mute_repetitions = False,
        )
        self.multi_notifier.update()

    def debug(self, msg, notify=False, *args, **kwargs):
        logging.debug(msg, *args, **kwargs)
        if notify:
            self.logging_notify(msg)

    def info(self, msg, notify=False, dialog=False, title=None, *args, **kwargs):
        logging.info(msg, *args, **kwargs)
        if notify:
            self.logging_notify(msg)

        if dialog:
            show_info_notification(title=title, message=msg)

    def warning(self, msg, notify=False, dialog=False, title=None, *args, **kwargs):
        logging.warning(msg, *args, **kwargs)
        if notify:
            self.logging_notify(msg, icon='active-error')

        if dialog:
            show_warning_notification(title=title, message=msg)

    def error(self, msg, notify=False, dialog=False, title=None, *args, **kwargs):
        logging.error(msg, *args, **kwargs)
        if notify:
            self.logging_notify(msg, icon="active-error")

        if dialog:
            show_error_dialog(title=title, message=msg)
