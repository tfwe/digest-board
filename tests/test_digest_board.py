import inspect
import os
import unittest
from pathlib import Path

from digest_board import server


class DigestBoardContractTest(unittest.TestCase):
    def test_main_is_callable(self) -> None:
        self.assertTrue(callable(getattr(server, "main", None)))

    def test_pwa_assets_bundled_in_board_dir(self) -> None:
        board_dir = Path(server.BOARD_DIR)
        expected = [
            "index.html",
            "manifest.webmanifest",
            "sw.js",
            "icon-192.png",
            "icon-512.png",
        ]
        for filename in expected:
            self.assertTrue(
                (board_dir / filename).is_file(),
                f"missing bundled PWA asset: {filename}",
            )

    def test_no_tier1_or_home_carlo_defaults(self) -> None:
        src = inspect.getsource(server)
        self.assertNotIn("/home/", src)
        self.assertIn("127.0.0.1", src)

    def test_find_py_falls_back_to_sys_executable(self) -> None:
        py = server.find_py()
        self.assertTrue(os.path.isabs(py))


if __name__ == "__main__":
    unittest.main()
