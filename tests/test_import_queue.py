import json
from pathlib import Path
import threading
import time
import types
import unittest
from unittest.mock import patch
import test_storage as fixtures
from p115tool import P115Tool
from p115tool.models import RemoteFile, SafetyError, ToolError
from p115tool.native_ui import dispatch
from p115tool.storage import IMPORT_QUEUE_LIMIT, SHARE_VIDEO_LIMIT


class ImportQueueTests(unittest.TestCase):
    setUp = fixtures.StorageTests.setUp

    def payload(self, code='external1'):
        return {'link':'https://115.com/s/'+code,'password':'abcd'}

    def add_share(self, code):
        self.drive.shares[code]={'0':[RemoteFile('7',code+'.mkv',100,fixtures.SHA)]}

    def wait_idle(self):
        deadline=time.monotonic()+10
        while self.storage.busy and time.monotonic()<deadline:
            self.storage._thread.join(.1)
        self.assertFalse(self.storage.busy)
        self.assertEqual(self.storage.import_queue()['pending'],0)

    def hold_import(self):
        entered=threading.Event();release=threading.Event()
        self.addCleanup(release.set)
        original=self.service.virtual_organizer
        def organize(relative):
            if relative=='影片.mkv':
                entered.set()
                if not release.wait(8): raise RuntimeError('Test timed out')
            return original(relative)
        self.service.virtual_organizer=organize
        result=self.storage.start('import',self.payload())
        self.assertEqual(result['state'],'RUNNING');self.assertRegex(result['task_id'],r'^[a-f0-9]{32}$')
        self.assertTrue(entered.wait(2))
        return release

    def test_native_import_queue_is_fifo_deduplicated_and_secret_free(self):
        release=self.hold_import();self.add_share('external2');self.add_share('external3')
        plugin=P115Tool();plugin._service=self.service
        for position,code in enumerate(('external2','external3'),1):
            response=dispatch(plugin,'action',{'action':'import_share',**self.payload(code)})
            self.assertEqual(response['state'],'QUEUED');self.assertEqual(response['position'],position)
        response=self.storage.start('import',self.payload('external2'))
        self.assertEqual(response['state'],'ALREADY_QUEUED')
        self.assertEqual(self.storage.start('import',self.payload())['state'],'ALREADY_QUEUED')
        listing=self.storage.listing()
        self.assertEqual([t['state'] for t in listing['import_queue']['tasks']],['RUNNING','QUEUED','QUEUED'])
        persisted=self.service.query('SELECT value FROM resource_job',one=True)['value']
        for secret in ('external1','external2','external3','abcd','https://115.com/s/'):
            self.assertNotIn(secret,json.dumps(listing));self.assertNotIn(secret,persisted)
        release.set();self.wait_idle()
        self.assertEqual([t['state'] for t in self.storage.import_queue()['tasks']],['DONE']*3)
        rows=self.service.query("SELECT share_code FROM resource_storage ORDER BY rowid")
        self.assertEqual([r['share_code'] for r in rows],['external1','external2','external3'])
        self.assertFalse(any(c[0] in ('mkdir','receive','delete','share') for c in self.drive.calls))

    def test_imports_wait_for_strm_worker_then_continue_after_failure(self):
        self.service._worker=types.SimpleNamespace(is_alive=lambda:True)
        self.add_share('external3')
        for code in ('missing1','external3'):
            self.assertEqual(self.storage.start('import',self.payload(code))['state'],'QUEUED')
        self.assertFalse(self.drive.calls)
        self.service._worker=None;self.storage.drain_pending();self.wait_idle()
        self.assertEqual([t['state'] for t in self.storage.import_queue()['tasks']],['FAILED','DONE'])
        self.assertEqual(self.storage.start('import',self.payload('external3'))['state'],'RUNNING')
        self.wait_idle()  # Explicit reimport after completion remains supported.

    def test_scan_accepts_multiple_imports_and_drains_them_after_scan(self):
        entered=threading.Event();release=threading.Event();self.addCleanup(release.set)
        original=self.storage.scan_actual
        def scan(job):
            entered.set();release.wait(8);original(job)
        self.add_share('external2')
        with patch.object(self.storage,'scan_actual',side_effect=scan):
            self.storage.start('scan');self.assertTrue(entered.wait(2))
            for code in ('external1','external2'):
                self.assertEqual(self.storage.start('import',self.payload(code))['state'],'QUEUED')
            release.set();self.wait_idle()
        self.assertEqual([t['state'] for t in self.storage.import_queue()['tasks']],['DONE','DONE'])

    def test_real_strm_worker_completion_automatically_starts_waiting_share(self):
        entered=threading.Event();release=threading.Event();self.addCleanup(release.set)
        def generate():entered.set();release.wait(8)
        with patch.object(self.service,'generate_all',side_effect=generate):
            self.service.start();worker=self.service._worker
            self.assertTrue(entered.wait(2))
            self.assertEqual(self.storage.start('import',self.payload())['state'],'QUEUED')
            release.set();worker.join(5);self.assertFalse(worker.is_alive());self.wait_idle()
        self.assertEqual(self.storage.import_queue()['tasks'][0]['state'],'DONE')

    def test_other_storage_task_finishes_before_import_starts(self):
        entered=threading.Event();release=threading.Event();self.addCleanup(release.set)
        def cleanup(job):entered.set();release.wait(8)
        with patch.object(self.storage,'cleanup',side_effect=cleanup):
            self.storage.start('cleanup');self.assertTrue(entered.wait(2))
            self.assertEqual(self.storage.start('import',self.payload())['state'],'QUEUED')
            self.assertFalse(self.drive.calls)
            release.set();self.wait_idle()
        self.assertEqual(self.storage.import_queue()['tasks'][0]['state'],'DONE')

    def test_queue_history_is_bounded_after_many_completions(self):
        self.service._worker=types.SimpleNamespace(is_alive=lambda:True)
        for number in range(60):self.storage.start('import',self.payload('missing'+str(number)))
        self.service._worker=None;self.storage.drain_pending();self.wait_idle()
        tasks=self.storage.import_queue()['tasks']
        self.assertEqual(len(tasks),50);self.assertEqual(tasks[0]['number'],11)
        self.assertTrue(all(t['state']=='FAILED' for t in tasks))

    def test_queue_capacity_and_shutdown_drop_waiting_credentials(self):
        self.service._worker=types.SimpleNamespace(is_alive=lambda:True)
        for number in range(IMPORT_QUEUE_LIMIT):
            self.assertEqual(self.storage.start('import',self.payload('queued'+str(number)))['state'],'QUEUED')
        self.assertEqual(self.storage.start('import',self.payload('overflow')),{'state':'QUEUE_FULL'})
        self.assertEqual(self.storage.start('import',self.payload('queued0'))['state'],'ALREADY_QUEUED')
        self.storage.close()
        self.assertEqual(self.storage._import_queue,[]);self.assertEqual(self.storage._import_keys,{})
        self.assertTrue(all(t['state']=='INTERRUPTED' for t in self.storage.import_queue()['tasks']))
        self.service._worker=None;self.storage.drain_pending();self.assertFalse(self.storage.busy)
        self.service._closed=True
        with self.assertRaises(ToolError):self.storage.start('import',self.payload())

    def test_failed_thread_start_does_not_strand_following_import(self):
        self.service._worker=types.SimpleNamespace(is_alive=lambda:True)
        self.add_share('external2')
        self.storage.start('import',self.payload());self.storage.start('import',self.payload('external2'))
        self.service._worker=None
        original=threading.Thread.start;attempts=[]
        def start(thread):
            attempts.append(thread)
            if len(attempts)==1:raise RuntimeError(fixtures.PRIVATE)
            original(thread)
        with patch('p115tool.storage.threading.Thread.start',new=start):
            self.storage.drain_pending();self.wait_idle()
        self.assertEqual([t['state'] for t in self.storage.import_queue()['tasks']],['FAILED','DONE'])
        self.assertNotIn(fixtures.PRIVATE,json.dumps(self.storage.import_queue()))

    def test_large_share_progress_and_limit_before_registration(self):
        self.drive.shares['external1']['0']=[RemoteFile(str(n+1),'episode'+str(n)+'.mkv',100,fixtures.SHA)
                                             for n in range(1001)]
        progress=[]
        files=self.storage.share_tree('external1','abcd',progress=lambda scanned,found:progress.append((scanned,found)))
        self.assertEqual(len(files),1001);self.assertEqual(progress[-1],(1,1001))
        self.drive.shares['external1']['0']=[RemoteFile(str(n+1),'episode'+str(n)+'.mkv',100,fixtures.SHA)
                                             for n in range(SHARE_VIDEO_LIMIT+1)]
        self.storage.start('import',self.payload());self.wait_idle()
        self.assertEqual(self.storage.job()['error'],'SHARE_VIDEO_LIMIT')
        self.assertEqual(self.storage.listing()['total'],0)
        self.assertFalse(any(c[0] in ('mkdir','receive','delete','share') for c in self.drive.calls))

    def test_bulk_virtual_import_keeps_strms_and_avoids_redundant_commits(self):
        size = 40
        self.drive.shares['external1']['0'] = [
            RemoteFile(str(i + 1), f'episode{i}.mkv', 100, fixtures.SHA) for i in range(size)
        ]
        commits = []
        db = self.service._db

        def trace(sql):
            if sql == 'COMMIT':
                commits.append(None)

        def run_import():
            commits.clear()
            started = time.perf_counter()
            self.storage.start('import', self.payload())
            self.wait_idle()
            job = self.storage.job()
            self.assertEqual((job['state'], job['done'], job['failed']), ('DONE', size, 0))
            return len(commits), time.perf_counter() - started

        db.set_trace_callback(trace)
        try:
            first, first_seconds = run_import()
            rows = self.service.query('SELECT file_id,token,strm_path FROM strm_files ORDER BY file_id')
            self.assertEqual(len(rows), size)
            mtimes = {row['file_id']: Path(row['strm_path']).stat().st_mtime_ns for row in rows}
            repeat, repeat_seconds = run_import()
        finally:
            db.set_trace_callback(None)

        print(f'virtual share: {size} files; first {first} commits in {first_seconds:.3f}s, '
              f'repeat {repeat} commits in {repeat_seconds:.3f}s')
        self.assertEqual(rows, self.service.query('SELECT file_id,token,strm_path FROM strm_files ORDER BY file_id'))
        self.assertEqual(mtimes, {row['file_id']: Path(row['strm_path']).stat().st_mtime_ns for row in rows})
        self.assertFalse(any(c[0] in ('mkdir','receive','delete','share') for c in self.drive.calls))
        self.assertLessEqual(first, size * 3 + 10)
        self.assertLessEqual(repeat, 10)

    def test_failed_virtual_mapping_does_not_leave_an_index_entry(self):
        self.service.query("CREATE TRIGGER reject_share BEFORE INSERT ON resource_storage "
                           "BEGIN SELECT RAISE(ABORT, 'fixture rejects share'); END")
        self.storage.start('import', self.payload())
        self.wait_idle()
        self.assertEqual(self.storage.job()['state'], 'PARTIAL')
        self.assertEqual(self.service.query('SELECT count(*) n FROM strm_files', one=True)['n'], 0)
        self.assertEqual(list(Path(self.config.strm_dir).rglob('*.strm')), [])

    def test_clear_import_history_keeps_active_tasks_and_only_clears_finished(self):
        self.add_share('external2')
        self.storage.start('import', self.payload('missing1'))
        self.wait_idle()
        release = self.hold_import()
        self.assertEqual(self.storage.start('import', self.payload('external2'))['state'], 'QUEUED')
        plugin = P115Tool()
        plugin._service = self.service
        result = dispatch(plugin, 'action', {'action': 'clear_import_history'})
        self.assertEqual(result, {'state': 'IMPORT_HISTORY_CLEARED', 'cleared': 1})
        self.assertEqual([t['state'] for t in self.storage.import_queue()['tasks']], ['RUNNING', 'QUEUED'])
        release.set()
        self.wait_idle()
        cleared = dispatch(plugin, 'action', {'action': 'clear_import_history'})
        self.assertEqual(cleared, {'state': 'IMPORT_HISTORY_CLEARED', 'cleared': 2})
        self.assertEqual(self.storage.import_queue()['tasks'], [])
        self.assertEqual(dispatch(plugin, 'action', {'action': 'clear_import_history'}), {'state': 'IMPORT_HISTORY_CLEARED', 'cleared': 0})


if __name__=='__main__':unittest.main()
