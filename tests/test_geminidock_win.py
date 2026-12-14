"""Automated unit & mock-UIA end-to-end tests for GeminiDock Windows MVP."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from geminidock_win.mcp_server import handle_request
from geminidock_win.platform_utils import (
    file_lock,
    is_pid_alive,
    windows_to_wsl_path,
    wsl_to_windows_path,
)
from geminidock_win.cdp_backend import cdp_doctor
from geminidock_win.runner import dispatch_task, has_done_marker, list_tasks, main as runner_main, pack_context_files, run_doctor


class TestPlatformUtils(unittest.TestCase):
    def test_wsl_windows_path_conversion(self):
        self.assertEqual(wsl_to_windows_path("/mnt/c/Users/luckydorothy/proj"), r"C:\Users\luckydorothy\proj")
        self.assertEqual(wsl_to_windows_path("/mnt/d"), "D:\\")
        self.assertEqual(windows_to_wsl_path(r"C:\Users\luckydorothy\proj"), "/mnt/c/Users/luckydorothy/proj")
        self.assertEqual(wsl_to_windows_path("/home/user/repo"), "/home/user/repo")

    def test_file_lock_acquire_and_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            lp = Path(tmp) / "dispatch.lock"
            with file_lock(lp, timeout_sec=2.0):
                self.assertTrue(lp.exists())
            with file_lock(lp, timeout_sec=2.0):
                self.assertTrue(lp.exists())

    def test_current_pid_is_alive(self):
        self.assertTrue(is_pid_alive(os.getpid()))
        self.assertFalse(is_pid_alive(-1))


class TestRunnerAndMockUia(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.proj = self.root / "demo_repo"
        self.proj.mkdir()
        self.state = self.root / "state"
        self._prev_state = os.environ.get("GEMINIDOCK_STATE_DIR")
        self._prev_mock = os.environ.get("GEMINIDOCK_MOCK_UIA")
        self._prev_delay = os.environ.get("GEMINIDOCK_MOCK_DELAY_SEC")
        os.environ["GEMINIDOCK_STATE_DIR"] = str(self.state)
        os.environ["GEMINIDOCK_MOCK_UIA"] = "1"
        os.environ["GEMINIDOCK_MOCK_DELAY_SEC"] = "0.01"

    def tearDown(self):
        for key, prev in [
            ("GEMINIDOCK_STATE_DIR", self._prev_state),
            ("GEMINIDOCK_MOCK_UIA", self._prev_mock),
            ("GEMINIDOCK_MOCK_DELAY_SEC", self._prev_delay),
        ]:
            if prev is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = prev
        self._tmp.cleanup()

    def test_done_marker_detection(self):
        self.assertTrue(has_done_marker("hello\nDONE\n"))
        self.assertTrue(has_done_marker("hello\n`DONE`  \r\n"))
        self.assertFalse(has_done_marker("still running..."))
        self.assertFalse(has_done_marker("DONE\nnot the last line"))

    def test_doctor_in_mock_mode(self):
        code, summary = run_doctor(mock=True)
        self.assertEqual(code, 0)
        self.assertEqual(summary["fail"], 0)

    def test_end_to_end_dispatch_and_status(self):
        code, rec = dispatch_task(
            project_dir_raw=str(self.proj),
            brief_text="Write unit tests for parser.py",
            timeout_min=0.2,
            poll_sec=0.05,
            mock=True,
        )
        self.assertEqual(code, 0)
        self.assertEqual(rec["status"], "completed")
        result_path = Path(rec["result_path"])
        self.assertTrue(result_path.is_file())
        self.assertTrue(has_done_marker(result_path.read_text(encoding="utf-8")))

        all_tasks = list_tasks(show_all=True)
        self.assertEqual(len(all_tasks), 1)
        self.assertEqual(all_tasks[0]["task_id"], rec["task_id"])

    def test_cli_shorthand_dispatch(self):
        brief = self.root / "brief.md"
        brief.write_text("Refactor utils.py", encoding="utf-8")
        exit_code = runner_main(["--mock", "--dir", str(self.proj), "--brief", str(brief), "--poll", "0.05", "--timeout", "0.2"])
        self.assertEqual(exit_code, 0)

    def test_pack_context_files(self):
        sample = self.proj / "hello.py"
        sample.write_text("print('hi')\nprint('bye')\n", encoding="utf-8")
        packed = pack_context_files(self.proj, ["hello.py", "missing.py"])
        self.assertIn("1: print('hi')", packed)
        self.assertIn("missing.py` (NOT FOUND)", packed)

    def test_cdp_doctor_shape(self):
        res = cdp_doctor(self.state, port=19999)
        self.assertIsInstance(res, dict)
        self.assertIn("chrome_exe", res)
        self.assertIn("cdp_reachable", res)


class TestMcpServer(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.proj = self.root / "mcp_repo"
        self.proj.mkdir()
        os.environ["GEMINIDOCK_STATE_DIR"] = str(self.root / "state")
        os.environ["GEMINIDOCK_MOCK_UIA"] = "1"
        os.environ["GEMINIDOCK_MOCK_DELAY_SEC"] = "0.01"
        os.environ["GEMINIDOCK_POLL_SEC"] = "0.05"

    def tearDown(self):
        for k in ("GEMINIDOCK_STATE_DIR", "GEMINIDOCK_MOCK_UIA", "GEMINIDOCK_MOCK_DELAY_SEC", "GEMINIDOCK_POLL_SEC"):
            os.environ.pop(k, None)
        self._tmp.cleanup()

    def test_mcp_initialize_and_tools_list(self):
        init_resp = handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "gemini-app")

        tools_resp = handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        names = [t["name"] for t in tools_resp["result"]["tools"]]
        self.assertEqual(names, ["dispatch", "followup", "status", "doctor"])

    def test_mcp_dispatch_and_followup(self):
        resp = handle_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "dispatch",
                    "arguments": {"dir": str(self.proj), "brief_text": "Check README", "timeout": 0.2},
                },
            }
        )
        self.assertFalse(resp["result"].get("isError", False))
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertTrue(Path(payload["result_path"]).is_file())
        self.assertIn("DONE", payload["result"])
        self.assertTrue(payload["conv_id"])

        follow = handle_request(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "followup",
                    "arguments": {
                        "conv_id": payload["conv_id"],
                        "dir": str(self.proj),
                        "text": "Also add edge case tests",
                        "timeout": 0.2,
                    },
                },
            }
        )
        self.assertFalse(follow["result"].get("isError", False))

    def test_mcp_stdio_subprocess(self):
        repo_dir = Path(__file__).resolve().parent.parent
        env = os.environ.copy()
        env["PYTHONPATH"] = str(repo_dir)
        req_line = json.dumps({"jsonrpc": "2.0", "id": 9, "method": "tools/list"}) + "\n"
        proc = subprocess.run(
            [sys.executable, "-m", "geminidock_win.mcp_server"],
            input=req_line,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=env,
            timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(data["id"], 9)
        self.assertEqual(len(data["result"]["tools"]), 4)


if __name__ == "__main__":
    unittest.main()
