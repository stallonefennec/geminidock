"""Pure-Python Windows UI Automation (UIA COM) helper for Gemini Desktop.

Replaces macOS ax_helper.swift for Windows 11 MVP.
Supports:
  - probe   : Locate the running Gemini Desktop window without stealing focus.
  - inspect : Dump the UIA control tree (Name, ControlType, AutomationId, Patterns)
              so selectors can be verified/tuned in seconds on any Gemini.exe version.
  - send    : Inject prompt text into the Task Mode composer via UIA ValuePattern
              (zero focus steal, zero clipboard pollution) and invoke Send.
  - confirm : Auto-invoke standard tool-run confirmation buttons (Run / Allow / 运行).
  - status  : Detect whether Gemini is currently generating (Stop button visible).

Set GEMINIDOCK_MOCK_UIA=1 (or pass --mock) to run deterministic offline tests on
Linux/CI without a Windows desktop session.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Default bilingual (ZH + EN) UIA matching heuristics for Windows Gemini Desktop.
# Users can override any pattern via %LOCALAPPDATA%\geminidock\state\selectors.json
DEFAULT_SELECTORS = {
    "window_title_regex": r"(?i)\bgemini\b",
    "process_names": ["Gemini.exe", "GoogleGemini.exe"],
    "composer_control_types": ["EditControl", "DocumentControl"],
    "composer_name_regex": r"(?i)(ask gemini|enter a prompt|describe a task|message|输入|提问|任务|prompt)",
    "send_button_regex": r"(?i)^(send|send message|submit|发送|提交)(\s|$)",
    "stop_button_regex": r"(?i)(stop|停止|中止|cancel generation)",
    "confirm_button_regex": r"(?i)^(run|allow|approve|confirm|运行|允许|同意|确认运行|继续)$",
    "new_chat_button_regex": r"(?i)(new chat|new task|新对话|新建任务)",
    "task_mode_button_regex": r"(?i)^task$",
}


@dataclass
class UiaResult:
    ok: bool
    code: int = 0
    message: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "code": self.code, "message": self.message, "data": self.data}


def load_selectors(state_dir: Path | None = None) -> dict[str, Any]:
    merged = dict(DEFAULT_SELECTORS)
    if state_dir:
        override_file = state_dir / "selectors.json"
        if override_file.is_file():
            try:
                user_cfg = json.loads(override_file.read_text(encoding="utf-8"))
                if isinstance(user_cfg, dict):
                    merged.update(user_cfg)
            except (OSError, ValueError):
                pass
    return merged


def _is_mock_mode(cli_mock: bool = False) -> bool:
    return cli_mock or os.environ.get("GEMINIDOCK_MOCK_UIA", "").strip().lower() in {"1", "true", "yes"}


# ---------------------------------------------------------------------------
# Mock UIA backend (for Linux cloud sandbox & GitHub Actions CI testing)
# ---------------------------------------------------------------------------
def _mock_dispatch(command: str, args: argparse.Namespace) -> UiaResult:
    if command == "probe":
        return UiaResult(
            ok=True,
            message="Mock Gemini Desktop window ready",
            data={
                "title": "Gemini (Mock)",
                "process_name": "Gemini.exe",
                "pid": os.getpid(),
                "composer_found": True,
                "composer_name": "Ask Gemini",
                "mock": True,
            },
        )
    if command == "inspect":
        tree = [
            {"depth": 0, "control_type": "WindowControl", "name": "Gemini (Mock)", "automation_id": "GeminiMainWindow", "patterns": []},
            {"depth": 1, "control_type": "DocumentControl", "name": "Ask Gemini", "automation_id": "PromptComposer", "patterns": ["ValuePattern"]},
            {"depth": 1, "control_type": "ButtonControl", "name": "Send", "automation_id": "SendButton", "patterns": ["InvokePattern"]},
        ]
        return UiaResult(ok=True, message="Mock UIA tree dumped", data={"nodes": tree, "count": len(tree), "mock": True})
    if command == "send":
        text = Path(args.text_file).read_text(encoding="utf-8") if args.text_file else (args.text or "")
        # In mock mode, if the brief specifies a result.md path, auto-write a synthetic DONE result
        # so end-to-end runner & MCP tests exercise the full file-handoff loop!
        auto_result = os.environ.get("GEMINIDOCK_MOCK_AUTO_RESULT", "1").strip().lower() not in {"0", "false", "no"}
        if auto_result:
            m = re.search(r"RESULT_PATH:\s*(.+)", text)
            if m:
                rpath = Path(m.group(1).strip().strip("`\"'"))
                rpath.parent.mkdir(parents=True, exist_ok=True)
                delay = float(os.environ.get("GEMINIDOCK_MOCK_DELAY_SEC", "0.05"))
                if delay > 0:
                    time.sleep(delay)
                rpath.write_text(
                    "# Mock Gemini Execution Result\n\n"
                    f"- Received prompt length: {len(text)} chars\n"
                    f"- Conv ID: {args.conv_id or 'mock-conv-001'}\n"
                    "- Status: completed in mock UIA mode\n\n"
                    "DONE\n",
                    encoding="utf-8",
                )
        return UiaResult(
            ok=True,
            message="Mock message dispatched via UIA",
            data={"conv_id": args.conv_id or "mock-conv-001", "chars": len(text), "method": "mock_value_pattern"},
        )
    if command == "confirm":
        return UiaResult(ok=True, message="No pending confirmation buttons (mock)", data={"clicked": 0, "mock": True})
    if command == "status":
        return UiaResult(ok=True, message="Idle (mock)", data={"generating": False, "mock": True})
    return UiaResult(ok=False, code=2, message=f"Unknown mock command: {command}")


# ---------------------------------------------------------------------------
# Live Windows UIA COM backend (pure Python via `uiautomation` / COM)
# ---------------------------------------------------------------------------
def _import_uia():
    if sys.platform != "win32":
        raise RuntimeError(
            "Windows UI Automation requires Windows 10/11. "
            "For offline testing on Linux/WSL, set GEMINIDOCK_MOCK_UIA=1."
        )
    try:
        import uiautomation as auto  # type: ignore

        return auto
    except ImportError as exc:
        raise RuntimeError(
            "Missing Python package 'uiautomation'. Run scripts/install.ps1 or `pip install uiautomation comtypes`."
        ) from exc


def _get_process_name(pid: int) -> str:
    if sys.platform != "win32" or pid <= 0:
        return ""
    import ctypes

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(512)
        size = ctypes.c_ulong(len(buf))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return Path(buf.value).name
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _find_gemini_window(auto: Any, selectors: dict[str, Any]):
    title_re = re.compile(selectors["window_title_regex"])
    proc_names = {p.lower() for p in selectors.get("process_names", [])}
    root = auto.GetRootControl()
    candidates = []
    for ctrl in root.GetChildren():
        try:
            name = ctrl.Name or ""
            pid = int(ctrl.ProcessId or 0)
            pname = _get_process_name(pid)
            if pname.lower() in proc_names or title_re.search(name):
                score = (2 if pname.lower() in proc_names else 0) + (1 if title_re.search(name) else 0)
                candidates.append((score, ctrl, name, pname, pid))
        except Exception:
            continue
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0]


def _ensure_window_visible(win: Any) -> None:
    """Restore minimized Chromium/Electron window so RootWebArea hydrates its UIA tree."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        hwnd = int(getattr(win, "NativeWindowHandle", 0) or 0)
        if hwnd and ctypes.windll.user32.IsIconic(hwnd):
            ctypes.windll.user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            time.sleep(0.8)
    except Exception:
        pass


