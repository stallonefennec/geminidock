from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_CDP_PORT = int(os.environ.get("GEMINIDOCK_CDP_PORT", "19333"))
DEFAULT_CDP_HOST = "127.0.0.1"
GEMINI_APP_URL = "https://gemini.google.com/app"

EXIT_OK = 0
EXIT_CDP_UNAVAILABLE = 10
EXIT_AUTH_REQUIRED = 11
EXIT_MODEL_DOWNGRADED = 12
EXIT_STALLED = 13
EXIT_CDP_ERROR = 14
EXIT_TIMEOUT = 124

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_CLIPBOARD_HOOK_JS = r"""
(() => {
  if (window.__geminidock_clipboard_hooked) return;
  window.__geminidock_clipboard_hooked = true;
  window.__geminidock_copied = "";

  const writeTextHook = function (text) {
    try {
      window.__geminidock_copied = String(text ?? "");
    } catch (_) {}
    return Promise.resolve();
  };

  const writeHook = async function (items) {
    try {
      if (Array.isArray(items)) {
        for (const item of items) {
          if (item && Array.isArray(item.types) && item.types.includes("text/plain")) {
            const blob = await item.getType("text/plain");
            if (blob && typeof blob.text === "function") {
              window.__geminidock_copied = await blob.text();
              return;
            }
          }
        }
      }
    } catch (_) {}
  };

  try {
    if (typeof Clipboard !== "undefined" && Clipboard.prototype) {
      Object.defineProperty(Clipboard.prototype, "writeText", {
        configurable: true,
        writable: true,
        value: writeTextHook,
      });
      Object.defineProperty(Clipboard.prototype, "write", {
        configurable: true,
        writable: true,
        value: writeHook,
      });
    }
  } catch (_) {}

  try {
    if (navigator && navigator.clipboard) {
      navigator.clipboard.writeText = writeTextHook;
      navigator.clipboard.write = writeHook;
    }
  } catch (_) {}
})();
"""


class CdpProtocolError(RuntimeError):
    """Raised when a CDP JSON-RPC call fails or times out."""


def _profile_dir(state_dir: Path) -> Path:
    return state_dir / "chrome-profile"


def _http_request(
    method: str,
    url: str,
    timeout: float = 3.0,
) -> tuple[int, str]:
    req = urllib.request.Request(url=url, method=method)
    with _NO_PROXY_OPENER.open(req, timeout=timeout) as resp:
        status = getattr(resp, "status", 200)
        body = resp.read().decode("utf-8", errors="replace")
        return status, body


def _http_json(method: str, url: str, timeout: float = 3.0) -> dict[str, Any]:
    _, body = _http_request(method, url, timeout=timeout)
    data = json.loads(body)
    if not isinstance(data, dict):
        raise CdpProtocolError(f"Expected JSON object from {url}, got {type(data).__name__}")
    return data


def _probe_cdp_version(port: int = DEFAULT_CDP_PORT) -> dict[str, Any] | None:
    try:
        return _http_json("GET", f"http://{DEFAULT_CDP_HOST}:{port}/json/version", timeout=2.0)
    except Exception:
        return None


def find_chrome_exe() -> str | None:
    env_path = os.environ.get("GEMINIDOCK_CHROME_PATH", "").strip()
    if env_path and Path(env_path).is_file():
        return env_path

    candidates: list[Path] = []
    if sys.platform == "win32":
        prog_files = os.environ.get("ProgramFiles", r"C:\Program Files")
        prog_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        local_app_data = os.environ.get("LOCALAPPDATA", "")
        rel_paths = [
            r"Google\Chrome\Application\chrome.exe",
            r"Microsoft\Edge\Application\msedge.exe",
            r"Chromium\Application\chrome.exe",
        ]
        for base in (prog_files, prog_files_x86, local_app_data):
            if not base:
                continue
            for rel in rel_paths:
                candidates.append(Path(base) / rel)
        candidates.extend(
            [
                Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
                Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
            ]
        )

    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)

    for binary in (
        "google-chrome",
        "google-chrome-stable",
        "chromium",
        "chromium-browser",
        "msedge",
        "chrome",
    ):
        found = shutil.which(binary)
        if found:
            return found

    return None


