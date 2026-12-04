import os
import tempfile
import threading
import time
import unittest

from Sync import SyncError, normalize_time, sync_folder


def write(path, data=b'x', mtime=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(data)
    if mtime:
        os.utime(path, (mtime, mtime))


class SyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src = os.path.join(self.tmp.name, 'src')
        self.dst = os.path.join(self.tmp.name, 'dst')
        os.makedirs(self.src)

    def tearDown(self):
        self.tmp.cleanup()

    def test_copies_tree_and_reports_progress(self):
        write(os.path.join(self.src, 'a.txt'), b'hello')
        write(os.path.join(self.src, 'sub', 'deep', 'b.bin'), os.urandom(9 * 1024 * 1024))
        os.makedirs(os.path.join(self.src, 'empty'))
        seen = []
        res = sync_folder(self.src, self.dst, on_progress=lambda d, t: seen.append((d, t)))
        self.assertEqual(res['copied'], 2)
        self.assertEqual(res['errors'], [])
        with open(os.path.join(self.dst, 'sub', 'deep', 'b.bin'), 'rb') as a, \
                open(os.path.join(self.src, 'sub', 'deep', 'b.bin'), 'rb') as b:
            self.assertEqual(a.read(), b.read())
        self.assertTrue(os.path.isdir(os.path.join(self.dst, 'empty')))
        self.assertEqual(max(d for d, _ in seen), seen[-1][1])  # progress reaches 100%
        self.assertFalse([f for _, _, fs in os.walk(self.dst) for f in fs if f.endswith('.fstmp')])

    def test_second_run_skips_unchanged_and_copies_changed(self):
        write(os.path.join(self.src, 'a.txt'), b'one')
        write(os.path.join(self.src, 'b.txt'), b'two')
        sync_folder(self.src, self.dst)
        write(os.path.join(self.src, 'b.txt'), b'two changed', mtime=time.time() + 10)
        res = sync_folder(self.src, self.dst)
        self.assertEqual((res['copied'], res['skipped']), (1, 1))
        with open(os.path.join(self.dst, 'b.txt'), 'rb') as f:
            self.assertEqual(f.read(), b'two changed')

    def test_mirror_deletes_extras_only_when_enabled(self):
        write(os.path.join(self.src, 'keep.txt'))
        write(os.path.join(self.dst, 'old', 'extra.txt'))
        self.assertEqual(sync_folder(self.src, self.dst)['deleted'], 0)
        self.assertTrue(os.path.exists(os.path.join(self.dst, 'old', 'extra.txt')))
        res = sync_folder(self.src, self.dst, mirror=True)
        self.assertEqual(res['deleted'], 1)
        self.assertFalse(os.path.exists(os.path.join(self.dst, 'old')))
        self.assertTrue(os.path.exists(os.path.join(self.dst, 'keep.txt')))

    def test_overwrites_read_only_destination(self):
        write(os.path.join(self.src, 'r.txt'), b'new', mtime=time.time() + 10)
        write(os.path.join(self.dst, 'r.txt'), b'old')
        os.chmod(os.path.join(self.dst, 'r.txt'), 0o444)
        self.assertEqual(sync_folder(self.src, self.dst)['errors'], [])

    def test_cancel_stops_and_leaves_no_temp_files(self):
        for i in range(20):
            write(os.path.join(self.src, f'f{i}.bin'), os.urandom(5 * 1024 * 1024))
        cancel = threading.Event()
        res = sync_folder(self.src, self.dst, on_progress=lambda d, t: d > 0 and cancel.set(), cancel=cancel)
        self.assertTrue(res['cancelled'])
        self.assertLess(res['copied'], 20)
        self.assertFalse([f for f in os.listdir(self.dst) if f.endswith('.fstmp')])

    def test_rejects_nested_or_same_folders(self):
        with self.assertRaises(SyncError):
            sync_folder(self.src, self.src)
        with self.assertRaises(SyncError):
            sync_folder(self.src, os.path.join(self.src, 'inner'))
        with self.assertRaises(SyncError):
            sync_folder(os.path.join(self.tmp.name, 'missing'), self.dst)

    def test_normalize_time(self):
        self.assertEqual(normalize_time('9:5'), '09:05')
        self.assertEqual(normalize_time(''), '')
        self.assertRaises(ValueError, normalize_time, '25:00')


class UISmokeTests(unittest.TestCase):
    def test_app_starts_with_and_without_jobs(self):
        import tkinter as tk
        import Sync
        with tempfile.TemporaryDirectory() as tmp:
            Sync.settings_file = os.path.join(tmp, 'settings.json')
            for jobs in ([], [{'src': tmp, 'dst': os.path.join(tmp, 'out'), 'time': '7:05'}]):
                Sync.save_settings({'jobs': jobs})
                root = tk.Tk()
                try:
                    app = Sync.SyncApp(root, tray=False)
                    root.update()
                    self.assertEqual(len(app.cards), len(jobs))
                finally:
                    root.destroy()


if __name__ == '__main__':
    unittest.main()