def _walk_uia_tree(root_ctrl: Any, max_depth: int = 35, max_nodes: int = 4000):
    """Breadth-first UIA control walk with depth and node bounds."""
    queue = [(root_ctrl, 0)]
    visited = 0
    while queue and visited < max_nodes:
        ctrl, depth = queue.pop(0)
        visited += 1
        yield ctrl, depth
        if depth >= max_depth:
            continue
        try:
            for child in ctrl.GetChildren():
                queue.append((child, depth + 1))
        except Exception:
            continue


def _supported_patterns(ctrl: Any) -> list[str]:
    names = []
    for pat_name, method_name in [
        ("ValuePattern", "GetValuePattern"),
        ("InvokePattern", "GetInvokePattern"),
        ("LegacyIAccessiblePattern", "GetLegacyIAccessiblePattern"),
        ("SelectionItemPattern", "GetSelectionItemPattern"),
    ]:
        try:
            fn = getattr(ctrl, method_name, None)
            if fn and fn() is not None:
                names.append(pat_name)
        except Exception:
            continue
    return names


def _win_probe(selectors: dict[str, Any]) -> UiaResult:
    auto = _import_uia()
    with auto.UIAutomationInitializerInThread():
        hit = _find_gemini_window(auto, selectors)
        if not hit:
            return UiaResult(
                ok=False,
                code=10,
                message="Gemini Desktop window not found. Please launch Gemini for Windows and sign in first.",
            )
        _, win, title, pname, pid = hit
        _ensure_window_visible(win)
        composer = _find_composer(win, selectors)
        return UiaResult(
            ok=True,
            message="Gemini Desktop window detected",
            data={
                "title": title,
                "process_name": pname,
                "pid": pid,
                "composer_found": composer is not None,
                "composer_name": ((composer.Name or "").strip() if composer is not None else ""),
            },
        )


