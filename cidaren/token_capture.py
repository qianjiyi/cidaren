"""Managed, Windows-only credential capture for the local web console."""

from __future__ import annotations

import atexit
import hashlib
import ipaddress
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Callable

if sys.platform == "win32":  # pragma: no branch - the first release is Windows-only
    import ctypes
    import winreg


ACTIVE_STATES = {"starting", "waiting", "validating", "cancelling", "restoring"}
CAPTURE_SERVER = "127.0.0.1:8888"


class ProxyInUseError(RuntimeError):
    pass


def _atomic_write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
        os.replace(tmp_name, path)
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass


@dataclass(frozen=True)
class ProxySnapshot:
    enabled: bool
    server: str
    override: str


class WindowsProxySettings:
    REGISTRY_PATH = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"

    def _require_windows(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("Token 获取功能首版仅支持 Windows")

    def read(self) -> ProxySnapshot:
        self._require_windows()
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self.REGISTRY_PATH, 0, winreg.KEY_READ) as key:
            def value(name: str, default):
                try:
                    return winreg.QueryValueEx(key, name)[0]
                except FileNotFoundError:
                    return default

            return ProxySnapshot(
                enabled=bool(value("ProxyEnable", 0)),
                server=str(value("ProxyServer", "")),
                override=str(value("ProxyOverride", "")),
            )

    def write(self, snapshot: ProxySnapshot, *, before_write=None) -> None:
        self._require_windows()
        current = self.read()
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self.REGISTRY_PATH, 0, winreg.KEY_WRITE) as key:
            for name, field, kind in [('ProxyEnable', 'enabled', winreg.REG_DWORD),
                                      ('ProxyServer', 'server', winreg.REG_SZ),
                                      ('ProxyOverride', 'override', winreg.REG_SZ)]:
                value = getattr(snapshot, field)
                current = replace(current, **{field: value})
                if before_write is not None:
                    before_write(current)  # Persist intent before each non-atomic registry write.
                winreg.SetValueEx(key, name, 0, kind, int(value) if field == 'enabled' else value)
        self._notify()

    @staticmethod
    def _notify() -> None:
        internet_set_option = ctypes.windll.Wininet.InternetSetOptionW
        if not internet_set_option(0, 39, 0, 0) or not internet_set_option(0, 37, 0, 0):
            raise OSError('Windows 未确认代理设置更新，请重试恢复')

    def enable_capture(self, *, before_write=None) -> None:
        current = self.read()
        self.write(ProxySnapshot(True, CAPTURE_SERVER, current.override or "<local>"), before_write=before_write)

    def restore_if_owned(self, original: ProxySnapshot, *, owned_states=(), before_write=None) -> tuple[bool, str]:
        current = self.read()
        if current == original:
            self._notify()
            return True, "原代理设置已恢复"
        owned = current in owned_states if owned_states else current.enabled and current.server.lower() == CAPTURE_SERVER
        if owned:
            self.write(original, before_write=before_write)
            if self.read() != original:
                raise OSError('代理设置写入后核对失败，保留恢复记录')
            return True, "原代理设置已恢复"
        return False, "检测到代理设置已被其他程序修改，未覆盖当前设置"


def is_loopback_request(remote_addr: str | None, origin_host: str | None) -> bool:
    try:
        remote_ok = bool(remote_addr and ipaddress.ip_address(remote_addr).is_loopback)
    except ValueError:
        remote_ok = False
    if not remote_ok:
        return False
    if not origin_host:
        return True
    return origin_host.lower() in {"localhost", "127.0.0.1", "::1"}


def _certificate_fingerprint(path: Path) -> bytes:
    pem = path.read_text(encoding="ascii")
    der = ssl.PEM_cert_to_DER_cert(pem)
    return hashlib.sha256(der).digest()


def certificate_is_trusted(cert_path: Path) -> bool:
    if sys.platform != "win32" or not cert_path.exists():
        return False
    target = _certificate_fingerprint(cert_path)
    for cert_bytes, encoding, _trust in ssl.enum_certificates("ROOT"):
        if encoding == "x509_asn" and hashlib.sha256(cert_bytes).digest() == target:
            return True
    return False


