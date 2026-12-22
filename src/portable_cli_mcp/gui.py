"""Small desktop window that starts and stops the server (`PortableCLI.pyw`)."""

from __future__ import annotations

import json
import os
import queue
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

from .config import ConfigError, load_config, resolve_under_root
from .oauth import OWNER_CODE_TTL, OAuthStore, normalize_public_url
from .takeover import TakeoverError, is_running, stop_running_instance
from .tunnel import read_ngrok_authtoken

# Supervisor, tunnel and database shutdown normally finish well within this.
STOP_TIMEOUT_SECONDS = 60.0
# A token left on screen ends up in screenshots.
TOKEN_VISIBLE_SECONDS = 60


def console_python() -> str:
    """`pythonw.exe` has no standard streams, so the server runs on `python.exe`."""
    executable = Path(sys.executable)
    if executable.name.lower() == "pythonw.exe":
        return str(executable.with_name("python.exe"))
    return str(executable)


class ServerProcess:
    """Runs `serve` as a child that also stops when this process disappears."""

    def __init__(self, root: Path, *, tunnel: bool = True) -> None:
        self.root = root
        self.tunnel = tunnel
        self.lines: queue.Queue[str] = queue.Queue()
        self._process: subprocess.Popen[str] | None = None
        self._stop_requested_at: float | None = None
        self._takeover: threading.Thread | None = None

    @property
    def replacing(self) -> bool:
        return self._takeover is not None and self._takeover.is_alive()

    def another_is_running(self) -> bool:
        try:
            return is_running(self._data_dir())
        except (ConfigError, OSError):
            return False  # `serve` explains what is wrong.

    def _data_dir(self) -> Path:
        return resolve_under_root(self.root, load_config(self.root).data_dir)

    def public_mcp_url(self) -> str:
        """The URL to register in Claude, or nothing while it is not configured."""
        try:
            url = load_config(self.root).tunnel.get("public_url")
            return "" if url is None else normalize_public_url(url) + "/mcp"
        except (ConfigError, OSError, ValueError):
            return ""  # `serve` explains what is wrong.

    def issue_connection_code(self) -> str:
        """The one-time code that lets its holder connect to the configured CLIs."""
        scopes = [f"{provider}:session.send" for provider in load_config(self.root).workers]
        return self._oauth_store().issue_owner_code(scopes)

    def connection_code_outstanding(self) -> bool:
        return self._oauth_store().owner_code_outstanding()

    def _oauth_store(self) -> OAuthStore:
        return OAuthStore(self._data_dir() / "security.sqlite3")

    def replace_other(self) -> None:
        """Stop the other server in the background; `replacing` turns false when done."""
        def work() -> None:
            try:
                clean = stop_running_instance(self._data_dir())
                self.lines.put("前のサーバーを終了しました。" if clean else "前のサーバーを強制的に終了しました。")
            except (TakeoverError, ConfigError, OSError) as exc:
                self.lines.put(f"前のサーバーを終了できませんでした（{exc}）。"
                               "起動したPowerShellの画面を閉じるか、PCを再起動してください。")

        self._takeover = threading.Thread(target=work, daemon=True)
        self._takeover.start()

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    @property
    def stopping(self) -> bool:
        return self.running and self._stop_requested_at is not None

    def start(self) -> None:
        if self.running:
            return
        command = [console_python(), "-m", "portable_cli_mcp.cli", "--root", str(self.root),
                   "serve", "--stop-with-stdin", "--verify-missing"]
        command += ["--tunnel"] if self.tunnel else ["--port", "0"]
        self._stop_requested_at = None
        self._process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            # One hidden console for the whole process tree; no windows flash up.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        threading.Thread(target=self._read, args=(self._process,), daemon=True).start()

    def _read(self, process: subprocess.Popen[str]) -> None:
        assert process.stdout is not None and process.stdin is not None
        with process.stdout:
            for line in process.stdout:
                self.lines.put(line.rstrip("\r\n"))
        try:
            process.stdin.close()
        except OSError:
            pass

    def request_stop(self) -> None:
        """Ask for a clean shutdown; `running` turns false when it is done."""
        if self.running and self._stop_requested_at is None:
            assert self._process is not None and self._process.stdin is not None
            self._stop_requested_at = time.monotonic()
            try:
                self._process.stdin.close()
            except OSError:
                pass  # It is exiting already.

    def kill_if_stuck(self) -> bool:
        """Guardians still reap the CLIs when the server itself is killed."""
        if self.stopping and time.monotonic() - self._stop_requested_at > STOP_TIMEOUT_SECONDS:
            assert self._process is not None
            self._process.kill()
            return True
        return False


CHECKS = {"session.send": "応答", "session.resume": "会話の継続"}