def _win_inspect(selectors: dict[str, Any], max_depth: int = 30) -> UiaResult:
    auto = _import_uia()
    with auto.UIAutomationInitializerInThread():
        hit = _find_gemini_window(auto, selectors)
        if not hit:
            return UiaResult(ok=False, code=10, message="Gemini Desktop window not found.")
        _, win, title, pname, pid = hit
        _ensure_window_visible(win)
        nodes = []
        for ctrl, depth in _walk_uia_tree(win, max_depth=max_depth, max_nodes=4000):
            try:
                ctype = ctrl.ControlTypeName or ""
                cname = (ctrl.Name or "").strip()
                aid = (ctrl.AutomationId or "").strip()
                cls = (ctrl.ClassName or "").strip()
                if cname.startswith("More options for ") or cname == "Open notebook actions menu":
                    continue
                if not cname and not aid and ctype not in {"EditControl", "DocumentControl", "ButtonControl"}:
                    continue
                if depth > 12 and ctype not in {"EditControl", "ButtonControl", "DocumentControl", "ComboBoxControl", "CheckBoxControl"}:
                    continue
                nodes.append(
                    {
                        "depth": depth,
                        "control_type": ctype,
                        "name": cname[:120],
                        "automation_id": aid[:80],
                        "class_name": cls[:80],
                        "patterns": _supported_patterns(ctrl),
                    }
                )
            except Exception:
                continue
        return UiaResult(
            ok=True,
            message=f"Inspected {len(nodes)} UIA nodes",
            data={"title": title, "process_name": pname, "pid": pid, "nodes": nodes, "count": len(nodes)},
        )


def _find_composer(win: Any, selectors: dict[str, Any]):
    allowed_types = set(selectors["composer_control_types"])
    name_re = re.compile(selectors["composer_name_regex"])
    best = None
    best_score = -1
    for ctrl, _ in _walk_uia_tree(win, max_depth=35, max_nodes=4000):
        try:
            ctype = ctrl.ControlTypeName or ""
            if ctype not in allowed_types:
                continue
            aid = (ctrl.AutomationId or "").strip()
            cls = (ctrl.ClassName or "").strip()
            if ctype == "DocumentControl" and (aid == "RootWebArea" or cls == "WebView"):
                continue
            cname = (ctrl.Name or "").strip()
            score = 1
            if ctype == "EditControl":
                score += 5
            if "ql-editor" in cls:
                score += 3
            if name_re.search(cname):
                score += 4
            if ctrl.GetValuePattern() is not None:
                score += 3
            if ctrl.IsEnabled:
                score += 1
            if score > best_score:
                best_score = score
                best = ctrl
        except Exception:
            continue
    return best


