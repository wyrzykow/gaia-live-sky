from pathlib import Path
import shutil
import subprocess
import unittest


class FrontendTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is optional for frontend checks")
    def test_completion_estimate_handles_pauses_restarts_and_split_tiles(self):
        result = subprocess.run(
            [shutil.which("node"), str(Path(__file__).with_name("check_progress.cjs"))],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
