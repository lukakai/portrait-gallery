import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch


APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

from web_server import GalleryServer  # noqa: E402


class ServiceRestartTest(unittest.TestCase):
    @staticmethod
    def _make_server() -> GalleryServer:
        server = GalleryServer.__new__(GalleryServer)
        server.config = {"gallery": {}}
        server._restart_scheduled = False
        server._restart_service_manager = "python"
        return server

    def test_launchd_detection_requires_current_pid_and_keepalive(self):
        server = self._make_server()
        output = """
        gui/501/com.lukai.portrait-gallery = {
            pid = 4321
            properties = keepalive | runatload
        }
        """
        completed = subprocess.CompletedProcess([], 0, output, "")
        with (
            patch("web_server.sys.platform", "darwin"),
            patch("web_server.os.getpid", return_value=4321),
            patch("web_server.os.getuid", return_value=501),
            patch("web_server.subprocess.run", return_value=completed) as run,
        ):
            self.assertTrue(server._launchd_manages_current_process())

        run.assert_called_once_with(
            ["/bin/launchctl", "print", "gui/501/com.lukai.portrait-gallery"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )

    def test_managed_restart_exits_for_launchd_without_spawning_child(self):
        server = self._make_server()
        loop = MagicMock()
        with (
            patch.object(server, "_launchd_manages_current_process", return_value=True),
            patch("web_server.asyncio.get_running_loop", return_value=loop),
            patch("web_server.subprocess.Popen") as popen,
        ):
            scheduled, message = server._schedule_python_restart("test", delay=0.5)

        self.assertTrue(scheduled)
        self.assertIn("launchd", message)
        self.assertEqual("launchd", server._restart_service_manager)
        loop.call_later.assert_called_once()
        self.assertEqual(0.5, loop.call_later.call_args.args[0])
        popen.assert_not_called()