def _find_button(win: Any, regex_pattern: str):
    pat = re.compile(regex_pattern)
    for ctrl, _ in _walk_uia_tree(win, max_depth=35, max_nodes=4000):
        try:
            if (ctrl.ControlTypeName or "") != "ButtonControl":
                continue
            cname = (ctrl.Name or "").strip()
            if cname and pat.search(cname) and ctrl.IsEnabled:
                return ctrl
        except Exception:
            continue
    return None


def _value_applied(val_pat: Any, text: str) -> bool:
    try:
        current = (val_pat.Value or "").strip()
        probe_prefix = text.strip().splitlines()[0][:24] if text.strip() else ""
        return bool(probe_prefix and probe_prefix in current)
    except Exception:
        return False


def _paste_into_composer(auto: Any, win: Any, composer: Any, text: str) -> None:
    prev_clip = None
    try:
        prev_clip = auto.GetClipboardText()
    except Exception:
        prev_clip = None
    try:
        win.SwitchToThisWindow()
        time.sleep(0.25)
        composer.Click(simulateMove=False)
        time.sleep(0.15)
        # Clear any existing draft then paste via Win32 Ctrl+V (reliable on Chromium ql-editor)
        auto.PressKey(auto.Keys.VK_CONTROL)
        auto.SendKey(auto.Keys.VK_A, waitTime=0.05)
        auto.ReleaseKey(auto.Keys.VK_CONTROL)
        auto.SendKey(auto.Keys.VK_DELETE, waitTime=0.05)
        auto.SetClipboardText(text)
        time.sleep(0.05)
        auto.PressKey(auto.Keys.VK_CONTROL)
        auto.SendKey(auto.Keys.VK_V, waitTime=0.1)
        auto.ReleaseKey(auto.Keys.VK_CONTROL)
        time.sleep(0.35)
    finally:
        if prev_clip is not None:
            try:
                auto.SetClipboardText(prev_clip)
            except Exception:
                pass


def _win_send(selectors: dict[str, Any], text: str, conv_id: str, allow_focus_fallback: bool) -> UiaResult:
    auto = _import_uia()
    with auto.UIAutomationInitializerInThread():
        hit = _find_gemini_window(auto, selectors)
        if not hit:
            return UiaResult(ok=False, code=10, message="Gemini Desktop window not found.")
        _, win, title, pname, pid = hit
        _ensure_window_visible(win)

        composer = _find_composer(win, selectors)
        if composer is None:
            return UiaResult(
                ok=False,
                code=14,
                message="Could not locate Gemini prompt input box via UIA. Run `geminidock inspect` to check control names.",
            )

        method = "value_pattern"
        injected = False
        val_pat = None
        try:
            val_pat = composer.GetValuePattern()
        except Exception:
            val_pat = None

        if val_pat is not None and not getattr(val_pat, "IsReadOnly", False):
            try:
                val_pat.SetValue(text)
                time.sleep(0.15)
                injected = _value_applied(val_pat, text)
            except Exception:
                injected = False

        if not injected:
            cls = (composer.ClassName or "").strip()
            if allow_focus_fallback or "ql-editor" in cls:
                _paste_into_composer(auto, win, composer, text)
                method = "focus_clipboard_paste"
                injected = True
            else:
                legacy = None
                try:
                    legacy = composer.GetLegacyIAccessiblePattern()
                except Exception:
                    legacy = None
                if legacy is not None:
                    legacy.SetValue(text)
                    method = "legacy_iaccessible"
                    injected = True
                else:
                    return UiaResult(
                        ok=False,
                        code=14,
                        message=(
                            "Gemini composer does not accept background ValuePattern.SetValue. "
                            "Run `geminidock inspect` or re-run with --allow-focus-fallback."
                        ),
                    )

        time.sleep(0.2)
        send_btn = _find_button(win, selectors["send_button_regex"])
        if send_btn is not None:
            inv = send_btn.GetInvokePattern()
            if inv is not None:
                inv.Invoke()
            else:
                send_btn.Click(simulateMove=False)
        elif allow_focus_fallback or method == "focus_clipboard_paste":
            auto.SendKey(auto.Keys.VK_RETURN, waitTime=0.05)
        else:
            return UiaResult(
                ok=False,
                code=14,
                message="Send button not found via UIA. Run `geminidock inspect` to verify the button label.",
            )

        return UiaResult(
            ok=True,
            message="Dispatched prompt to Gemini Desktop",
            data={"title": title, "pid": pid, "conv_id": conv_id or f"win-{pid}-{int(time.time())}", "method": method, "chars": len(text)},
        )