def _spawn_detached(cmd: list[str]) -> subprocess.Popen[bytes]:
    kwargs: dict[str, Any] = {
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "stdin": subprocess.DEVNULL,
    }
    if sys.platform == "win32":
        creationflags = (
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "DETACHED_PROCESS", 0)
        )
        kwargs["creationflags"] = creationflags
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(cmd, **kwargs)


def _pid_file(state_dir: Path) -> Path:
    return state_dir / "cdp_chrome.pid"


def stop_cdp_browser(state_dir: Path, port: int = DEFAULT_CDP_PORT) -> tuple[int, str]:
    """Gracefully stop ONLY the dedicated geminidock CDP Chrome instance (never touches daily Chrome)."""
    profile_str = str(_profile_dir(state_dir).resolve())
    stopped_any = False

    # 1. Try graceful CDP Browser.close if port is listening
    ver = _probe_cdp_version(port)
    if ver and ver.get("webSocketDebuggerUrl"):
        try:
            client = CdpPageClient(str(ver["webSocketDebuggerUrl"]), open_timeout=4.0)
            try:
                client.call("Browser.close", timeout=4.0)
                stopped_any = True
            finally:
                client.close()
        except Exception:
            pass
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and _probe_cdp_version(port) is not None:
            time.sleep(0.2)

    # 2. Terminate any remaining Chrome process strictly matching the full dedicated profile_dir path
    if sys.platform == "win32":
        escaped = profile_str.replace("'", "''")
        ps = (
            f"$p = '{escaped}'; "
            "$procs = Get-CimInstance Win32_Process -Filter \"Name='chrome.exe' OR Name='msedge.exe'\" "
            "| Where-Object { $_.CommandLine -and $_.CommandLine.IndexOf($p, [System.StringComparison]::OrdinalIgnoreCase) -ge 0 }; "
            "foreach ($pr in $procs) { Stop-Process -Id $pr.ProcessId -Force -ErrorAction SilentlyContinue; Write-Output $pr.ProcessId }"
        )
        try:
            res = subprocess.run(
                ["powershell.exe", "-NoProfile", "-Command", ps],
                capture_output=True,
                text=True,
                timeout=8,
            )
            if res.stdout.strip():
                stopped_any = True
        except Exception:
            pass
    else:
        try:
            r = subprocess.run(["pkill", "-f", profile_str], capture_output=True, timeout=5)
            if r.returncode == 0:
                stopped_any = True
        except Exception:
            pass

    # Wait up to 3s for CDP port release
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline and _probe_cdp_version(port) is not None:
        time.sleep(0.2)

    try:
        _pid_file(state_dir).unlink(missing_ok=True)
    except OSError:
        pass

    if _probe_cdp_version(port) is not None:
        return EXIT_CDP_ERROR, f"CDP port {DEFAULT_CDP_HOST}:{port} is still active after stop attempt."
    if stopped_any:
        return EXIT_OK, f"Stopped dedicated geminidock CDP browser ({profile_str})."
    return EXIT_OK, "No running dedicated geminidock CDP browser found."


def launch_login_browser(state_dir: Path) -> tuple[int, str]:
    chrome_exe = find_chrome_exe()
    if not chrome_exe:
        return (
            EXIT_CDP_UNAVAILABLE,
            "Chrome/Edge executable not found. Set GEMINIDOCK_CHROME_PATH to chrome.exe.",
        )

    # Release dedicated profile lock before launching clean login window
    stop_cdp_browser(state_dir, port=DEFAULT_CDP_PORT)

    profile = _profile_dir(state_dir)
    profile.mkdir(parents=True, exist_ok=True)

    cmd = [
        chrome_exe,
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        GEMINI_APP_URL,
    ]
    try:
        proc = _spawn_detached(cmd)
    except OSError as exc:
        return EXIT_CDP_UNAVAILABLE, f"Failed to launch login browser: {exc}"

    msg = (
        f"Launched clean login browser (PID {proc.pid}) with profile '{profile}'. "
        "Please sign in to https://gemini.google.com/app and close all browser windows "
        "of this profile before running CDP tasks."
    )
    return EXIT_OK, msg


