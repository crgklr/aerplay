"""The settings of the app's earlier name are copied once, and never touched."""
import os
import tempfile
import unittest
from unittest import mock

from aerplay import core


class CarryOver(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.old, self.new = os.path.join(folder.name, "old"), os.path.join(folder.name, "new")
        for name, value in (("OLD_CONFIG_DIR", self.old), ("CONFIG_DIR", self.new)):
            patch = mock.patch.object(core, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def write(self, folder, text):
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, "config.json"), "w") as fh:
            fh.write(text)

    def read(self, folder):
        with open(os.path.join(folder, "config.json")) as fh:
            return fh.read()

    def test_copied_when_new(self):
        self.write(self.old, "old")
        core.carry_over_settings()
        self.assertEqual((self.read(self.new), self.read(self.old)), ("old", "old"))

    def test_never_over_existing_settings(self):
        self.write(self.old, "old")
        self.write(self.new, "new")
        core.carry_over_settings()
        self.assertEqual(self.read(self.new), "new")

    def test_nothing_to_copy(self):
        core.carry_over_settings()
        self.assertFalse(os.path.exists(self.new))


if __name__ == "__main__":
    unittest.main()