def _win_confirm(selectors: dict[str, Any]) -> UiaResult:
    auto = _import_uia()
    with auto.UIAutomationInitializerInThread():
        hit = _find_gemini_window(auto, selectors)
        if not hit:
            return UiaResult(ok=False, code=10, message="Gemini Desktop window not found.")
        _, win, *_ = hit
        btn = _find_button(win, selectors["confirm_button_regex"])
        if btn is None:
            return UiaResult(ok=True, message="No confirmation button pending", data={"clicked": 0})
        inv = btn.GetInvokePattern()
        if inv is not None:
            inv.Invoke()
            return UiaResult(ok=True, message=f"Invoked confirmation button: {btn.Name}", data={"clicked": 1, "button": btn.Name})
        return UiaResult(ok=True, message="Confirmation button found without InvokePattern", data={"clicked": 0, "button": btn.Name})


def _win_status(selectors: dict[str, Any]) -> UiaResult:
    auto = _import_uia()
    with auto.UIAutomationInitializerInThread():
        hit = _find_gemini_window(auto, selectors)
        if not hit:
            return UiaResult(ok=False, code=10, message="Gemini Desktop window not found.")
        _, win, title, pname, pid = hit
        stop_btn = _find_button(win, selectors["stop_button_regex"])
        return UiaResult(
            ok=True,
            message="Generating" if stop_btn is not None else "Idle",
            data={"generating": stop_btn is not None, "title": title, "pid": pid},
        )


def run_helper(command: str, args: argparse.Namespace, state_dir: Path | None = None) -> UiaResult:
    if _is_mock_mode(getattr(args, "mock", False)):
        return _mock_dispatch(command, args)
    selectors = load_selectors(state_dir)
    try:
        if command == "probe":
            return _win_probe(selectors)
        if command == "inspect":
            return _win_inspect(selectors, max_depth=int(getattr(args, "depth", 6)))
        if command == "send":
            text = Path(args.text_file).read_text(encoding="utf-8") if getattr(args, "text_file", None) else (getattr(args, "text", "") or "")
            return _win_send(
                selectors,
                text=text,
                conv_id=getattr(args, "conv_id", "") or "",
                allow_focus_fallback=bool(getattr(args, "allow_focus_fallback", False)),
            )
        if command == "confirm":
            return _win_confirm(selectors)
        if command == "status":
            return _win_status(selectors)
        return UiaResult(ok=False, code=2, message=f"Unknown command: {command}")
    except Exception as exc:
        return UiaResult(ok=False, code=15, message=f"UIA helper error: {exc}")


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description="GeminiDock Windows UIA Helper")
    parser.add_argument("--mock", action="store_true", help="Run in mock UIA mode (no Windows GUI required)")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("probe", help="Check if Gemini Desktop window is running and accessible")

    p_inspect = sub.add_parser("inspect", help="Dump UIA control tree of Gemini Desktop")
    p_inspect.add_argument("--depth", type=int, default=30, help="Max UIA tree depth (default 30)")

    p_send = sub.add_parser("send", help="Inject prompt text and click Send")
    p_send.add_argument("--text", default="", help="Inline prompt text")
    p_send.add_argument("--text-file", default="", help="Path to UTF-8 prompt file")
    p_send.add_argument("--conv-id", default="", help="Optional conversation ID")
    p_send.add_argument("--allow-focus-fallback", action="store_true", help="Allow focus+paste fallback if ValuePattern is unsupported")

    sub.add_parser("confirm", help="Click pending standard tool confirmation button")
    sub.add_parser("status", help="Check whether Gemini is currently generating")

    args = parser.parse_args(argv)
    res = run_helper(args.command, args)
    sys.stdout.write(json.dumps(res.to_dict(), ensure_ascii=False) + "\n")
    return 0 if res.ok else (res.code or 1)


if __name__ == "__main__":
    sys.exit(main())
