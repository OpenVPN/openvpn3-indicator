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

###
#
# FollowingBus
#
###

class FollowingBus:
    '''A D-Bus connection whose proxies follow a service across restarts.

    dbus-python resolves a well-known bus name to the unique name of its
    current owner when a proxy object is created, unless it is asked to
    follow name owner changes.  The openvpn3 module creates its proxies
    without asking for that, so once a manager has exited (they do after
    a few idle minutes, the configuration manager by default after three)
    every call through such a proxy fails for good, and so does the signal
    subscription on it.  Handing the module this wrapper instead of the
    connection makes every proxy address the well-known name, which also
    starts the service again when needed.
    '''

    def __init__(self, bus):
        self._bus = bus

    def get_object(self, bus_name, object_path, **kwargs):
        kwargs.setdefault('follow_name_owner_changes', True)
        return self._bus.get_object(bus_name, object_path, **kwargs)

    def __getattr__(self, name):
        return getattr(self._bus, name)
