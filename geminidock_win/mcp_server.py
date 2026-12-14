#!/usr/bin/env python3
"""Cross-platform stdio MCP server for GeminiDock Windows (zero third-party deps, Python 3.9+)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from . import __version__
from .runner import dispatch_task, list_tasks, run_doctor

SERVER_INFO = {"name": "gemini-app", "version": __version__}
PROTOCOL_VERSION = "2024-11-05"

TOOLS = [
    {
        "name": "dispatch",
        "description": "向本机 Windows Gemini 桌面端（任务模式）派发一件新任务并等待 result.md 完成。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "dir": {"type": "string", "description": "目标项目文件夹绝对路径（支持 Windows 路径或 WSL /mnt/ 路径）"},
                "brief_text": {"type": "string", "description": "任务书正文内容"},
                "timeout": {"type": "number", "description": "超时时间（分钟），默认 15", "default": 15},
                "allow_focus_fallback": {
                    "type": "boolean",
                    "description": "当 UIA ValuePattern 不可用时是否允许临时聚焦粘贴兜底（默认 false）",
                    "default": False,
                },
            },
            "required": ["dir", "brief_text"],
        },
    },
    {
        "name": "followup",
        "description": "在已有 Gemini 桌面端对话（conv_id）中继续追问并等待 result.md 更新。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "conv_id": {"type": "string", "description": "要追问的会话 ID"},
                "dir": {"type": "string", "description": "目标项目文件夹绝对路径"},
                "text": {"type": "string", "description": "追问内容"},
                "timeout": {"type": "number", "description": "超时时间（分钟），默认 15", "default": 15},
            },
            "required": ["conv_id", "dir", "text"],
        },
    },
    {
        "name": "status",
        "description": "查看 GeminiDock 当前在跑和最近的任务状态。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "all": {"type": "boolean", "description": "是否包含全部历史任务", "default": False},
            },
        },
    },
    {
        "name": "doctor",
        "description": "检测 Windows Gemini 桌面端窗口与 UIA 环境是否就绪。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _mock_enabled() -> bool:
    return os.environ.get("GEMINIDOCK_MOCK_UIA", "").strip().lower() in {"1", "true", "yes"}


def _handle_dispatch(project_dir: str, brief_text: str, timeout: float, conv_id: str = "", allow_focus: bool = False) -> dict:
    poll = float(os.environ.get("GEMINIDOCK_POLL_SEC", "2.0"))
    code, record = dispatch_task(
        project_dir_raw=project_dir,
        brief_text=brief_text,
        timeout_min=timeout,
        poll_sec=poll,
        conv_id=conv_id,
        allow_focus_fallback=allow_focus,
        mock=_mock_enabled(),
    )
    if code != 0:
        err = record.get("error") or f"exit {code}"
        return {"isError": True, "content": [{"type": "text", "text": f"执行失败 (exit {code}): {err}"}]}
    result_path = record.get("result_path", "")
    result_text = ""
    if result_path and Path(result_path).is_file():
        result_text = Path(result_path).read_text(encoding="utf-8", errors="replace")
    payload = {
        "result_path": result_path,
        "conv_id": record.get("conv_id", ""),
        "result": result_text,
    }
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}]}


def handle_request(req: dict) -> dict | None:
    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method == "notifications/initialized" or req_id is None:
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if name == "dispatch":
            res = _handle_dispatch(
                args["dir"],
                args["brief_text"],
                float(args.get("timeout", 15)),
                allow_focus=bool(args.get("allow_focus_fallback", False)),
            )
        elif name == "followup":
            res = _handle_dispatch(
                args["dir"],
                args["text"],
                float(args.get("timeout", 15)),
                conv_id=str(args["conv_id"]),
            )
        elif name == "status":
            tasks = list_tasks(show_all=bool(args.get("all", False)))
            res = {"content": [{"type": "text", "text": json.dumps(tasks, ensure_ascii=False, indent=2)}]}
        elif name == "doctor":
            code, summary = run_doctor(mock=_mock_enabled())
            res = {"isError": code != 0, "content": [{"type": "text", "text": json.dumps(summary, ensure_ascii=False, indent=2)}]}
        else:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unknown tool: {name}"}}
        return {"jsonrpc": "2.0", "id": req_id, "result": res}

    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def main() -> int:
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        resp = handle_request(req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
