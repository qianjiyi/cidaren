"""Runtime config helpers for cidaren."""

from __future__ import annotations

import json
import hashlib
import hmac
import os
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

import certifi

if __package__:
    from .local_files import retry_file_access
else:
    from local_files import retry_file_access


BASE_DIR = Path(__file__).resolve().parent.parent


def _resolve_env_file(path: str | os.PathLike | None) -> Path:
    if not path:
        path = ".env"
    p = Path(path)
    return p if p.is_absolute() else (BASE_DIR / p)


# 默认 .env，可通过环境变量 CIDAREN_ENV_FILE 或 set_env_file() 覆盖（多实例隔离）
ENV_FILE = _resolve_env_file(os.environ.get("CIDAREN_ENV_FILE"))


def set_env_file(path: str | os.PathLike) -> Path:
    """切换当前进程使用的 .env 文件路径（多实例并行时隔离配置）。"""
    global ENV_FILE
    ENV_FILE = _resolve_env_file(path)
    return ENV_FILE

CONFIG_FIELDS = [
    "USERTOKEN",
    "ABC",
    "AUTH_V",
    "USER_AGENT",
    "LLM_URL",
    "LLM_KEY",
    "LLM_MODEL",
    "COURSE_ID",
    "STUDY_GRADE",
    "MAX_CONCURRENT_TASKS",
    "VOCABGO_PROXY_MODE",
    "VOCABGO_PROXY_URL",
    "LLM_PROXY_MODE",
    "LLM_PROXY_URL",
]

DEFAULT_CONFIG = {
    "USERTOKEN": "",
    "ABC": "",
    "AUTH_V": "",
    "USER_AGENT": "",
    "LLM_URL": "https://ai.saurlax.com/v1",
    "LLM_KEY": "",
    "LLM_MODEL": "step-3.6",
    "COURSE_ID": "CET4_v2",
    "STUDY_GRADE": "2",
    "MAX_CONCURRENT_TASKS": "4",
    "VOCABGO_PROXY_MODE": "direct",
    "VOCABGO_PROXY_URL": "",
    "LLM_PROXY_MODE": "direct",
    "LLM_PROXY_URL": "",
}

REQUIRED_AUTH_FIELDS = ("USERTOKEN", "ABC", "AUTH_V")
SECRET_FIELDS = (*REQUIRED_AUTH_FIELDS, 'USER_AGENT', 'LLM_KEY', 'VOCABGO_PROXY_URL', 'LLM_PROXY_URL')
CONFIG_LOCK = threading.RLock()
_REVISION_KEY = os.urandom(32)


def public_config(config):
    def revision(keys):
        raw = json.dumps([config.get(key, '') for key in keys], ensure_ascii=False).encode()
        return hmac.new(_REVISION_KEY, raw, hashlib.sha256).hexdigest()
    visible = {key: config.get(key, '') for key in CONFIG_FIELDS if key not in SECRET_FIELDS}
    # Older manually edited URLs can contain credentials or query tokens.
    try:
        parsed = urlsplit(visible['LLM_URL'])
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            visible['LLM_URL'] = ''
    except ValueError:
        visible['LLM_URL'] = ''
    task_keys = (*REQUIRED_AUTH_FIELDS, 'USER_AGENT', 'COURSE_ID', 'STUDY_GRADE',
                 'VOCABGO_PROXY_MODE', 'VOCABGO_PROXY_URL')
    return {'config': visible, 'secret_status': {key: bool(config.get(key)) for key in SECRET_FIELDS},
            'config_version': revision(CONFIG_FIELDS), 'task_version': revision(task_keys)}


def save_web_config(payload):
    if not isinstance(payload, dict):
        raise ValueError('配置必须是 JSON 对象')
    with CONFIG_LOCK:
        current = get_runtime_config()
        version = payload.get('config_version')
        if not isinstance(version, str) or not hmac.compare_digest(version.encode('utf-8'), public_config(current)['config_version'].encode('ascii')):
            raise ValueError('配置已变化，请重新读取后保存')
        clears = payload.get('clear_secrets', [])
        if not isinstance(clears, list) or any(key not in SECRET_FIELDS for key in clears):
            raise ValueError('清除字段不合法')
        changes = {key: value for key, value in payload.items() if key in CONFIG_FIELDS}
        if any(not isinstance(value, str) for value in changes.values()):
            raise ValueError('配置字段必须是文字')
        changes = {key: value.strip() for key, value in changes.items()}
        for key in SECRET_FIELDS:
            if key in clears:
                changes[key] = ''
            elif not changes.get(key, '').strip():
                changes.pop(key, None)
        target = changes.get('LLM_URL', current.get('LLM_URL', '')).strip()
        try:
            previous, parsed = urlsplit(current.get('LLM_URL', '')), urlsplit(target)
            if target and (parsed.scheme not in {'http', 'https'} or not parsed.hostname
                           or parsed.username or parsed.password or parsed.query or parsed.fragment):
                raise ValueError
            old_origin = (previous.scheme, previous.hostname, previous.port or (443 if previous.scheme == 'https' else 80))
            new_origin = (parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80))
        except ValueError:
            raise ValueError('模型地址需要有效的 HTTP(S) 地址，不能包含凭据或查询参数') from None
        if (old_origin != new_origin and current.get('LLM_KEY')
                and changes.get('LLM_KEY', current['LLM_KEY'].strip()) == current['LLM_KEY'].strip()):
            raise ValueError('模型网关已更换，请重新填写新的 Key 或明确清除原 Key')
        return save_runtime_config(changes)


