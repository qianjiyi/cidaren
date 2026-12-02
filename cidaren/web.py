"""
词达人 Web 控制台
- 列出所有任务（task_name / progress / score）
- 点击启动按钮在子进程中刷题
- 定时刷新分数和子进程日志
- 支持在前端编辑 token / LLM 配置并同步写入 .env
"""
import os, sys, subprocess, threading, time, signal, socket, webbrowser
import hashlib, json, uuid
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse
from flask import Flask, jsonify, request, Response

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import a as quiz  # noqa
    from config import (
        build_subprocess_env,
        env_file_path,
        get_missing_auth_fields,
        get_runtime_config,
        save_runtime_config,
        save_web_config,
        public_config,
        set_ca_defaults,
    )
    from token_capture import CaptureManager, is_loopback_request
    from bank_store import BankError, prepare_default_store
    from task_categories import CATEGORY_FIELDS, OFFICIAL_STATUS_FIELDS, classify_task
    from task_safety import SafetyStore, SafetyError
    from task_lists import read_class_tasks
    from network import LogBuffer
else:
    from . import a as quiz  # noqa
    from .config import (
        build_subprocess_env,
        env_file_path,
        get_missing_auth_fields,
        get_runtime_config,
        save_runtime_config,
        save_web_config,
        public_config,
        set_ca_defaults,
    )
    from .token_capture import CaptureManager, is_loopback_request
    from .bank_store import BankError, prepare_default_store
    from .task_categories import CATEGORY_FIELDS, OFFICIAL_STATUS_FIELDS, classify_task
    from .task_safety import SafetyStore, SafetyError
    from .task_lists import read_class_tasks
    from .network import LogBuffer

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 65536


def _same_origin():
    try:
        origin = urlparse(request.headers.get('Origin', ''))
        target = urlparse(request.host_url)
        return (origin.scheme in {'http', 'https'} and not origin.username and not origin.password
                and origin.path in {'', '/'} and not origin.query and not origin.fragment
                and (origin.scheme, origin.hostname, origin.port or (443 if origin.scheme == 'https' else 80))
                == (target.scheme, target.hostname, target.port or (443 if target.scheme == 'https' else 80)))
    except ValueError:
        return False


@app.before_request
def protect_local_console():
    try:
        host = urlparse(request.host_url).hostname
        local = host in {'localhost', '127.0.0.1', '::1'} and is_loopback_request(request.remote_addr, host)
    except ValueError:
        local = False
    if not local:
        return jsonify(ok=False, error='仅允许本机控制台地址'), 403
    if request.headers.get('Origin') is not None and not _same_origin():
        return jsonify(ok=False, error='请求来源与控制台不一致'), 403
    if request.headers.get('Sec-Fetch-Site') in {'cross-site', 'same-site'}:
        return jsonify(ok=False, error='仅允许同源控制台请求'), 403
    if request.method not in {'GET', 'HEAD', 'OPTIONS'}:
        if not _same_origin():
            return jsonify(ok=False, error='写入请求需要同源 Origin'), 403
        if not request.is_json or not isinstance(request.get_json(silent=True), dict):
            return jsonify(ok=False, error='请求需要 JSON 对象'), 415
        instance = request.headers.get('X-Cidaren-Instance')
        if instance and instance != SERVER_INSTANCE:
            return jsonify(ok=False, error='控制台已重启，请等待刷新后重新选择操作'), 409


@app.after_request
def private_api_response(response):
    if request.path.startswith('/api/'):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['X-Cidaren-Instance'] = SERVER_INSTANCE
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response

# ==== 子进程任务状态 ====
JOBS = {}  # 稳定任务键 -> 进程及运行状态
JOBS_LOCK = threading.RLock()
JOBS_SEQ = 0
SERVER_INSTANCE = uuid.uuid4().hex
TASK_CACHE_LOCK = threading.RLock()
TASK_CACHE = {}
ACCOUNT_CACHE = {}
TASK_REFRESH = {"scope": None, "epoch": 0, "running": False, "last_attempt": 0,
                "updated_at": None, "seq": 0, "warnings": []}
JOB_QUEUE = deque()
DISPATCH_EVENT = threading.Event()
SHUTTING_DOWN = threading.Event()
DISPATCH_THREAD = None
SAFETY = SafetyStore(Path(__file__).resolve().parent.parent)
RECOVERY_FIELDS = ("recovery_required", "recovery_id", "recovery_reason")
TEST_STATE_FIELDS = ("test_completed", "test_end_code")
LOG_MAX = 500
TASK_METADATA_FIELDS = (
    "source", "source_label", "task_id", "release_id", "course_id", "list_id", "task_type", "grade",
    "task_name", "progress", "score", "free", "over_status", "over_time", "start_time", "release_time", "stale", "account_key",
    *OFFICIAL_STATUS_FIELDS,
)
JOB_STATE_FIELDS = (
    "job_key", "running", "done", "loop", "waiting", "active", "stopped", "status", "has_logs", "exit_code", "round",
    *RECOVERY_FIELDS,
    *TEST_STATE_FIELDS,
    "account_current",
    "queued", "starting", "queue_position",
)


def task_metadata(task):
    return {field: task[field] for field in TASK_METADATA_FIELDS if field in task}


def _auth_scope(config):
    return hashlib.sha256(json.dumps([config.get(k, "") for k in ("USERTOKEN", "ABC", "AUTH_V")]).encode()).hexdigest()


def _resolve_account(config, client=None):
    """从服务器确认身份；Token 只作为本机列表缓存键。"""
    if client is None:
        with _client(config) as owned:
            return _resolve_account(config, owned)
    key = client.get_account_key()
    if _auth_scope(config) != _auth_scope(get_runtime_config()):
        return key
    with TASK_CACHE_LOCK:
        ACCOUNT_CACHE[_auth_scope(config)] = key
    with JOBS_LOCK:
        for job in JOBS.values():
            if job.get("loop") and job.get("account_key") != key:
                job["loop"] = False
                job["cancel_event"].set()
                job["logs"].append("[loop] 当前账号已改变，停止旧账号的循环")
                _touch_jobs()
            if job.get("phase") in {"queued", "starting"} and job.get("account_key") != key:
                _cancel_pending(job, "当前账号已改变，取消待启动任务")
    return key


def _safety_identity(task, account=None):
    return dict(account_key=account or task.get("account_key"), source=task.get("source") or "class",
                release_id=task.get("release_id"), course_id=task.get("course_id"),
                list_id=task.get("list_id") or task.get("release_id"))


def _inspect_safety(identity):
    try:
        return SAFETY.inspect(**identity)
    except SafetyError as exc:
        return exc


def _with_recovery(task, account=None, active=False, context=None):
    row = dict(task)
    fields = dict(recovery_required=False, recovery_id=None, recovery_reason=None,
                  test_completed=False, test_end_code=None)
    if account or row.get("account_key"):
        try:
            identity = _safety_identity(row, account)
            cache = context['safety'] if context is not None else {}
            key = tuple(identity.items())
            if key not in cache:
                cache[key] = _inspect_safety(identity)
            state = cache[key]
            if isinstance(state, SafetyError):
                raise state
            fields.update(test_completed=bool(state.get("test_completed")), test_end_code=state.get("test_end_code"))
            if not active:
                fields.update(recovery_required=bool(state.get("paused")), recovery_id=state.get("recovery_id"),
                              recovery_reason=state.get("reason"))
        except SafetyError as exc:
            if not active:
                fields.update(recovery_required=True, recovery_reason=str(exc))
    row.update(fields)
    if row["test_completed"]:
        row = classify_task(row)
    if row["recovery_required"]:
        row.update(can_start=False, can_loop_start=False, repeatable=False)
    return row


def _remote_task(config, source, release_id, course_id=None, list_id=None, client=None):
    if client is None:
        with _client(config) as owned:
            return _remote_task(config, source, release_id, course_id, list_id, owned)
    c = client
    account = _resolve_account(config, c)
    records = _list_study_tasks(c, course_id) if source == "study" else _list_class_tasks(c)
    matches = [r for r in records if str(r.get("list_id") if source == "study" else r.get("release_id"))
               == str(list_id or release_id)]
    return _confirmed_task(config, source, release_id, course_id, list_id, account, matches)


def _confirmed_task(config, source, release_id, course_id, list_id, account, matches):
    if len(matches) != 1:
        raise ValueError("服务器未能唯一确认该账号的任务归属，请在官方端核对")
    if source == "study" and matches[0].get("course_id") not in (None, course_id):
        raise ValueError("服务器自学词表所属课程与所选任务不符")
    row = {**task_metadata(matches[0]), "source": source, "source_label": "自学" if source == "study" else "班级",
           "account_key": account, "release_id": release_id, "stale": False}
    if source == "study":
        row.update(course_id=course_id, list_id=list_id or release_id, release_id=list_id or release_id)
    _refresh_cached_record(config, source, row, course_id)
    with JOBS_LOCK:
        for job in JOBS.values():
            if (job.get("account_key") == account and job.get("source") == source
                    and _safety_identity(job) == _safety_identity(row)):
                display_row = _retain_cached_official_status(row, job.get("task_meta")) if source == "class" else row
                job["task_meta"] = task_metadata(display_row)
                job["task_confirmed"] = True
                _touch_jobs()
    return classify_task(row)


def _stop_changed_auth_loops(previous, current):
    auth_changed = _auth_scope(previous) != _auth_scope(current) or previous.get("USER_AGENT") != current.get("USER_AGENT")
    study_changed = any(previous.get(k) != current.get(k) for k in ("COURSE_ID", "STUDY_GRADE"))
    with JOBS_LOCK:
        for job in JOBS.values():
            affected = auth_changed or (study_changed and job.get("source") == "study")
            if affected and job.get("phase") in {"queued", "starting"}:
                _cancel_pending(job, "账号或课程配置已变化，取消待启动任务")
            if affected and job.get("loop"):
                job["loop"] = False
                job["cancel_event"].set()
                job["logs"].append("[loop] 鉴权已更换，停止后续循环；刷新账号和任务后可手动启动")
                _touch_jobs()
    DISPATCH_EVENT.set()


