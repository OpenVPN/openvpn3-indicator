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
import queue
import threading
import traceback

from gi.repository import GLib

###
#
# Worker
#
###

class Worker:
    '''Runs blocking calls on one thread and reports back on the main loop.

    The OpenVPN 3 services answer through D-Bus, and every call to them can
    block: the openvpn3 module retries its ping with sleeps when a manager is
    slow, and a session whose backend died does not answer at all.  None of
    that may happen on the main loop.  A frozen main loop does not answer the
    status notifier host either, which then drops the tray item, and nothing
    can bring it back until the process is responsive again.

    Jobs run one after another in the order they were submitted, so a
    Disconnect submitted after a Connect runs after it.  The result or the
    exception of a job is delivered to the callbacks on the main loop.
    '''

    def __init__(self, name):
        self.queue = queue.SimpleQueue()
        self.thread = threading.Thread(target=self.run, name=name, daemon=True)
        self.thread.start()

    def submit(self, function, *args, done=None, failed=None):
        '''Queue function(*args) for the worker thread.

        done(result) or failed(exception) is called on the main loop once the
        job has finished.  The function must not touch application state:
        it runs concurrently with the main loop.
        '''
        self.queue.put((function, args, done, failed))

    def run(self):
        while True:
            # Jobs are executed in a separate method so that their arguments
            # and results are released on this thread: objects of the openvpn3
            # module make D-Bus calls when they are garbage collected.
            self.execute(*self.queue.get())

    def execute(self, function, args, done, failed):
        try:
            result = function(*args)
        except Exception as excp:
            logging.debug(traceback.format_exc())
            if failed is not None:
                GLib.idle_add(self.deliver, failed, excp)
        else:
            if done is not None:
                GLib.idle_add(self.deliver, done, result)

    @staticmethod
    def deliver(callback, argument):
        callback(argument)
        return GLib.SOURCE_REMOVE
