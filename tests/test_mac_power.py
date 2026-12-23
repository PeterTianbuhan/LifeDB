import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from components.desktop import mac_power
from lifedb import CodeMode
from lifedb.registry import Registry

LOG = """2025-01-02 23:00:00 -0800 Sleep   Entering Sleep state due to 'test'
2025-01-02 23:00:01 -0800 Wake Requests    [some scheduled service]
2025-01-02 23:11:08 -0800 DarkWake    DarkWake from Normal Sleep [test]
2025-01-02 23:11:08 -0800 Wake    DarkWake to FullWake from Normal Sleep
2025-01-02 23:40:00 -0800 Wake    Wake from Deep Idle [test]
2025-01-02 23:40:01 -0800 WakeTime   WakeTime: 3 ms
"""


class PowerTest(unittest.TestCase):
    def test_refresh_and_query_using_only_registered_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(mac_power.subprocess, "Popen") as start:
                root = Path(tmp)
                process = start.return_value.__enter__.return_value
                process.stdout = LOG.splitlines()
                process.wait.return_value = 0
                for _ in range(2):
                    self.assertEqual(mac_power.collect(root), 4)
                self.assertNotIn(b"scheduled service", (root / "power.sqlite").read_bytes())
                process.wait.return_value = 1
                process.stdout = LOG.splitlines()[:1]
                with self.assertRaises(ValueError):
                    mac_power.collect(root)
                process.wait.return_value = 0
                process.stdout = ["no data"]
                with self.assertRaises(ValueError):
                    mac_power.collect(root)
            registry = Registry(root / "catalog.sqlite", root)
            registry.register(
                "mac_power", "power.sqlite", "power", ["seq", "at", "event"], "Device transitions"
            )
            data = CodeMode(root, registry=registry).execute(
                'sql("SELECT at,event FROM mac_power ORDER BY seq", compact=True)'
            )["result"]
            self.assertEqual(data["rows"][0], ["2025-01-03T15:00:00.000000+08:00", "sleep"])
            self.assertEqual([r[1] for r in data["rows"]], ["sleep", "darkwake", "wake", "wake"])
