import os
import tempfile
import unittest
from unittest import mock

from aerplay import vlc


class Offer(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dest = os.path.join(folder.name, "vlc/lua/extensions/aerplay.lua")
        self.here = os.path.join(folder.name, "present")
        with open(self.here, "w") as fh:
            fh.write("#!/bin/sh\n")
        os.chmod(self.here, 0o755)
        for name, value in (("DEST", self.dest), ("LUA", (self.here,)), ("COMMANDS", (self.here,))):
            self.patch(name, value)
        which = mock.patch.object(vlc.shutil, "which", return_value="/usr/bin/vlc")
        self.which = which.start()
        self.addCleanup(which.stop)

    def patch(self, name, value):
        patch = mock.patch.object(vlc, name, value)
        patch.start()
        self.addCleanup(patch.stop)

    def read(self, path):
        with open(path) as fh:
            return fh.read()

    def test_added_once(self):
        self.assertTrue(vlc.can_add())
        self.assertFalse(vlc.added())       # asking changes nothing
        vlc.add()
        self.assertEqual(self.read(self.dest), self.read(vlc.source()))
        self.assertEqual(os.listdir(os.path.dirname(self.dest)), ["aerplay.lua"])
        self.assertFalse(vlc.can_add())

    def test_not_offered_where_it_cannot_work(self):
        self.which.return_value = None      # no VLC, or only the Flatpak
        self.assertFalse(vlc.can_add())
        self.which.return_value = "/usr/bin/vlc"
        for name in ("LUA", "COMMANDS", "SOURCES"):
            with mock.patch.object(vlc, name, ("/nonexistent",)):
                self.assertFalse(vlc.can_add(), name)

    def test_update_never_adds(self):
        vlc.refresh()
        self.assertFalse(vlc.added())
        vlc.add()
        with open(self.dest, "w") as fh:
            fh.write("an earlier version")
        vlc.refresh()
        self.assertEqual(self.read(self.dest), self.read(vlc.source()))
