"""Core CLI runner for GeminiDock Windows MVP.

Handles:
  - Isolated .gemini-task/<task_id>/ handoff directory creation
  - Serialized dispatch lock (cross-platform msvcrt / fcntl)
  - Prompt dispatch via uia_helper.py (pure Python UIA COM)
  - Polling result.md until trailing DONE marker + optional auto-confirm
  - Task status ledger & doctor/inspect diagnostics
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from . import __version__
from .platform_utils import (
    IS_WINDOWS,
    file_lock,
    format_for_gemini_app,
    get_state_dir,
    log_event,
    normalize_project_dir,
    read_json,
    write_json_atomic,
)
from .uia_helper import UiaResult, run_helper

EXIT_OK = 0
EXIT_NO_WINDOW = 10
EXIT_UIA_ERROR = 14
EXIT_TIMEOUT = 124


def has_done_marker(text: str) -> bool:
    lines = text.rstrip().splitlines()
    return bool(lines and lines[-1].strip("`*_ \t\r") == "DONE")


def build_wrapped_prompt(project_dir: Path, task_id: str, brief_text: str, result_path: Path, is_followup: bool = False) -> str:
    win_project = format_for_gemini_app(project_dir)
    win_result = format_for_gemini_app(result_path)
    header = (
        f"[GeminiDock Windows Task · {task_id}]\n"
        f"PROJECT_DIR: {win_project}\n"
        f"RESULT_PATH: {win_result}\n"
    )
    if not is_followup:
        header += (
            "ISOLATION_RULE: Treat this as a brand-new independent task inside PROJECT_DIR. "
            "Do not assume context from unrelated prior tasks.\n"
        )
    else:
        header += "FOLLOWUP_RULE: Continue inside this conversation and overwrite RESULT_PATH with the updated final report.\n"

    footer = (
        "\n\n---\n"
        f"MANDATORY OUTPUT CONTRACT: When finished, write your complete report to `{win_result}` "
        "and end the very last line of that file with exact marker `DONE`."
    )
    return f"{header}\n{brief_text.strip()}{footer}\n"


def _tasks_dir() -> Path:
    d = get_state_dir() / "tasks"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _save_task_record(task_id: str, record: dict[str, Any]) -> None:
    write_json_atomic(_tasks_dir() / f"{task_id}.json", record)


def _call_uia(command: str, mock: bool = False, **kwargs: Any) -> UiaResult:
    ns = argparse.Namespace(mock=mock, **kwargs)
    return run_helper(command, ns, state_dir=get_state_dir())


def dispatch_task(
    project_dir_raw: str,
    brief_text: str,
    timeout_min: float = 15.0,
    poll_sec: float = 2.0,
    conv_id: str = "",
    auto_confirm: bool = True,
    allow_focus_fallback: bool = False,
    mock: bool = False,
) -> tuple[int, dict[str, Any]]:
    project_dir = normalize_project_dir(project_dir_raw)
    if not project_dir.is_dir():
        msg = f"Project directory does not exist: {project_dir}"
        log_event("error", msg)
        return 2, {"error": msg}

    task_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    handoff_dir = project_dir / ".gemini-task" / task_id
    handoff_dir.mkdir(parents=True, exist_ok=True)
    brief_file = handoff_dir / "brief.md"
    result_file = handoff_dir / "result.md"

    wrapped = build_wrapped_prompt(
        project_dir=project_dir,
        task_id=task_id,
        brief_text=brief_text,
        result_path=result_file,
        is_followup=bool(conv_id),
    )
    brief_file.write_text(wrapped, encoding="utf-8")

    started_iso = datetime.datetime.now().astimezone().isoformat()
    record: dict[str, Any] = {
        "task_id": task_id,
        "status": "dispatching",
        "dir": str(project_dir),
        "brief_path": str(brief_file),
        "result_path": str(result_file),
        "conv_id": conv_id,
        "pid": os.getpid(),
        "started_at": started_iso,
        "updated_at": started_iso,
    }
    _save_task_record(task_id, record)

    # Hold dispatch lock ONLY during UIA injection so multiple tasks can run concurrently
    lock_path = get_state_dir() / "dispatch.lock"
    try:
        with file_lock(lock_path, timeout_sec=60.0):
            res = _call_uia(
                "send",
                mock=mock,
                text="",
                text_file=str(brief_file),
                conv_id=conv_id,
                allow_focus_fallback=allow_focus_fallback,
            )
    except TimeoutError as exc:
        record["status"] = "lock_timeout"
        record["error"] = str(exc)
        _save_task_record(task_id, record)
        return EXIT_TIMEOUT, record

    if not res.ok:
        record["status"] = "failed"
        record["error"] = res.message
        record["updated_at"] = datetime.datetime.now().astimezone().isoformat()
        _save_task_record(task_id, record)
        log_event("error", f"Task {task_id} dispatch failed: {res.message}")
        return (res.code or EXIT_UIA_ERROR), record

    resolved_conv_id = str(res.data.get("conv_id") or conv_id or "")
    record["conv_id"] = resolved_conv_id
    record["status"] = "running"
    record["uia_method"] = res.data.get("method", "")
    if "fg_ms" in res.data:
        record["fg_ms"] = res.data["fg_ms"]
    record["updated_at"] = datetime.datetime.now().astimezone().isoformat()
    _save_task_record(task_id, record)
    log_event("info", f"Dispatched task {task_id} (conv_id={resolved_conv_id}) to {project_dir}")

    pre_copy_count = res.data.get("pre_copy_count")
    # Poll result.md until trailing DONE or UIA Copy auto-capture completes
    deadline = time.monotonic() + max(1.0, timeout_min * 60.0)
    sleep_interval = max(0.05, poll_sec)
    while time.monotonic() < deadline:
        if result_file.is_file():
            content = result_file.read_text(encoding="utf-8", errors="replace")
            if has_done_marker(content):
                record["status"] = "completed"
                record["updated_at"] = datetime.datetime.now().astimezone().isoformat()
                _save_task_record(task_id, record)
                log_event("info", f"Task {task_id} completed -> {result_file}")
                return EXIT_OK, record

        if not mock and isinstance(pre_copy_count, int):
            cap = _call_uia("capture", mock=False, min_copy_count=pre_copy_count + 1)
            if cap.ok and cap.data.get("ready") and cap.data.get("text"):
                captured = str(cap.data["text"]).rstrip()
                if not has_done_marker(captured):
                    captured = f"{captured}\n\nDONE\n"
                else:
                    captured = f"{captured}\n"
                result_file.write_text(captured, encoding="utf-8")
                record["status"] = "completed"
                record["capture_mode"] = "uia_copy_invoke"
                record["updated_at"] = datetime.datetime.now().astimezone().isoformat()
                _save_task_record(task_id, record)
                log_event("info", f"Task {task_id} captured via UIA Copy -> {result_file}")
                return EXIT_OK, record

        if auto_confirm:
            _call_uia("confirm", mock=mock)

        time.sleep(sleep_interval)

    record["status"] = "timeout"
    record["error"] = f"Timed out after {timeout_min} min waiting for DONE in {result_file}"
    record["updated_at"] = datetime.datetime.now().astimezone().isoformat()
    _save_task_record(task_id, record)
    log_event("warn", f"Task {task_id} timed out")
    return EXIT_TIMEOUT, record


def list_tasks(show_all: bool = False) -> list[dict[str, Any]]:
    items = []
    for p in sorted(_tasks_dir().glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True):
        data = read_json(p)
        if not data:
            continue
        if show_all or data.get("status") in {"dispatching", "running"}:
            items.append(data)
    return items[: (50 if show_all else 20)]


def run_doctor(mock: bool = False) -> tuple[int, dict[str, Any]]:
    checks: list[dict[str, str]] = []
    state_dir = get_state_dir()

    checks.append({"name": "python", "status": "PASS", "detail": f"{sys.version.split()[0]} ({sys.platform})"})
    checks.append({"name": "state_dir", "status": "PASS", "detail": str(state_dir)})

    if IS_WINDOWS and not mock:
        try:
            import uiautomation  # type: ignore  # noqa: F401

            checks.append({"name": "uiautomation_pkg", "status": "PASS", "detail": "uiautomation installed"})
        except ImportError:
            checks.append({"name": "uiautomation_pkg", "status": "FAIL", "detail": "Run scripts/install.ps1 to install uiautomation"})
    else:
        checks.append({"name": "uiautomation_pkg", "status": "PASS" if mock else "WARN", "detail": "Mock mode" if mock else "Non-Windows host (use WSL bridge or --mock)"})

    probe = _call_uia("probe", mock=mock)
    if probe.ok:
        checks.append({"name": "gemini_window", "status": "PASS", "detail": f"{probe.data.get('title')} (pid={probe.data.get('pid')})"})
        if probe.data.get("composer_found"):
            checks.append({"name": "composer", "status": "PASS", "detail": probe.data.get("composer_name") or "EditControl matched"})
        else:
            checks.append({"name": "composer", "status": "FAIL", "detail": "Prompt composer not found (open a Chat/Task view in Gemini Desktop)"})
    else:
        checks.append({"name": "gemini_window", "status": "FAIL", "detail": probe.message})

    fail_cnt = sum(1 for c in checks if c["status"] == "FAIL")
    warn_cnt = sum(1 for c in checks if c["status"] == "WARN")
    pass_cnt = sum(1 for c in checks if c["status"] == "PASS")
    summary = {"pass": pass_cnt, "warn": warn_cnt, "fail": fail_cnt, "checks": checks}
    return (0 if fail_cnt == 0 else EXIT_NO_WINDOW), summary


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(
        prog="geminidock",
        description="GeminiDock for Windows — Background CLI & MCP subagent for Gemini Desktop (Task mode)",
    )
    parser.add_argument("--version", action="version", version=f"geminidock-win {__version__}")
    parser.add_argument("--mock", action="store_true", help="Run with mock UIA backend (for headless tests)")

    # Support both upstream shorthand (`geminidock --dir ... --brief ...`) and explicit subcommands
    parser.add_argument("--dir", dest="root_dir", default="", help="Target project directory (shorthand for dispatch)")
    parser.add_argument("--brief", dest="root_brief", default="", help="Path to task brief markdown file")
    parser.add_argument("--conv-id", dest="root_conv_id", default="", help="Existing conversation ID for followup")
    parser.add_argument("--timeout", dest="root_timeout", type=float, default=15.0, help="Timeout in minutes (default 15)")
    parser.add_argument("--poll", dest="root_poll", type=float, default=2.0, help="Result polling interval in seconds (default 2)")
    parser.add_argument("--allow-focus-fallback", dest="root_focus", action="store_true", help="Allow focus+paste fallback if ValuePattern is rejected")

    sub = parser.add_subparsers(dest="subcommand")

    p_disp = sub.add_parser("dispatch", help="Dispatch a task to Gemini Desktop and wait for result.md")
    p_disp.add_argument("--dir", required=True, help="Target project directory")
    p_disp.add_argument("--brief", required=True, help="Path to brief markdown file")
    p_disp.add_argument("--conv-id", default="", help="Optional conversation ID")
    p_disp.add_argument("--timeout", type=float, default=15.0, help="Timeout in minutes")
    p_disp.add_argument("--poll", type=float, default=2.0, help="Polling interval in seconds")
    p_disp.add_argument("--allow-focus-fallback", action="store_true")

    p_stat = sub.add_parser("status", help="Show running or historical tasks")
    p_stat.add_argument("--all", action="store_true", help="Include completed/failed tasks")
    p_stat.add_argument("--json", action="store_true", help="Output raw JSON")

    sub.add_parser("check", help="Run environment & Gemini Desktop window doctor")
    sub.add_parser("doctor", help="Alias for check")

    p_insp = sub.add_parser("inspect", help="Dump UIA control tree of Gemini Desktop window")
    p_insp.add_argument("--depth", type=int, default=30, help="Max UIA tree depth")

    args = parser.parse_args(argv)

    if args.subcommand in {"check", "doctor"}:
        code, summary = run_doctor(mock=args.mock)
        for c in summary["checks"]:
            print(f"[{c['status']}] {c['name']}: {c['detail']}")
        print(f"Summary: PASS={summary['pass']} WARN={summary['warn']} FAIL={summary['fail']}")
        return code

    if args.subcommand == "inspect":
        res = _call_uia("inspect", mock=args.mock, depth=args.depth)
        print(json.dumps(res.to_dict(), ensure_ascii=False, indent=2))
        return 0 if res.ok else (res.code or EXIT_NO_WINDOW)

    if args.subcommand == "status":
        tasks = list_tasks(show_all=args.all)
        if args.json:
            print(json.dumps(tasks, ensure_ascii=False, indent=2))
            return 0
        if not tasks:
            print("No active tasks." if not args.all else "No recorded tasks.")
            return 0
        for t in tasks:
            print(f"{t.get('task_id')} | {t.get('status')} | conv={t.get('conv_id') or '-'} | {t.get('dir')}")
        return 0

    # Handle explicit `dispatch` or upstream shorthand `--dir ... --brief ...`
    if args.subcommand == "dispatch" or (args.root_dir and args.root_brief):
        proj = args.dir if args.subcommand == "dispatch" else args.root_dir
        bf = args.brief if args.subcommand == "dispatch" else args.root_brief
        cid = args.conv_id if args.subcommand == "dispatch" else args.root_conv_id
        tout = args.timeout if args.subcommand == "dispatch" else args.root_timeout
        poll = args.poll if args.subcommand == "dispatch" else args.root_poll
        focus = args.allow_focus_fallback if args.subcommand == "dispatch" else args.root_focus

        brief_path = Path(bf).expanduser()
        if not brief_path.is_file():
            print(f"Brief file not found: {brief_path}", file=sys.stderr)
            return 2
        brief_text = brief_path.read_text(encoding="utf-8")
        code, record = dispatch_task(
            project_dir_raw=proj,
            brief_text=brief_text,
            timeout_min=tout,
            poll_sec=poll,
            conv_id=cid,
            allow_focus_fallback=focus,
            mock=args.mock,
        )
        if code != 0:
            print(record.get("error", f"Dispatch failed (exit {code})"), file=sys.stderr)
            return code
        # Match upstream contract: last stdout line is absolute path to result.md
        print(record["result_path"])
        return 0

    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
