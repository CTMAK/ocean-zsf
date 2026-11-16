"""Real SQLite/POSIX journal tests; ZFS executor remains FakeControl."""
import uuid
import unittest
from unittest.mock import patch

from ocean_zfs.service import Service
from tests.test_storage import StorageTests, encoded


class ChangeTests(unittest.TestCase):
    setUp = StorageTests.setUp
    tearDown = StorageTests.tearDown
    call = StorageTests.call
    node = StorageTests.node
    issue = StorageTests.issue
    assert_code = StorageTests.assert_code

    def write(self, path, value=b'one', expected=None):
        return self.call('file.write', project_id='p1', path=path,
                         content=encoded(value), expected_revision=expected)

    def test_agent_and_backend_share_cursor(self):
        self.write('Backend/one')
        grant = self.issue('Backend')
        self.call('grant.phase', grant_id=grant['grant_id'], phase='agent')
        revision = self.node(grant, 'workspace.write', path='two', content=encoded(b'two'), expected_revision=None)['revision']
        result = self.call('changes.read', project_id='p1', limit=1)
        self.assertEqual(1, result['cursor'])
        self.assertTrue(result['has_more'])
        result = self.call('changes.read', project_id='p1', after=result['cursor'])
        event = result['changes'][0]
        self.assertEqual('Backend/two', event['path'])
        self.assertEqual('agent', event['source'])
        self.assertEqual(revision, event['revision'])
        self.assertNotIn('content', event)
        manifest = self.call('files.manifest', project_id='p1')
        self.assertEqual(event['version'], next(e['version'] for e in manifest['entries'] if e['path']=='Backend/two'))
        self.assert_code('Forbidden', lambda: self.node(grant, 'changes.read', project_id='p1'))

    def test_manifest_metadata_and_reserved_config(self):
        self.write('Backend/x')
        before = self.call('files.manifest', project_id='p1')
        self.assertFalse(any('.agents' in e['path'].split('/') for e in before['entries']))
        entry = next(e for e in before['entries'] if e['path'] == 'Backend/x')
        self.assertNotIn('content', entry)
        revision = self.call('file.read', project_id='p1', path='Backend/x')['revision']
        self.write('Backend/x', b'new', revision)
        after = self.call('files.manifest', project_id='p1')
        self.assertGreater(after['cursor'], before['cursor'])
        self.assertNotEqual(entry['version'], next(e for e in after['entries'] if e['path'] == 'Backend/x')['version'])

    def test_remove_rename_and_failed_cas(self):
        revision = self.write('Backend/x')['revision']
        self.call('file.rename', project_id='p1', path='Backend/x', target='Backend/y', expected_target_revision=None)
        self.assert_code('RevisionConflict', lambda: self.write('Backend/y', b'wrong', '0'*64))
        self.call('file.remove', project_id='p1', path='Backend/y', expected_revision=revision)
        events = self.call('changes.read', project_id='p1')['changes']
        self.assertEqual(['write', 'rename', 'reset', 'remove'], [e['action'] for e in events])
        self.assertEqual('Backend/y', events[1]['target'])
        self.assertNotIn('revision', events[2])

    def test_retention_and_future_cursor_require_reset(self):
        self.s.changes.RETAIN = 2
        for i in range(4):
            self.write('Backend/f' + str(i))
        self.assertTrue(self.call('changes.read', project_id='p1', after=0)['reset'])
        self.assertTrue(self.call('changes.read', project_id='p1', after=99)['reset'])
        result = self.call('changes.read', project_id='p1', after=2)
        self.assertEqual([3, 4], [e['seq'] for e in result['changes']])
        self.assert_code('InvalidCursor', lambda: self.call('changes.read', project_id='p1', after=True))

    def test_interrupted_commit_survives_restart_with_reset(self):
        with patch.object(self.s.changes, 'append', side_effect=OSError('disk failure')):
            with self.assertRaises(OSError):
                self.write('Backend/x')
        self.assertEqual(1, self.s.db.execute('SELECT count(*) FROM file_intents').fetchone()[0])
        self.s.close()
        self.s = Service(self.base / 'metadata.db', self.control,
                         clock=lambda: self.clock[0], mount_check=lambda _: True)
        events = self.call('changes.read', project_id='p1')['changes']
        self.assertEqual(['reset'], [e['action'] for e in events])
        self.assertEqual('interrupted_mutation', events[0]['reason'])
        self.assertEqual(encoded(b'one'), self.call('file.read', project_id='p1', path='Backend/x')['content'])
        self.assertEqual(0, self.s.db.execute('SELECT count(*) FROM file_intents').fetchone()[0])

    def test_snapshot_tracks_cursor_and_skips_unchanged(self):
        self.write('Backend/x')
        identifier = str(uuid.uuid4())
        refs = self.call('snapshot.create', project_id='p1', snapshot_id=identifier, skip_unchanged=True)
        self.assertIn('project', refs)
        listing = self.call('snapshot.list', project_id='p1')
        self.assertEqual(1, listing['snapshots'][0]['cursor'])
        calls = len(self.control.calls)
        self.assertTrue(self.call('snapshot.create', project_id='p1', snapshot_id=str(uuid.uuid4()), skip_unchanged=True)['skipped'])
        self.assertEqual(calls, len(self.control.calls))
        self.write('Backend/y')
        self.assertIn('project', self.call('snapshot.create', project_id='p1', snapshot_id=str(uuid.uuid4()), skip_unchanged=True))


del StorageTests