def describe(line: str) -> tuple[str | None, str]:
    """Turn one line of server output into (new state, text for the log)."""
    try:
        event = json.loads(line)
    except ValueError:
        event = None
    state = event.get("state") if isinstance(event, dict) else None
    if state == "serving":
        tools = "、".join(event.get("tools") or ()) or "なし（CLIの設定とログインを確認してください）"
        return "serving", f"公開しました: {event.get('public_mcp_url') or event.get('address')}\n使えるツール: {tools}"
    name = f"{event.get('provider')} の{CHECKS.get(event.get('capability'), '動作')}" if state else ""
    if state == "verifying":
        return None, f"{name}を確認しています。"
    if state == "verified":
        return None, f"{name}: 確認できました。"
    if state == "unverified":
        hint = ""
        if "auth_required" in str(event.get("detail")) or "Not logged in" in str(event.get("detail")):
            hint = "\nそのCLIを直接起動してログインしてから、起動し直してください。"
        return None, f"{name}: 使えません（{event.get('detail')}）。{hint}"
    if state == "stopped":
        return "stopped", "終了処理が完了しました。"
    return None, line


class App:
    COLORS = {"停止中": "#6b7280", "起動中…": "#b45309", "動作中": "#15803d", "終了中…": "#b45309", "切り替え中…": "#b45309",
              "エラー": "#b91c1c"}

    def __init__(self, window, server: ServerProcess) -> None:
        import tkinter as tk
        from tkinter import scrolledtext, ttk

        self.window = window
        self.server = server
        self.serving = False
        self.closing = False
        self.was_running = False
        self.replacing = False
        self.code_expires_at: float | None = None

        window.title("Portable CLI コネクター")
        window.minsize(460, 300)
        frame = ttk.Frame(window, padding=14)
        frame.pack(fill="both", expand=True)
        self.status = tk.Label(frame, font=("", 16, "bold"), anchor="w")
        self.status.pack(fill="x")
        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=10)
        self.start_button = ttk.Button(buttons, text="起動", command=self.start)
        self.stop_button = ttk.Button(buttons, text="終了", command=self.stop)
        for button in (self.start_button, self.stop_button):
            button.pack(side="left", expand=True, fill="x", padx=2, ipady=6)
        connect = ttk.Frame(frame)
        connect.pack(fill="x", pady=(0, 10))
        connect.columnconfigure(1, weight=1)
        ttk.Label(connect, text="コネクターのURL").grid(row=0, column=0, sticky="w", padx=2)
        self.url = tk.StringVar(window, server.public_mcp_url() or "（未設定）")
        ttk.Entry(connect, textvariable=self.url, state="readonly").grid(row=0, column=1, sticky="ew", padx=8)
        self.url_button = ttk.Button(connect, text="コピー", command=lambda: self.copy(self.server.public_mcp_url()))
        self.url_button.grid(row=0, column=2, pady=(0, 6))
        self.code_button = ttk.Button(connect, text="接続コードを発行", command=self.issue_code)
        self.code_button.grid(row=1, column=0, sticky="ew", padx=2)
        self.code = tk.StringVar(window)
        self.code_field = ttk.Entry(connect, textvariable=self.code, state="readonly", width=21,
                                    font=("Consolas", 14), justify="center")
        self.code_field.grid(row=1, column=1, sticky="ew", padx=8)
        self.copy_button = ttk.Button(connect, text="コピー", command=self.copy_code)
        self.copy_button.grid(row=1, column=2)
        ttk.Label(connect, text="ngrokのトークン").grid(row=2, column=0, sticky="w", padx=2)
        self.token = tk.StringVar(window, "（非表示）")
        ttk.Entry(connect, textvariable=self.token, state="readonly").grid(row=2, column=1, sticky="ew", padx=8)
        token_buttons = ttk.Frame(connect)
        token_buttons.grid(row=2, column=2, pady=(6, 0))
        self.token_button = ttk.Button(token_buttons, text="表示", width=5, command=self.toggle_token)
        self.token_copy_button = ttk.Button(token_buttons, text="コピー", width=6, command=self.copy_token)
        for button in (self.token_button, self.token_copy_button):
            button.pack(side="left")
        self.token_timer: str | None = None
        self.log = scrolledtext.ScrolledText(frame, height=10, width=64, wrap="word", state="disabled")
        self.log.pack(fill="both", expand=True)
        window.protocol("WM_DELETE_WINDOW", self.close)
        self.show("停止中")
        self.poll()

    def show(self, text: str) -> None:
        self.status.configure(text=text, fg=self.COLORS[text])
        running = self.server.running
        url = self.server.public_mcp_url()  # The settings may have changed since.
        self.url.set(url or "（未設定）")
        self.url_button.configure(state="normal" if url else "disabled")
        busy = running or self.closing or self.server.replacing
        self.start_button.configure(state="disabled" if busy else "normal")
        self.stop_button.configure(state="normal" if running and not self.server.stopping else "disabled")

        self.code_button.configure(state="normal" if text == "動作中" else "disabled")
        if text != "動作中":
            self.hide_code()

    def issue_code(self) -> None:
        try:
            code = self.server.issue_connection_code()
        except (ConfigError, OSError, ValueError, sqlite3.Error) as exc:
            self.write(f"接続コードを発行できませんでした: {exc}")
            return
        self.code.set(code)
        self.copy_button.configure(state="normal")
        self.code_expires_at = time.monotonic() + OWNER_CODE_TTL
        self.copy_code()
        # The code itself stays out of the log, which people copy into chats.
        self.write(f"接続コードを発行し、コピーしました（{OWNER_CODE_TTL // 60}分間有効、1回限り）。\n"
                   "Claudeのコネクター設定で「接続」を押し、開いた許可画面に貼り付けてください。\n"
                   "自分で開いた画面以外には入力しないでください。")
        self.window.after(1000, self.watch_code, self.code_expires_at)

    def copy_code(self) -> None:
        self.copy(self.code.get())

    def copy(self, text: str) -> None:
        if text:
            self.window.clipboard_clear()
            self.window.clipboard_append(text)

    def read_token(self) -> str | None:
        try:
            token = read_ngrok_authtoken()
        except (OSError, ValueError):  # Without details: they could quote the file.
            self.write("ngrokの設定ファイルを読めませんでした。")
            return None
        if token is None:
            self.write("このPCには、ngrokのトークンが登録されていません。")
        return token

    def toggle_token(self) -> None:
        if self.token_timer is not None:
            self.hide_token()
        elif (token := self.read_token()) is not None:
            self.token.set(token)
            self.token_button.configure(text="隠す")
            self.token_timer = self.window.after(TOKEN_VISIBLE_SECONDS * 1000, self.hide_token)

    def hide_token(self) -> None:
        if self.token_timer is not None:
            self.window.after_cancel(self.token_timer)
            self.token_timer = None
        self.token.set("（非表示）")
        self.token_button.configure(text="表示")

    def copy_token(self) -> None:
        if (token := self.read_token()) is not None:
            self.copy(token)
            self.write("ngrokのトークンをコピーしました。チャットなどには貼らないでください。")

    def hide_code(self) -> None:
        self.code.set("")
        self.code_expires_at = None
        self.copy_button.configure(state="disabled")

    def watch_code(self, expires_at: float) -> None:
        if self.code_expires_at != expires_at:
            return  # Hidden, or replaced by a newer code with its own watch.
        try:
            outstanding = self.server.connection_code_outstanding()
        except (ConfigError, OSError, sqlite3.Error):
            outstanding = True  # Busy; ask again.
        if time.monotonic() >= expires_at:
            self.write("接続コードの期限が切れました。")
        elif not outstanding:
            self.write("接続コードが使われ、接続が許可されました。")
        else:
            self.window.after(1000, self.watch_code, expires_at)
            return
        self.hide_code()

    def write(self, text: str) -> None:
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def confirm_replace(self) -> bool:
        from tkinter import messagebox
        return messagebox.askyesno(
            "既に動いています",
            "このUSBのサーバーが、別の画面で既に動いています。\n\n"
            "終了して、ここから起動し直しますか？\n実行中の依頼は中断されます。",
            parent=self.window)

    def start(self) -> None:
        self.serving = False
        if self.server.another_is_running():
            if self.confirm_replace():
                self.write("前のサーバーを終了しています。")
                self.replacing = True
                self.server.replace_other()
                self.show("切り替え中…")
            else:
                self.write("別の画面のサーバーをそのまま使います。")
            return
        self.launch()

    def launch(self) -> None:
        try:
            self.server.start()
        except OSError as exc:
            self.write(f"起動できませんでした: {exc}")
            self.show("エラー")
            return
        self.was_running = True
        self.write("起動しています。初回や設定を変えた後は、CLIの確認に数分かかることがあります。")
        self.show("起動中…")

    def stop(self) -> None:
        self.server.request_stop()
        if self.server.running:
            self.write("終了しています。")
            self.show("終了中…")

    def close(self) -> None:
        self.closing = True
        self.stop()
        if not self.server.running and not self.replacing:
            self.window.destroy()

    def drain(self) -> None:
        while True:
            try:
                line = self.server.lines.get_nowait()
            except queue.Empty:
                return
            state, text = describe(line)
            self.write(text)
            if state == "serving" and not self.server.stopping:
                self.serving = True
                self.show("動作中")

    def poll(self) -> None:
        # Read this before draining, so the last lines of a finished run are shown.
        running = self.server.running
        switched = self.replacing and not self.server.replacing
        self.drain()
        if self.server.kill_if_stuck():
            self.write("時間内に終了しなかったため、強制終了しました。")
        if self.was_running and not running:
            self.was_running = False
            asked = self.server._stop_requested_at is not None
            if asked:
                self.write("USBを取り外せます。")
            self.show("停止中" if asked else "エラー")
            if self.closing:
                self.window.destroy()
                return
        if switched:  # Last: `running` above is about the run before this launch.
            self.replacing = False
            if self.closing:
                self.window.destroy()
                return
            if self.server.another_is_running():
                self.show("エラー")
            else:
                self.launch()
        self.window.after(200, self.poll)


def main(root: Path) -> None:
    import tkinter as tk

    window = tk.Tk()
    App(window, ServerProcess(root))
    window.mainloop()