def _parse_env_value(raw: str) -> str:
    value = raw.strip()
    if not value:
        return ""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        try:
            return json.loads(value) if value[0] == '"' else value[1:-1]
        except Exception:
            return value[1:-1]
    return value


def _format_env_value(value: str) -> str:
    if value is None:
        value = ""
    value = str(value)
    if value == "":
        return '""'
    if any(ch.isspace() for ch in value) or any(ch in value for ch in '#"\\'):
        return json.dumps(value, ensure_ascii=False)
    return value


def load_env_file() -> dict[str, str]:
    try:
        raw = retry_file_access(lambda: ENV_FILE.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    data: dict[str, str] = {}
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().removeprefix("export ").strip()
        if not key:
            continue
        data[key] = _parse_env_value(value)
    return data


def get_runtime_config() -> dict[str, str]:
    with CONFIG_LOCK:
        # The web runner inherits all fields as one launch snapshot. This also
        # applies to its suggestion thread while another process saves config.
        if os.environ.get('CIDAREN_WEB_TASK') == '1' and all(key in os.environ for key in CONFIG_FIELDS):
            return {key: os.environ[key] for key in CONFIG_FIELDS}
        config = dict(DEFAULT_CONFIG)
        config.update(load_env_file())
        for key in CONFIG_FIELDS:
            if key in os.environ:
                config[key] = os.environ[key]
        return config


def save_runtime_config(payload: dict[str, object]) -> dict[str, str]:
    with CONFIG_LOCK:
        return _save_runtime_config(payload)


def _save_runtime_config(payload):
    if not isinstance(payload, dict):
        raise ValueError("配置必须是 JSON 对象")
    current = get_runtime_config()
    for key in CONFIG_FIELDS:
        if key not in payload:
            continue
        value = payload.get(key, "")
        current[key] = "" if value is None else str(value).strip()

    merged = dict(DEFAULT_CONFIG)
    merged.update(current)
    try:
        limit = int(merged["MAX_CONCURRENT_TASKS"])
    except (ValueError, TypeError):
        raise ValueError("并发任务数需要填写 1 到 8 的整数") from None
    if not 1 <= limit <= 8:
        raise ValueError("并发任务数需要填写 1 到 8 的整数")
    for prefix in ("VOCABGO", "LLM"):
        mode = merged[f"{prefix}_PROXY_MODE"]
        if mode not in {"direct", "system", "custom"}:
            raise ValueError("代理模式必须为 direct、system 或 custom")
        if mode == "custom":
            try:
                parsed = urlsplit(merged[f"{prefix}_PROXY_URL"])
                valid = parsed.scheme in {"http", "https"} and parsed.hostname and parsed.port != 0
            except ValueError:
                valid = False
            if not valid:
                raise ValueError(f"{prefix}_PROXY_URL 需要有效的 http:// 或 https:// 代理地址")

    lines = [
        "# cidaren runtime config",
        "# Generated by Web 控制台，按需修改即可。",
        "",
        "# 词达人鉴权",
    ]
    for key in REQUIRED_AUTH_FIELDS:
        lines.append(f"{key}={_format_env_value(merged.get(key, ''))}")
    lines.append(f"USER_AGENT={_format_env_value(merged.get('USER_AGENT', ''))}")

    lines.extend([
        "",
        "# LLM 兜底",
        f"LLM_URL={_format_env_value(merged.get('LLM_URL', ''))}",
        f"LLM_KEY={_format_env_value(merged.get('LLM_KEY', ''))}",
        f"LLM_MODEL={_format_env_value(merged.get('LLM_MODEL', ''))}",
        "",
        "# 自学任务课程",
        f"COURSE_ID={_format_env_value(merged.get('COURSE_ID', ''))}",
        f"STUDY_GRADE={_format_env_value(merged.get('STUDY_GRADE', ''))}",
        "",
    ])

    lines.extend(["# 并发和网络路线"])
    for key in ("MAX_CONCURRENT_TASKS", "VOCABGO_PROXY_MODE", "VOCABGO_PROXY_URL", "LLM_PROXY_MODE", "LLM_PROXY_URL"):
        lines.append(f"{key}={_format_env_value(merged[key])}")
    lines.append("")

    ENV_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{ENV_FILE.name}.", suffix=".tmp", dir=ENV_FILE.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write("\n".join(lines))
            stream.flush()
            os.fsync(stream.fileno())
        retry_file_access(lambda: os.replace(tmp_name, ENV_FILE))
    finally:
        try:
            os.unlink(tmp_name)
        except FileNotFoundError:
            pass
    for key in CONFIG_FIELDS:
        os.environ[key] = merged.get(key, DEFAULT_CONFIG.get(key, ""))
    return merged


def get_missing_auth_fields(config: dict[str, str] | None = None) -> list[str]:
    cfg = config or get_runtime_config()
    return [key for key in REQUIRED_AUTH_FIELDS if not (cfg.get(key) or "").strip()]


def set_ca_defaults(env):
    bundle = env.get('REQUESTS_CA_BUNDLE') or env.get('SSL_CERT_FILE') or certifi.where()
    for key in ('REQUESTS_CA_BUNDLE', 'SSL_CERT_FILE'):
        if not env.get(key):
            env[key] = bundle


def build_subprocess_env(config: dict[str, str] | None = None) -> dict[str, str]:
    cfg = config or get_runtime_config()
    env = os.environ.copy()
    for key in CONFIG_FIELDS:
        env[key] = cfg.get(key, DEFAULT_CONFIG.get(key, ""))
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    set_ca_defaults(env)
    return env


def env_file_path() -> str:
    return str(ENV_FILE)




