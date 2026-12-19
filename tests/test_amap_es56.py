import os
import shutil
import subprocess
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JS_TEST = os.path.join(REPO_ROOT, "tests", "test_amap_es56.js")


class TestAmapEs56(unittest.TestCase):
    def test_amap_es56_node_suite(self):
        node = shutil.which("node")
        self.assertIsNotNone(node, "node is required to run tests/test_amap_es56.js")
        proc = subprocess.run(
            [node, JS_TEST],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"tests/test_amap_es56.js failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}",
        )


if __name__ == "__main__":
    unittest.main()
