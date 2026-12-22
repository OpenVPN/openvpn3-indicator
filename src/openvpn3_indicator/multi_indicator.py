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

import logging
import uuid

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gio, GLib, Gtk
try:
    gi.require_version('AyatanaAppIndicator3', '0.1')
    from gi.repository import AyatanaAppIndicator3 as AppIndicator3
except (ValueError, ImportError):
    gi.require_version('AppIndicator3', '0.1')
    from gi.repository import AppIndicator3

from openvpn3_indicator.about import *

WATCHER = 'org.kde.StatusNotifierWatcher'
WATCHER_PATH = '/StatusNotifierWatcher'
REGISTRATION_INTERVAL_MS = 30000

###
#
# MultiIndicator
#
###

class MultiIndicator():

    @property
    def identifier(self):
        return self._identifier

    def sub_identifier(self, num):
        if num == 0:
            return f'{self.identifier}'
        return f'{self.identifier}-{num}'

    def sub_indicator(self, num):
        while len(self._sub_indicators) <= num:
            sub = AppIndicator3.Indicator.new(
                self.sub_identifier(len(self._sub_indicators)),
                self.default_icon,
                self.default_category
                )
            sub.set_ordering_index(num)
            self._sub_indicators.append(sub)
        return self._sub_indicators[num]

    def __init__(self, identifier):
        self._identifier = identifier
        self._sub_indicators = list()
        self._indicators = dict()
        self.default_icon = f'{APPLICATION_NAME}'
        self.default_description = f'{APPLICATION_TITLE}'
        self.default_title = f'{APPLICATION_TITLE}'
        self.default_category = AppIndicator3.IndicatorCategory.SYSTEM_SERVICES
        self.invalid = False
        self._ready = True
        self._watch = None
        self._bus = None
        self._owner = None
        self._host_signal = None
        self._check_source = None
        self._pending = None

    @property
    def ready(self):
        return self._ready

    def watch(self):
        """Wait for a tray host without blocking the GTK main loop."""
        if self._watch is not None:
            return
        self._ready = False
        self._watch = Gio.bus_watch_name(
            Gio.BusType.SESSION, WATCHER, Gio.BusNameWatcherFlags.NONE,
            self._watcher_changed, self._watcher_changed,
        )

    def _watcher_changed(self, bus, name, owner=None):
        # AppIndicator follows the watcher itself. Recreating the items here
        # could export their D-Bus paths twice while the old items are alive.
        self._disconnect_watcher()
        if not owner:
            logging.info('Waiting for the desktop tray')
            return
        self._bus = bus
        self._owner = owner
        self._host_signal = bus.signal_subscribe(
            owner, WATCHER, None, WATCHER_PATH, None, Gio.DBusSignalFlags.NONE, self._host_changed,
        )
        self._check_registration()

    def _disconnect_watcher(self):
        self._cancel_check()
        if self._host_signal is not None:
            self._bus.signal_unsubscribe(self._host_signal)
            self._host_signal = None
        self._bus = None
        self._owner = None
        self._ready = False

    def _host_changed(self, bus, sender, path, interface, signal, parameters):
        if sender == self._owner and signal in ('StatusNotifierHostRegistered', 'StatusNotifierHostUnregistered'):
            self._ready = False
            self._schedule_check(0)

    def _cancel_check(self):
        if self._check_source is not None:
            GLib.source_remove(self._check_source)
            self._check_source = None
        if self._pending is not None:
            self._pending.cancel()
            self._pending = None

    def _schedule_check(self, delay):
        self._cancel_check()
        self._check_source = GLib.timeout_add(delay, self._check_registration)

    def _check_registration(self):
        self._check_source = None
        self._pending = Gio.Cancellable()
        self._bus.call(
            self._owner, WATCHER_PATH, 'org.freedesktop.DBus.Properties', 'GetAll',
            GLib.Variant('(s)', (WATCHER,)), GLib.VariantType.new('(a{sv})'),
            Gio.DBusCallFlags.NONE, 3000, self._pending, self._registration_received, self._pending,
        )
        return GLib.SOURCE_REMOVE

    def _registration_received(self, bus, result, request):
        if request is not self._pending:
            return
        self._pending = None
        try:
            properties, = bus.call_finish(result).unpack()
        except GLib.Error as exc:
            logging.debug('Cannot read tray watcher properties: %s', exc)
            self._schedule_check(2000)
            return

        was_ready = self._ready
        self._ready = properties.get('IsStatusNotifierHostRegistered', True)
        if not self._ready:
            self._schedule_check(1000)
            return
        if not was_ready:
            # Give the library time to register before checking the new host.
            self._schedule_check(1000)
            self.update()
            return
        self._schedule_check(REGISTRATION_INTERVAL_MS)
        if 'RegisteredStatusNotifierItems' in properties:
            self._verify_registration(bus.get_unique_name(), set(properties['RegisteredStatusNotifierItems']))

    def _verify_registration(self, sender, registered):
        for target in self._sub_indicators:
            if target.get_status() != AppIndicator3.IndicatorStatus.ACTIVE:
                continue
            server = target.get_property('dbus-menu-server')
            if server is None:
                continue
            # The menu is a child of the item. GNOME and Plasma report the
            # item path alone, prefixed with the bus name, or separated by @.
            path = server.get_property('dbus-object').rsplit('/', 1)[0]
            if registered.isdisjoint((path, sender + path, sender + '@' + path)):
                # Both AppIndicator libraries retry registration on this write.
                logging.info('Restoring missing tray registration for %s', path)
                target.set_property('icon-name', target.get_property('icon-name'))

    def invalidate(self):
        self.invalid = True

    class Indicator():

        @property
        def parent(self):
            return self._parent

        @property
        def identifier(self):
            return self._identifier

        def __init__(self, parent, identifier, active=False, icon=None, description=None, title=None, order_key=None, menu=None):
            self._parent = parent
            self._identifier = identifier
            self._active = active
            self._icon = icon or self.parent.default_icon
            self._description = description or self.parent.default_description
            self._title = title or self.parent.default_title
            self._order_key = order_key or self.identifier
            self._menu = menu
            self._menu_key = None

        def close(self):
            if self.parent:
                self.parent.del_indicator(self)

        @property
        def active(self):
            return self._active
        @active.setter
        def active(self, active):
            active = bool(active)
            if self._active != active:
                self._active = active
                if self.parent:
                    self.parent.invalidate()

        @property
        def icon(self):
            return self._icon
        @icon.setter
        def icon(self, icon):
            icon = str(icon)
            if self._icon != icon:
                self._icon = icon
                if self.parent and self.active:
                    self.parent.invalidate()

        @property
        def description(self):
            return self._description
        @description.setter
        def description(self, description):
            description = str(description)
            if self._description != description:
                self._description = description
                if self.parent and self.active:
                    self.parent.invalidate()

        @property
        def title(self):
            return self._title
        @title.setter
        def title(self, title):
            title = str(title)
            if self._title != title:
                self._title = title
                if self.parent and self.active:
                    self.parent.invalidate()

        @property
        def order_key(self):
            return self._order_key
        @order_key.setter
        def order_key(self, order_key):
            order_key = str(order_key)
            if self._order_key != order_key:
                self._order_key = order_key
                if self.parent and self.active:
                    self.parent.invalidate()

        @property
        def menu(self):
            return self._menu
        @menu.setter
        def menu(self, menu):
            if self._menu != menu:
                self._menu = menu
                self._menu_key = None
                if self.parent and self.active:
                    self.parent.invalidate()

        def update_menu(self, key, build, *args):
            if self.menu is None or self._menu_key != key:
                self.menu = build(*args)
                self._menu_key = key

    def new_indicator(self, **kwargs):
        identifier = str(uuid.uuid4())
        indicator = self.Indicator(self, identifier, **kwargs)
        self._indicators[identifier] = indicator
        logging.debug(f'Created Indicator {identifier}')
        if indicator.active:
            self.invalidate()
        return indicator

    def del_indicator(self, indicator):
        if indicator.parent == self:
            if indicator.identifier in self._indicators:
                del self._indicators[indicator.identifier]
                if indicator.active:
                    self.invalidate()
                logging.debug(f'Destroyed Indicator {indicator.identifier}')
            indicator._parent = None

    def commit_indicator(self, indicator, num):
        target = self.sub_indicator(num)
        target.set_icon_full(indicator.icon, indicator.description)
        target.set_title(indicator.title)
        # Reattaching the same menu can close it on the tray host.
        if indicator.menu is None or target.get_menu() is not indicator.menu:
            target.set_menu(indicator.menu if indicator.menu is not None else Gtk.Menu())
            # A reply already in flight cannot include this registration.
            if self._owner:
                self._schedule_check(1000)
        target.set_status(AppIndicator3.IndicatorStatus.ACTIVE)

    def hide_indicator(self, num):
        target = self.sub_indicator(num)
        if target.get_status() != AppIndicator3.IndicatorStatus.PASSIVE:
            target.set_menu(Gtk.Menu())
            target.set_status(AppIndicator3.IndicatorStatus.PASSIVE)

    def update(self):
        if self.invalid and self._ready:
            logging.debug('Repairing Indicators')
            indicators = list()
            for indicator in self._indicators.values():
                if indicator.active:
                    indicators.append(indicator)
            num = 0
            for indicator in sorted(indicators, key=lambda i : i.order_key):
                self.commit_indicator(indicator, num)
                num += 1
            for other in range(num, len(self._sub_indicators)):
                self.hide_indicator(other)
            self.invalid=False

    def close(self):
        if self._watch is not None:
            Gio.bus_unwatch_name(self._watch)
            self._watch = None
        self._disconnect_watcher()
        for target in self._sub_indicators:
            target.set_status(AppIndicator3.IndicatorStatus.PASSIVE)
        for indicator in list(self._indicators.values()):
            indicator.close()
        self._sub_indicators.clear()
