"""Local evaluation of context rules against server-confirmed learning answers."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3

try:
    from .bank_store import BankError, encode_answer, norm, normalized, scope_key
except ImportError:  # direct script entry point
    from bank_store import BankError, encode_answer, norm, normalized, scope_key


RULE_VERSION = 'context-pos-v1'
_PART_OF_SPEECH = re.compile(r'^(n|v|vt|vi|a|adj|ad|adv|pron|prep|conj|num|art|int|aux)\.\s*(.+)$')


def predict_context(topic):
    """Suggest a tag only when every option has the same explicit part of speech."""
    if topic.get('topic_mode') != 11 or topic.get('test_protocol_version'):
        return None
    remark = (topic.get('stem') or {}).get('remark')
    options = topic.get('options') or []
    if not isinstance(remark, str) or not remark.strip() or not options:
        return None
    texts, tags, meanings, parts_of_speech = set(), set(), [], set()
    for option in options:
        tag = option.get('answer_tag')
        if type(tag) not in {str, int} or isinstance(tag, str) and not tag.strip():
            return None
        text = norm(option.get('content'))
        match = _PART_OF_SPEECH.fullmatch(text)
        if match is None or text in texts or str(tag) in tags:
            return None
        texts.add(text)
        tags.add(str(tag))
        parts_of_speech.add(match[1])
        fragments = re.split(r'[;,、]', match[2])
        if any(re.fullmatch(r'[\u4e00-\u9fff]{2,}', fragment.strip())
               and fragment.strip() in remark for fragment in fragments):
            meanings.append(tag)
    if len(parts_of_speech) != 1 or len(meanings) != 1:
        return None
    return meanings[0]


def diagnostic_path():
    folder = Path(os.environ.get('CIDAREN_DIAGNOSTIC_DIR') or
                  Path(__file__).resolve().parents[1] / 'data' / 'diagnostics')
    return folder / 'rule-observations.sqlite3'


def _answer_hash(topic, answer):
    encoded = normalized(encode_answer(topic, answer))
    raw = json.dumps(encoded, ensure_ascii=False, sort_keys=True).encode('utf-8')
    return hashlib.sha256(raw).hexdigest()


def record_observation(topic, task_kind, *, confirmed=None, timeout=.1):
    """Best-effort diagnostics must never interrupt a learning submission."""
    if task_kind not in {'class', 'study'} or topic.get('topic_mode') != 11 or topic.get('test_protocol_version'):
        return False
    try:
        prediction = predict_context(topic)
        predicted_hash = _answer_hash(topic, prediction) if prediction is not None else None
        confirmed_hash = _answer_hash(topic, confirmed) if confirmed is not None else None
        question = scope_key(topic)
        path = diagnostic_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # A scored observation runs between final verification and progress save.
        with closing(sqlite3.connect(path, timeout=timeout)) as con:
            con.execute('PRAGMA foreign_keys=ON')
            con.executescript('''
                CREATE TABLE IF NOT EXISTS observations (
                    version TEXT NOT NULL, question_key TEXT NOT NULL, prediction TEXT,
                    updated_at TEXT NOT NULL, PRIMARY KEY(version,question_key));
                CREATE TABLE IF NOT EXISTS confirmations (
                    version TEXT NOT NULL, question_key TEXT NOT NULL, answer_hash TEXT NOT NULL,
                    PRIMARY KEY(version,question_key,answer_hash),
                    FOREIGN KEY(version,question_key) REFERENCES observations(version,question_key));
            ''')
            with con:
                con.execute('''INSERT INTO observations VALUES(?,?,?,?)
                    ON CONFLICT(version,question_key) DO UPDATE SET updated_at=excluded.updated_at''',
                    (RULE_VERSION, question, predicted_hash, datetime.now(timezone.utc).isoformat()))
                if confirmed_hash is not None:
                    con.execute('INSERT OR IGNORE INTO confirmations VALUES(?,?,?)',
                                (RULE_VERSION, question, confirmed_hash))
        return True
    except (BankError, OSError, sqlite3.Error, ValueError, TypeError, KeyError):
        print('[规则观察] 本地诊断未能写入')
        return False


def rule_report():
    path = diagnostic_path().resolve()
    versions = {RULE_VERSION: dict(observed=0, suggested=0, checked=0, correct=0, unchecked=0,
                                   without_suggestion=0, conflicts=0)}
    if path.is_file():
        try:
            with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as con:
                rows = con.execute('''SELECT o.version,o.prediction,COUNT(c.answer_hash),MIN(c.answer_hash)
                    FROM observations o LEFT JOIN confirmations c
                    ON c.version=o.version AND c.question_key=o.question_key
                    GROUP BY o.version,o.question_key''')
                for version, prediction, count, answer in rows:
                    totals = versions.setdefault(version, dict.fromkeys(versions[RULE_VERSION], 0))
                    totals['observed'] += 1
                    if prediction is None:
                        totals['without_suggestion'] += 1
                        continue
                    totals['suggested'] += 1
                    if count == 1:
                        totals['checked'] += 1
                        totals['correct'] += prediction == answer
                    else:
                        totals['unchecked'] += 1
                        totals['conflicts'] += count > 1
        except sqlite3.Error as exc:
            raise OSError('规则诊断文件无法读取，请核对本地诊断目录') from exc
    return {'path': str(path), 'versions': versions,
            'note': 'checked/correct 仅统计有建议且得到唯一服务器判对答案的题；冲突计入 unchecked。'}
