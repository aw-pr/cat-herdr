import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

if __package__:
    from . import _isolated_environment
else:
    import _isolated_environment

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import als_alerts
from src.cat_herdr import als_alerts as installed_alerts


class DocumentCacheTest(unittest.TestCase):
    def test_a_rewritten_file_keeps_one_reading(self):
        for module in (als_alerts, installed_alerts):
            with self.subTest(module=module.__name__), tempfile.TemporaryDirectory() as folder:
                path = Path(folder) / "budget.json"
                before = len(module._documents)
                for tick in range(5):
                    path.write_text(json.dumps({"idle_ticks_used": tick}))
                    os.utime(path, ns=(tick, tick))
                    self.assertEqual(module.document(path), {"idle_ticks_used": tick})
                self.assertEqual(len(module._documents), before + 1)
                path.unlink()
                self.assertEqual(module.document(path), {})
                self.assertEqual(len(module._documents), before)


if __name__ == "__main__":
    unittest.main()
