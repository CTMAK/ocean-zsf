"""A nonempty directory rejection must not be confused with post-delete I/O failure."""
import errno
import unittest
from unittest.mock import patch

from tests.test_storage import StorageTests, encoded


class RemoveDirectoryTests(unittest.TestCase):
    setUp = StorageTests.setUp
    tearDown = StorageTests.tearDown
    call = StorageTests.call
    assert_code = StorageTests.assert_code

    def test_nonempty_remove_preserves_children_and_allows_later_write(self):
        self.call('file.mkdir', project_id='p1', path='nonempty')
        self.call('file.write', project_id='p1', path='nonempty/a', content=encoded(b'keep'), expected_revision=None)
        self.assert_code('DirectoryNotEmpty', lambda: self.call('file.remove', project_id='p1', path='nonempty'))
        self.assertEqual(['a'], self.call('file.list', project_id='p1', path='nonempty')['entries'])
        self.call('file.write', project_id='p1', path='nonempty/b', content=encoded(b'new'), expected_revision=None)
        self.assertEqual(['a', 'b'], self.call('file.list', project_id='p1', path='nonempty')['entries'])

    def test_post_remove_fsync_failure_is_still_uncertain(self):
        self.call('file.mkdir', project_id='p1', path='empty')
        with patch('ocean_zfs.files.os.fsync', side_effect=OSError(errno.EIO, 'controlled fsync failure')):
            with self.assertRaises(OSError) as error:
                self.call('file.remove', project_id='p1', path='empty')
        self.assertEqual(errno.EIO, error.exception.errno)
        self.assertNotIn('empty', self.call('file.list', project_id='p1', path='')['entries'])


del StorageTests
