"""Offline regressions for state-file contention and uncertain submissions."""
import errno
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from cidaren import a, local_files, task_safety
from cidaren.task_safety import SafetyError, SafetyPaused, SafetyStore, account_key


ACCOUNT = account_key({'id': 10001})


class SafetyRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = SafetyStore(self.temp.name)

    def scope(self):
        return self.store.scope(ACCOUNT, 'class', release_id=101)

    def state(self):
        return self.store.inspect(ACCOUNT, 'class', release_id=101)

    def test_inspecting_unstarted_tasks_does_not_create_lock_files(self):
        self.store.path.mkdir(parents=True)
        for release in range(100, 200):
            self.assertFalse(self.store.inspect(ACCOUNT, 'class', release_id=release)['paused'])
        self.assertEqual(list(self.store.path.iterdir()), [])

    def test_separate_tasks_can_read_while_one_record_is_locked(self):
        other = SafetyStore(self.temp.name)
        with self.scope() as context:
            context.begin_round()
            read = threading.Event()
            def inspect_other():
                other.inspect(ACCOUNT, 'class', release_id=102)
                read.set()
            with task_safety._record_lock(context.path):
                worker = threading.Thread(target=inspect_other)
                worker.start()
                independent = read.wait(1)
            worker.join(2)
            self.assertTrue(independent)

    @unittest.skipUnless(os.name == 'nt', 'Windows file sharing behavior')
    def test_short_reader_lock_during_confirmation_does_not_replay_request(self):
        blocked = threading.Event()
        original_replace = os.replace
        readers, workers = [], []

        def replace(source, target):
            try:
                return original_replace(source, target)
            except PermissionError:
                blocked.set()
                raise

        def callback():
            reader = context.path.open('rb')
            readers.append(reader)
            def release_reader():
                if blocked.wait(2):
                    time.sleep(.02)
                reader.close()
            worker = threading.Thread(target=release_reader)
            workers.append(worker)
            worker.start()
            return {'code': 1}

        request = Mock(side_effect=callback)
        with self.scope() as context:
            context.begin_round()
            try:
                with patch.object(task_safety.os, 'replace', side_effect=replace):
                    self.assertEqual(context.execute('VerifyAnswer', {'topic_code': 'fixture'},
                                                     request, lambda response: True), {'code': 1})
            finally:
                for worker in workers:
                    worker.join(3)
                for reader in readers:
                    reader.close()
            self.assertTrue(blocked.is_set(), 'the test must actually hit Windows contention')
            request.assert_called_once()
            self.assertFalse(self.state()['paused'])
            self.assertTrue(context.is_seen('fixture'))

    @unittest.skipUnless(os.name == 'nt', 'Windows file sharing behavior')
    def test_persistent_reader_lock_keeps_pending_record_and_blocks_replay(self):
        readers = []
        def callback():
            reader = context.path.open('rb')
            readers.append(reader)
            return {'code': 1}
        request = Mock(side_effect=callback)
        with self.scope() as context:
            context.begin_round()
            try:
                with self.assertRaisesRegex(SafetyError, '替换状态文件.*winerror='):
                    context.execute('VerifyAnswer', {'topic_code': 'fixture'}, request, lambda value: True)
            finally:
                for reader in readers:
                    reader.close()
            pending = self.state()
            self.assertTrue(pending['pending'])
            with self.assertRaises(SafetyPaused):
                context.execute('VerifyAnswer', {'topic_code': 'fixture'}, request, lambda value: True)
            request.assert_called_once()
            self.assertEqual(self.state()['recovery_id'], pending['recovery_id'])
            self.assertEqual(list(self.store.path.glob('.state-*.tmp')), [])

    def test_disk_error_before_request_preserves_old_record_without_retry(self):
        request = Mock()
        with self.scope() as context:
            context.begin_round()
            previous = context.path.read_bytes()
            failure = OSError(errno.ENOSPC, 'fixture-private-path-and-data')
            with patch.object(task_safety.os, 'replace', side_effect=failure) as replace, \
                    patch.object(local_files.time, 'sleep') as sleep:
                with self.assertRaises(SafetyError) as error:
                    context.execute('VerifyAnswer', {}, request, lambda value: True)
            request.assert_not_called()
            replace.assert_called_once()
            sleep.assert_not_called()
            self.assertIn('errno=28', str(error.exception))
            self.assertNotIn('fixture-private', str(error.exception))
            self.assertEqual(context.path.read_bytes(), previous)
            self.assertEqual(list(self.store.path.glob('.state-*.tmp')), [])

    def test_sync_error_never_replaces_record_or_sends_request(self):
        request = Mock()
        with self.scope() as context:
            context.begin_round()
            previous = context.path.read_bytes()
            with patch.object(task_safety.os, 'fsync', side_effect=OSError(errno.ENOSPC, 'fixture')), \
                    patch.object(task_safety.os, 'replace') as replace:
                with self.assertRaisesRegex(SafetyError, '写入临时文件'):
                    context.execute('VerifyAnswer', {}, request, lambda value: True)
            replace.assert_not_called()
            request.assert_not_called()
            self.assertEqual(context.path.read_bytes(), previous)
            self.assertEqual(list(self.store.path.glob('.state-*.tmp')), [])

    @unittest.skipUnless(os.name == 'nt', 'Windows file sharing behavior')
    def test_read_conflicts_preserve_pending_state_and_fail_closed_if_persistent(self):
        with self.scope() as context:
            context.before_write('VerifyAnswer', 'fixture')
        pending = self.state()
        original_open = Path.open
        failures = [2]
        failure = PermissionError(errno.EACCES, 'fixture-private-file-path')
        failure.winerror = 32
        def read(path, *args, **kwargs):
            if path.suffix == '.json' and failures[0]:
                failures[0] -= 1
                raise failure
            return original_open(path, *args, **kwargs)
        with patch.object(Path, 'open', new=read), patch.object(local_files.time, 'sleep'):
            self.assertEqual(self.state(), pending)
            del failure.winerror
            failures[0] = 2
            self.assertEqual(self.state(), pending)
            failure.winerror = 32
            failures[0] = 100
            with self.assertRaisesRegex(SafetyError, '读取状态文件.*winerror=32') as error:
                self.state()
            self.assertNotIn('fixture-private', str(error.exception))
        self.assertEqual(self.state(), pending)

    @unittest.skipUnless(os.name == 'nt', 'Windows file sharing behavior')
    def test_status_reads_do_not_release_or_acquire_the_active_task_lease(self):
        with self.scope() as context:
            context.begin_round()
            self.assertFalse(self.state()['paused'])
            other = SafetyStore(self.temp.name)
            with self.assertRaisesRegex(SafetyError, '另一进程运行'):
                with other.scope(ACCOUNT, 'class', release_id=101):
                    self.fail('a reader must not release the task lease')

    @unittest.skipUnless(os.name == 'nt', 'Windows file sharing behavior')
    def test_reader_in_another_process_finishes_before_state_is_replaced(self):
        script = '''
from pathlib import Path
import sys, time
from cidaren.task_safety import _state_file_access
path = Path(sys.argv[1])
with _state_file_access(path):
    with path.open('rb') as reader:
        print('locked', flush=True)
        time.sleep(.08)
        assert reader.read()
'''
        with self.scope() as context:
            context.begin_round()
            child = subprocess.Popen([sys.executable, '-B', '-c', script, str(context.path)],
                                     cwd=Path(__file__).resolve().parents[1],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            try:
                self.assertEqual(child.stdout.readline().strip(), 'locked')
                request = Mock(return_value={'code': 1})
                context.execute('VerifyAnswer', {'topic_code': 'fixture'}, request, lambda value: True)
                _, error = child.communicate(timeout=5)
                self.assertEqual(child.returncode, 0, error)
                request.assert_called_once()
                self.assertFalse(self.state()['paused'])
            finally:
                if child.poll() is None:
                    child.kill()
                child.communicate(timeout=5)

    def test_status_polling_during_repeated_submissions_does_not_corrupt_state(self):
        stopped = threading.Event()
        errors, observed = [], []
        def poll():
            try:
                while not stopped.is_set():
                    observed.append(self.state())
                    time.sleep(.001)
            except Exception as exc:
                errors.append(exc)
        def response():
            # Give polling a realistic scheduling opportunity while the
            # simulated remote request is in flight (no real network).
            time.sleep(.005)
            return {'code': 1}
        request = Mock(side_effect=response)
        with self.scope() as context:
            context.begin_round()
            workers = [threading.Thread(target=poll) for _ in range(2)]
            for worker in workers:
                worker.start()
            try:
                for index in range(50):
                    context.execute('VerifyAnswer', {'topic_code': f'fixture-{index}'},
                                    request, lambda value: True)
            finally:
                stopped.set()
                for worker in workers:
                    worker.join(3)
            self.assertFalse(errors)
            self.assertTrue(observed)
            self.assertEqual(request.call_count, 50)
            self.assertFalse(self.state()['paused'])
            self.assertTrue(context.is_seen('fixture-49'))

    def test_invalid_verification_records_field_shape_and_cannot_be_replayed(self):
        private = 'fixture-private-topic-answer-token'
        response = {'code': 1, 'jv': '3_1021', 'msg': private,
                    'data': {'topic_code': private, 'answer_result': 2,
                             'over_status': 1, 'answer_corrects': [private]}}
        request = Mock(return_value=response)
        with self.scope() as context:
            context.begin_round()
            with self.assertRaises(SafetyPaused):
                context.execute('VerifyAnswer', {'topic_code': private}, request,
                                lambda value: a._strict_verification(value['data']))
            state = self.state()
            self.assertTrue(state['pending'])
            self.assertIn('answer_result=integer:2', state['reason'])
            self.assertIn('over_status=integer:1', state['reason'])
            self.assertNotIn(private, context.path.read_text(encoding='utf-8'))
            with self.assertRaises(SafetyPaused):
                context.execute('VerifyAnswer', {}, request, lambda value: True)
            request.assert_called_once()

    def test_diagnostics_distinguish_missing_type_and_value_without_private_text(self):
        cases = [({}, 'answer_result=missing'),
                 ({'answer_result': None}, 'answer_result=null'),
                 ({'answer_result': False}, 'answer_result=boolean'),
                 ({'answer_result': '1'}, 'answer_result=string:1'),
                 ({'answer_result': 2}, 'answer_result=integer:2'),
                 ({'answer_result': 1.0}, 'answer_result=number'),
                 ({'answer_result': 'fixture-secret'}, 'answer_result=string')]
        for fields, expected in cases:
            with self.subTest(fields=fields):
                result = task_safety._response_diagnostic({'code': 1, 'data': fields}, action='VerifyAnswer')
                self.assertIn(expected, result)
                self.assertIn('topic_code=missing', result)
                self.assertNotIn('fixture-secret', result)
        result = task_safety._response_diagnostic({'data': {'topic_code': '  '}}, action='VerifyAnswer')
        self.assertIn('topic_code=string:empty', result)

    def test_unknown_flags_remain_rejected_without_guessing_remote_result(self):
        good = {'topic_code': 'fixture', 'answer_result': 1, 'over_status': 1}
        for field in ('answer_result', 'over_status'):
            for invalid in (None, True, False, '1', 1.0, -1, 2, 3, {}, []):
                with self.subTest(field=field, invalid=invalid):
                    with self.assertRaises(SafetyError):
                        a._strict_verification({**good, field: invalid})
            incomplete = dict(good)
            del incomplete[field]
            with self.assertRaises(SafetyError):
                a._strict_verification(incomplete)
        for result in (0, 1):
            for over in (0, 1):
                data = {**good, 'answer_result': result, 'over_status': over}
                self.assertEqual(a._strict_verification(data), data)


if __name__ == '__main__':
    unittest.main()
