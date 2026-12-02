import errno
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cidaren.bank_store import BankError, BankStore


class MigrationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.bank = BankStore(root / 'data' / 'lexicon.sqlite3')
        self.backups = self.bank.path.parent / 'local_backups'
        self.source = root / 'bank.json'
        self.raw = '\ufeff{\r\n  "15::示例::first|second": {"ans": 0}\r\n}\r\n'.encode('utf-8')
        self.source.write_bytes(self.raw)
        self.enterContext(patch.object(BankStore, '_backend', side_effect=AssertionError('unexpected Git operation')))
        self.enterContext(patch('cidaren.bank_store.socket.socket.connect_ex', return_value=errno.ECONNREFUSED))

    def test_migration_preserves_source_bytes_and_existing_install_skips_backup(self):
        first = self.bank.migrate(self.source)
        self.assertFalse(first['already_migrated'])
        self.assertEqual(first['legacy_candidates'], 1)
        digest = hashlib.sha256(self.raw).hexdigest()
        saved = Path(first['backup']['reference'])
        self.assertEqual(saved, self.backups / f'before-migration-{digest}.json')
        self.assertEqual(saved.read_bytes(), self.raw)
        self.assertEqual(first['migration']['sha256'], digest)
        self.assertEqual(first['backup']['sha256'], digest)

        self.source.unlink()
        with patch.object(self.bank, '_save_migration_source', side_effect=AssertionError('backup repeated')):
            self.assertTrue(self.bank.migrate(self.source)['already_migrated'])
        self.assertEqual(list(self.backups.iterdir()), [saved])
        self.bank.validate()

    def test_backup_write_failure_precedes_import_and_retry_succeeds(self):
        with patch('cidaren.bank_store.os.replace', side_effect=OSError(errno.ENOSPC, 'disk full')):
            with self.assertRaisesRegex(BankError, '本地备份'):
                self.bank.migrate(self.source)
        self.assertFalse(self.bank.path.exists())
        self.assertEqual(self.source.read_bytes(), self.raw)
        self.assertEqual(list(self.backups.iterdir()), [])
        self.assertEqual(self.bank.migrate(self.source)['legacy'], 1)

    def test_failed_import_leaves_one_complete_backup_for_the_retry(self):
        with patch.object(self.bank, '_index', side_effect=BankError('interrupted import')):
            with self.assertRaisesRegex(BankError, 'interrupted import'):
                self.bank.migrate(self.source)
        saved, = self.backups.glob('*.json')
        self.assertEqual(saved.read_bytes(), self.raw)
        with self.bank.connection() as con:
            self.assertIsNone(con.execute("SELECT value FROM metadata WHERE key='migration'").fetchone())
        retry = self.bank.migrate(self.source)
        self.assertEqual(retry['legacy'], 1)
        self.assertEqual(list(self.backups.iterdir()), [saved])
        self.assertEqual(retry['backup']['reference'], str(saved))

    def test_restore_migration_backup_locally_and_keep_the_previous_database(self):
        backup = self.bank.migrate(self.source)['backup']
        self.source.unlink()
        with self.bank.transaction() as con:
            con.execute("INSERT INTO metadata VALUES('after_migration', 'fixture')")

        previous = BankStore(self.bank.restore(backup)['previous_backup']['reference'])
        previous.validate()
        self.assertEqual(previous.path.parent, self.backups)
        with previous.connection() as con:
            self.assertEqual(con.execute("SELECT value FROM metadata WHERE key='after_migration'").fetchone()[0],
                             'fixture')
        self.bank.validate()
        self.assertEqual(self.bank.counts()['legacy'], 1)
        with self.bank.connection() as con:
            self.assertIsNone(con.execute("SELECT value FROM metadata WHERE key='after_migration'").fetchone())

    def test_damaged_migration_backup_does_not_replace_existing_database(self):
        saved = Path(self.bank.migrate(self.source)['backup']['reference'])
        saved.write_bytes(b'{}')
        with self.assertRaisesRegex(BankError, '校验失败'):
            self.bank.restore(saved)
        self.assertEqual(self.bank.counts()['legacy'], 1)
        self.assertEqual(list(self.backups.iterdir()), [saved])


if __name__ == '__main__':
    unittest.main()