def _cached_task(config, source, task_id, release_id, course_id=None, list_id=None, *, read_recovery=True):
    key = _job_key(source, task_id, release_id, course_id, list_id)
    scope = (_auth_scope(config), source, str(course_id or "CET4_v2") if source == "study" else "")
    found = None
    with TASK_CACHE_LOCK:
        for row in TASK_CACHE.get(scope, []):
            if _job_key(row.get("source"), row.get("task_id"), row.get("release_id"), row.get("course_id"), row.get("list_id")) == key:
                found = dict(row)
                break
    if found is None:
        return None
    row = classify_task(found)
    return _with_recovery(row) if read_recovery else row


def _refresh_cached_record(config, source, record, course_id=None):
    """A loop's existing score request also refreshes eligibility; no extra network request."""
    scope = (_auth_scope(config), source, str(course_id or "CET4_v2") if source == "study" else "")
    release_id = record.get("list_id") if source == "study" else record.get("release_id")
    key = _job_key(source, record.get("task_id"), release_id, course_id, record.get("list_id"))
    with TASK_CACHE_LOCK:
        rows = TASK_CACHE.get(scope, [])
        for index, row in enumerate(rows):
            if _job_key(source, row.get("task_id"), row.get("release_id"), row.get("course_id"), row.get("list_id")) == key:
                refreshed = {**task_metadata(row), **task_metadata(record), "source": source, "stale": False}
                rows[index] = classify_task(_retain_cached_official_status(refreshed, row) if source == "class" else refreshed)
                TASK_REFRESH["seq"] += 1
                break


def _retain_cached_official_status(record, previous):
    """Keep a known display tab while marking a failed current classification stale."""
    if (record.get("official_status") == "unknown" and previous
            and previous.get("official_status") in {"ongoing", "ended"}):
        reason = previous.get("official_status_reason") or "上次明确的词达人官方分类"
        if "本次官方分类读取失败" not in reason:
            reason += "；本次官方分类读取失败，保留上次明确分类，请刷新重试"
        return {**record, **{field: previous[field] for field in OFFICIAL_STATUS_FIELDS if field in previous},
                "official_status_stale": True, "official_status_reason": reason}
    return dict(record)


def _job_key(source, task_id, release_id, course_id=None, list_id=None, account_key=None):
    source = source or "class"
    if source == "study":
        key = (source, str(course_id or "CET4_v2"), str(list_id or release_id))
    else:
        # A new test starts with task_id=-1, then receives its practice ID.
        # The account and release identify the same task throughout that change.
        key = (source, "release", str(release_id))
    return (*key, account_key) if account_key else key


