import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server
from video_library import range_suffix

URL = 'https://www.bilibili.com/video/BV1bK411W797'


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.service = server.VideoService({'python': sys.executable, 'cache': str(self.base / 'cache')})
        self.service.jobs.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def job(self, number=1, age=8*86400, frames=False, status='completed'):
        request = self.service.request(URL, [number], [1] if frames else [])
        job = {'id': f'{number:032x}', 'created': time.time()-age, 'finished': time.time()-age,
               'status': status, 'request': request, 'result': {'status': 'ready'}}
        if status == 'running':
            job.update(pid=os.getpid(), started=time.time())
        folder = self.service.jobs / job['id']
        folder.mkdir()
        (folder / 'progress.log').write_text('temporary log')
        (folder / 'result.json').write_text('{}')
        self.service.save(self.service.job_path(job['id']), job)
        return job, folder

    def test_stale_cleanup_preserves_text_checkpoints_and_note_images(self):
        job, folder = self.job(frames=True)
        image = folder / 'frames/BV1bK411W797-p1/frame-1.png'
        image.parent.mkdir(parents=True)
        image.write_bytes(b'temporary frame')
        note = self.base / '视频笔记/frame-1.png'
        note.parent.mkdir()
        note.write_bytes(b'copied note image')
        text = self.service.cache / 'BV1bK411W797-p1-full'
        text.mkdir(parents=True)
        for name in ('metadata.json', 'segments.json', 'transcript.md', 'checkpoint.json', 'bcut-task.json'):
            (text / name).write_text('keep')
        self.service.cleanup_stale()
        self.assertFalse(folder.exists())
        self.assertTrue(note.is_file())
        self.assertEqual(len(list(text.iterdir())), 5)
        saved = json.loads(self.service.job_path(job['id']).read_text())
        self.assertTrue(saved['artifacts_cleaned'])

    def test_one_day_logs_expire_but_frames_have_seven_days(self):
        job, folder = self.job(age=2*86400, frames=True)
        frame = folder / 'frames/frame-1.png'
        frame.parent.mkdir()
        frame.write_bytes(b'keep')
        self.service.cleanup_stale()
        self.assertFalse((folder / 'progress.log').exists())
        self.assertFalse((folder / 'result.json').exists())
        self.assertTrue(frame.exists())
        self.assertIn('result', json.loads(self.service.job_path(job['id']).read_text()))

    def test_recent_access_extends_frame_retention(self):
        job, folder = self.job(frames=True)
        self.service.snapshot(job['id'])
        self.service.cleanup_stale()
        self.assertTrue((folder / 'progress.log').exists())

    def test_active_or_queued_video_protects_older_tasks(self):
        for status in ('running', 'queued'):
            with self.subTest(status=status):
                old, folder = self.job(number=1)
                active, other = self.job(number=2, status=status)
                self.service.cleanup_stale()
                self.assertTrue((folder / 'progress.log').exists())
                self.assertTrue((other / 'progress.log').exists())
                for job in (old, active):
                    self.service.clean_artifacts(job)
                    self.service.job_path(job['id']).unlink()

    def test_failed_job_media_removed_without_deleting_resume_records(self):
        job, folder = self.job(age=60, status='failed')
        text = self.service.cache / 'BV1bK411W797-p1-full'
        text.mkdir(parents=True)
        for name in ('audio.m4a', 'interval.wav', 'audio.m4a.part', 'checkpoint.json', 'bcut-task.json'):
            (text / name).write_bytes(b'file')
        self.service.cleanup_stale()
        self.assertEqual(sorted(p.name for p in text.iterdir()), ['bcut-task.json', 'checkpoint.json'])

    def test_cleanup_error_is_reported_and_does_not_delete_result(self):
        job, folder = self.job()
        with patch.object(self.service, 'cleanup_media', side_effect=PermissionError('locked file')):
            self.service.cleanup_stale()
        self.assertEqual(self.service.snapshot(job['id'])['cleanup_error'], 'locked file')
        self.assertTrue(folder.exists())

    def test_cleanup_rejects_directory_resolving_outside_jobs_on_windows_too(self):
        job, folder = self.job()
        outside = self.base / 'notes'
        outside.mkdir()
        sentinel = outside / 'keep.txt'
        sentinel.write_text('keep')
        original = Path.resolve
        def resolve(path, *args, **kwargs):
            return outside if path == folder else original(path, *args, **kwargs)
        with patch.object(Path, 'resolve', resolve):
            self.service.cleanup_stale()
        self.assertTrue(sentinel.exists())
        self.assertTrue(folder.exists())
        self.assertIn('cleanup_error', self.service.snapshot(job['id']))

    @unittest.skipUnless(os.name != 'nt', 'Windows symlink creation needs additional privilege')
    def test_linked_task_directory_cannot_delete_outside_files(self):
        job, folder = self.job()
        self.service.clean_artifacts(job)
        outside = self.base / 'notes'
        outside.mkdir()
        (outside / 'keep.txt').write_text('keep')
        folder.symlink_to(outside, target_is_directory=True)
        self.service.cleanup_stale()
        self.assertTrue((outside / 'keep.txt').is_file())
        self.assertIn('cleanup_error', self.service.snapshot(job['id']))

    def test_cleaned_transcription_reuses_completed_job_without_worker(self):
        job, folder = self.job()
        text = self.service.cache / 'BV1bK411W797-p1-full'
        text.mkdir(parents=True)
        for name in ('metadata.json', 'transcript.md'):
            (text / name).write_text('{}')
        job['result'] = {'status': 'ready', 'parts': [{'metadata': str(text/'metadata.json'),
                                                   'transcript': str(text/'transcript.md')}]}
        import hashlib
        job['id'] = hashlib.sha256(json.dumps(job['request'], sort_keys=True).encode()).hexdigest()[:32]
        self.service.job_path(f'{1:032x}').unlink()
        self.service.clean_artifacts(job)
        self.service.save(self.service.job_path(job['id']), job)
        with patch.object(self.service, 'health', return_value={'status': 'ready'}), \
                patch.object(server.subprocess, 'Popen') as spawn:
            result = self.service.start(URL, [1])
        self.assertEqual(result['status'], 'completed')
        spawn.assert_not_called()

    def test_decimal_range_names_do_not_collide_and_support_small_values(self):
        self.assertNotEqual(range_suffix(1000.001, 2000.001), range_suffix(1000.002, 2000.002))
        self.assertEqual(range_suffix(10, 20), 'range-10-20')
        self.assertEqual(range_suffix(1e-8, 1e-7), 'range-0.00000001-0.0000001')
        self.assertEqual(range_suffix(-0.0, 1.0), range_suffix(0, 1))


class QueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_workers_finish_in_order_across_two_connections_without_polling(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            worker = base / 'reader.py'
            worker.write_text('''import argparse, json, time
from pathlib import Path
p=argparse.ArgumentParser()
p.add_argument('url')
p.add_argument('--engine')
p.add_argument('--output')
p.add_argument('--parts')
a=p.parse_args()
root=Path(a.output)
root.mkdir(exist_ok=True)
with (root/'starts.txt').open('a') as f: f.write(a.parts+'\\n')
time.sleep(0.1)
folder=root/('BV1bK411W797-p'+a.parts+'-full')
folder.mkdir(exist_ok=True)
for name in ('metadata.json','transcript.md'): (folder/name).write_text('{}')
print(json.dumps({'status':'ready','parts':[{'metadata':str(folder/'metadata.json'),'transcript':str(folder/'transcript.md')}]}))
''', encoding='utf-8')
            settings = {'python': sys.executable, 'cache': str(base/'cache')}
            first, second = server.VideoService(settings), server.VideoService(settings)
            first.reader = second.reader = worker
            try:
                with patch.object(first, 'health', return_value={'status': 'ready'}):
                    one = first.start(URL, [1])
                    two = first.start(URL, [2])
                async with first.lifespan(None), second.lifespan(None):
                    for _ in range(60):
                        data = json.loads(first.job_path(two['task_id']).read_text())
                        if data['status'] == 'completed':
                            break
                        await asyncio.sleep(0.1)
                    self.assertEqual(data['status'], 'completed')
                    self.assertEqual(json.loads(first.job_path(one['task_id']).read_text())['status'], 'completed')
                    self.assertEqual((first.cache/'starts.txt').read_text().splitlines(), ['1', '2'])
            finally:
                for service in (first, second):
                    for child in service.processes.values():
                        if child.poll() is None:
                            child.terminate()
                        child.wait()

    async def test_lifespan_advances_queue_without_status_calls_and_stops_monitor(self):
        with tempfile.TemporaryDirectory() as temp:
            service = server.VideoService({'python': sys.executable, 'cache': str(Path(temp)/'cache')})
            first = Mock(pid=1, poll=Mock(return_value=None))
            second = Mock(pid=2, poll=Mock(return_value=None))
            with patch.object(service, 'health', return_value={'status': 'ready'}), \
                    patch.object(server.subprocess, 'Popen', side_effect=[first, second]) as spawn:
                job = service.start(URL, [1])
                service.start(URL, [2])
                output = service.jobs / job['task_id'] / 'result.json'
                output.write_text('{"status":"failed"}')
                first.poll.return_value = 1
                async with service.lifespan(None):
                    for _ in range(100):
                        if spawn.call_count == 2:
                            break
                        await asyncio.sleep(0.02)
                    self.assertEqual(spawn.call_count, 2)
                    self.assertEqual(json.loads(service.job_path(job['task_id']).read_text())['status'], 'failed')
                calls = spawn.call_count
                await asyncio.sleep(0.03)
                self.assertEqual(spawn.call_count, calls)


if __name__ == '__main__':
    unittest.main()
