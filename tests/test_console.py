import atexit
from concurrent.futures import ThreadPoolExecutor
import errno
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import subprocess
import sys
import unittest
from unittest.mock import MagicMock, Mock, patch

from cidaren import config, local_files, network, web
from cidaren.token_capture import CAPTURE_SERVER, CaptureManager, ProxySnapshot, WindowsProxySettings

# Importing the console must not restore this machine's real proxy on test exit.
atexit.unregister(web.CAPTURE.shutdown)


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        original = config.ENV_FILE
        config.set_env_file(Path(self.temp.name) / '.env')
        self.addCleanup(config.set_env_file, original)
        self.env = patch.dict(os.environ, {**config.DEFAULT_CONFIG, 'USERTOKEN': 'fake-token',
            'ABC': 'fake-abc', 'AUTH_V': 'fake-auth', 'LLM_KEY': 'fake-key'})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.client = web.app.test_client()
        self.origin = {'Origin': 'http://localhost', 'Sec-Fetch-Site': 'same-origin'}
        capture = patch.object(web.CAPTURE, 'is_active', return_value=False)
        capture.start()
        self.addCleanup(capture.stop)
        safety = patch.object(web.SAFETY, 'inspect', return_value={'paused': False, 'test_completed': False})
        safety.start()
        self.addCleanup(safety.stop)
        web.JOBS.clear()
        web.JOB_QUEUE.clear()
        web.SHUTTING_DOWN.clear()
        self.addCleanup(web.JOBS.clear)
        self.addCleanup(web.JOB_QUEUE.clear)

    def post_config(self, changes):
        version = self.client.get('/api/config').json['config_version']
        return self.client.post('/api/config', json={'config_version': version, **changes}, headers=self.origin)

    def test_reader_reports_safety_pause_separately_from_stop_and_crash(self):
        for code, stopped, expected in [(3, False, '[safety]'), (1, False, '退出码 1'),
                                        (-15, True, '[task] 本轮已停止')]:
            with self.subTest(code=code, stopped=stopped):
                job = {'logs': [], 'loop': True, 'stopped': stopped}
                web.JOBS['fixture-reader'] = job
                process = Mock(stdout=io.BytesIO('fixture reason\n'.encode('utf-8')), returncode=code)
                with patch.object(web, '_query_score') as query, patch.object(web, '_spawn_job') as spawn:
                    web._reader_thread('fixture-reader', process, job)
                self.assertTrue(job['done'])
                self.assertFalse(job['loop'])
                self.assertEqual(job['exit_code'], code)
                self.assertIn(expected, job['logs'][-1])
                self.assertNotIn('异常退出', job['logs'][-1])
                self.assertEqual(job['logs'][0], 'fixture reason')
                query.assert_not_called()
                spawn.assert_not_called()

    def test_broken_log_pipe_keeps_slot_until_actual_exit(self):
        waiting, exited = threading.Event(), threading.Event()
        proc = Mock(returncode=None)
        proc.stdout.readline.side_effect = OSError('pipe closed')
        def wait():
            waiting.set()
            self.assertTrue(exited.wait(3))
            proc.returncode = 3
            return 3
        proc.wait.side_effect = wait
        job = {**self.task(), 'proc': proc, 'logs': [], 'loop': True, 'done': False, 'phase': 'running'}
        key = web._job_key('class', 11, 22, account_key='account')
        web.JOBS[key] = job
        with ThreadPoolExecutor() as pool:
            reader = pool.submit(web._reader_thread, key, proc, job)
            try:
                self.assertTrue(waiting.wait(2))
                proc.stdout.close.assert_called_once()
                self.assertEqual(web._occupied_slots(), 1)
                self.assertEqual(self.client.get('/api/jobs').json['jobs'][0]['status'], 'running')
                self.assertFalse(job['loop'])
            finally:
                exited.set()
            reader.result(2)
        self.assertEqual(web._occupied_slots(), 0)
        self.assertEqual(self.client.get('/api/jobs').json['jobs'][0]['status'], 'paused')
        with patch.object(web.SAFETY, 'inspect', return_value={'paused': True, 'reason': '请核对'}):
            self.assertEqual(self.client.get('/api/jobs').json['jobs'][0]['status'], 'recovery_required')

    def test_slow_snapshot_allows_stop_and_rechecks_replaced_job(self):
        for endpoint in ('/api/jobs', '/api/tasks'):
            with self.subTest(endpoint=endpoint):
                web.JOBS.clear()
                web.JOB_QUEUE.clear()
                _, tasks, batch = self.learning_batch(2)
                key, first = batch[0]
                other = batch[1][1]
                blocked, resume = threading.Event(), threading.Event()
                def inspect(**identity):
                    self.assertFalse(web.JOBS_LOCK._is_owned())
                    if identity['release_id'] == first['release_id'] and not blocked.is_set():
                        blocked.set()
                        self.assertTrue(resume.wait(4))
                        return {'paused': True, 'recovery_id': 'obsolete'}
                    return {'paused': False}
                with patch.object(web.SAFETY, 'inspect', side_effect=inspect), patch.object(web, '_request_task_refresh'), patch.object(web, '_cached_tasks_snapshot', return_value=(tasks, {})), ThreadPoolExecutor() as pool:
                    listing = pool.submit(web.app.test_client().get, endpoint)
                    try:
                        self.assertTrue(blocked.wait(2))
                        stopping = pool.submit(web.app.test_client().post, '/api/stop', headers=self.origin, json={
                            'source':'class', 'task_id':other['task_id'], 'release_id':other['release_id'], 'account_key':'account'})
                        response = stopping.result(1.5)
                        self.assertEqual(response.status_code, 200)
                        self.assertTrue(other['stopped'])
                        with web.JOBS_LOCK:
                            replacement = {**first, 'round': 9}
                            web.JOBS[key] = replacement
                            web._touch_jobs()
                    finally:
                        resume.set()
                    result = listing.result(2).json
                self.assertEqual(result['instance_id'], response.json['instance_id'])
                row = next(row for row in result['jobs'] if row['release_id'] == first['release_id'])
                self.assertEqual(row['round'], 9)
                self.assertFalse(row['recovery_required'])
                self.assertIsNone(row['recovery_id'])

    def test_old_instance_post_is_rejected_before_dispatch(self):
        instance = self.client.get('/api/jobs').json['instance_id']
        with patch.object(web, '_queue_job') as queue:
            response = self.client.post('/api/start', json={}, headers={**self.origin, 'X-Cidaren-Instance':'retired'})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.headers['X-Cidaren-Instance'], instance)
        queue.assert_not_called()

    def test_stop_still_signals_the_process_if_config_cannot_be_read(self):
        proc = Mock()
        job = {**self.task(), 'proc':proc, 'logs':[], 'phase':'running', 'done':False,
               'cancel_event':threading.Event()}
        web.JOBS[web._job_key('class', 11, 22, account_key='account')] = job
        with patch.object(web, 'get_runtime_config', side_effect=OSError('config busy')):
            response = self.client.post('/api/stop', json={'task_id':11, 'release_id':22, 'account_key':'account'},
                                        headers=self.origin)
        self.assertTrue(response.json['ok'])
        self.assertTrue(job['stopped'])
        proc.send_signal.assert_called_once()

    @unittest.skipUnless(os.name == 'nt', 'Windows file sharing')
    def test_config_replace_retries_same_file_and_persistent_error_preserves_values(self):
        self.assertEqual(self.post_config({'LLM_MODEL':'initial'}).status_code, 200)
        original_replace = os.replace
        sources = []
        def replace(src, dest):
            sources.append(src)
            if len(sources) <= 2:
                raise PermissionError(errno.EACCES, 'fixture sharing conflict')
            return original_replace(src, dest)
        with patch.object(config.os, 'replace', side_effect=replace), patch.object(local_files.time, 'sleep'):
            self.assertEqual(self.post_config({'LLM_MODEL':'next'}).status_code, 200)
        self.assertEqual(len(sources), 3)
        self.assertEqual(len(set(sources)), 1)
        saved = config.ENV_FILE.read_bytes()
        for failure, attempts in [(PermissionError(errno.EACCES, 'held'), 6), (OSError(errno.ENOSPC, 'full'), 1)]:
            with patch.object(config.os, 'replace', side_effect=failure) as move, patch.object(local_files.time, 'sleep'):
                response = self.post_config({'LLM_MODEL': 'unsaved'})
            self.assertEqual(response.status_code, 503)
            self.assertEqual(move.call_count, attempts)
            self.assertEqual(config.ENV_FILE.read_bytes(), saved)
            self.assertEqual(os.environ['LLM_MODEL'], 'next')
            self.assertFalse(list(config.ENV_FILE.parent.glob('*.tmp')))
        with patch.object(config, 'load_env_file', side_effect=OSError('read denied')):
            self.assertEqual(self.client.get('/api/config').status_code, 503)

    def test_child_uses_launch_config_and_keeps_custom_ca(self):
        cfg = config.get_runtime_config()
        for supplied in ({'SSL_CERT_FILE':'custom.pem'}, {'REQUESTS_CA_BUNDLE':'requests.pem'},
                         {'SSL_CERT_FILE':'ssl.pem', 'REQUESTS_CA_BUNDLE':'requests.pem'}, {}):
            with patch.dict(os.environ, supplied, clear=True):
                child = config.build_subprocess_env(cfg)
                config.set_ca_defaults(os.environ)
                for name in ('SSL_CERT_FILE', 'REQUESTS_CA_BUNDLE'):
                    self.assertEqual(os.environ[name], child[name])
                    if name in supplied:
                        self.assertEqual(child[name], supplied[name])
                with patch.dict(os.environ, {**child, 'CIDAREN_WEB_TASK':'1'}, clear=True), patch.object(config, 'load_env_file', side_effect=AssertionError('unexpected disk read')):
                    self.assertEqual(config.get_runtime_config(), cfg)
                    with network.create_session(cfg, 'llm') as session:
                        self.assertEqual(session.verify, supplied.get('REQUESTS_CA_BUNDLE') or supplied.get('SSL_CERT_FILE') or config.certifi.where())

    def test_gateway_endpoint_and_http_200_failures_are_classified_without_retry(self):
        url = 'https://model.invalid/v1/chat/completions'
        for base in ('https://model.invalid/', 'https://model.invalid/v1/', url, url + '/'):
            self.assertEqual(web.quiz._chat_completions_url(base), url)
        for payload, kind in [({'error':{'message':'private-content'}}, 'gateway'),
                              ({'choices':[]}, 'shape'), ({'choices':[{'message':{'content':[]}}]}, 'shape'),
                              ({'choices':[{'message':{'content':'answer'}}]}, 'ok')]:
            response = Mock(status_code=200)
            response.json.return_value = payload
            send = Mock(return_value=response)
            with patch.object(network, '_record_event') as event:
                if kind == 'ok':
                    self.assertEqual(network.request_json(send, service='llm', action='chat/completions', attempts=2), payload)
                else:
                    with self.assertRaises(network.NetworkError) as caught:
                        network.request_json(send, service='llm', action='chat/completions', attempts=2)
                    self.assertEqual(caught.exception.kind, kind)
                    self.assertNotIn('private-content', str(caught.exception))
                self.assertEqual(event.call_args.args[0]['kind'], kind)
                self.assertNotIn('private-content', str(event.call_args))
            send.assert_called_once()
            response.close.assert_called_once()

    def test_host_and_cross_site_requests_rejected_without_writes(self):
        with patch.object(web, 'save_web_config') as save:
            self.assertEqual(self.client.get('/api/config', headers={'Host': 'attacker.invalid:5001'}).status_code, 403)
            for origin in ['https://attacker.invalid', 'null', 'http://localhost:88']:
                response = self.client.post('/api/config', data='{"LLM_URL":"https://attacker.invalid"}',
                    content_type='text/plain', headers={'Origin': origin, 'Sec-Fetch-Site': 'cross-site'})
                self.assertEqual(response.status_code, 403)
            self.assertEqual(self.client.post('/api/start_all', data={}).status_code, 403)
            self.assertEqual(self.client.post('/api/config', data='{}', headers=self.origin).status_code, 415)
            self.assertEqual(self.client.post('/api/auth/capture/start', json={}, headers={'Origin': 'null'}).status_code, 403)
            save.assert_not_called()

    def test_secret_preserve_replace_clear_and_stale_config(self):
        data = self.client.get('/api/config').json
        self.assertTrue(data['secret_status']['LLM_KEY'])
        self.assertNotIn('fake-key', json.dumps(data))
        self.assertNotIn('USERTOKEN', data['config'])
        response = self.post_config({'LLM_MODEL': 'new-model', 'LLM_KEY': ''})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(config.get_runtime_config()['LLM_KEY'], 'fake-key')
        self.assertNotIn('fake-key', response.get_data(as_text=True))
        self.assertEqual(self.client.post('/api/config', json={'config_version': data['config_version']}, headers=self.origin).status_code, 400)
        self.assertEqual(self.post_config({'LLM_KEY': 'replacement'}).status_code, 200)
        self.assertEqual(config.get_runtime_config()['LLM_KEY'], 'replacement')
        self.assertEqual(self.post_config({'clear_secrets': ['LLM_KEY']}).status_code, 200)
        self.assertEqual(config.get_runtime_config()['LLM_KEY'], '')

    def test_gateway_cannot_forward_old_key_to_new_origin(self):
        self.assertEqual(self.post_config({'LLM_URL': 'https://ai.saurlax.com:443/v1'}).status_code, 200)
        self.assertEqual(self.post_config({'LLM_URL': 'https://another.invalid/v1'}).status_code, 400)
        self.assertEqual(self.post_config({'LLM_URL': 'http://ai.saurlax.com/v1'}).status_code, 400)
        self.assertEqual(self.post_config({'LLM_URL': 'https://another.invalid/v1', 'LLM_KEY': 'new-key'}).status_code, 200)
        self.assertEqual(config.get_runtime_config()['LLM_KEY'], 'new-key')

    def test_gateway_checks_the_same_trimmed_key_that_is_saved(self):
        before = config.get_runtime_config()
        response = self.post_config({'LLM_URL': 'https://other.invalid/v1', 'LLM_KEY': ' fake-key \t'})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(config.get_runtime_config(), before)
        self.assertEqual(self.post_config({'LLM_URL': 'https://other.invalid/v1', 'LLM_KEY': ' replacement '} ).status_code, 200)
        self.assertEqual(config.get_runtime_config()['LLM_KEY'], 'replacement')

    def test_task_revision_changes_for_auth_but_not_model(self):
        before = self.client.get('/api/config').json
        model = self.post_config({'LLM_MODEL': 'other'}).json
        self.assertEqual(before['task_version'], model['task_version'])
        auth = self.post_config({'USERTOKEN': 'next-token'}).json
        self.assertNotEqual(before['task_version'], auth['task_version'])

    def task(self, task_id=11):
        return {'source': 'class', 'task_id': task_id, 'release_id': 22, 'task_type': 2,
                'account_key': 'account', 'task_name': 'test', 'score': 0, 'progress': 0, 'free': 1,
                'over_status': 2, 'official_status': 'ongoing', 'official_status_stale': False,
                'official_status_checked_at': int(time.time() * 1000)}

    def test_preflight_is_visible_and_cancel_prevents_later_spawn(self):
        entered, release, finished = threading.Event(), threading.Event(), threading.Event()
        task = self.task()
        def remote(*args, **kwargs):
            entered.set()
            if not release.wait(3):
                raise AssertionError('test timed out')
            return task
        original_worker = web._prepare_queued_job
        def worker(*args):
            try:
                original_worker(*args)
            finally:
                finished.set()
        with patch.object(web, '_cached_task', return_value=task), patch.object(web, '_remote_task', side_effect=remote), patch.object(web, '_prepare_queued_job', side_effect=worker), patch.object(web, '_spawn_job') as spawn:
            try:
                result = self.client.post('/api/start', json={'task_id': 11, 'release_id': 22}, headers=self.origin)
                self.assertEqual(result.status_code, 200)
                self.assertTrue(entered.wait(2))
                jobs = self.client.get('/api/jobs').json['jobs']
                self.assertEqual(jobs[0]['status'], 'starting')
                stopped = self.client.post('/api/stop', json={'task_id': 11, 'release_id': 22, 'account_key': 'account'}, headers=self.origin)
                self.assertEqual(stopped.status_code, 200)
            finally:
                release.set()
                self.assertTrue(finished.wait(3))
            spawn.assert_not_called()

    def test_test_slot_limit_and_no_loop(self):
        cfg = config.get_runtime_config()
        with patch.object(web.threading, 'Thread'):
            with self.assertRaises(ValueError):
                web._queue_job('class', 11, 22, config=cfg, task_meta=self.task(), loop=True)
            job = web._queue_job('class', 11, 22, config=cfg, task_meta=self.task())
            self.assertEqual(job['phase'], 'starting')
            low = {**cfg, 'MAX_CONCURRENT_TASKS': '1'}
            with self.assertRaises(ValueError):
                web._queue_job('class', 12, 22, config=low, task_meta=self.task(12))

    def test_successful_preflight_uses_guarded_runner_and_rechecks_lower_limit(self):
        cfg, task = config.get_runtime_config(), self.task()
        with patch.object(web.threading, 'Thread'), patch.object(web, '_remote_task', return_value=task), patch.object(web.subprocess, 'Popen') as spawn:
            job = web._queue_job('class', 11, 22, config=cfg, task_meta=task)
            key = web._job_key('class', 11, 22, account_key='account')
            web._prepare_queued_job(key, job)
            self.assertEqual(web.JOBS[key]['phase'], 'running')
            self.assertEqual(spawn.call_args.kwargs['env']['CIDAREN_WEB_TASK'], '1')
        web.JOBS.clear()
        with patch.object(web.threading, 'Thread'), patch.object(web, '_remote_task', return_value=task), patch.object(web.subprocess, 'Popen') as spawn:
            first = web._queue_job('class', 11, 22, config=cfg, task_meta=task)
            second = {**task, 'release_id': 23}
            web._queue_job('class', 11, 23, config=cfg, task_meta=second)
            with patch.dict(os.environ, {'MAX_CONCURRENT_TASKS': '1'}):
                web._prepare_queued_job(key, first)
            spawn.assert_not_called()
            self.assertEqual(first['phase'], 'failed')

    def test_batch_snapshots_read_config_once(self):
        cfg = config.get_runtime_config()
        with patch.object(web.threading, 'Thread'):
            for index in range(4):
                task = {**self.task(index + 1), 'task_type': 1, 'release_id': index + 100}
                web._queue_job('class', index + 1, index + 100, config=cfg, task_meta=task)
        with patch.object(web, 'get_runtime_config', wraps=web.get_runtime_config) as read:
            jobs = self.client.get('/api/jobs').json['jobs']
        self.assertEqual(read.call_count, 1)
        self.assertEqual([job['queue_position'] for job in jobs], [1, 2, 3, 4])

    def test_task_snapshot_reads_each_safety_record_once_per_request(self):
        cfg = config.get_runtime_config()
        tasks = [{**self.task(index + 1), 'task_type': 1, 'release_id': index + 100} for index in range(100)]
        with patch.object(web.threading, 'Thread'):
            for task in tasks:
                web._queue_job('class', task['task_id'], task['release_id'], config=cfg, task_meta=task)
        with patch.object(web, '_request_task_refresh'), patch.object(web, '_cached_tasks_snapshot', return_value=(tasks, {})), patch.object(web.SAFETY, 'inspect', return_value={'paused': False, 'test_completed': False}) as inspect:
            first = self.client.get('/api/tasks')
            self.assertEqual(first.status_code, 200)
            self.assertEqual(len(first.json['jobs']), 100)
            self.assertEqual(inspect.call_count, 100)
            inspect.reset_mock()
            inspect.return_value = {'paused': True, 'test_completed': False, 'recovery_id': 'new', 'reason': 'needs review'}
            second = self.client.get('/api/tasks')
            self.assertEqual(inspect.call_count, 100)
            self.assertTrue(all(row['recovery_required'] for row in second.json['jobs']))
            self.assertTrue(all(row['recovery_required'] for row in second.json['tasks']))

    def test_second_web_start_checks_port_before_proxy_recovery(self):
        with patch.object(web.socket, 'socket') as socket, patch.object(web.CAPTURE, 'recover_stale_proxy') as restore:
            socket.return_value.__enter__.return_value.bind.side_effect = OSError('port in use')
            with self.assertRaises(SystemExit):
                web.main()
        restore.assert_not_called()

    def learning_batch(self, count=4):
        cfg = config.get_runtime_config()
        tasks = [{**self.task(index + 1), 'task_type': 1, 'release_id': index + 100} for index in range(count)]
        batch = []
        with patch.object(web.threading, 'Thread'):
            for task in tasks:
                job = web._queue_job('class', task['task_id'], task['release_id'], config=cfg, task_meta=task)
                job['phase'] = 'starting'
                key = web._job_key('class', task['task_id'], task['release_id'], account_key='account')
                batch.append((key, job))
        web.JOB_QUEUE.clear()
        return cfg, tasks, batch

    def official_client(self, tasks, on_read=None):
        client = Mock()
        client.get_account_key.return_value = 'account'
        def page(*, page, size, search_type):
            self.assertFalse(web.JOBS_LOCK._is_owned())
            if on_read is not None and search_type == '0':
                on_read()
            rows = [] if search_type == '2' else tasks
            return {'code': 1, 'data': {'records': rows, 'total': len(rows)}}
        client.page_task.side_effect = page
        return client

    def test_learning_batch_shares_identity_and_three_lists_but_checks_each_job(self):
        cfg, tasks, batch = self.learning_batch()
        def change_during_read():
            with web.JOBS_LOCK:
                web._cancel_pending(batch[0][1], 'cancelled during shared read')
            tasks[1]['task_id'] = 999
        client = self.official_client(tasks, change_during_read)
        with patch.object(web, '_client') as factory, patch.object(web.threading, 'Thread'), patch.object(web.subprocess, 'Popen') as spawn:
            factory.return_value.__enter__.return_value = client
            web._prepare_learning_batch(batch, cfg)
        self.assertEqual(client.get_account_key.call_count, 1)
        self.assertEqual([call.kwargs['search_type'] for call in client.page_task.call_args_list], ['0', '1', '2'])
        self.assertEqual(spawn.call_count, 2)
        self.assertEqual(web.JOBS[batch[0][0]]['phase'], 'stopped')
        self.assertEqual(web.JOBS[batch[1][0]]['phase'], 'failed')
        self.assertTrue(all(web.JOBS[key]['phase'] == 'running' for key, job in batch[2:]))

    def test_shared_read_failure_releases_slots_and_next_batch_fetches_again(self):
        cfg, tasks, batch = self.learning_batch()
        client = self.official_client(tasks)
        client.page_task.side_effect = RuntimeError('simulated remote failure')
        with patch.object(web, '_client') as factory, patch.object(web.threading, 'Thread'), patch.object(web.subprocess, 'Popen') as spawn:
            factory.return_value.__enter__.return_value = client
            web._prepare_learning_batch(batch, cfg)
            spawn.assert_not_called()
            self.assertEqual(web._occupied_slots(), 0)
            self.assertTrue(all(job['phase'] == 'failed' for key, job in batch))
            cfg, tasks, retry = self.learning_batch(2)
            fresh_client = self.official_client(tasks)
            factory.return_value.__enter__.return_value = fresh_client
            web._prepare_learning_batch(retry, cfg)
        self.assertEqual(factory.call_count, 2)
        self.assertEqual(fresh_client.get_account_key.call_count, 1)
        self.assertEqual(fresh_client.page_task.call_count, 3)
        self.assertEqual(spawn.call_count, 2)

    def test_batch_rechecks_changed_auth_before_any_process_is_created(self):
        cfg, tasks, batch = self.learning_batch()
        client = self.official_client(tasks, lambda: os.environ.update(ABC='different-account-auth'))
        with patch.object(web, '_client') as factory, patch.object(web.subprocess, 'Popen') as spawn:
            factory.return_value.__enter__.return_value = client
            web._prepare_learning_batch(batch, cfg)
        spawn.assert_not_called()
        self.assertEqual(web._occupied_slots(), 0)

    def test_batch_rechecks_pause_and_lowered_concurrency_per_item(self):
        cfg, tasks, batch = self.learning_batch()
        client = self.official_client(tasks, lambda: os.environ.update(MAX_CONCURRENT_TASKS='1'))
        def safety(**identity):
            return {'paused': identity['release_id'] == tasks[2]['release_id'], 'reason': 'review', 'test_completed': False}
        with patch.object(web, '_client') as factory, patch.object(web.SAFETY, 'inspect', side_effect=safety), patch.object(web.threading, 'Thread'), patch.object(web.subprocess, 'Popen') as spawn:
            factory.return_value.__enter__.return_value = client
            web._prepare_learning_batch(batch, cfg)
        self.assertEqual(spawn.call_count, 1)
        self.assertEqual(web.JOBS[batch[2][0]]['phase'], 'failed')
        self.assertEqual(web.JOBS[batch[3][0]]['phase'], 'running')

    def test_batch_duplicate_release_fails_only_the_ambiguous_item(self):
        cfg, tasks, batch = self.learning_batch()
        records = [*tasks, dict(tasks[0])]
        with patch.object(web, '_client') as factory, patch.object(web, '_list_class_tasks', return_value=records), patch.object(web.threading, 'Thread'), patch.object(web.subprocess, 'Popen') as spawn:
            factory.return_value.__enter__.return_value.get_account_key.return_value = 'account'
            web._prepare_learning_batch(batch, cfg)
        self.assertEqual(spawn.call_count, 3)
        self.assertEqual(web.JOBS[batch[0][0]]['phase'], 'failed')

    def test_dispatch_groups_only_same_account_learning_and_keeps_other_sources_separate(self):
        cfg, tasks, batch = self.learning_batch()
        for key, job in batch[2:]:
            job['account_key'] = 'another-account'
        test = {**batch[0][1], 'task_type': 2}
        study = {**batch[0][1], 'source': 'study', 'task_type': 3}
        with patch.object(web.threading, 'Thread') as thread:
            web._start_preflights([*batch, (('test',), test), (('study',), study)], cfg)
        calls = thread.call_args_list
        grouped = [call for call in calls if call.kwargs['target'] is web._prepare_learning_batch]
        individual = [call for call in calls if call.kwargs['target'] is web._prepare_queued_job]
        self.assertEqual([len(call.kwargs['args'][0]) for call in grouped], [2, 2])
        self.assertEqual(len(individual), 2)

    def test_shared_preflight_shutdown_and_replaced_job_cannot_launch_old_objects(self):
        cfg, tasks, batch = self.learning_batch()
        client = self.official_client(tasks, web.SHUTTING_DOWN.set)
        with patch.object(web, '_client') as factory, patch.object(web.subprocess, 'Popen') as spawn:
            factory.return_value.__enter__.return_value = client
            web._prepare_learning_batch(batch, cfg)
        spawn.assert_not_called()
        self.assertEqual(web._occupied_slots(), 0)
        web.SHUTTING_DOWN.clear()
        cfg, tasks, batch = self.learning_batch()
        replacement = {**batch[0][1], 'phase': 'queued'}
        def replace():
            with web.JOBS_LOCK:
                web.JOBS[batch[0][0]] = replacement
        client = self.official_client(tasks, replace)
        with patch.object(web, '_client') as factory, patch.object(web.threading, 'Thread'), patch.object(web.subprocess, 'Popen') as spawn:
            factory.return_value.__enter__.return_value = client
            web._prepare_learning_batch(batch, cfg)
        self.assertEqual(spawn.call_count, 3)
        self.assertIs(web.JOBS[batch[0][0]], replacement)
        self.assertEqual(replacement['phase'], 'queued')


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.proxy = Mock()
        self.proxy.read.return_value = ProxySnapshot(False, '', '')
        self.proxy.restore_if_owned.return_value = (True, 'restored')
        self.saved = Mock()
        self.capture = CaptureManager(Path(self.temp.name), self.saved, Mock(return_value=(True, 'fake')), lambda: False,
            proxy=self.proxy, lease_path=Path(self.temp.name) / 'proxy-owner.lock')
        atexit.unregister(self.capture.shutdown)

    def test_timeout_stays_active_until_proxy_cleanup_and_reports_write_failure(self):
        self.capture.timeout_seconds = 0
        restoring, resume = threading.Event(), threading.Event()
        def history(outcome, message):
            self.assertEqual(outcome, 'restored')
            restoring.set()
            self.assertTrue(resume.wait(3))
            raise OSError(errno.ENOSPC, 'fixture volume full')
        process = Mock()
        process.poll.return_value = 0
        with patch('cidaren.token_capture.sys.platform', 'win32'), patch.object(self.capture, '_port_available', return_value=True), patch.object(self.capture, '_start_proxy_process', return_value=process), patch.object(self.capture, '_wait_until_ready'), patch.object(self.capture, '_ensure_certificate_trusted'), patch.object(self.capture, '_write_recovery_history', side_effect=history), ThreadPoolExecutor() as pool:
            worker = pool.submit(self.capture._run)
            try:
                self.assertTrue(restoring.wait(2))
                state = self.capture.status()
                self.assertEqual((state['state'], state['active'], state['can_cancel']), ('restoring', True, False))
                self.assertFalse(self.capture.start()[0])
                self.assertFalse(self.capture.cancel()[0])
            finally:
                resume.set()
            worker.result(2)
        state = self.capture.status()
        self.assertFalse(state['active'])
        self.assertEqual(state['state'], 'failed')
        self.assertIn('恢复', state['message'])
        self.assertIn(str(errno.ENOSPC), state['message'])
        self.assertTrue(self.capture.recovery_path.exists())
        self.assertTrue(self.capture.recover_stale_proxy())
        self.assertFalse(self.capture.recovery_path.exists())
        self.saved.assert_not_called()

    def test_failed_restore_preserves_original_record_until_retry_succeeds(self):
        self.capture.data_dir.mkdir()
        self.capture.recovery_path.write_text(json.dumps({'original': {'enabled': False, 'server': 'old-proxy', 'override': ''}}), encoding='utf-8')
        self.proxy.restore_if_owned.side_effect = OSError('registry busy')
        self.assertFalse(self.capture.recover_stale_proxy())
        self.assertTrue(self.capture.recovery_path.exists())
        self.proxy.restore_if_owned.side_effect = None
        self.assertTrue(self.capture.recover_stale_proxy())
        self.assertFalse(self.capture.recovery_path.exists())

    def test_cancel_during_validation_cannot_save_credentials(self):
        def validate(credentials):
            self.assertTrue(self.capture.cancel()[0])
            return True, 'fake'
        self.capture.validate_credentials = validate
        process = Mock()
        process.poll.return_value = 0
        with patch('cidaren.token_capture.sys.platform', 'win32'), patch.object(self.capture, '_port_available', return_value=True), patch.object(self.capture, '_start_proxy_process', return_value=process), patch.object(self.capture, '_wait_until_ready'), patch.object(self.capture, '_ensure_certificate_trusted'), patch.object(self.capture, '_load_result', return_value={'USERTOKEN': 'fake'}):
            self.capture._run()
        self.saved.assert_not_called()
        self.assertEqual(self.capture.status()['state'], 'cancelled')

    def test_second_instance_cannot_restore_or_delete_active_capture_record(self):
        self.capture.data_dir.mkdir()
        payload = json.dumps({'original': {'enabled': False, 'server': 'old', 'override': ''}})
        self.capture.recovery_path.write_text(payload, encoding='utf-8')
        second = CaptureManager(Path(self.temp.name), Mock(), Mock(), lambda: False,
            proxy=self.proxy, lease_path=self.capture.lease_path)
        atexit.unregister(second.shutdown)
        with self.capture._proxy_lease():
            self.assertFalse(second.recover_stale_proxy())
            second.shutdown()
            self.proxy.restore_if_owned.assert_not_called()
            self.assertEqual(self.capture.recovery_path.read_text(encoding='utf-8'), payload)
        self.assertTrue(second.recover_stale_proxy())

    def test_proxy_lease_is_exclusive_across_processes(self):
        code = f'''import atexit
from pathlib import Path
from unittest.mock import Mock
from cidaren.token_capture import CaptureManager, ProxyInUseError
c = CaptureManager(Path({self.temp.name!r}), Mock(), Mock(), lambda: False, proxy=Mock(), lease_path=Path({str(self.capture.lease_path)!r}))
atexit.unregister(c.shutdown)
try:
    with c._proxy_lease():
        print('unexpected ownership')
except ProxyInUseError:
    print('busy')
'''
        with self.capture._proxy_lease():
            result = subprocess.run([sys.executable, '-B', '-c', code], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'busy')

    def test_proxy_partial_registry_restore_can_retry_to_exact_original(self):
        original = ProxySnapshot(False, 'previous:123', 'old-override')
        registry = {'ProxyEnable': 1, 'ProxyServer': CAPTURE_SERVER, 'ProxyOverride': '<local>'}
        fake = MagicMock(REG_DWORD=4, REG_SZ=1, HKEY_CURRENT_USER=1, KEY_READ=1, KEY_WRITE=2)
        fake.QueryValueEx.side_effect = lambda key, name: (registry[name], 1)
        failed = False
        def set_value(key, name, reserved, kind, value):
            nonlocal failed
            if name == 'ProxyServer' and not failed:
                failed = True
                raise OSError('simulated registry failure')
            registry[name] = value
        fake.SetValueEx.side_effect = set_value
        self.capture.data_dir.mkdir()
        self.capture.recovery_path.write_text(json.dumps({'original': original.__dict__, 'owned_states': [
            {'enabled': True, 'server': CAPTURE_SERVER, 'override': '<local>'}]}), encoding='utf-8')
        self.capture.proxy = WindowsProxySettings()
        with patch('cidaren.token_capture.winreg', fake), patch.object(self.capture.proxy, '_notify'), patch.object(self.capture.proxy, '_require_windows'):
            self.assertFalse(self.capture.recover_stale_proxy())
            self.assertEqual(registry['ProxyEnable'], 0)
            self.assertEqual(registry['ProxyServer'], CAPTURE_SERVER)
            self.assertTrue(self.capture.recovery_path.exists())
            self.assertTrue(self.capture.recover_stale_proxy())
            self.assertEqual(self.capture.proxy.read(), original)
        self.assertFalse(self.capture.recovery_path.exists())

    def test_proxy_external_change_preserves_snapshot_without_overwriting(self):
        self.capture.data_dir.mkdir()
        payload = {'original': {'enabled': False, 'server': 'previous', 'override': ''}, 'owned_states': [
            {'enabled': True, 'server': CAPTURE_SERVER, 'override': '<local>'}]}
        self.capture.recovery_path.write_text(json.dumps(payload), encoding='utf-8')
        self.capture.proxy = WindowsProxySettings()
        with patch.object(self.capture.proxy, 'read', return_value=ProxySnapshot(True, 'external:9000', '')), patch.object(self.capture.proxy, 'write') as write:
            self.assertFalse(self.capture.recover_stale_proxy())
        write.assert_not_called()
        self.assertEqual(json.loads(self.capture.recovery_path.read_text(encoding='utf-8')), payload)

    def test_failed_capture_enable_can_restore_its_partial_writes(self):
        original = ProxySnapshot(False, 'old-proxy', '')
        registry = {'ProxyEnable': 0, 'ProxyServer': 'old-proxy', 'ProxyOverride': ''}
        fake = MagicMock(REG_DWORD=4, REG_SZ=1, HKEY_CURRENT_USER=1, KEY_READ=1, KEY_WRITE=2)
        fake.QueryValueEx.side_effect = lambda key, name: (registry[name], 1)
        def set_value(key, name, reserved, kind, value):
            if name == 'ProxyServer' and value == CAPTURE_SERVER:
                raise OSError('enable failed after first registry write')
            registry[name] = value
        fake.SetValueEx.side_effect = set_value
        self.capture.data_dir.mkdir()
        record = {'original': original.__dict__, 'owned_states': [original.__dict__]}
        self.capture.recovery_path.write_text(json.dumps(record), encoding='utf-8')
        self.capture.proxy = WindowsProxySettings()
        with patch('cidaren.token_capture.winreg', fake), patch.object(self.capture.proxy, '_notify'), patch.object(self.capture.proxy, '_require_windows'):
            with self.assertRaises(OSError):
                self.capture.proxy.enable_capture(before_write=lambda state: self.capture._remember_proxy_state(record, state))
            self.assertTrue(self.capture.recover_stale_proxy())
            self.assertEqual(self.capture.proxy.read(), original)

    def test_proxy_notification_failure_keeps_snapshot_until_retry(self):
        self.capture.data_dir.mkdir()
        original = ProxySnapshot(False, 'previous', '')
        self.capture.recovery_path.write_text(json.dumps({'original': original.__dict__}), encoding='utf-8')
        self.capture.proxy = WindowsProxySettings()
        with patch.object(self.capture.proxy, 'read', return_value=original), patch.object(self.capture.proxy, '_notify', side_effect=[OSError('notify failed'), None]):
            self.assertFalse(self.capture.recover_stale_proxy())
            self.assertTrue(self.capture.recovery_path.exists())
            self.assertTrue(self.capture.recover_stale_proxy())
        self.assertFalse(self.capture.recovery_path.exists())

    def test_proxy_notification_checks_windows_failure_result(self):
        with patch('cidaren.token_capture.ctypes') as ctypes:
            ctypes.windll.Wininet.InternetSetOptionW.return_value = 0
            with self.assertRaises(OSError):
                WindowsProxySettings._notify()
            ctypes.windll.Wininet.InternetSetOptionW.return_value = 1
            WindowsProxySettings._notify()


if __name__ == '__main__':
    unittest.main()
