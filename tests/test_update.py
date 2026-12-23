import datetime
import importlib.util
import pathlib
import unittest

path = pathlib.Path(__file__).resolve().parent.parent / "scripts/update-yt-dlp.py"
spec = importlib.util.spec_from_file_location("update", path)
update = importlib.util.module_from_spec(spec)
spec.loader.exec_module(update)
NOW = datetime.datetime(2026, 12, 20, 12, tzinfo=datetime.timezone.utc)


def out(day, yanked=False):
    return [{"yanked": yanked, "upload_time_iso_8601": f"2026-12-{day:02}T11:00:00.000000Z"}]


class Newest(unittest.TestCase):
    def test_takes_the_newest(self):
        self.assertEqual(update.newest({"2026.9.30": out(1), "2026.12.2": out(2)}, NOW), "2026.12.2")

    def test_skips_new_withdrawn_empty_and_prerelease(self):
        releases = {"2026.12.1": out(1), "2026.12.20": out(20), "2026.12.10": out(10, True),
                    "2026.12.11": [], "2026.12.12.dev0": out(12)}
        self.assertEqual(update.newest(releases, NOW), "2026.12.1")


if __name__ == "__main__":
    unittest.main()
