import json
import io
import sqlite3
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import closing, contextmanager, redirect_stdout
from unittest.mock import patch

from cidaren.bank_store import BankError, BankStore, encode_answer, exact_key, prepare_default_store, verification_learning
from cidaren.git_backups import GitBackups
from cidaren.test_protocol import normalize_topic
from cidaren import a, test_runner
from cidaren.bank_store import Match


def question(mode=15, stem='example', options=None, **extra):
    return normalize_topic({'topic_mode': mode, 'topic_code': 'demo', 'stem': {'content': stem},
                            'options': options or [{'answer_tag': 'A', 'content': 'first'},
                                                   {'answer_tag': 'B', 'content': 'second'}], **extra})


class LearningTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.bank = BankStore(Path(self.temp.name) / 'bank.sqlite3')
        self.bank._import_legacy(b'{}')

    def test_confirmed_end_saves_once_while_another_writer_holds_the_wordbank(self):
        for source in ('class', 'study', 'test'):
            for correct in (0, 1):
                with self.subTest(source=source, correct=correct), closing(sqlite3.connect(self.bank.path)) as writer:
                    topic = question(stem=f'{source}-{correct}')
                    client = unittest.mock.Mock(spec=a.Client)
                    client._active_topic, client._current_code = topic, 'demo'
                    client._task_context = unittest.mock.Mock()
                    client._task_context.test_clock.return_value = {'elapsed_ms': 0}
                    client._task_metadata = {'source': source}
                    client.task_type = {'class': 1, 'study': 3, 'test': 2}[source]
                    start = {'code': 1, 'data': topic}
                    client.start_answer.return_value = client.study_start_answer.return_value = client.test_start_answer.return_value = start
                    verify = client.study_verify if source == 'study' else client.verify
                    save = client.study_submit if source == 'study' else client.submit
                    def confirm(*args):
                        writer.execute('BEGIN IMMEDIATE')
                        return {'code': 1, 'data': {'topic_code': 'next', 'answer_result': correct, 'over_status': 1}}
                    verify.side_effect = confirm
                    save.return_value = {'code': 20004 if source == 'test' else 20001}
                    started = time.monotonic()
                    with redirect_stdout(io.StringIO()) as output, patch.object(a, '_select_answer', return_value=('A', 'rule')), patch.object(test_runner, '_select', return_value=('A', 'rule')):
                        if source == 'test':
                            test_runner._run(client, 11, 22, self.bank, a)
                        else:
                            a._run_quiz(client, 11, 22, source, 'course', 'list', client.task_type, 2, self.bank)
                    self.assertLess(time.monotonic() - started, 1.5)
                    self.assertEqual(output.getvalue().count('[词库漏记]'), 1)
                    verify.assert_called_once()
                    save.assert_called_once()
                    self.assertTrue(writer.in_transaction)
                    writer.rollback()
                    self.assertIsNone(self.bank.lookup(topic).answer)
                    self.assertFalse(self.bank.is_rejected(topic, 'A'))

    def test_short_write_lock_can_clear_within_the_learning_budget(self):
        topic = question()
        with closing(sqlite3.connect(self.bank.path, check_same_thread=False)) as writer:
            writer.execute('BEGIN IMMEDIATE')
            release = threading.Timer(.04, writer.rollback)
            release.start()
            try:
                with verification_learning(True):
                    self.bank.record(topic, 'A', 'rule', 'confirmed')
            finally:
                release.join()
        self.assertEqual(self.bank.lookup(topic).answer, 'A')

    def test_busy_commit_rolls_back_and_other_database_errors_still_surface(self):
        with closing(sqlite3.connect(self.bank.path)) as reader:
            reader.execute('BEGIN')
            reader.execute('SELECT * FROM metadata').fetchall()
            with redirect_stdout(io.StringIO()) as output, verification_learning(True):
                self.bank.record(question(), 'A', 'rule', 'confirmed')
            self.assertIn('[词库漏记]', output.getvalue())
        self.assertEqual(self.bank.counts()['formal'], 0)
        with self.assertRaises(BankError), verification_learning(True), self.bank.transaction() as con:
            con.execute('SELECT * FROM nonexistent_table')
        with self.bank.connection() as normal:
            self.assertEqual(normal.execute('PRAGMA busy_timeout').fetchone()[0], 10000)

    def test_full_startup_checks_indexes_and_database_once(self):
        with patch('cidaren.bank_store.BankStore', return_value=self.bank), patch.object(self.bank, 'ensure_indexes', wraps=self.bank.ensure_indexes) as indexes, patch.object(self.bank, 'validate', wraps=self.bank.validate) as validate, patch.object(self.bank, 'status') as status:
            self.assertIs(prepare_default_store(), self.bank)
            indexes.assert_called_once()
            validate.assert_called_once()
            status.assert_not_called()

    def test_pending_never_promotes_but_current_confirmation_does(self):
        topic = question()
        self.bank.record(topic, 'A', 'LLM')
        self.assertEqual(self.bank.counts()['formal'], 0)
        self.bank.record(topic, 'A', 'LLM', 'confirmed')
        self.assertEqual(self.bank.counts()['formal'], 1)
        self.bank.record(topic, 'A', 'LLM')
        self.assertEqual(self.bank.counts()['formal'], 1)
        self.assertEqual(self.bank.auto_promote()['counts'], {'pending': 1})

    def test_confirmation_reuses_reordered_options(self):
        topic = question()
        self.bank.record(topic, 'A', 'LLM', 'confirmed')
        moved = question(options=[{'answer_tag': 90, 'content': 'second'}, {'answer_tag': 23, 'content': 'first'}])
        self.assertEqual(self.bank.lookup(moved).answer, 23)

    def test_conflicting_late_confirmation_blocks_old_formal_in_both_orders(self):
        for order in [('A', 'B'), ('B', 'A')]:
            topic = question(stem=str(order))
            for tag in order:
                self.bank.record(topic, tag, 'LLM', 'confirmed')
            self.assertIsNone(self.bank.lookup(topic).answer)
            self.assertIn('conflict', self.bank.auto_promote()['counts'])

    def test_ambiguous_new_answer_skips_learning_and_old_record_remains_readable(self):
        topic = question(options=[{'answer_tag': 'A', 'content': 'same'}, {'answer_tag': 'B', 'content': 'same'}])
        self.assertIsNone(self.bank.record(topic, 'A', 'LLM', 'confirmed'))
        with self.bank.transaction() as con:
            self.bank._insert(con, topic, encode_answer(topic, 'A'), 'A', 'cache', 'confirmed', 'old-version')
        self.bank.validate()
        self.assertIsNone(self.bank.lookup(topic).answer)
        self.assertEqual(self.bank.auto_promote()['counts'], {'ambiguous': 1})
        self.assertEqual(self.bank.preview()[0]['auto_status'], 'ambiguous')

    def test_other_corruption_still_fails(self):
        topic = question()
        with self.bank.transaction() as con:
            self.bank._insert(con, topic, {'kind': 'choice', 'text': 'absent'}, 'A', 'cache', 'confirmed', 'broken')
        with self.assertRaises(BankError):
            self.bank.validate()
        with self.assertRaises(BankError):
            self.bank.lookup(topic)

    def test_complete_multiple_needs_independent_confirmation(self):
        topic = question(31, answer_num=2)
        self.bank.record(topic, ['A'], 'rule', 'confirmed', detail={'fully_verified': True})
        self.bank.record(topic, ['A', 'B'], 'rule', 'confirmed')
        self.assertEqual(self.bank.counts()['formal'], 0)
        self.bank.record(topic, ['A', 'B'], 'rule', 'confirmed', detail={'fully_verified': True})
        self.assertEqual(self.bank.counts()['formal'], 1)

    def test_rejected_relation_stays_disabled_after_confirmation(self):
        topic = question()
        self.bank.reject(topic, 'A')
        self.bank.record(topic, 'A', 'LLM', 'confirmed')
        self.assertTrue(self.bank.is_rejected(topic, 'A'))
        self.assertIsNone(self.bank.lookup(topic).answer)
        self.assertEqual(self.bank.auto_promote()['counts'], {'rejected': 1})

    def test_official_definitions_promote_as_group_and_keep_both_meanings(self):
        topic = {'topic_mode': 0, 'stem': {'content': 'word'}, 'options': [
            {'answer_tag': 0, 'content': 'first'}, {'answer_tag': 1, 'content': 'second'}]}
        self.assertEqual(len(self.bank.record_definitions(topic)), 2)
        self.assertEqual(self.bank.counts()['formal'], 2)
        self.assertIsNone(self.bank.lookup(question(stem='word')).answer)
        self.assertEqual(self.bank.lookup(question(stem='word', options=[
            {'answer_tag': 5, 'content': 'first'}, {'answer_tag': 6, 'content': 'unrelated'}])).answer, 5)

    def test_old_official_group_with_one_rejection_stays_together(self):
        topic = {'topic_mode': 0, 'stem': {'content': 'word'}, 'options': [
            {'answer_tag': 0, 'content': 'first'}, {'answer_tag': 1, 'content': 'second'}]}
        with self.bank.transaction() as con:
            for index in range(2):
                rid = self.bank._insert(con, topic, encode_answer(topic, index), index, 'cache', 'official', 'official_definitions')
                con.execute('INSERT INTO observations(record_id,exact_key,outcome,detail_json,created_at) VALUES(?,?,?,?,?)',
                            (rid, exact_key(topic), 'official', '{}', 'old'))
        self.bank.reject(topic, 0)
        self.assertEqual(self.bank.auto_promote(apply=True)['promoted'], 0)
        self.assertEqual(self.bank.counts()['cache'], 2)

    def test_backfill_snapshot_idempotence_and_observations(self):
        topic = question()
        with self.bank.transaction() as con:
            rid = self.bank._insert(con, topic, encode_answer(topic, 'A'), 'A', 'cache', 'confirmed', 'old')
            con.execute('INSERT INTO observations(record_id,exact_key,outcome,detail_json,created_at) VALUES(?,?,?,?,?)',
                        (rid, exact_key(topic), 'confirmed', '{}', 'old'))
        dry = self.bank.auto_promote()
        self.assertEqual(dry['eligible'], 1)
        self.assertEqual(self.bank.counts()['formal'], 0)
        applied = self.bank.auto_promote(apply=True)
        self.assertEqual(applied['promoted'], 1)
        previous = BankStore(applied['backup'])
        self.assertEqual(previous.counts()['formal'], 0)
        self.assertEqual(self.bank.auto_promote(apply=True)['promoted'], 0)
        with self.bank.connection() as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM observations WHERE record_id=?', (rid,)).fetchone()[0], 1)

    def test_concurrent_confirmation_deduplicates_and_keeps_observations(self):
        topic, errors = question(), []
        def record():
            try:
                self.bank.record(topic, 'A', 'LLM', 'confirmed')
            except Exception as exc:
                errors.append(exc)
        threads = [threading.Thread(target=record) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.bank.counts()['formal'], 1)
        with self.bank.connection() as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM observations').fetchone()[0], 4)

    def test_readiness_avoids_full_scan_and_preview_pages(self):
        for i in range(5):
            self.bank.record(question(stem=str(i)), 'A', 'LLM')
        self.assertEqual([r['id'] for r in self.bank.preview(limit=2, offset=2)], [3, 4])
        with patch.dict('os.environ', {'CIDAREN_BANK_DB': str(self.bank.path)}), patch.object(BankStore, 'validate', side_effect=AssertionError('full scan')):
            prepare_default_store(full=False)

    def test_json_versions_and_sqlite_restore_keep_verified_answers(self):
        topic = question()
        self.bank.record(topic, 'A', 'LLM', 'confirmed')
        exported = Path(self.temp.name) / 'export.json'
        self.bank.export(exported)
        for version in (1, 2):
            payload = json.loads(exported.read_text(encoding='utf-8'))
            payload['version'] = version
            if version == 1:
                payload.pop('sequences')
            source = Path(self.temp.name) / f'v{version}.json'
            source.write_text(json.dumps(payload), encoding='utf-8')
            target = Path(self.temp.name) / f'v{version}.sqlite3'
            BankStore._restore_json(source, target)
            restored = BankStore(target)
            restored.validate()
            self.assertEqual(restored.lookup(topic).answer, 'A')
        # Exercise the public restore path with an entirely offline backup backend.
        backend = unittest.mock.Mock()
        backend.publish.return_value = {'reference': 'offline-test'}
        restored = BankStore(Path(self.temp.name) / 'restored.sqlite3', backup_backend=backend)
        with patch('cidaren.bank_store.socket.socket') as socket:
            socket.return_value.__enter__.return_value.connect_ex.return_value = 1
            restored.restore(target)
        self.assertEqual(restored.lookup(topic).answer, 'A')

    def test_incomplete_rule_multiple_falls_back_to_model(self):
        topic = question(31, answer_num=2)
        quiz = unittest.mock.Mock()
        quiz._match_answer.return_value = ['A']
        quiz._llm_answer.return_value = ['A', 'B']
        bank = unittest.mock.Mock()
        bank.lookup.return_value = Match()
        bank.is_rejected.return_value = False
        with patch.object(test_runner, '_suggest', side_effect=lambda work: (work(), True)[1]):
            answer, source = test_runner._select(bank, topic, test_runner.time.monotonic() + 2, quiz)
        self.assertEqual((answer, source), (['A', 'B'], 'LLM'))

    def test_ambiguous_answer_still_completes_test_submission(self):
        topic = question(options=[{'answer_tag': 'A', 'content': 'same'}, {'answer_tag': 'B', 'content': 'same'}])
        client = unittest.mock.Mock()
        client._active_topic, client._current_code = topic, 'demo'
        client._task_context.test_clock.return_value = {'elapsed_ms': 0}
        client.test_start_answer.return_value = {'code': 1, 'data': topic}
        client.verify.return_value = {'code': 1, 'data': {'topic_code': 'next-code', 'answer_result': 1, 'over_status': 1}}
        client.submit.return_value = {'code': 20004}
        with patch.object(test_runner, '_select', return_value=('A', 'rule')):
            test_runner._run(client, 11, 22, self.bank, a)
        client.submit.assert_called_once()
        self.assertEqual(self.bank.counts()['cache'], 0)

    def test_multiple_same_text_options_can_submit_but_cannot_be_learned(self):
        topic = question(31, answer_num=2, options=[{'answer_tag': 'A', 'content': 'same'}, {'answer_tag': 'B', 'content': 'same'}])
        self.assertEqual(test_runner._candidate(topic, ['A', 'B']), ['A', 'B'])
        client = unittest.mock.Mock()
        client._active_topic, client._current_code = topic, 'demo'
        client._task_context.test_clock.return_value = {'elapsed_ms': 0}
        client.test_start_answer.return_value = {'code': 1, 'data': topic}
        client.verify.side_effect = [
            {'code': 1, 'data': {'topic_code': 'v1', 'answer_result': 1, 'over_status': 0, 'clean_status': 2}},
            {'code': 1, 'data': {'topic_code': 'v2', 'answer_result': 1, 'over_status': 1, 'clean_status': 2}}]
        client.submit.return_value = {'code': 20004}
        with patch.object(test_runner, '_select', return_value=(['A', 'B'], 'rule')):
            test_runner._run(client, 11, 22, self.bank, a)
        client.submit.assert_called_once()
        self.assertEqual(self.bank.counts()['cache'], 0)

    def test_unproven_and_conflicting_old_candidates_do_not_partially_promote(self):
        topic = question()
        with self.bank.transaction() as con:
            for tag in ('A', 'B'):
                rid = self.bank._insert(con, topic, encode_answer(topic, tag), tag, 'cache', 'confirmed', 'old')
                con.execute('INSERT INTO observations(record_id,exact_key,outcome,detail_json,created_at) VALUES(?,?,?,?,?)',
                            (rid, exact_key(topic), 'confirmed', '{}', 'old'))
            other = question(stem='missing-evidence')
            self.bank._insert(con, other, encode_answer(other, 'A'), 'A', 'cache', 'confirmed', 'old')
        self.assertEqual(self.bank.auto_promote(apply=True)['counts'], {'conflict': 2, 'missing_evidence': 1})
        self.assertEqual(self.bank.counts()['formal'], 0)

    def test_snapshot_failure_rolls_back_and_retains_cache(self):
        topic = question()
        with self.bank.transaction() as con:
            rid = self.bank._insert(con, topic, encode_answer(topic, 'A'), 'A', 'cache', 'confirmed', 'old')
            con.execute('INSERT INTO observations(record_id,exact_key,outcome,detail_json,created_at) VALUES(?,?,?,?,?)',
                        (rid, exact_key(topic), 'confirmed', '{}', 'old'))
        with patch.object(self.bank, '_local_snapshot', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.bank.auto_promote(apply=True)
        self.assertEqual(self.bank.counts()['formal'], 0)
        self.assertEqual(self.bank.counts()['cache'], 1)

    def test_lookup_requires_evidence_in_both_directions(self):
        topic = question(stem='planet')
        with self.bank.transaction() as con:
            rid = self.bank._insert(con, topic, encode_answer(topic, 'A'), 'A', 'cache', 'confirmed', 'old')
            self.bank._index(con, rid)
        self.assertEqual(self.bank.preview()[0]['auto_status'], 'missing_evidence')
        self.assertIsNone(self.bank.lookup(topic).answer)
        reverse = question(17, stem='first', options=[{'answer_tag': 10, 'content': 'planet'}])
        self.assertIsNone(self.bank.lookup(reverse).answer)
        self.bank.record(topic, 'B', 'server', 'confirmed')
        self.assertEqual(self.bank.lookup(topic).answer, 'B')

    def test_conflicting_origin_cannot_recommend_reverse_or_fall_back_to_history(self):
        topic = question(stem='planet')
        for tag in ('A', 'B'):
            self.bank.record(topic, tag, 'server', 'confirmed')
        reverse = question(17, stem='second', options=[{'answer_tag': 10, 'content': 'planet'}])
        with self.bank.transaction() as con:
            rid = self.bank._insert(con, reverse, encode_answer(reverse, 10), 10, 'historical', 'legacy', 'old')
            self.bank._index(con, rid)
        hit = self.bank.lookup(reverse)
        self.assertIsNone(hit.answer)
        self.assertIn('冲突', hit.reason)

    def test_incomplete_official_group_is_not_recommended(self):
        topic = {'topic_mode': 0, 'stem': {'content': 'planet'}, 'options': [
            {'answer_tag': 0, 'content': 'first'}, {'answer_tag': 1, 'content': 'second'}]}
        with self.bank.transaction() as con:
            rid = self.bank._insert(con, topic, encode_answer(topic, 0), 0, 'cache', 'official', 'official_definitions')
            con.execute('INSERT INTO observations(record_id,exact_key,outcome,detail_json,created_at) VALUES(?,?,?,?,?)',
                        (rid, exact_key(topic), 'official', '{}', 'old'))
            self.bank._index(con, rid)
        self.assertEqual(self.bank.preview()[0]['auto_status'], 'incomplete_group')
        current = question(stem='planet', options=[{'answer_tag': 5, 'content': 'first'}])
        self.assertIsNone(self.bank.lookup(current).answer)

    def test_case_variant_word_options_complete_submission_without_learning(self):
        topic = question(32, stem='{}', options=[{'answer_tag': 0, 'content': 'US'}, {'answer_tag': 1, 'content': 'us'}])
        client = unittest.mock.Mock()
        client._active_topic, client._current_code = topic, 'demo'
        client._task_context.test_clock.return_value = {'elapsed_ms': 0}
        client.test_start_answer.return_value = {'code': 1, 'data': topic}
        client.verify.return_value = {'code': 1, 'data': {'topic_code': 'end', 'answer_result': 1, 'over_status': 1}}
        client.submit.return_value = {'code': 20004}
        with patch.object(test_runner, '_select', return_value=('US', 'rule')):
            test_runner._run(client, 11, 22, self.bank, a)
        client.submit.assert_called_once()
        self.assertEqual(self.bank.counts()['formal'], 0)
        self.assertEqual(self.bank.counts()['cache'], 0)
        with self.bank.transaction() as con:
            self.bank._insert(con, topic, encode_answer(topic, 'US'), 'US', 'cache', 'confirmed', 'old')
        self.bank.validate()
        self.assertEqual(self.bank.preview()[0]['auto_status'], 'ambiguous')

    def test_guess_excludes_rejected_answers_and_stops_when_exhausted(self):
        topic = question()
        self.bank.reject(topic, 'A')
        with patch.object(a, '_match_answer', return_value=None), patch.object(a, '_llm_answer', return_value=None):
            self.assertEqual(a._select_answer(self.bank, topic, {})[0], 'B')
            self.bank.reject(topic, 'B')
            self.assertIsNone(a._select_answer(self.bank, topic, {})[0])

    def test_learning_records_each_actual_failed_correction(self):
        topic = {'topic_mode': 15, 'topic_code': 'demo', 'stem': {'content': 'example'},
                 'options': [{'answer_tag': tag, 'content': tag} for tag in 'ABC']}
        client = unittest.mock.Mock(spec=a.Client)
        client._task_context, client._task_metadata = object(), {'source': 'class'}
        client._current_code, client.task_type = 'demo', 1
        client.verify.side_effect = [
            {'code': 1, 'data': {'topic_code': 'v1', 'answer_result': 0, 'over_status': 0, 'answer_corrects': ['B']}},
            {'code': 1, 'data': {'topic_code': 'v2', 'answer_result': 0, 'over_status': 0, 'answer_corrects': ['C']}},
            {'code': 1, 'data': {'topic_code': 'v3', 'answer_result': 1, 'over_status': 1}}]
        with patch.object(a, '_select_answer', return_value=('A', 'rule')), patch.object(a, '_sleep'):
            self.assertTrue(a._verify_question(client, topic, 'class', self.bank, {})[0])
        self.assertTrue(self.bank.is_rejected(topic, 'A'))
        self.assertTrue(self.bank.is_rejected(topic, 'B'))
        self.assertFalse(self.bank.is_rejected(topic, 'C'))
        self.assertEqual(self.bank.lookup(topic).answer, 'C')

    def test_learning_multiple_needs_complete_candidates_and_final_selection(self):
        topic = {'topic_mode': 31, 'topic_code': 'demo', 'answer_num': 2,
                 'stem': {'content': 'word', 'remark': [{'relation': 'first'}]},
                 'options': [{'answer_tag': 'A', 'content': 'first'}, {'answer_tag': 'B', 'content': 'second'}]}
        with patch.object(a, '_match_answer', return_value=['A']), patch.object(a, '_llm_answer', return_value=['A', 'B']):
            self.assertEqual(a._select_answer(self.bank, topic, {}), (['A', 'B'], 'LLM'))
        client = unittest.mock.Mock(spec=a.Client)
        client._task_context, client._task_metadata = object(), {'source': 'class'}
        client._current_code, client.task_type = 'demo', 1
        client.verify.side_effect = [
            {'code': 1, 'data': {'topic_code': 'v1', 'answer_result': 1, 'over_status': 0, 'clean_status': 2}},
            {'code': 1, 'data': {'topic_code': 'v2', 'answer_result': 1, 'over_status': 1, 'clean_status': 0}}]
        with patch.object(a, '_select_answer', return_value=(['A', 'B'], 'rule')), patch.object(a, '_sleep'):
            self.assertTrue(a._verify_question(client, topic, 'class', self.bank, {})[0])
        self.assertEqual(self.bank.counts()['formal'], 0)
        self.assertIsNone(self.bank.lookup(topic).answer)

    def test_optimize_upgrades_legacy_indexes_and_dry_run_is_read_only(self):
        with self.bank.connection() as con:
            for name in ('record_semantic', 'observation_record', 'record_stage'):
                con.execute(f'DROP INDEX {name}')
        before = self.bank.path.read_bytes()
        self.bank.auto_promote()
        self.assertEqual(self.bank.path.read_bytes(), before)
        self.bank.optimize()
        with self.bank.connection() as con:
            indexes = {r['name'] for r in con.execute('PRAGMA index_list(records)')}
        self.assertTrue({'record_semantic', 'record_stage'} <= indexes)
        self.assertEqual(self.bank.counts()['formal'], 0)

    def test_official_group_review_reuses_evidence_queries(self):
        topic = {'topic_mode': 0, 'stem': {'content': 'word'}, 'options': [
            {'answer_tag': i, 'content': meaning} for i, meaning in enumerate(['first', 'second', 'third'])]}
        self.bank.record_definitions(topic)
        statements = []
        original = self.bank.connection
        @contextmanager
        def traced(*args, **kwargs):
            with original(*args, **kwargs) as con:
                con.set_trace_callback(statements.append)
                yield con
        with patch.object(self.bank, 'connection', traced):
            self.bank.record_definitions(topic)
        self.assertEqual(self.bank.counts()['formal'], 3)
        with self.bank.connection() as con:
            self.assertEqual(con.execute('SELECT COUNT(*) FROM observations').fetchone()[0], 6)
        self.assertLess(sum('SELECT' in sql.upper() for sql in statements), 40)

    def test_evidence_stream_skips_wrong_scope_and_invalid_details(self):
        topic = question(31, answer_num=2)
        with self.bank.transaction() as con:
            rid = self.bank._insert(con, topic, encode_answer(topic, ['A', 'B']), ['A', 'B'], 'cache', 'confirmed', 'old')
            for detail in ('null', '[]', '{}', '{"fully_verified":1}', '{"fully_verified":"true"}', '{"fully_verified":false}'):
                con.execute('INSERT INTO observations(record_id,exact_key,outcome,detail_json,created_at) VALUES(?,?,?,?,?)',
                            (rid, exact_key(topic), 'confirmed', detail, 'old'))
            for key, outcome in [('wrong-key', 'confirmed'), (exact_key(topic), 'pending')]:
                con.execute('INSERT INTO observations(record_id,exact_key,outcome,detail_json,created_at) VALUES(?,?,?,?,?)',
                            (rid, key, outcome, '{"fully_verified":true}', 'old'))
        self.assertIsNone(self.bank.lookup(topic).answer)
        with self.bank.transaction() as con:
            con.execute('INSERT INTO observations(record_id,exact_key,outcome,detail_json,created_at) VALUES(?,?,?,?,?)',
                        (rid, exact_key(topic), 'confirmed', '{"fully_verified":true}', 'new'))
        self.assertEqual(self.bank.lookup(topic).answer, ['A', 'B'])

    def test_evidence_stream_stops_after_first_qualifying_observation(self):
        topic = question()
        with self.bank.transaction() as con:
            rid = self.bank._insert(con, topic, encode_answer(topic, 'A'), 'A', 'cache', 'confirmed', 'old')
            details = ['[]', '{}'] + ['{}'] * 1000
            con.executemany('INSERT INTO observations(record_id,exact_key,outcome,detail_json,created_at) VALUES(?,?,?,?,?)',
                            [(rid, exact_key(topic), 'confirmed', detail, 'old') for detail in details])
        reads = 0
        original = self.bank.connection
        def count_reads(cursor, row):
            nonlocal reads
            if len(cursor.description) == 1 and cursor.description[0][0] == 'detail_json':
                reads += 1
            return sqlite3.Row(cursor, row)
        @contextmanager
        def counted(*args, **kwargs):
            with original(*args, **kwargs) as con:
                con.row_factory = count_reads
                yield con
        with patch.object(self.bank, 'connection', counted):
            self.assertEqual(self.bank.lookup(topic).answer, 'A')
        self.assertEqual(reads, 2)


class BackupTests(unittest.TestCase):
    def test_only_tracked_sources_are_collected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'cidaren').mkdir()
            (root / 'cidaren' / 'bank_store.py').write_text('# source', encoding='utf-8')
            for name in ['credentials.json', 'id_rsa', 'notes.txt']:
                (root / name).write_text('private-test-value', encoding='utf-8')
            def git(*args):
                subprocess.run(['git', *args], cwd=root, check=True, capture_output=True)
            git('init')
            git('remote', 'add', 'origin', 'https://example.invalid/repo.git')
            git('add', 'cidaren/bank_store.py')
            self.assertEqual(set(GitBackups(root)._source_files()), {'cidaren/bank_store.py'})


if __name__ == '__main__':
    unittest.main()