def _int_or_default(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _score_full(score):
    try:
        return float(score) >= 100
    except (TypeError, ValueError):
        return False


def _find_job(source, task_id, release_id, course_id=None, list_id=None, account_key=None):
    with JOBS_LOCK:
        key = _job_key(source, task_id, release_id, course_id, list_id, account_key)
        job = JOBS.get(key)
        if job or account_key:
            return job
        matches = [job for identity, job in JOBS.items() if identity[:3] == key]
        return matches[0] if len(matches) == 1 else None


def _touch_jobs():
    """只在 JOBS_LOCK 内调用；浏览器用代次拒绝旧状态。"""
    global JOBS_SEQ
    JOBS_SEQ += 1


def _job_active(job):
    return bool(job and (job.get("phase") in {"queued", "starting"} or not job.get("done")
                        or (job.get("loop") and not job.get("stopped"))))


def _snapshot_context(config=None):
    with TASK_CACHE_LOCK:
        account = ACCOUNT_CACHE.get(_auth_scope(config or get_runtime_config()))
    queued = [job for key, job in JOB_QUEUE if JOBS.get(key) is job and job.get('phase') == 'queued']
    return {'account': account, 'positions': {id(job): index for index, job in enumerate(queued, 1)},
            'safety': {}, 'snapshots': {}}


def _job_snapshots(context=None):
    context = _snapshot_context() if context is None else context
    return [_job_snapshot(job, context) for job in JOBS.values()]


@contextmanager
def _read_snapshot(config=None, *, selection=None, task_list=False, extra_rows=()):
    """Read per-task files outside the registry lock. Publish only a matching generation."""
    config = config if config is not None else get_runtime_config()
    while True:
        with JOBS_LOCK:
            version = JOBS_SEQ
            job = _find_job(*selection) if selection is not None else None
            jobs = JOBS.values() if selection is None else ([job] if job else [])
            rows, refresh = _cached_tasks_snapshot(config) if task_list else ([], {})
            identities = {tuple(_safety_identity(row).items()) for row in (*jobs, *rows, *extra_rows)
                          if row.get('account_key')}
        safety = {key: _inspect_safety(dict(key)) for key in identities}
        with JOBS_LOCK:
            if JOBS_SEQ != version:
                continue
            if 'tasks_seq' in refresh:
                with TASK_CACHE_LOCK:
                    if refresh['tasks_seq'] != TASK_REFRESH['seq']:
                        continue
            context = _snapshot_context(config)
            context['safety'] = safety
            yield context, job, rows, refresh
            return


def _job_reply(**fields):
    # Flask encodes the detached payload after the view releases JOBS_LOCK.
    return dict(instance_id=SERVER_INSTANCE, seq=JOBS_SEQ, **fields)


def _job_snapshot(job, context=None):
    """只返回公开状态；调用方持有 JOBS_LOCK。"""
    context = _snapshot_context() if context is None else context
    current_account, positions = context['account'], context['positions']
    if id(job) in context['snapshots']:
        return context['snapshots'][id(job)]
    running = not job["done"]
    queued = job.get("phase") == "queued"
    starting = job.get("phase") == "starting"
    waiting = bool(not queued and not starting and job["done"] and job.get("loop") and not job.get("stopped"))
    if starting:
        status = "stopping" if job.get("stopped") else "starting"
    elif queued:
        status = "queued"
    elif running:
        status = "stopping" if job.get("stopped") else "running"
    elif waiting:
        status = "waiting"
    elif job.get("stopped"):
        status = "stopped"
    elif job.get("exit_code") == SafetyError.code:
        status = "paused"
    elif job.get("exit_code") not in (None, 0):
        status = "failed"
    else:
        status = "completed"
    key = _job_key(job["source"], job["task_id"], job["release_id"], job.get("course_id"), job.get("list_id"), job.get("account_key"))
    state = {
        "job_key": json.dumps(key, ensure_ascii=False, separators=(",", ":")),
        "source": job["source"], "source_label": "自学" if job["source"] == "study" else "班级",
        "task_id": job["task_id"], "release_id": job["release_id"],
        "course_id": job.get("course_id"), "list_id": job.get("list_id"),
        "task_type": job.get("task_type"), "grade": job.get("grade"),
        "account_key": job.get("account_key"),
        "account_current": True,
        "task_name": job.get("task_name") or f"任务 {job['task_id']}",
        "running": running, "done": job["done"],
        "loop": bool(job.get("loop")), "waiting": waiting, "active": _job_active(job),
        "stopped": bool(job.get("stopped")), "status": status, "has_logs": True,
        "exit_code": job.get("exit_code"), "round": job.get("round", 1),
        "queued": queued, "starting": starting,
        "queue_position": positions.get(id(job)) if queued else None,
    }
    metadata = job.get("task_meta")
    eligibility = classify_task(metadata or state)
    state.update({field: eligibility[field] for field in CATEGORY_FIELDS})
    if current_account and current_account != job.get("account_key"):
        state.update(account_current=False, can_start=False, can_loop_start=False,
                     category="unknown", category_label="资格待确认", category_reason="旧账号任务，仅保留停止和日志；切回该账号后刷新",
                     eligibility_reason="当前账号与此任务账号不符", source_label="旧账号 · " + state["source_label"])
    if job.get("account_snapshot") != state["account_current"]:
        job["account_snapshot"] = state["account_current"]
        _touch_jobs()
    if job.get("task_confirmed") is False:
        reason = "远端列表中未确认该任务，保留本机控制和日志；请刷新任务列表"
        state.update(category="unknown", category_label="资格待确认", category_reason=reason,
                     eligibility_reason=reason, can_start=False, can_loop_start=False, repeatable=False,
                     official_status_stale=True)
        if state.get("official_status") in {"ongoing", "ended"} and state.get("official_status_checked_at", 0) > 0:
            state["official_status_reason"] = (state.get("official_status_reason") or "上次明确的词达人官方分类") + "；" + reason
        else:
            state.update(official_status="unknown", official_status_label="状态待确认", official_status_reason=reason,
                         official_status_checked_at=0)
    if metadata:
        for field in ("score", "progress"):
            if field in metadata:
                state[field] = metadata[field]
    state = _with_recovery(state, job.get("account_key"), active=running, context=context)
    recovery = tuple(state[field] for field in (*RECOVERY_FIELDS, *TEST_STATE_FIELDS))
    if job.get("recovery_snapshot") != recovery:
        job["recovery_snapshot"] = recovery
        _touch_jobs()
    if state["recovery_required"]:
        state["status"] = "recovery_required"
    context['snapshots'][id(job)] = state
    return state


def _merge_jobs(tasks, context=None):
    """远端列表缺失时保留本机任务；状态始终取锁内最新快照。"""
    context = _snapshot_context() if context is None else context
    rows = {}
    for task in tasks:
        key = _job_key(task.get("source"), task.get("task_id"), task.get("release_id"), task.get("course_id"), task.get("list_id"), task.get("account_key"))
        rows[key] = {**_with_recovery(classify_task(task), context=context), "job_key": json.dumps(key, ensure_ascii=False, separators=(",", ":")),
                     "running": False, "done": False, "loop": False, "waiting": False,
                     "active": False, "stopped": False, "status": "idle", "has_logs": False,
                     "exit_code": None, "round": 0, "account_current": True}
        if rows[key]["recovery_required"]:
            rows[key].update(status="recovery_required", has_logs=True)
    with JOBS_LOCK:
        for key, job in JOBS.items():
            state = _job_snapshot(job, context)
            if key in rows:
                same_account = rows[key].get("account_key") == job.get("account_key")
                rows[key].update({field: state[field] for field in JOB_STATE_FIELDS if same_account or field not in (*RECOVERY_FIELDS, *TEST_STATE_FIELDS)})
                if not same_account:
                    continue
                if rows[key].get("test_completed"):
                    rows[key] = classify_task(rows[key])
                metadata = task_metadata(rows[key])
                if job.get("task_meta") != metadata or job.get("task_confirmed") is False:
                    job["task_meta"] = metadata
                    job["task_confirmed"] = True
                    _touch_jobs()
                    context['snapshots'].pop(id(job), None)
            else:
                if job.get("task_confirmed") is not False:
                    job["task_confirmed"] = False
                    _touch_jobs()
                    context['snapshots'].pop(id(job), None)
                rows[key] = _job_snapshot(job, context)
        return list(rows.values())


def _client(config=None):
    cfg = config or get_runtime_config()
    missing = get_missing_auth_fields(cfg)
    if missing:
        raise ValueError(f"请先在配置面板填写: {', '.join(missing)}")
    return quiz.Client(
        cfg["USERTOKEN"],
        cfg["ABC"],
        cfg["AUTH_V"],
        ua=cfg.get("USER_AGENT", ""),
        config=cfg,
    )


def _has_active_jobs():
    """包括正在执行以及循环模式等待重启的任务。"""
    with JOBS_LOCK:
        return any(_job_active(job) for job in JOBS.values())


def _validate_captured_credentials(credentials):
    try:
        with quiz.Client(
            credentials["USERTOKEN"],
            credentials["ABC"],
            credentials["AUTH_V"],
            ua=credentials.get("USER_AGENT", ""),
            config=get_runtime_config(),
        ) as c:
            response = c.main_info()
        if response.get("code") != 1:
            return False, response.get("msg") or f"服务端返回 code={response.get('code')}"
        user_info = (response.get("data") or {}).get("user_info") or {}
        identity = user_info.get("student_name") or user_info.get("student_code") or "账号有效"
        return True, str(identity)
    except Exception as exc:
        return False, str(exc)


CAPTURE = CaptureManager(
    Path(__file__).resolve().parent.parent,
    save_runtime_config,
    _validate_captured_credentials,
    _has_active_jobs,
)


def _capture_request_allowed():
    origin = request.headers.get("Origin")
    origin_host = urlparse(origin).hostname if origin else None
    return is_loopback_request(request.remote_addr, origin_host)


def _max_concurrency(config=None):
    return max(1, min(8, _int_or_default((config or get_runtime_config()).get("MAX_CONCURRENT_TASKS"), 4)))


def _occupied_slots():
    return sum(not job["done"] or job.get("phase") == "starting" for job in JOBS.values())


def _launch_scope(config, source):
    return (_auth_scope(config), config.get("USER_AGENT", ""),
            *((config.get("COURSE_ID", "CET4_v2"), config.get("STUDY_GRADE", "2")) if source == "study" else ()))


def _cancel_pending(job, reason):
    """Caller holds JOBS_LOCK. In-flight checks retain their slot until they return."""
    job["stopped"], job["loop"] = True, False
    job["cancel_event"].set()
    if job.get("phase") == "queued":
        job["phase"] = "stopped"
    job["logs"].append("[queue] " + reason)
    _touch_jobs()


class TaskUnavailable(ValueError):
    """An individual task is ineligible or was already started."""


def _queue_job(source, task_id, release_id, *, config, task_meta, loop=False,
               course_id=None, list_id=None, grade=None, expected_job=None):
    global DISPATCH_THREAD
    checked = _with_recovery(classify_task(task_meta))
    with JOBS_LOCK:
        if SHUTTING_DOWN.is_set() or CAPTURE.is_active():
            raise ValueError("服务正在退出或获取鉴权，暂不能加入队列")
        if _launch_scope(config, source) != _launch_scope(get_runtime_config(), source):
            raise ValueError("配置已变化，请刷新任务列表")
        server_type = quiz._strict_int(checked.get('task_type'))
        if server_type not in ({3} if source == 'study' else {1, 2}):
            raise ValueError('任务类型不支持')
        test = source == 'class' and server_type == 2
        if test and (loop or _occupied_slots() >= _max_concurrency(config)):
            raise ValueError('测试只支持单次执行，名额已满时请稍后手动启动')
        if not checked.get("account_key") or not checked.get("can_start") or (loop and not checked.get("can_loop_start")):
            raise TaskUnavailable(checked.get("recovery_reason") or checked.get("category_reason") or "任务资格尚未确认")
        key = _job_key(source, task_id, release_id, course_id, list_id, checked["account_key"])
        old = JOBS.get(key)
        if expected_job is not None:
            if old is not expected_job or not old.get("done") or not old.get("loop") or old.get("stopped"):
                raise ValueError("任务状态已变化，取消旧循环")
        elif _job_active(old):
            raise TaskUnavailable("任务已在运行或排队")
        logs = old["logs"] if old else LogBuffer(maxlen=LOG_MAX)
        job = dict(proc=None, logs=logs, done=True, exit_code=None, phase='starting' if test else 'queued', source=source,
                   task_id=task_id, release_id=release_id, course_id=course_id, list_id=list_id,
                   task_type=quiz._strict_int(checked["task_type"]), grade=grade, account_key=checked["account_key"],
                   task_name=checked.get("task_name"), task_meta=task_metadata(checked), task_confirmed=True,
                   loop=loop, stopped=False, cancel_event=threading.Event(), round=old.get("round", 0) if old else 0,
                   launch_scope=_launch_scope(config, source))
        logs.append('[queue] 正在核验测试资格' if test else "[queue] 已加入队列；轮到本任务时重新确认资格")
        JOBS[key] = job
        if test:
            _touch_jobs()
            threading.Thread(target=_prepare_queued_job, args=(key, job), name='test-preflight', daemon=True).start()
            return job
        JOB_QUEUE.append((key, job))
        _touch_jobs()
        if DISPATCH_THREAD is None or not DISPATCH_THREAD.is_alive():
            DISPATCH_THREAD = threading.Thread(target=_dispatch_jobs, name="task-dispatcher", daemon=True)
            DISPATCH_THREAD.start()
        DISPATCH_EVENT.set()
        return job


def _dispatch_jobs():
    while not SHUTTING_DOWN.is_set():
        DISPATCH_EVENT.wait(1)
        DISPATCH_EVENT.clear()
        try:
            config = get_runtime_config()
        except OSError:
            continue  # Keep reservations and retry only the local config read.
        launches = []
        with JOBS_LOCK:
            for key, job in list(JOB_QUEUE):
                if JOBS.get(key) is job and job.get("phase") == "queued" and job["launch_scope"] != _launch_scope(config, job["source"]):
                    _cancel_pending(job, "账号或课程配置已变化，取消排队")
            while JOB_QUEUE and _occupied_slots() < _max_concurrency(config) and not SHUTTING_DOWN.is_set():
                key, job = JOB_QUEUE.popleft()
                if JOBS.get(key) is not job or job.get("phase") != "queued":
                    continue
                job["phase"] = "starting"
                job["logs"].append("[queue] 正在确认账号及最新任务资格")
                _touch_jobs()
                launches.append((key, job))
        _start_preflights(launches, config)


def _start_preflights(launches, config):
    batches = {}
    for key, job in launches:
        if job['source'] == 'class' and job['task_type'] == 1:
            group = job['account_key'], job['launch_scope']
            batches.setdefault(group, []).append((key, job))
        else:
            threading.Thread(target=_prepare_queued_job, args=(key, job), name='task-preflight', daemon=True).start()
    for batch in batches.values():
        threading.Thread(target=_prepare_learning_batch, args=(batch, config), name='learning-preflight', daemon=True).start()


def _preflight_failed(key, job, error):
    with JOBS_LOCK:
        if JOBS.get(key) is job:
            job.update(phase='stopped' if job.get('stopped') else 'failed', done=True, loop=False,
                       exit_code=None if job.get('stopped') else 2)
            job['logs'].append(f'[queue] 未启动：{error}')
            _touch_jobs()
    DISPATCH_EVENT.set()


def _prepare_learning_batch(batch, config):
    # The snapshot belongs to these reserved slots only, never to a later batch.
    try:
        with JOBS_LOCK:
            active = [(key, job) for key, job in batch if JOBS.get(key) is job
                      and not job['cancel_event'].is_set() and job.get('phase') == 'starting']
        if not active:
            for key, job in batch:
                _preflight_failed(key, job, '任务已取消')
            return
        if SHUTTING_DOWN.is_set() or active[0][1]['launch_scope'] != _launch_scope(get_runtime_config(), 'class'):
            raise ValueError('任务已取消或配置已变化')
        with _client(config) as client:
            account = _resolve_account(config, client)
            records = _list_class_tasks(client)
        by_release = {}
        for record in records:
            by_release.setdefault(str(record.get('release_id')), []).append(record)
    except Exception as exc:
        for key, job in batch:
            _preflight_failed(key, job, exc)
        return
    for key, job in batch:
        _prepare_queued_job(key, job, config=config, snapshot=(account, by_release))


def _prepare_queued_job(key, job, *, config=None, snapshot=None):
    try:
        config = config if config is not None else get_runtime_config()
        if (job['cancel_event'].is_set() or SHUTTING_DOWN.is_set()
                or job['launch_scope'] != _launch_scope(config, job['source'])
                or job['launch_scope'] != _launch_scope(get_runtime_config(), job['source'])):
            raise ValueError("任务已取消或配置已变化")
        if snapshot is None:
            fresh = _remote_task(config, job["source"], job["release_id"], job.get("course_id"), job.get("list_id"))
        else:
            if job['source'] != 'class' or job['task_type'] != 1:
                raise ValueError('只有同批班级学习任务可以共享预检')
            account, by_release = snapshot
            fresh = _confirmed_task(config, 'class', job['release_id'], None, None, account,
                                    by_release.get(str(job['release_id']), []))
        if fresh["account_key"] != job["account_key"]:
            raise ValueError("账号身份已变化，任务未启动")
        if (quiz._strict_int(fresh.get("task_type")) != job["task_type"]
                or (job["source"] == "class" and str(fresh["task_id"]) != str(job["task_id"]))):
            raise ValueError("服务器任务类型或编号已变化，请刷新后重新选择")
        with JOBS_LOCK:
            if JOBS.get(key) is not job or job["cancel_event"].is_set() or SHUTTING_DOWN.is_set():
                raise ValueError("任务已取消或配置已变化")
        grade = (_int_or_default(fresh.get("grade"), _int_or_default(config.get("STUDY_GRADE"), 2))
                 if job["source"] == "study" else job.get("grade"))
        _spawn_job(job["source"], fresh["task_id"], job["release_id"], loop=job["loop"], config=config,
                   course_id=job.get("course_id"), list_id=job.get("list_id"), task_type=fresh["task_type"],
                   grade=grade, task_name=fresh.get("task_name"), task_meta=fresh, expected_job=job)
    except Exception as exc:
        _preflight_failed(key, job, exc)
    finally:
        DISPATCH_EVENT.set()


def _shutdown_jobs():
    SHUTTING_DOWN.set()
    processes = []
    with JOBS_LOCK:
        for job in JOBS.values():
            job["loop"] = False
            job["cancel_event"].set()
            if job.get("phase") in {"queued", "starting"}:
                _cancel_pending(job, "服务退出，取消待启动任务")
            elif not job["done"] and job.get("proc"):
                job["stopped"] = True
                processes.append(job["proc"])
                try:
                    job["proc"].terminate()
                except OSError:
                    pass
        JOB_QUEUE.clear()
    DISPATCH_EVENT.set()
    # Keep the bank runtime open until terminated children have had time to exit.
    # Share one wait budget, rather than waiting the full timeout for every task.
    deadline = time.monotonic() + 3
    for proc in processes:
        try:
            proc.wait(timeout=max(0, deadline - time.monotonic()))
        except (OSError, subprocess.TimeoutExpired):
            pass


def _list_class_tasks(c):
    return read_class_tasks(c)


def _list_study_tasks(c, course_id):
    """拉取自学任务。"""
    checked_at = int(time.time() * 1000)
    resp = c.study_task_list(course_id=course_id)
    data = quiz._task_data(resp, "读取自学任务列表", allow_empty=True)
    tasks = data.get("task_list") or []
    if not isinstance(tasks, list) or any(not isinstance(row, dict) for row in tasks):
        raise ValueError("自学任务列表格式错误")
    return [{**row, "official_status": "unknown", "official_status_checked_at": checked_at,
             "official_status_reason": "自学列表未提供官方进行中 / 已结束分类；能否运行请查看程序执行状态"}
            for row in tasks]


def _list_scope(config):
    return (*_launch_scope(config, "study"), config.get("VOCABGO_PROXY_MODE", "direct"), config.get("VOCABGO_PROXY_URL", ""))


def _request_task_refresh(config, *, force=False):
    """Only one upstream refresh runs, regardless of browser count or config churn."""
    scope = _list_scope(config)
    launch = None
    with TASK_CACHE_LOCK:
        if TASK_REFRESH["scope"] != scope:
            TASK_REFRESH.update(scope=scope, epoch=TASK_REFRESH["epoch"] + 1, last_attempt=0,
                                updated_at=None, warnings=[])
            TASK_REFRESH["seq"] += 1
        if (not TASK_REFRESH["running"] and not SHUTTING_DOWN.is_set()
                and (force or time.monotonic() - TASK_REFRESH["last_attempt"] >= 30)):
            TASK_REFRESH["running"] = True
            launch = (dict(config), scope, TASK_REFRESH["epoch"])
    if launch:
        threading.Thread(target=_refresh_tasks_worker, args=launch, name="task-list-refresh", daemon=True).start()


def _refresh_tasks_worker(config, scope, epoch):
    warnings, any_success = [], False
    course = str(config.get("COURSE_ID") or "CET4_v2")
    sources = (("class", "班级", ""), ("study", "自学", course))
    try:
        with _client(config) as client:
            account = client.get_account_key()
            for source, label, course_id in sources:
                key = (_auth_scope(config), source, course_id)
                with TASK_CACHE_LOCK:
                    if TASK_REFRESH["epoch"] != epoch:
                        break
                    previous = {str(r.get("release_id")): dict(r) for r in TASK_CACHE.get(key, [])}
                try:
                    records = _list_class_tasks(client) if source == "class" else _list_study_tasks(client, course_id)
                    rows = []
                    for record in records:
                        if source == "class":
                            record = _retain_cached_official_status(record, previous.get(str(record.get("release_id"))))
                        rid = record.get("release_id") if source == "class" else record.get("list_id")
                        row = {**task_metadata(record), "source": source, "source_label": label,
                               "account_key": account, "release_id": rid, "task_id": record.get("task_id") or 0,
                               "stale": False, "can_start": rid is not None}
                        if source == "study":
                            row.update(course_id=record.get("course_id") or course_id, list_id=rid,
                                       grade=_int_or_default(record.get("grade"), _int_or_default(config.get("STUDY_GRADE"), 2)))
                        rows.append(classify_task(row))
                    if source == "class" and any(r.get("official_status") == "unknown" or r.get("official_status_stale") for r in rows):
                        warnings.append("部分班级任务官方分类本次未确认，保留上次明确分类并标记过期")
                    with TASK_CACHE_LOCK:
                        if TASK_REFRESH["epoch"] == epoch and _list_scope(get_runtime_config()) == scope and not CAPTURE.is_active():
                            TASK_CACHE[key] = rows
                            ACCOUNT_CACHE[_auth_scope(config)] = account
                            TASK_REFRESH["seq"] += 1
                            any_success = True
                except Exception as exc:
                    warnings.append(f"{label}读取失败，保留上次列表：{exc}")
                    with TASK_CACHE_LOCK:
                        if TASK_REFRESH["epoch"] == epoch:
                            TASK_CACHE[key] = [{**r, "stale": True} for r in TASK_CACHE.get(key, [])]
            # Stop obsolete queues/loops only after confirming a current account.
            if _list_scope(get_runtime_config()) == scope:
                with JOBS_LOCK:
                    for job in JOBS.values():
                        if job.get("account_key") != account:
                            if job.get("phase") in {"queued", "starting"}:
                                _cancel_pending(job, "当前账号已改变，取消待启动任务")
                            if job.get("loop"):
                                job["loop"] = False
                                job["cancel_event"].set()
                                _touch_jobs()
    except Exception as exc:
        warnings.append(f"账号读取失败，保留上次列表：{exc}")
        with TASK_CACHE_LOCK:
            if TASK_REFRESH["epoch"] == epoch:
                for source, _, course_id in sources:
                    key = (_auth_scope(config), source, course_id)
                    TASK_CACHE[key] = [{**r, "stale": True} for r in TASK_CACHE.get(key, [])]
    finally:
        with TASK_CACHE_LOCK:
            TASK_REFRESH["running"] = False
            if TASK_REFRESH["epoch"] == epoch:
                TASK_REFRESH.update(last_attempt=time.monotonic(), warnings=warnings)
                if any_success:
                    TASK_REFRESH["updated_at"] = int(time.time() * 1000)
                TASK_REFRESH["seq"] += 1
            superseded = TASK_REFRESH["epoch"] != epoch
        if superseded and not SHUTTING_DOWN.is_set() and not CAPTURE.is_active():
            current = get_runtime_config()
            if not get_missing_auth_fields(current):
                _request_task_refresh(current)


def _cached_tasks_snapshot(config):
    scope = _auth_scope(config)
    course = str(config.get("COURSE_ID") or "CET4_v2")
    with TASK_CACHE_LOCK:
        tasks = [dict(row) for key in ((scope, "class", ""), (scope, "study", course)) for row in TASK_CACHE.get(key, [])]
        state = {"refreshing": TASK_REFRESH["running"], "updated_at": TASK_REFRESH["updated_at"],
                 "tasks_seq": TASK_REFRESH["seq"], "warnings": list(TASK_REFRESH["warnings"])}
    return tasks, state


def _reader_thread(job_id, proc, job=None):
    """绑定本轮对象，旧线程不能修改或重启后来替换的任务。"""
    with JOBS_LOCK:
        job = job or JOBS[job_id]
    try:
        for line in iter(proc.stdout.readline, b""):
            text = line.decode("utf-8", errors="replace").rstrip()
            with JOBS_LOCK:
                if JOBS.get(job_id) is job:
                    job["logs"].append(text)
                    if text == quiz.NO_PENDING_WORDS_MESSAGE:
                        job["no_pending_words"] = True
    except (OSError, ValueError):
        with JOBS_LOCK:
            if JOBS.get(job_id) is job:
                job["logs"].append("[task] 日志管道已中断，等待当前进程退出，后续需手动启动")
                job["loop"] = False
                _touch_jobs()
    finally:
        try:
            proc.stdout.close()
        except (OSError, ValueError):
            pass
    while True:
        try:
            proc.wait()
            break
        except OSError:
            try:
                if proc.poll() is not None:
                    break
            except OSError:
                pass
            time.sleep(.2)
    with JOBS_LOCK:
        if JOBS.get(job_id) is not job:
            return
        job["done"] = True
        job["phase"] = "completed"
        job["exit_code"] = proc.returncode
        _touch_jobs()
        DISPATCH_EVENT.set()
        if proc.returncode != 0:
            job["loop"] = False
            if job.get("stopped"):
                job["logs"].append("[task] 本轮已停止")
            elif proc.returncode == SafetyError.code:
                job["logs"].append("[safety] 本轮已安全暂停，未自动重试；请按上方原因核对处理")
            else:
                job["logs"].append(f"[task] 本轮退出（退出码 {proc.returncode}），已停止自动续跑；请查看上方错误")
            _touch_jobs()
            return
        if proc.returncode == 0 and job.get("loop") and job.get("no_pending_words"):
            job["loop"] = False
            job["logs"].append("[loop] 单词已满分，停止循环")
            return
        if not job.get("loop") or job.get("stopped"):
            return

    # 循环模式: 如果未满分则重新启动
    if job.get("loop") and not job.get("stopped"):
        try:
            score = _query_score(job["source"], job["task_id"], job["release_id"], job.get("course_id"), job.get("list_id"), job.get("account_key"))
        except Exception as e:
            with JOBS_LOCK:
                if JOBS.get(job_id) is job:
                    job["logs"].append(f"[loop] 查询分数失败: {e}")
                    job["loop"] = False
                    _touch_jobs()
            return
        try:
            config = get_runtime_config()
            eligibility = _cached_task(config, job["source"], job["task_id"], job["release_id"], job.get("course_id"), job.get("list_id"))
        except OSError:
            with JOBS_LOCK:
                if JOBS.get(job_id) is job:
                    job["loop"] = False
                    job["logs"].append("[loop] 无法读取本机配置，已停止循环")
                    _touch_jobs()
            return
        with JOBS_LOCK:
            if JOBS.get(job_id) is not job or job.get("stopped") or not job.get("loop"):
                return
            if eligibility:
                job["task_meta"] = task_metadata(eligibility)
            if score is None:
                job["loop"] = False
                job["logs"].append("[loop] 服务器未返回当前任务分数，停止循环；请刷新后核对")
                _touch_jobs()
                return
            if _score_full(score):
                job["loop"] = False
                job["logs"].append(f"[loop] 已满分 ({score}), 停止循环")
                _touch_jobs()
                return
            if not eligibility or not eligibility["can_loop_start"]:
                job["loop"] = False
                job["logs"].append("[loop] 停止循环: " + (eligibility["category_reason"] if eligibility else "当前鉴权下无法确认任务资格，请刷新列表"))
                _touch_jobs()
                return
            job["logs"].append(f"[loop] 当前分数={score}, 5s 后重新启动...")
        if job["cancel_event"].wait(5):
            return
        try:
            config = get_runtime_config()
            eligibility = _cached_task(config, job["source"], job["task_id"], job["release_id"], job.get("course_id"), job.get("list_id"))
            if not eligibility or not eligibility["can_loop_start"]:
                raise ValueError(eligibility["category_reason"] if eligibility else "请刷新任务列表")
            _queue_job(job["source"], eligibility["task_id"], job["release_id"], loop=True, config=config,
                       course_id=job.get("course_id"), list_id=job.get("list_id"),
                       grade=job.get("grade"), task_meta=eligibility, expected_job=job)
        except Exception as exc:
            with JOBS_LOCK:
                if JOBS.get(job_id) is not job or job.get("stopped") or not job.get("loop"):
                    return
                job["loop"] = False
                job["exit_code"] = 1
                job["logs"].append(f"[loop] 无法重新启动，已停止循环: {exc}")
                _touch_jobs()


def _query_score(source, task_id, release_id, course_id=None, list_id=None, expected_account=None):
    """轻量查询单个任务当前分数"""
    config = get_runtime_config()
    with _client(config) as c:
        return _query_score_with_client(c, config, source, task_id, release_id, course_id, list_id, expected_account)


def _query_score_with_client(c, config, source, task_id, release_id, course_id, list_id, expected_account):
    account = _resolve_account(config, c)
    if expected_account and account != expected_account:
        raise ValueError("当前账号已改变，不能继续旧账号的任务")
    if source == "study":
        resp = c.study_task_list(course_id=course_id or "CET4_v2")
        recs = quiz._task_data(resp, "读取自学分数").get("task_list") or []
        for r in recs:
            if str(r.get("list_id")) == str(list_id or release_id):
                _refresh_cached_record(config, source, r, course_id)
                return r.get("score")
        return None

    page = 1
    while page <= 20:
        resp = c.page_task(page=page, size=50)
        recs = quiz._task_data(resp, "读取班级分数").get("records") or []
        if not recs:
            return None
        for r in recs:
            if str(r.get("task_id")) == str(task_id) and str(r.get("release_id")) == str(release_id):
                _refresh_cached_record(config, source, r)
                return r.get("score")
        if len(recs) < 50:
            return None
        page += 1
    return None


def _spawn_job(source, task_id, release_id, loop=False, config=None, course_id=None, list_id=None, task_type=None, grade=None, task_name=None, expected_job=None, task_meta=None):
    checked = _with_recovery(classify_task(task_meta or {}))
    with JOBS_LOCK:
        if expected_job is not None:
            config = get_runtime_config()
            if expected_job['launch_scope'] != _launch_scope(config, source) or expected_job['cancel_event'].is_set():
                raise ValueError("任务已取消或配置已变化")
        return _spawn_job_locked(source, task_id, release_id, loop, config, course_id, list_id, task_type, grade, task_name, expected_job, checked)


def _spawn_job_locked(source, task_id, release_id, loop, config, course_id, list_id, task_type, grade, task_name, expected_job, task_meta):
    """启动子进程跑一个 task, 配置通过环境变量透传给 runner。"""
    course_id = (course_id or "CET4_v2") if source == "study" else None
    list_id = (list_id or release_id) if source == "study" else None
    key = _job_key(source, task_id, release_id, course_id, list_id, (task_meta or {}).get("account_key"))
    old = JOBS.get(key)
    if expected_job is not None:
        if old is not expected_job or old.get("stopped") or old.get("phase") != "starting":
            raise ValueError("任务状态已变化，取消旧循环重启")
        if _occupied_slots() > _max_concurrency(config):
            raise ValueError('并发上限已调整，请稍后重试')
    elif _job_active(old):
        raise ValueError("任务正在运行或等待循环重启")
    elif _occupied_slots() >= _max_concurrency(config):
        raise ValueError("当前执行名额已满")
    if SHUTTING_DOWN.is_set():
        raise ValueError("服务正在退出，任务未启动")
    account = (task_meta or {}).get("account_key")
    if not account:
        raise ValueError("账号尚未由服务器确认，请刷新任务列表")
    if expected_job and account != expected_job.get("account_key"):
        raise ValueError("当前账号已改变，取消旧账号的循环")
    checked = task_meta
    if checked["recovery_required"]:
        raise SafetyError(checked["recovery_reason"] or "提交状态需核对")
    server_type = quiz._strict_int(checked.get("task_type"))
    if (checked.get("source") != source or server_type not in ({1, 2} if source == "class" else {3})
            or str(checked.get("task_id")) != str(task_id)):
        raise ValueError("服务器任务类型或编号未确认，任务未启动")
    if source == "class" and str(checked.get("release_id")) != str(release_id):
        raise ValueError("服务器发布编号不符，任务未启动")
    if source == "class" and server_type == 2 and loop:
        raise ValueError("测试仅支持单次执行，不能自动循环")
    if not checked.get("can_start") or (loop and not checked.get("can_loop_start")):
        raise ValueError(checked.get("category_reason") or "任务当前不允许启动或循环")
    task_type = server_type
    task_meta = checked
    if source == "study":
        args = ["study", str(task_id), str(list_id or release_id), str(course_id or "CET4_v2"), str(task_type or 3), str(grade or 2)]
    else:
        args = ["class", str(task_id), str(release_id)]
    environment = build_subprocess_env(config)
    environment["CIDAREN_TASK_ACCOUNT_KEY"] = account
    environment['CIDAREN_WEB_TASK'] = '1'
    proc = subprocess.Popen(
        [sys.executable, "-u", "-m", "cidaren._runner", *args],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        env=environment,
    )
    # 保留旧的 logs (循环模式下追加)
    if old and old.get("account_key") != account:
        old = None
    logs = old["logs"] if old else LogBuffer(maxlen=LOG_MAX)
    if old and old.get("round", 0):
        logs.append(f"========== 第 {old.get('round', 1) + 1} 轮启动 ==========")
    job = {
        "proc": proc,
        "logs": logs,
        "started": time.time(),
        "done": False,
        "phase": "running",
        "exit_code": None,
        "source": source,
        "release_id": release_id,
        "task_id": task_id,
        "course_id": course_id,
        "list_id": list_id,
        "task_type": task_type,
        "account_key": account,
        "grade": grade,
        "task_name": task_name or (old.get("task_name") if old else None),
        "task_meta": task_metadata(task_meta) if task_meta else (old.get("task_meta") if old else None),
        "task_confirmed": task_meta is not None,
        "loop": loop,
        "stopped": False,
        "no_pending_words": False,
        "cancel_event": threading.Event(),
        "round": (old.get("round", 0) + 1) if old else 1,
    }
    JOBS[key] = job
    _touch_jobs()
    threading.Thread(target=_reader_thread, args=(key, proc, job), daemon=True).start()
    return job


# ==== Routes ====

@app.route("/")
def index():
    return Response(_INDEX_HTML, mimetype="text/html; charset=utf-8", headers={"Cache-Control": "no-cache"})


@app.route("/ui.js")
def ui_script():
    return Response(Path(__file__).with_name("web_ui.js").read_text(encoding="utf-8"),
                    mimetype="application/javascript", headers={"Cache-Control": "no-cache"})


@app.route("/api/config")
def api_config():
    try:
        config = get_runtime_config()
    except OSError:
        return jsonify(ok=False, error="配置文件暂时无法读取，请检查文件占用和访问权限"), 503
    return jsonify({
        "ok": True,
        **public_config(config),
        "env_file": env_file_path(),
        "missing_auth": get_missing_auth_fields(config),
    })


@app.route("/api/config", methods=["POST"])
def api_save_config():
    body = request.get_json(silent=True)
    try:
        previous = get_runtime_config()
        saved = save_web_config(body)
    except OSError:
        return jsonify(ok=False, error="配置读写失败，请检查文件占用、空间和访问权限后重试"), 503
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    _stop_changed_auth_loops(previous, saved)
    if _list_scope(previous) != _list_scope(saved):
        with TASK_CACHE_LOCK:
            TASK_REFRESH.update(scope=_list_scope(saved), epoch=TASK_REFRESH["epoch"] + 1,
                                last_attempt=0, updated_at=None, warnings=[])
            TASK_REFRESH["seq"] += 1
    return jsonify({
        "ok": True,
        **public_config(saved),
        "env_file": env_file_path(),
        "missing_auth": get_missing_auth_fields(saved),
    })


@app.route("/api/auth/capture/start", methods=["POST"])
def api_capture_start():
    if not _capture_request_allowed():
        return jsonify({"ok": False, "error": "仅允许从本机控制台启动获取"}), 403
    with JOBS_LOCK:
        ok, message = CAPTURE.start()
    status = CAPTURE.status()
    return jsonify({"ok": ok, "message": message, "capture": status}), (200 if ok else 409)


@app.route("/api/auth/capture/status")
def api_capture_status():
    if not _capture_request_allowed():
        return jsonify({"ok": False, "error": "仅允许从本机控制台读取状态"}), 403
    return jsonify({"ok": True, "capture": CAPTURE.status()})


@app.route("/api/auth/capture/cancel", methods=["POST"])
def api_capture_cancel():
    if not _capture_request_allowed():
        return jsonify({"ok": False, "error": "仅允许从本机控制台取消获取"}), 403
    ok, message = CAPTURE.cancel()
    return jsonify({"ok": ok, "message": message, "capture": CAPTURE.status()}), (200 if ok else 409)


@app.route("/api/tasks")
def api_tasks():
    if CAPTURE.is_active():
        return jsonify({"ok": False, "capturing": True, "error": "正在获取鉴权，任务列表已暂停刷新"}), 409
    config = get_runtime_config()
    missing = get_missing_auth_fields(config)
    if missing:
        return jsonify({"ok": False, "error": f"请先填写配置: {', '.join(missing)}"}), 400
    _request_task_refresh(config, force=request.args.get("refresh") == "1")
    if CAPTURE.is_active():
        return jsonify({"ok": False, "capturing": True, "error": "正在获取鉴权，任务列表已暂停刷新"}), 409
    with _read_snapshot(config, task_list=True) as (context, _, tasks, refresh):
        return _job_reply(ok=True, tasks=_merge_jobs(tasks, context), jobs=_job_snapshots(context), **refresh)


@app.route("/api/jobs")
def api_jobs():
    """本地状态查询，不访问词达人服务器。"""
    if CAPTURE.is_active():
        return jsonify({"ok": False, "capturing": True, "error": "正在获取鉴权，任务状态刷新已暂停"}), 409
    with _read_snapshot() as (context, _, _, _):
        return _job_reply(ok=True, jobs=_job_snapshots(context))


def _request_task(body, config=None):
    if not isinstance(body, dict):
        raise ValueError("任务参数必须是 JSON 对象")
    source = body.get("source") or "class"
    if source not in {"class", "study"}:
        raise ValueError("未知任务来源")
    try:
        task_id = int(str(body.get("task_id", 0)))
        release_id = body.get("release_id")
        if source == "class":
            release_id = int(str(release_id))
    except (TypeError, ValueError):
        raise ValueError("任务编号格式错误") from None
    if source == "study" and task_id == -1:
        task_id = 0
    if (task_id < (-1 if source == "class" else 0) or (source == "class" and task_id == 0)
            or release_id in (None, "") or (source == "class" and release_id <= 0)):
        raise ValueError("任务编号不完整")
    # -1 is only a syntactic placeholder here. Starting still requires cached
    # and fresh server metadata to confirm an eligible, unopened class test.
    course_id = None
    if source == "study":
        course_id = str(body.get("course_id") or (config or get_runtime_config()).get("COURSE_ID") or "CET4_v2").strip()
    list_id = body.get("list_id") or release_id
    return source, task_id, release_id, course_id, list_id


@app.route("/api/start", methods=["POST"])
def api_start():
    if CAPTURE.is_active():
        return jsonify({"ok": False, "error": "正在获取鉴权，暂不能启动任务"}), 409
    body = request.get_json(silent=True)
    config = get_runtime_config()
    try:
        source, task_id, release_id, course_id, list_id = _request_task(body, config)
    except (TypeError, ValueError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    grade = _int_or_default(body.get("grade") or config.get("STUDY_GRADE"), 2)
    loop = bool(body.get("loop", False))
    missing = get_missing_auth_fields(config)
    if missing:
        return jsonify({"ok": False, "error": f"请先填写配置: {', '.join(missing)}"}), 400
    cached = _cached_task(config, source, task_id, release_id, course_id, list_id, read_recovery=False)
    if not cached:
        return jsonify({"ok": False, "error": "当前任务信息尚未确认，请先刷新任务列表"}), 409
    if body.get("account_key") is not None and body["account_key"] != cached.get("account_key"):
        return jsonify({"ok": False, "error": "所选任务属于其他账号，请刷新当前账号的任务列表"}), 409
    if source == "class" and str(cached.get("task_id")) != str(task_id):
        return jsonify({"ok": False, "error": "服务器任务编号已变化，请刷新后重新选择"}), 409
    try:
        _queue_job(source, task_id, release_id, loop=loop, config=config, course_id=course_id,
                   list_id=list_id, grade=grade, task_meta=cached)
        selection = (source, task_id, release_id, course_id, list_id, cached.get("account_key"))
        with _read_snapshot(config, selection=selection) as (context, job, _, _):
            return _job_reply(ok=True, job=_job_snapshot(job, context))
    except (ValueError, SafetyError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409


@app.route("/api/start_all", methods=["POST"])
def api_start_all():
    """一键启动所有班级任务循环"""
    if CAPTURE.is_active():
        return jsonify({"ok": False, "error": "正在获取鉴权，暂不能启动任务"}), 409
    try:
        config = get_runtime_config()
        missing = get_missing_auth_fields(config)
        if missing:
            return jsonify({"ok": False, "error": f"请先填写配置: {', '.join(missing)}"}), 400
        with TASK_CACHE_LOCK:
            tasks = [dict(row) for row in TASK_CACHE.get((_auth_scope(config), "class", ""), [])]
        if not tasks:
            _request_task_refresh(config)
            return jsonify({"ok": False, "error": "正在后台读取班级任务，请待列表更新后重试"}), 409
        queued = 0
        skipped = 0
        for row in tasks:
            if quiz._strict_int(row.get("task_type")) != 1:
                skipped += 1
                continue
            try:
                _queue_job("class", row['task_id'], row['release_id'], loop=True, config=config, task_meta=row)
                queued += 1
            except TaskUnavailable:
                skipped += 1
        with _read_snapshot(config) as (context, _, _, _):
            return _job_reply(ok=True, started=0, queued=queued, accepted=queued, skipped=skipped,
                              max_concurrent_tasks=_max_concurrency(config), jobs=_job_snapshots(context))
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


def _recovery_request_allowed():
    if not is_loopback_request(request.remote_addr, urlparse(request.host_url).hostname):
        return False
    origin = urlparse(request.headers.get("Origin", ""))
    target = urlparse(request.host_url)
    try:
        return (origin.scheme in {"http", "https"} and not origin.username and not origin.password
                and origin.path in {"", "/"} and not origin.query and not origin.fragment
                and (origin.scheme, origin.hostname, origin.port or (443 if origin.scheme == "https" else 80))
                == (target.scheme, target.hostname, target.port or (443 if target.scheme == "https" else 80))
                and request.headers.get("Sec-Fetch-Site") not in {"cross-site", "same-site"}
                and request.is_json)
    except ValueError:
        return False


@app.route("/api/tasks/recovery/ack", methods=["POST"])
def api_recovery_ack():
    if not _recovery_request_allowed():
        return jsonify({"ok": False, "error": "仅允许本机同源网页确认恢复"}), 403
    if CAPTURE.is_active():
        return jsonify({"ok": False, "error": "正在获取鉴权，暂不能重新同步"}), 409
    body = request.get_json(silent=True)
    config = get_runtime_config()
    try:
        source, task_id, release_id, course_id, list_id = _request_task(body, config)
        if body.get("confirmed") is not True or not isinstance(body.get("recovery_id"), str):
            raise ValueError("请先在官方端核对，并明确确认当前暂停记录")
        account = _resolve_account(config)
        if body.get("account_key") != account:
            raise ValueError("账号身份已变化，保留原账号的暂停记录")
        with JOBS_LOCK:
            job = _find_job(source, task_id, release_id, course_id, list_id, account)
            if _job_active(job):
                raise ValueError("任务仍在运行，请先停止任务并等待退出")
            acknowledged_job = job
        refreshed = None

        def validate():
            nonlocal refreshed
            refreshed = _remote_task(config, source, release_id, course_id, list_id)
            if refreshed["account_key"] != account or _auth_scope(config) != _auth_scope(get_runtime_config()):
                raise ValueError("重新同步期间账号已变化，暂停保留")
            if CAPTURE.is_active():
                raise ValueError("正在获取鉴权，暂停保留")
            return True

        SAFETY.ack(**_safety_identity({"source": source, "release_id": release_id, "course_id": course_id,
                                     "list_id": list_id}, account),
                   expected_recovery_id=body["recovery_id"], validate=validate)
        with JOBS_LOCK:
            job = _find_job(source, task_id, release_id, course_id, list_id, account)
            if job and job is acknowledged_job and job.get("account_key") == account:
                job["task_meta"] = task_metadata(refreshed)
                job["loop"] = False
                job["logs"].append("[recovery] 已人工核对并只读重新同步；未重放请求，需手动启动")
            _touch_jobs()
        with _read_snapshot(config, extra_rows=[refreshed]) as (context, _, _, _):
            return _job_reply(ok=True, task=_with_recovery(refreshed, context=context), jobs=_job_snapshots(context))
    except (ValueError, SafetyError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 409
    except Exception as exc:
        return jsonify({"ok": False, "error": f"重新同步失败，暂停保留: {exc}"}), 500


@app.route("/api/stop", methods=["POST"])
def api_stop():
    body = request.get_json(silent=True)
    try:
        source, task_id, release_id, course_id, list_id = _request_task(body)
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    selection = (source, task_id, release_id, course_id, list_id, body.get("account_key"))
    error = None
    with JOBS_LOCK:
        job = _find_job(*selection)
        if not job:
            return jsonify({"ok": False, "error": "任务未运行"}), 404
        job["stopped"] = True
        job["loop"] = False
        job["cancel_event"].set()
        if job.get("phase") in {"queued", "starting"}:
            _cancel_pending(job, "已手动取消，尚未启动的任务不会执行")
        _touch_jobs()
        if not job["done"]:
            try:
                job["proc"].send_signal(signal.SIGTERM)
            except ProcessLookupError:
                pass  # 进程恰好退出，由 reader 收尾
            except Exception as exc:
                error = str(exc)
        DISPATCH_EVENT.set()
    try:
        config = get_runtime_config()
    except OSError:
        # The local signal has already been sent. Do not report a failed stop
        # just because display metadata cannot currently be read.
        if error is not None:
            return jsonify(ok=False, error=error), 500
        return jsonify(ok=True, message="已请求停止，配置暂时无法读取，稍后可刷新状态")
    with _read_snapshot(config, selection=selection) as (context, current, _, _):
        fields = dict(job=_job_snapshot(current, context) if current else None)
        if error is not None:
            return _job_reply(ok=False, error=error, **fields), 500
        return _job_reply(ok=True, **fields)


@app.route("/api/logs")
def api_logs_query():
    source = request.args.get("source") or "class"
    task_id = request.args.get("task_id")
    release_id = request.args.get("release_id")
    course_id = request.args.get("course_id")
    list_id = request.args.get("list_id")
    return _task_logs(source, task_id, release_id, course_id, list_id, request.args.get("account_key"))


@app.route("/api/logs/<int:task_id>/<int:release_id>")
def api_logs(task_id, release_id):
    return _task_logs("class", task_id, release_id)


def _task_logs(source, task_id, release_id, course_id=None, list_id=None, account=None):
    config = get_runtime_config()
    selection = (source, task_id, release_id, course_id, list_id, account)
    task = None
    if _find_job(*selection) is None:
        task = _cached_task(config, *selection[:-1], read_recovery=False)
        if task and account not in (None, task.get("account_key")):
            task = None
    with _read_snapshot(config, selection=selection, extra_rows=[task] if task else []) as (context, job, _, _):
        return _logs_response(job, _with_recovery(task, context=context) if task and not job else None, context)


def _logs_response(job, task=None, context=None):
    if not job:
        if task and task.get("recovery_required"):
            state = {**task, "running": False, "active": False, "waiting": False, "loop": False,
                     "done": True, "exit_code": 3, "status": "recovery_required", "has_logs": True}
            logs = ["⏸ " + (task.get("recovery_reason") or "提交状态需要核对"),
                    "本次服务没有此前进程的完整日志；暂停来自本机持久记录，请在官方端核对后重新同步。"]
            return _job_reply(ok=True, logs=logs, job=state, done=True, active=False, waiting=False,
                              loop=False, stopped=False, exit_code=3, status="recovery_required")
        return _job_reply(ok=False, logs=[], error="本次服务中还没有该任务的日志"), 404
    state = _job_snapshot(job, context)
    if not isinstance(job["logs"], LogBuffer):
        job["logs"] = LogBuffer(job["logs"], maxlen=LOG_MAX)
    delta = job["logs"].since(request.args.get("cursor"))
    return _job_reply(ok=True, **delta, job=state, done=state["done"], exit_code=state["exit_code"],
                      active=state["active"], waiting=state["waiting"], loop=state["loop"],
                      stopped=state["stopped"], status=state["status"])


# ==== HTML ====
_INDEX_HTML = '''<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>词达人 控制台</title>
<style>
  * { box-sizing: border-box; }
  [hidden] { display: none !important; }
  body { font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif;
         margin: 0; padding: 24px; background: #f5f7fb; color: #1d1d1f; }
  h1 { font-size: 26px; margin: 0 0 8px; }
  .subtitle { margin: 0 0 20px; color: #667085; font-size: 14px; }
  .layout { display: grid; gap: 20px; }
  .card { background: #fff; border: 1px solid #eaecf0; border-radius: 16px; box-shadow: 0 8px 24px rgba(15,23,42,.04); overflow: hidden; }
  .card-head { padding: 18px 20px; border-bottom: 1px solid #f2f4f7; display: flex; justify-content: space-between; align-items: center; gap: 12px; }
  .card-head h2 { margin: 0; font-size: 18px; }
  .card-head p { margin: 4px 0 0; color: #667085; font-size: 13px; }
  .card-body { padding: 20px; }
  .bar { display: flex; gap: 12px; align-items: center; margin-bottom: 16px; font-size: 13px; color: #666; flex-wrap: wrap; }
  button { font: inherit; padding: 6px 14px; border-radius: 6px; border: 1px solid #d2d2d7;
           background: white; cursor: pointer; }
  button:hover { background: #f0f0f0; }
  button.primary { background: #007aff; color: white; border-color: #007aff; }
  button.primary:hover { background: #0062cc; }
  button.danger { background: #ff3b30; color: white; border-color: #ff3b30; }
  button.loop { background: #5856d6; color: white; border-color: #5856d6; }
  button.loop:hover { background: #4845b0; }
  button:disabled { opacity: .5; cursor: not-allowed; }
  .btn-row { display: flex; gap: 10px; flex-wrap: wrap; }
  .grid { display: grid; grid-template-columns: repeat(2, minmax(280px, 1fr)); gap: 16px; }
  .field { display: flex; flex-direction: column; gap: 8px; }
  .field label { font-size: 13px; font-weight: 600; color: #344054; }
  .field input, .field select { width: 100%; border: 1px solid #d0d5dd; border-radius: 10px; padding: 10px 12px; font: inherit; }
  .field small { color: #667085; font-size: 12px; }
  .full { grid-column: 1 / -1; }
  .status-box { display: inline-flex; align-items: center; gap: 8px; padding: 8px 12px; border-radius: 999px; background: #f8fafc; border: 1px solid #e2e8f0; color: #475467; font-size: 12px; }
  .status-box.ok { background: #ecfdf3; color: #027a48; border-color: #d1fadf; }
  .status-box.warn { background: #fff7ed; color: #b54708; border-color: #fed7aa; }
  .capture-help { margin: 0; color: #667085; font-size: 13px; line-height: 1.7; }
  .capture-actions { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; margin-top: 16px; }
  .inline-code { font-family: ui-monospace, Menlo, monospace; background: #f2f4f7; padding: 2px 6px; border-radius: 6px; }
  table { width: 100%; border-collapse: collapse; background: white; border-radius: 8px; overflow: hidden;
          box-shadow: 0 1px 3px rgba(0,0,0,.06); }
  th, td { padding: 10px 12px; text-align: left; border-bottom: 1px solid #f0f0f0; font-size: 14px; }
  th { background: #fafafa; font-weight: 600; color: #666; font-size: 12px; text-transform: uppercase; }
  tr:last-child td { border-bottom: none; }
  .progress-bar { width: 100px; height: 6px; background: #e8e8ed; border-radius: 3px; overflow: hidden; display: inline-block; vertical-align: middle; margin-right: 6px; }
  .progress-bar > div { height: 100%; background: #34c759; transition: width .3s; }
  .score { font-weight: 600; }
  .score.full { color: #34c759; }
  .badge { display: inline-block; padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: 500; }
  .badge.run { background: #fff3cd; color: #856404; }
  .badge.done { background: #d4edda; color: #155724; }
  .badge.fail { background: #fee4e2; color: #b42318; }
  .task-sources { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 16px; padding-bottom: 16px; border-bottom: 1px solid #f2f4f7; }
  .task-sources button { padding: 8px 18px; font-weight: 600; }
  .task-sources button.selected { background: #007aff; border-color: #007aff; color: white; }
  .task-sources button.selected:hover { background: #0062cc; }
  .task-filters { display: flex; gap: 8px; flex-wrap: wrap; margin: 0 0 14px; align-items: center; }
  .task-filters button.selected { background: #eaf3ff; border-color: #007aff; color: #0059bf; }
  .filter-summary { color: #667085; font-size: 13px; }
  .other-source-activity { display: flex; gap: 12px; align-items: center; flex-wrap: wrap; margin-bottom: 14px; padding: 10px 12px; border: 1px solid #dbeafe; border-radius: 8px; background: #eff6ff; color: #175cd3; font-size: 13px; }
  .task-badges { display: flex; gap: 5px; flex-wrap: wrap; margin-bottom: 5px; }
  .badge.source { color: #475467; background: #f2f4f7; }
  .badge.task-kind { color: #6941c6; background: #f4f3ff; }
  .official-status.ongoing { color: #027a48; background: #ecfdf3; }
  .official-status.ended { color: #475467; background: #f2f4f7; }
  .official-status.unknown { color: #b54708; background: #fffaeb; }
  .execution.runnable { color: #175cd3; background: #eff8ff; }
  .execution.full { color: #027a48; background: #ecfdf3; }
  .execution.unsupported { color: #6941c6; background: #f4f3ff; }
  .execution.blocked, .execution.recovery { color: #b42318; background: #fef3f2; }
  .execution.unknown { color: #b54708; background: #fffaeb; }
  .task-reason { color: #667085; font-size: 12px; max-width: 420px; line-height: 1.5; margin-top: 4px; }
  .modal { display: none; position: fixed; inset: 0; background: rgba(0,0,0,.5); z-index: 100; }
  .modal.show { display: flex; align-items: center; justify-content: center; }
  .modal-body { background: #1e1e1e; color: #d4d4d4; width: 80vw; height: 75vh; border-radius: 8px;
                padding: 16px; overflow: hidden; display: flex; flex-direction: column; }
  .modal-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; color: white; }
  .modal-logs { flex: 1; overflow-y: auto; font-family: ui-monospace, Menlo, monospace; font-size: 12px;
                white-space: pre-wrap; word-break: break-word; line-height: 1.5; }
  @media (max-width: 900px) {
    body { padding: 16px; }
    .grid { grid-template-columns: 1fr; }
    table { display: block; overflow-x: auto; }
  }
</style>
</head>
<body>
  <h1>📚 cidaren 控制台</h1>
  <p class="subtitle">在浏览器里维护词达人鉴权与 LLM 配置，保存后自动写入 <span class="inline-code">.env</span>，并用于后续任务执行。</p>

  <div class="layout">
    <section class="card">
      <div class="card-head">
        <div>
          <h2>自动获取鉴权</h2>
          <p>从 PC 微信中的词达人学生端读取同一次请求里的完整鉴权字段。</p>
        </div>
        <div id="capture-pill" class="status-box">正在读取状态…</div>
      </div>
      <div class="card-body">
        <p class="capture-help">
          点击开始后，在 PC 微信里打开“词达人 → 学生端”并进入任意页面。成功后会先恢复系统代理、验证账号，
          再自动保存配置和刷新任务。首次使用会在当前用户证书库中信任本项目的独立抓取证书。
        </p>
        <div class="capture-actions">
          <button id="capture-start" class="primary" onclick="startCapture()">🔑 获取 Token</button>
          <button id="capture-cancel" class="danger" onclick="cancelCapture()" disabled>取消获取</button>
          <span id="capture-message">尚未开始获取</span>
        </div>
      </div>
    </section>

    <section class="card">
      <div class="card-head">
        <div>
          <h2>配置中心</h2>
          <p>这里填写 token / LLM 变量，点击保存后会同步落盘到项目根目录的 <span class="inline-code">.env</span>。</p>
        </div>
        <div id="config-pill" class="status-box">读取中...</div>
      </div>
      <div class="card-body">
        <div class="grid">
          <div class="field">
            <label for="USERTOKEN">USERTOKEN</label>
            <input id="USERTOKEN" type="password" autocomplete="off" />
            <small>词达人请求头中的 usertoken。</small>
          </div>
          <div class="field">
            <label for="ABC">ABC</label>
            <input id="ABC" type="password" autocomplete="off" />
            <small>词达人请求头中的 abc。</small>
          </div>
          <div class="field full">
            <label for="AUTH_V">AUTH_V</label>
            <input id="AUTH_V" type="password" autocomplete="off" />
            <small>词达人请求头中的 authorization-v。</small>
          </div>
          <div class="field full">
            <label for="USER_AGENT">USER_AGENT</label>
            <input id="USER_AGENT" type="password" autocomplete="off" />
            <small>自动获取时一并保存，任务请求会沿用微信中的 User-Agent。</small>
          </div>
          <div class="field">
            <label for="COURSE_ID">COURSE_ID</label>
            <input id="COURSE_ID" type="text" placeholder="CET4_v2" />
            <small>自学任务课程 ID。</small>
          </div>
          <div class="field">
            <label for="STUDY_GRADE">STUDY_GRADE</label>
            <input id="STUDY_GRADE" type="number" min="1" max="4" placeholder="2" />
            <small>自学模式: 1 快速 / 2 普通 / 3 完整 / 4 超级困难。</small>
          </div>
          <div class="field">
            <label for="LLM_URL">LLM_URL</label>
            <input id="LLM_URL" type="text" placeholder="https://ai.saurlax.com/" />
            <small>OpenAI 兼容接口地址，留空表示不启用 LLM 兜底。</small>
          </div>
          <div class="field">
            <label for="LLM_MODEL">LLM_MODEL</label>
            <input id="LLM_MODEL" type="text" placeholder="step-3.6" />
            <small>请求使用的模型名。</small>
          </div>
          <div class="field full">
            <label for="LLM_KEY">LLM_KEY</label>
            <input id="LLM_KEY" type="password" autocomplete="off" />
            <small>Bearer token / API Key。</small>
          </div>
          <div class="field full">
            <label for="MAX_CONCURRENT_TASKS">同时执行的任务数</label>
            <input id="MAX_CONCURRENT_TASKS" type="number" min="1" max="8" placeholder="4" />
            <small>默认 4 个，其余学习任务排队。降低上限后，已运行任务会先完成；测试名额不足时需稍后手动启动。</small>
          </div>
          <div class="field">
            <label for="VOCABGO_PROXY_MODE">词达人网络路线</label>
            <select id="VOCABGO_PROXY_MODE"><option value="direct">直连（默认）</option><option value="system">系统代理</option><option value="custom">指定代理</option></select>
          </div>
          <div class="field">
            <label for="LLM_PROXY_MODE">模型网络路线</label>
            <select id="LLM_PROXY_MODE"><option value="direct">直连（默认）</option><option value="system">系统代理</option><option value="custom">指定代理</option></select>
          </div>
          <div class="field" id="VOCABGO_PROXY_FIELD" hidden>
            <label for="VOCABGO_PROXY_URL">词达人代理地址</label>
            <input id="VOCABGO_PROXY_URL" type="password" autocomplete="off" placeholder="http://127.0.0.1:7890" />
          </div>
          <div class="field" id="LLM_PROXY_FIELD" hidden>
            <label for="LLM_PROXY_URL">模型代理地址</label>
            <input id="LLM_PROXY_URL" type="password" autocomplete="off" placeholder="http://127.0.0.1:7890" />
          </div>
        </div>

        <div class="bar" style="margin-top:18px; margin-bottom:0; justify-content:space-between;">
          <div id="env-path" class="status-box">.env 路径加载中...</div>
          <div class="btn-row">
            <button onclick="loadConfig()">重新读取</button>
            <button class="primary" onclick="saveConfig(false)">保存配置</button>
            <button class="primary" onclick="saveConfig(true)">保存并刷新任务</button>
          </div>
        </div>
      </div>
    </section>

    <section class="card" id="task-card">
      <div class="card-head">
        <div>
          <h2>任务面板</h2>
          <p>班级与自学分开查看和操作；每个来源按官方已结束状态分类，能否启动请查看行内原因。</p>
        </div>
        <div class="status-box">运行状态实时更新 · 分数每 30 秒刷新</div>
      </div>
      <div class="card-body">
        <div class="task-sources" id="task-sources" aria-label="任务来源">
          <button type="button" data-source="class" class="selected" aria-pressed="true">班级任务</button>
          <button type="button" data-source="study" aria-pressed="false">自学任务</button>
        </div>
        <div class="bar">
          <button id="refresh-tasks" onclick="loadTasks(true)">🔄 刷新任务</button>
          <button id="start-all" class="loop" onclick="startAllClassLoop()">🚀 一键循环班级学习任务</button>
          <span id="status">加载中...</span>
        </div>
        <div class="task-filters" id="task-filters" aria-label="词达人任务状态">
          <button type="button" data-filter="executable" class="selected" aria-pressed="true">可执行</button>
          <button type="button" data-filter="ended" aria-pressed="false">已结束</button>
          <span class="filter-summary" id="filter-summary" role="status"></span>
        </div>
        <div class="other-source-activity" id="other-source-activity" hidden>
          <span id="other-source-summary" role="status"></span>
          <button type="button" id="switch-other-source" data-role="source-switch">查看自学任务</button>
        </div>
        <table>
          <thead>
            <tr>
              <th style="width:40px">#</th>
              <th>任务名</th>
              <th style="width:160px">进度</th>
              <th style="width:80px">分数</th>
              <th style="width:220px">类型 · 官方状态 · 执行资格</th>
              <th style="width:200px">操作</th>
            </tr>
          </thead>
          <tbody id="tbody"></tbody>
        </table>
      </div>
    </section>
  </div>

  <div class="modal" id="modal" onclick="if(event.target===this)closeLogs()">
    <div class="modal-body">
      <div class="modal-head">
        <span id="modal-title">日志</span>
        <span id="modal-status" role="status"></span>
        <button onclick="closeLogs()">✕ 关闭</button>
      </div>
      <div class="modal-logs" id="modal-logs"></div>
    </div>
  </div>

<script src="/ui.js"></script>
</body>
</html>
'''


def main():
    set_ca_defaults(os.environ)
    host = "127.0.0.1"
    port = 5001
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((host, port))
        except OSError as exc:
            raise SystemExit(f"端口 {port} 已被占用。请先关闭占用该端口的程序。详细信息: {exc}")
    CAPTURE.recover_stale_proxy()
    try:
        bank = prepare_default_store()
        with bank.runtime():
            counts = bank.counts()
            print(f"📚 词库: {bank.path}，历史原文 {counts['legacy']} 条，缓存 {counts['cache']} 条")
            print(f"🌐 http://localhost:{port}")
            print(f"📄 配置文件: {env_file_path()}")
            if os.environ.get("CIDAREN_NO_BROWSER") != "1":
                threading.Timer(0.8, lambda: webbrowser.open(f"http://localhost:{port}")).start()
            try:
                app.run(host=host, port=port, debug=False, threaded=True)
            finally:
                _shutdown_jobs()
    except BankError as exc:
        raise SystemExit(f'词库错误: {exc}')


if __name__ == "__main__":
    main()