def ensure_cdp_browser(
    state_dir: Path,
    port: int = DEFAULT_CDP_PORT,
    headless: bool = True,
) -> tuple[bool, str]:
    if _probe_cdp_version(port) is not None:
        return True, f"CDP browser already listening on {DEFAULT_CDP_HOST}:{port}"

    chrome_exe = find_chrome_exe()
    if not chrome_exe:
        return (
            False,
            "Chrome/Edge executable not found. Set GEMINIDOCK_CHROME_PATH to chrome.exe.",
        )

    profile = _profile_dir(state_dir)
    profile.mkdir(parents=True, exist_ok=True)

    cmd = [
        chrome_exe,
        f"--user-data-dir={profile}",
        f"--remote-debugging-port={port}",
        f"--remote-debugging-address={DEFAULT_CDP_HOST}",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if headless:
        cmd.append("--headless=new")
    cmd.append("about:blank")

    try:
        _spawn_detached(cmd)
    except OSError as exc:
        return False, f"Failed to start CDP browser: {exc}"

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if _probe_cdp_version(port) is not None:
            return True, f"Started CDP browser on {DEFAULT_CDP_HOST}:{port}"
        time.sleep(0.25)

    return (
        False,
        f"Timed out waiting for CDP browser on {DEFAULT_CDP_HOST}:{port}. "
        "Ensure no non-debug Chrome window is locking the same profile directory.",
    )


def open_tab(port: int = DEFAULT_CDP_PORT) -> tuple[str, str]:
    url = f"http://{DEFAULT_CDP_HOST}:{port}/json/new?about:blank"
    try:
        data = _http_json("PUT", url, timeout=5.0)
    except urllib.error.HTTPError as exc:
        if exc.code == 405:
            data = _http_json("GET", url, timeout=5.0)
        else:
            raise CdpProtocolError(f"Failed to open CDP tab ({exc.code}): {exc}") from exc
    except Exception as exc:
        raise CdpProtocolError(f"Failed to open CDP tab: {exc}") from exc

    tab_id = str(data.get("id", "")).strip()
    ws_url = str(data.get("webSocketDebuggerUrl", "")).strip()
    if not tab_id or not ws_url:
        raise CdpProtocolError(f"Invalid /json/new response: {data}")
    return tab_id, ws_url


def close_tab(port: int = DEFAULT_CDP_PORT, tab_id: str = "") -> None:
    if not tab_id:
        return
    try:
        _http_request(
            "GET",
            f"http://{DEFAULT_CDP_HOST}:{port}/json/close/{tab_id}",
            timeout=3.0,
        )
    except Exception:
        pass


class CdpPageClient:
    """Minimal synchronous Page-level CDP client over a single tab WebSocket."""

    def __init__(self, ws_url: str) -> None:
        try:
            from websockets.sync.client import connect
        except ImportError as exc:
            raise CdpProtocolError(
                "Missing dependency 'websockets>=12.0'. Install with: pip install websockets"
            ) from exc

        self._ws = connect(
            ws_url,
            max_size=32 * 1024 * 1024,
            open_timeout=10,
        )
        self._seq = 0

    def __enter__(self) -> CdpPageClient:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:
            pass

    def call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> dict[str, Any]:
        self._seq += 1
        req_id = self._seq
        payload = {"id": req_id, "method": method, "params": params or {}}
        self._ws.send(json.dumps(payload))

        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CdpProtocolError(f"CDP call '{method}' timed out after {timeout}s")
            try:
                raw = self._ws.recv(timeout=remaining)
            except TimeoutError as exc:
                raise CdpProtocolError(
                    f"CDP call '{method}' timed out after {timeout}s"
                ) from exc

            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            msg = json.loads(raw)
            if not isinstance(msg, dict):
                continue
            if msg.get("id") != req_id:
                continue
            if "error" in msg:
                err = msg["error"]
                raise CdpProtocolError(f"CDP '{method}' failed: {err}")
            result = msg.get("result")
            return result if isinstance(result, dict) else {}

    def eval_js(
        self,
        expr: str,
        await_promise: bool = True,
        user_gesture: bool = False,
        timeout: float = 15.0,
    ) -> Any:
        res = self.call(
            "Runtime.evaluate",
            {
                "expression": expr,
                "returnByValue": True,
                "awaitPromise": await_promise,
                "userGesture": user_gesture,
            },
            timeout=timeout,
        )
        if "exceptionDetails" in res:
            details = res["exceptionDetails"]
            exc_obj = details.get("exception", {})
            desc = exc_obj.get("description") or details.get("text") or str(details)
            raise CdpProtocolError(f"JS evaluation error: {desc}")
        return res.get("result", {}).get("value")

    def install_clipboard_hook(self) -> None:
        self.call(
            "Page.addScriptToEvaluateOnNewDocument",
            {"source": _CLIPBOARD_HOOK_JS},
        )
        # Also apply immediately to current document if already initialized.
        try:
            self.eval_js(_CLIPBOARD_HOOK_JS, await_promise=False)
        except Exception:
            pass

    def insert_text(self, text: str) -> None:
        chunk_size = 16384
        if len(text) <= chunk_size:
            self.call("Input.insertText", {"text": text}, timeout=30.0)
            return
        for idx in range(0, len(text), chunk_size):
            self.call("Input.insertText", {"text": text[idx : idx + chunk_size]}, timeout=30.0)


def cdp_doctor(state_dir: Path, port: int = DEFAULT_CDP_PORT) -> dict[str, Any]:
    websockets_ok = False
    websockets_ver = ""
    try:
        import websockets

        websockets_ok = True
        websockets_ver = getattr(websockets, "__version__", "unknown")
    except ImportError:
        pass

    chrome_exe = find_chrome_exe()
    profile = _profile_dir(state_dir)
    version_info = _probe_cdp_version(port)

    return {
        "websockets_installed": websockets_ok,
        "websockets_version": websockets_ver,
        "chrome_exe": chrome_exe,
        "profile_dir": str(profile),
        "profile_exists": profile.exists(),
        "cdp_host": DEFAULT_CDP_HOST,
        "cdp_port": port,
        "cdp_reachable": version_info is not None,
        "cdp_browser": (version_info or {}).get("Browser", ""),
    }


_JS_CHECK_READY_OR_AUTH = r"""
(() => {
  const href = String(window.location.href || "");
  if (href.includes("accounts.google.com") || href.includes("/ServiceLogin")) {
    return { status: "auth_required", reason: "Redirected to Google Sign-In", href };
  }
  const editor =
    document.querySelector(".ql-editor[contenteditable='true']") ||
    document.querySelector("rich-textarea [contenteditable='true']") ||
    document.querySelector(".ql-editor");
  if (editor) {
    return { status: "ready", href };
  }
  const signInEl = Array.from(document.querySelectorAll("a, button")).find((el) => {
    const text = (el.textContent || "").trim();
    const aria = (el.getAttribute("aria-label") || "").trim();
    const link = (el.getAttribute("href") || "").trim();
    return (
      link.includes("accounts.google.com/ServiceLogin") ||
      /^(Sign in|登录|登入)$/i.test(text) ||
      /^(Sign in|登录|登入)$/i.test(aria)
    );
  });
  if (signInEl) {
    return { status: "auth_required", reason: "Sign-in button detected on page", href };
  }
  return { status: "loading", href };
})()
"""

_JS_READ_MODEL = r"""
(() => {
  const selectors = [
    "button[aria-label*='mode picker' i]",
    "button[aria-label*='model' i]",
    "button[aria-label*='模型']",
    "button[data-test-id*='bard-mode']",
    "[data-test-id='bard-mode-menu-button'] button",
    "bard-mode-switcher button",
  ];
  for (const sel of selectors) {
    const el = document.querySelector(sel);
    if (el) {
      const aria = (el.getAttribute("aria-label") || "").trim();
      const text = (el.textContent || "").replace(/\s+/g, " ").trim();
      const combined = [aria, text].filter(Boolean).join(" | ");
      if (combined) return combined;
    }
  }
  return "";
})()
"""

_JS_STATE_SNAPSHOT = r"""
(() => {
  const isVisible = (el) => {
    if (!el) return false;
    const rect = el.getBoundingClientRect();
    const style = window.getComputedStyle(el);
    return (
      rect.width > 0 &&
      rect.height > 0 &&
      style.visibility !== "hidden" &&
      style.display !== "none"
    );
  };

  const stopBtn = Array.from(document.querySelectorAll("button")).find((btn) => {
    if (!isVisible(btn)) return false;
    const label = `${btn.getAttribute("aria-label") || ""} ${btn.textContent || ""}`.trim();
    return /\bStop\b|Stop response|停止生成|停止回答|停止/i.test(label);
  });

  const copyBtns = Array.from(
    document.querySelectorAll(
      "message-actions button, copy-button button, button[data-test-id*='copy'], button[aria-label]"
    )
  ).filter((btn) => {
    const aria = (btn.getAttribute("aria-label") || "").trim();
    const testId = (btn.getAttribute("data-test-id") || "").trim();
    if (/code|代码/i.test(aria) || /code/i.test(testId)) return false;
    return (
      /^(Copy|Copy response|复制|复制回答|复制内容)$/i.test(aria) ||
      /copy-button/i.test(testId) ||
      (btn.closest("message-actions, copy-button") !== null && /copy|复制/i.test(aria))
    );
  });

  const messages = Array.from(
    document.querySelectorAll("message-content, .model-response-text, model-response")
  );
  const lastMsg = messages.length > 0 ? messages[messages.length - 1] : null;
  const lastText = lastMsg ? (lastMsg.innerText || "").trim() : "";

  const thoughts = Array.from(
    document.querySelectorAll("model-thoughts, [data-test-id*='thought'], .thought-content, .thoughts-header-button")
  );
  const lastThought = thoughts.length > 0 ? thoughts[thoughts.length - 1] : null;
  const thoughtText = lastThought ? (lastThought.innerText || "").trim() : "";

  return {
    isGenerating: Boolean(stopBtn),
    copyCount: copyBtns.length,
    lastLen: lastText.length,
    thoughtSig: `${thoughtText.length}:${thoughtText.slice(-40)}`,
    href: String(window.location.href || ""),
  };
})()
"""

_JS_FOCUS_AND_CLEAR_EDITOR = r"""
(() => {
  const editor =
    document.querySelector(".ql-editor[contenteditable='true']") ||
    document.querySelector("rich-textarea [contenteditable='true']") ||
    document.querySelector(".ql-editor");
  if (!editor) return false;
  editor.focus();
  try {
    const range = document.createRange();
    range.selectNodeContents(editor);
    const sel = window.getSelection();
    if (sel) {
      sel.removeAllRanges();
      sel.addRange(range);
    }
    document.execCommand("delete", false);
  } catch (_) {
    editor.textContent = "";
  }
  editor.focus();
  return true;
})()
"""

_JS_CLICK_SEND = r"""
(() => {
  const buttons = Array.from(document.querySelectorAll("button"));
  const sendBtn = buttons.find((btn) => {
    const aria = (btn.getAttribute("aria-label") || "").trim();
    const cls = String(btn.className || "");
    const match =
      /send|发送/i.test(aria) ||
      cls.includes("send-button");
    if (!match) return false;
    const disabled =
      btn.disabled ||
      btn.getAttribute("aria-disabled") === "true";
    return !disabled;
  });
  if (!sendBtn) return false;
  sendBtn.click();
  return true;
})()
"""

_JS_CLICK_LAST_COPY = r"""
(() => {
  window.__geminidock_copied = "";
  const copyBtns = Array.from(
    document.querySelectorAll(
      "message-actions button, copy-button button, button[data-test-id*='copy'], button[aria-label]"
    )
  ).filter((btn) => {
    const aria = (btn.getAttribute("aria-label") || "").trim();
    const testId = (btn.getAttribute("data-test-id") || "").trim();
    if (/code|代码/i.test(aria) || /code/i.test(testId)) return false;
    return (
      /^(Copy|Copy response|复制|复制回答|复制内容)$/i.test(aria) ||
      /copy-button/i.test(testId) ||
      (btn.closest("message-actions, copy-button") !== null && /copy|复制/i.test(aria))
    );
  });
  if (copyBtns.length === 0) return false;
  const target = copyBtns[copyBtns.length - 1];
  target.scrollIntoView({ block: "center", behavior: "instant" });
  target.click();
  return true;
})()
"""

_JS_READ_LAST_DOM_TEXT = r"""
(() => {
  const messages = Array.from(
    document.querySelectorAll("message-content, .model-response-text, model-response")
  );
  if (messages.length === 0) return "";
  return String(messages[messages.length - 1].innerText || "").trim();
})()
"""


def cdp_run_prompt(
    state_dir: Path,
    prompt_text: str,
    conv_url: str = "",
    require_model: str = "",
    timeout_sec: float = 900.0,
    stall_sec: float = 180.0,
    poll_sec: float = 2.0,
    port: int = DEFAULT_CDP_PORT,
    headless: bool = True,
) -> tuple[int, dict[str, Any]]:
    ok, browser_msg = ensure_cdp_browser(state_dir=state_dir, port=port, headless=headless)
    if not ok:
        return EXIT_CDP_UNAVAILABLE, {"error": browser_msg}

    tab_id = ""
    client: CdpPageClient | None = None
    try:
        tab_id, ws_url = open_tab(port=port)
        client = CdpPageClient(ws_url)
        client.call("Page.enable")
        client.call("Runtime.enable")
        client.install_clipboard_hook()

        target_url = conv_url.strip() or GEMINI_APP_URL
        client.call("Page.navigate", {"url": target_url}, timeout=20.0)

        # Wait up to 25s for editor or auth redirect.
        ready_deadline = time.monotonic() + 25.0
        while True:
            state = client.eval_js(_JS_CHECK_READY_OR_AUTH, await_promise=False) or {}
            status = state.get("status")
            if status == "auth_required":
                return (
                    EXIT_AUTH_REQUIRED,
                    {
                        "error": (
                            f"Google authentication required ({state.get('reason', 'unknown')}). "
                            "Run 'geminidock login --backend cdp' to sign in."
                        ),
                        "href": state.get("href", ""),
                    },
                )
            if status == "ready":
                break
            if time.monotonic() >= ready_deadline:
                return (
                    EXIT_CDP_ERROR,
                    {
                        "error": "Timed out (25s) waiting for Gemini .ql-editor to become ready.",
                        "href": state.get("href", ""),
                    },
                )
            time.sleep(0.5)

        # Wait up to 5s for mode picker & Angular composer hydration to settle.
        actual_model = ""
        model_deadline = time.monotonic() + 5.0
        while time.monotonic() < model_deadline:
            actual_model = str(client.eval_js(_JS_READ_MODEL, await_promise=False) or "").strip()
            if actual_model:
                break
            time.sleep(0.35)
        time.sleep(0.4)
        if require_model.strip():
            if require_model.strip().lower() not in actual_model.lower():
                return (
                    EXIT_MODEL_DOWNGRADED,
                    {
                        "error": f"Model mismatch: expected {require_model}, got {actual_model or '<unknown>'}",
                        "actual_model": actual_model,
                    },
                )

        pre_snap = client.eval_js(_JS_STATE_SNAPSHOT, await_promise=False) or {}
        pre_copy_count = int(pre_snap.get("copyCount", 0))
        pre_last_len = int(pre_snap.get("lastLen", 0))

        focused = client.eval_js(_JS_FOCUS_AND_CLEAR_EDITOR, await_promise=False, user_gesture=True)
        if not focused:
            return EXIT_CDP_ERROR, {"error": "Failed to focus .ql-editor before text injection."}

        client.insert_text(prompt_text)

        # Wait up to 5s for send button to become enabled, then click.
        send_deadline = time.monotonic() + 5.0
        sent = False
        while time.monotonic() < send_deadline:
            if client.eval_js(_JS_CLICK_SEND, await_promise=False, user_gesture=True):
                sent = True
                break
            time.sleep(0.25)
        if not sent:
            return EXIT_CDP_ERROR, {"error": "Send button did not become enabled after text injection."}

        # Poll generation progress with thinking-aware stall breaker.
        start_ts = time.monotonic()
        overall_deadline = start_ts + timeout_sec
        last_change_ts = start_ts
        last_seen_len = pre_last_len
        last_thought_sig = str(pre_snap.get("thoughtSig", ""))
        saw_generating = False
        saw_new_output = False
        final_url = target_url

        time.sleep(min(poll_sec, 1.5))
        while True:
            now = time.monotonic()
            if now >= overall_deadline:
                return (
                    EXIT_TIMEOUT,
                    {
                        "error": f"Generation timed out after {timeout_sec}s",
                        "actual_model": actual_model,
                    },
                )

            snap = client.eval_js(_JS_STATE_SNAPSHOT, await_promise=False) or {}
            is_generating = bool(snap.get("isGenerating", False))
            copy_count = int(snap.get("copyCount", 0))
            curr_len = int(snap.get("lastLen", 0))
            thought_sig = str(snap.get("thoughtSig", ""))
            if snap.get("href"):
                final_url = str(snap["href"])

            if is_generating:
                saw_generating = True

            if curr_len != last_seen_len:
                last_seen_len = curr_len
                last_change_ts = now
                if curr_len > 0:
                    saw_new_output = True
            elif thought_sig and thought_sig != last_thought_sig:
                # Thinking heartbeat prevents false stall abort without masking empty body
                last_thought_sig = thought_sig
                last_change_ts = now

            if is_generating and (now - last_change_ts) >= stall_sec:
                return (
                    EXIT_STALLED,
                    {
                        "error": f"Generation stalled with no output change for >= {stall_sec}s",
                        "last_len": curr_len,
                        "actual_model": actual_model,
                    },
                )

            if not is_generating:
                if copy_count > pre_copy_count:
                    break
                if saw_generating and saw_new_output and (now - last_change_ts) >= max(3.0, poll_sec * 1.5):
                    break

            time.sleep(poll_sec)

        # Capture response via Copy button + clipboard hook; fall back to DOM innerText.
        captured_text = ""
        capture_mode = "clipboard_hook"
        clicked_copy = bool(
            client.eval_js(_JS_CLICK_LAST_COPY, await_promise=False, user_gesture=True)
        )
        if clicked_copy:
            copy_deadline = time.monotonic() + 3.0
            while time.monotonic() < copy_deadline:
                copied = client.eval_js("window.__geminidock_copied || ''", await_promise=False)
                if isinstance(copied, str) and copied.strip():
                    captured_text = copied
                    break
                time.sleep(0.15)

        if not captured_text.strip():
            capture_mode = "dom_fallback"
            captured_text = str(
                client.eval_js(_JS_READ_LAST_DOM_TEXT, await_promise=False) or ""
            )

        current_href = client.eval_js("String(window.location.href || '')", await_promise=False)
        if isinstance(current_href, str) and current_href.strip():
            final_url = current_href.strip()

        return (
            EXIT_OK,
            {
                "text": captured_text,
                "conv_url": final_url,
                "actual_model": actual_model,
                "capture_mode": capture_mode,
            },
        )
    except CdpProtocolError as exc:
        return EXIT_CDP_ERROR, {"error": str(exc)}
    except Exception as exc:
        return EXIT_CDP_ERROR, {"error": f"Unexpected CDP error: {exc}"}
    finally:
        if client is not None:
            client.close()
        close_tab(port=port, tab_id=tab_id)
