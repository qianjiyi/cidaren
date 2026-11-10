from contextlib import nullcontext, redirect_stdout
from copy import deepcopy
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from cidaren import a, bank_tools, rule_observer, test_runner
from cidaren.bank_store import BankStore, Match
from cidaren.test_protocol import normalize_topic


def context_question():
    return {'topic_mode': 11, 'topic_code': 'fake-code',
            'stem': {'content': 'He is the {principal}.', 'remark': '他是这所学校的校长。'},
            'options': [{'answer_tag': 'A', 'content': 'n. 校长；负责人'},
                        {'answer_tag': 'B', 'content': 'n. 教师'}]}


class RuleObserverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        env = patch.dict(os.environ, {'CIDAREN_DIAGNOSTIC_DIR': self.temp.name})
        env.start()
        self.addCleanup(env.stop)

    def totals(self):
        return rule_observer.rule_report()['versions'][rule_observer.RULE_VERSION]

    def test_rule_requires_shared_explicit_pos_and_one_full_fragment(self):
        topic = context_question()
        self.assertEqual(rule_observer.predict_context(topic), 'A')
        variants = []
        cross_pos = deepcopy(topic)
        cross_pos['options'][1]['content'] = 'vt. 教育'
        variants.append(cross_pos)
        missing_pos = deepcopy(topic)
        missing_pos['options'][1]['content'] = '教师'
        variants.append(missing_pos)
        both_match = deepcopy(topic)
        both_match['options'][1]['content'] = 'n. 学校'
        variants.append(both_match)
        one_character = deepcopy(topic)
        one_character['options'][0]['content'] = 'n. 长'
        variants.append(one_character)
        partial_fragment = deepcopy(topic)
        partial_fragment['options'][0]['content'] = 'n. 学校校长'
        variants.append(partial_fragment)
        for variant in variants:
            with self.subTest(variant=variant):
                self.assertIsNone(rule_observer.predict_context(variant))

    def test_duplicate_text_tags_and_ambiguous_normalization_abstain(self):
        for duplicate in ('text', 'tag', 'normalized_text'):
            topic = context_question()
            if duplicate == 'tag':
                topic['options'][1]['answer_tag'] = 'A'
            elif duplicate == 'text':
                topic['options'][1]['content'] = topic['options'][0]['content']
            else:
                topic['options'][1]['content'] = 'N. 校长;负责人'
            self.assertIsNone(rule_observer.predict_context(topic))

    def test_report_deduplicates_reordered_questions_and_counts_unscored(self):
        topic = context_question()
        rule_observer.record_observation(topic, 'class')
        self.assertEqual(self.totals()['unchecked'], 1)
        moved = deepcopy(topic)
        moved['options'] = [{'answer_tag': 90, 'content': 'n. 教师'},
                            {'answer_tag': 23, 'content': 'n. 校长；负责人'}]
        for _ in range(2):
            rule_observer.record_observation(moved, 'study', confirmed=23)
        totals = self.totals()
        self.assertEqual((totals['observed'], totals['suggested'], totals['checked'], totals['correct'], totals['unchecked']),
                         (1, 1, 1, 1, 0))
        undecided = context_question()
        undecided['stem']['content'] = 'A second {principal}.'
        undecided['options'][1]['content'] = 'vt. 教育'
        rule_observer.record_observation(undecided, 'class', confirmed='A')
        self.assertEqual(self.totals()['without_suggestion'], 1)
        self.assertEqual(self.totals()['checked'], 1)

    def test_concurrent_duplicates_and_conflicting_confirmations(self):
        topic = context_question()
        threads = [threading.Thread(target=rule_observer.record_observation,
                    args=(topic, 'class'), kwargs={'confirmed': 'A'}) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(self.totals()['correct'], 1)
        rule_observer.record_observation(topic, 'class', confirmed='B')
        totals = self.totals()
        self.assertEqual((totals['observed'], totals['checked'], totals['correct'], totals['unchecked'], totals['conflicts']),
                         (1, 0, 0, 1, 1))

    def test_report_separates_rule_versions(self):
        topic = context_question()
        rule_observer.record_observation(topic, 'class')
        with patch.object(rule_observer, 'RULE_VERSION', 'future-version'):
            rule_observer.record_observation(topic, 'class', confirmed='A')
            versions = rule_observer.rule_report()['versions']
        self.assertEqual(versions[rule_observer.RULE_VERSION]['unchecked'], 1)
        self.assertEqual(versions['future-version']['correct'], 1)

    def run_learning(self, source, *, enabled=True, correct=True, hit=False):
        topic = context_question()
        bank = Mock()
        bank.lookup.return_value = Match(answer='B', source='精确题库') if hit else Match()
        bank.is_rejected.return_value = False
        bank.counts.return_value = {'formal': 0, 'cache': 0, 'legacy': 0}
        client = Mock(spec=a.Client)
        client._task_context, client._task_metadata = object(), {'source': source}
        client.task_type = 3 if source == 'study' else 1
        client._active_topic, client._current_code = topic, 'fake-code'
        start = {'code': 1, 'data': topic}
        verify = {'code': 1, 'data': {'topic_code': 'verified', 'answer_result': int(correct), 'over_status': 1}}
        client.start_answer.return_value = client.study_start_answer.return_value = start
        client.verify.return_value = client.study_verify.return_value = verify
        client.submit.return_value = client.study_submit.return_value = {'code': 20001}
        observer = nullcontext() if enabled else patch.object(a, 'record_observation', return_value=False)
        with observer, patch.object(a, '_llm_answer', return_value='B'), patch.object(a, '_sleep'), patch.object(a.random, 'randint', return_value=2500), redirect_stdout(io.StringIO()):
            a._run_quiz(client, 11, 22, source, 'course', 'list', 3, 2, bank)
        return client.method_calls

    def test_observer_preserves_class_and_study_verification_and_submission(self):
        for source in ('class', 'study'):
            before = self.run_learning(source, enabled=False)
            after = self.run_learning(source)
            self.assertEqual(before, after)
            verify_name = 'study_verify' if source == 'study' else 'verify'
            verifies = [call for call in after if call[0] == verify_name]
            self.assertEqual(verifies[0].args, ('fake-code', 'B'))
        totals = self.totals()
        self.assertEqual((totals['observed'], totals['checked'], totals['correct']), (1, 1, 0))

    def test_unscored_results_stay_unchecked_and_bank_hits_are_not_observed(self):
        self.run_learning('class', hit=True)
        self.assertFalse(rule_observer.diagnostic_path().exists())
        self.run_learning('class', correct=False)
        self.assertEqual((self.totals()['checked'], self.totals()['unchecked']), (0, 1))

    def test_diagnostic_write_failure_cannot_change_submission(self):
        before = self.run_learning('class', enabled=False)
        with patch.object(rule_observer.sqlite3, 'connect', side_effect=sqlite3.OperationalError('busy')):
            after = self.run_learning('class')
        self.assertEqual(before, after)

    def test_formal_test_entry_does_not_collect_rule_observations(self):
        topic = normalize_topic(context_question())
        bank, client = Mock(), Mock()
        bank.lookup.return_value = Match()
        bank.is_rejected.return_value = False
        client._active_topic, client._current_code = topic, 'fake-code'
        client._task_context.test_clock.return_value = {'elapsed_ms': 0}
        client.test_start_answer.return_value = {'code': 1, 'data': topic}
        client.verify.return_value = {'code': 1, 'data': {'topic_code': 'verified', 'answer_result': 1, 'over_status': 1}}
        client.submit.return_value = {'code': 20004}
        with patch.object(a, '_llm_answer', return_value='B'), patch.object(test_runner, '_suggest', side_effect=lambda work: (work(), True)[1]):
            test_runner._run(client, 11, 22, bank, a)
        client.submit.assert_called_once()
        self.assertFalse(rule_observer.diagnostic_path().exists())

    def test_report_is_read_only_and_independent_of_wordbank(self):
        target = Path(self.temp.name) / 'nonexistent-bank.sqlite3'
        with redirect_stdout(io.StringIO()) as output, patch.object(BankStore, 'validate', side_effect=AssertionError('wordbank opened')):
            self.assertEqual(bank_tools.main(['--db', str(target), 'rule-report']), 0)
        result = json.loads(output.getvalue())
        self.assertEqual(result['versions'][rule_observer.RULE_VERSION]['observed'], 0)
        self.assertFalse(target.exists())
        self.assertFalse(rule_observer.diagnostic_path().exists())


if __name__ == '__main__':
    unittest.main()