class CaptureManager:
    def __init__(
        self,
        base_dir: Path,
        save_credentials: Callable[[dict[str, str]], object],
        validate_credentials: Callable[[dict[str, str]], tuple[bool, str]],
        has_active_jobs: Callable[[], bool],
        *,
        timeout_seconds: float = 120,
        proxy: WindowsProxySettings | None = None,
        proxy_port: int = 8888,
        lease_path: Path | None = None,
    ) -> None:
        self.base_dir = Path(base_dir)
        self.data_dir = self.base_dir / ".capture"
        self.conf_dir = self.data_dir / "mitmproxy"
        self.result_path = self.data_dir / "credentials.json"
        self.recovery_path = self.data_dir / "proxy-recovery.json"
        self.last_recovery_path = self.data_dir / "last-proxy-recovery.json"
        self.save_credentials = save_credentials
        self.validate_credentials = validate_credentials
        self.has_active_jobs = has_active_jobs
        self.timeout_seconds = timeout_seconds
        self.proxy_port = proxy_port
        self.proxy = proxy or WindowsProxySettings()
        # Windows proxy settings are shared by all checkouts under this user.
        self.lease_path = Path(lease_path or Path(tempfile.gettempdir()) / 'cidaren-proxy-owner.lock')
        self._proxy_lock = threading.Lock()
        self._lock = threading.RLock()
        self._cancel = threading.Event()
        self._thread: threading.Thread | None = None
        self._process: subprocess.Popen | None = None
        self._recovery_message = "请检查系统代理恢复记录"
        self._status = {
            "state": "idle",
            "message": "尚未开始获取",
            "started_at": None,
            "expires_at": None,
            "updated_at": time.time(),
        }
        atexit.register(self.shutdown)

    def status(self) -> dict:
        with self._lock:
            state = self._status["state"]
            return {
                **self._status,
                "active": state in ACTIVE_STATES,
                "can_cancel": state in {"starting", "waiting", "validating"},
            }

    def is_active(self) -> bool:
        with self._lock:
            return self._status["state"] in ACTIVE_STATES

    def _set_status(self, state: str, message: str, **values) -> None:
        with self._lock:
            self._status.update(state=state, message=message, updated_at=time.time(), **values)

    def start(self) -> tuple[bool, str]:
        with self._lock:
            if self._status["state"] in ACTIVE_STATES:
                return False, "鉴权获取正在进行"
            if self.has_active_jobs():
                return False, "存在运行中或等待重启的任务，请先停止任务"
            self._cancel.clear()
            started = time.time()
            self._set_status(
                "starting",
                "正在启动本地抓取服务…",
                started_at=started,
                expires_at=started + self.timeout_seconds,
            )
            self._thread = threading.Thread(target=self._run, name="credential-capture", daemon=True)
            self._thread.start()
        return True, "已开始获取"

    def cancel(self) -> tuple[bool, str]:
        with self._lock:
            if self._status["state"] == "restoring":
                return False, "正在恢复系统代理，请稍候"
            if self._status["state"] not in ACTIVE_STATES:
                return False, "当前没有正在进行的鉴权获取"
            self._set_status("cancelling", "正在取消并恢复代理设置…")
            self._cancel.set()
            process = self._process
        if process and process.poll() is None:
            process.terminate()
        return True, "已请求取消"

    def shutdown(self) -> None:
        self._cancel.set()
        with self._lock:
            process = self._process
        if process and process.poll() is None:
            try:
                process.terminate()
                process.wait(timeout=3)
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass
        thread = self._thread
        if thread is not None and thread is not threading.current_thread() and thread.is_alive():
            thread.join(timeout=3)
        self.recover_stale_proxy()

    @contextmanager
    def _proxy_lease(self):
        if not self._proxy_lock.acquire(blocking=False):
            raise ProxyInUseError('本实例正在使用代理，恢复由当前抓取任务负责')
        handle, locked = None, False
        try:
            self.lease_path.parent.mkdir(parents=True, exist_ok=True)
            handle = self.lease_path.open('a+b')
            handle.seek(0, os.SEEK_END)
            if not handle.tell():
                handle.write(b'0')
                handle.flush()
            handle.seek(0)
            try:
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise ProxyInUseError('另一个控制台正在获取鉴权，请等待其完成') from None
            locked = True
            yield
        finally:
            try:
                if locked:
                    handle.seek(0)
                    if os.name == 'nt':
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        fcntl.flock(handle, fcntl.LOCK_UN)
            finally:
                if handle is not None:
                    handle.close()
                self._proxy_lock.release()

    def recover_stale_proxy(self) -> bool:
        try:
            with self._proxy_lease():
                try:
                    self._restore_for_session()
                except RuntimeError as exc:
                    self._set_status('failed', str(exc))
                    return False
                return True
        except ProxyInUseError:
            return False

    def _remember_proxy_state(self, record, state):
        states = record.setdefault('owned_states', [])
        if asdict(state) not in states:
            states.append(asdict(state))
            _atomic_write_json(self.recovery_path, record)

    def _recover_stale_proxy(self) -> bool:
        try:
            try:
                raw = self.recovery_path.read_text(encoding="utf-8")
            except FileNotFoundError:
                return True
            record = json.loads(raw)
            original = ProxySnapshot(**record["original"])
            states = tuple(ProxySnapshot(**state) for state in record.get('owned_states', []))
            restored, message = self.proxy.restore_if_owned(original, owned_states=states,
                before_write=lambda state: self._remember_proxy_state(record, state))
            outcome = "restored" if restored else "skipped_external_change"
        except Exception as exc:
            outcome, message = "failed", f"恢复代理失败: {exc}"
        self._recovery_message = message
        self._write_recovery_history(outcome, message)
        if outcome != 'restored':
            return False
        try:
            self.recovery_path.unlink()
        except FileNotFoundError:
            pass
        return True

    def _restore_for_session(self):
        try:
            if self._recover_stale_proxy():
                return
            reason = self._recovery_message
        except OSError as exc:
            code = getattr(exc, 'winerror', None) or exc.errno
            reason = f"系统或恢复文件读写失败（{code or type(exc).__name__}）"
        raise RuntimeError(f"系统代理恢复未完成：{reason}。请检查系统代理和本地恢复记录")

    def _write_recovery_history(self, outcome: str, message: str) -> None:
        _atomic_write_json(
            self.last_recovery_path,
            {"outcome": outcome, "message": message, "time": time.time()},
        )

    def _find_mitmdump(self) -> str:
        candidates = [
            Path(sys.executable).parent / "Scripts" / "mitmdump.exe",
            Path(sys.executable).parent / "Scripts" / "mitmdump",
        ]
        for candidate in candidates:
            if candidate.exists():
                return str(candidate)
        found = shutil.which("mitmdump")
        if found:
            return found
        raise RuntimeError("当前 Conda 环境未安装 mitmproxy/mitmdump")

    def _port_available(self) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", self.proxy_port))
            except OSError:
                return False
        return True

    def _port_listening(self) -> bool:
        try:
            with socket.create_connection(("127.0.0.1", self.proxy_port), timeout=0.2):
                return True
        except OSError:
            return False

    def _start_proxy_process(self, capture_id: str) -> subprocess.Popen:
        addon = Path(__file__).with_name("mitm_addon.py")
        env = os.environ.copy()
        env["CIDAREN_CAPTURE_RESULT"] = str(self.result_path)
        env["CIDAREN_CAPTURE_ID"] = capture_id
        command = [
            self._find_mitmdump(),
            "-s", str(addon),
            "--listen-host", "127.0.0.1",
            "--listen-port", str(self.proxy_port),
            "--quiet",
            "--set", f"confdir={self.conf_dir}",
            "--set", "console_eventlog_verbosity=error",
            "--allow-hosts", r"^app\.vocabgo\.com(?::443)?$",
        ]
        startupinfo = None
        creationflags = 0
        if sys.platform == "win32":
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            creationflags = subprocess.CREATE_NO_WINDOW
        return subprocess.Popen(
            command,
            cwd=self.base_dir,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            startupinfo=startupinfo,
            creationflags=creationflags,
        )

    def _wait_until_ready(self, process: subprocess.Popen) -> None:
        deadline = time.time() + 12
        cert_path = self.conf_dir / "mitmproxy-ca-cert.pem"
        while time.time() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"抓取服务启动失败，退出码 {process.returncode}")
            if self._port_listening() and cert_path.exists():
                return
            if self._cancel.wait(0.1):
                raise InterruptedError
        raise RuntimeError("抓取服务启动超时，请检查 8888 端口")

    def _ensure_certificate_trusted(self) -> None:
        cert_path = self.conf_dir / "mitmproxy-ca-cert.pem"
        if certificate_is_trusted(cert_path):
            return
        certutil = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "certutil.exe"
        result = subprocess.run(
            [str(certutil), "-addstore", "-f", "-user", "Root", str(cert_path)],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        if result.returncode != 0 or not certificate_is_trusted(cert_path):
            raise RuntimeError("无法信任本项目的抓取证书，请检查当前用户证书权限")

    def _load_result(self, capture_id: str) -> dict[str, str] | None:
        if not self.result_path.exists():
            return None
        try:
            payload = json.loads(self.result_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if payload.get("capture_id") != capture_id:
            return None
        fields = {key: str(payload.get(key) or "").strip() for key in ("USERTOKEN", "ABC", "AUTH_V", "USER_AGENT")}
        if not all(fields[key] for key in ("USERTOKEN", "ABC", "AUTH_V")):
            return None
        return fields

    def _terminate_process(self, process: subprocess.Popen | None) -> None:
        if not process or process.poll() is not None:
            return
        try:
            process.terminate()
            process.wait(timeout=3)
        except Exception:
            try:
                process.kill()
            except Exception:
                pass

    def _run(self) -> None:
        try:
            with self._proxy_lease():
                outcome = self._run_capture()
        except Exception as exc:
            outcome = 'failed', str(exc)
        self._set_status(*outcome)

    def _run_capture(self) -> tuple[str, str]:
        process = None
        original = None
        proxy_enabled = False
        capture_id = uuid.uuid4().hex
        try:
            if sys.platform != "win32":
                raise RuntimeError("Token 获取功能首版仅支持 Windows")
            self._restore_for_session()
            if not self._port_available():
                raise RuntimeError(f"端口 {self.proxy_port} 已被占用，无法启动抓取服务")
            self.data_dir.mkdir(parents=True, exist_ok=True)
            try:
                self.result_path.unlink()
            except FileNotFoundError:
                pass

            process = self._start_proxy_process(capture_id)
            with self._lock:
                self._process = process
            self._wait_until_ready(process)
            self._ensure_certificate_trusted()
            if self._cancel.is_set():
                raise InterruptedError

            original = self.proxy.read()
            record = {"version": 2, "capture_id": capture_id, "original": asdict(original),
                      "capture_server": CAPTURE_SERVER, "owned_states": [asdict(original)]}
            _atomic_write_json(self.recovery_path, record)
            proxy_enabled = True
            self.proxy.enable_capture(before_write=lambda state: self._remember_proxy_state(record, state))
            self._set_status("waiting", "请在 PC 微信中打开词达人学生端，等待自动获取…")

            deadline = time.time() + self.timeout_seconds
            credentials = None
            while time.time() < deadline:
                if self._cancel.wait(0.15):
                    raise InterruptedError
                credentials = self._load_result(capture_id)
                if credentials:
                    break
                if process.poll() is not None:
                    credentials = self._load_result(capture_id)
                    if credentials:
                        break
                    raise RuntimeError(f"抓取服务意外退出，退出码 {process.returncode}")
            if not credentials:
                return "timed_out", "获取超时，未读取到完整鉴权字段"

            self._terminate_process(process)
            self._set_status("restoring", "正在恢复系统代理…")
            proxy_enabled = False  # Retain the recovery record if this attempt fails.
            self._restore_for_session()

            self._set_status("validating", "已获取完整字段，正在验证账号…")
            valid, validation_message = self.validate_credentials(credentials)
            with self._lock:
                if self._cancel.is_set():
                    raise InterruptedError
                if not valid:
                    return "failed", f"鉴权验证失败：{validation_message}；原配置未改动"
                self.save_credentials(credentials)
                self._set_status("restoring", "正在清理本次获取使用的临时文件…")
                return "succeeded", f"鉴权已保存并验证成功：{validation_message}"
        except InterruptedError:
            return "cancelled", "已取消获取并完成清理"
        finally:
            self._set_status("restoring", "正在清理临时文件并核对系统代理…")
            try:
                try:
                    self._terminate_process(process)
                finally:
                    self.result_path.unlink(missing_ok=True)
            finally:
                with self._lock:
                    self._process = None
                if proxy_enabled:
                    self._restore_for_session()
