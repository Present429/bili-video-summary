import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

SERVER = Path(__file__).resolve().parents[1] / 'server.py'
sys.path.insert(0, str(SERVER.parent))
spec = importlib.util.spec_from_file_location('video_service', SERVER)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.service = module.VideoService({'python': sys.executable, 'cache': str(self.base / 'cache')})

    def tearDown(self):
        self.temp.cleanup()

    def test_inputs_are_restricted_to_public_video_operations(self):
        for url in ('file:///secret', 'https://example.com/video/BV1tuXaYrELq',
                    'https://user:password@www.bilibili.com/video/BV1tuXaYrELq',
                    'https://www.bilibili.com:9999/video/BV1tuXaYrELq'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.service.request(url)
        for parts in ([-1], [True], ["2; command"]):
            with self.assertRaises(ValueError):
                self.service.request('https://www.bilibili.com/video/BV1tuXaYrELq', parts)
        with self.assertRaises(ValueError):
            self.service.job_path('../../user-file')

    def test_tracking_parameters_do_not_create_duplicate_jobs(self):
        first = self.service.request('https://www.bilibili.com/video/BV1tuXaYrELq?p=30&vd_source=test')
        second = self.service.request('https://www.bilibili.com/video/BV1tuXaYrELq', [30, 30])
        self.assertEqual(first, second)

    def test_short_link_redirect_cannot_access_non_bilibili_services(self):
        handler = module.BiliRedirectHandler()
        request = module.Request('https://b23.tv/test')
        with self.assertRaises(ValueError):
            handler.redirect_request(request, None, 302, 'redirect', {}, 'http://127.0.0.1/private')
        target = handler.redirect_request(request, None, 302, 'redirect', {},
                                          'https://www.bilibili.com/video/BV1tuXaYrELq')
        self.assertEqual(target.host, 'www.bilibili.com')

    def test_health_block_prevents_starting_a_worker(self):
        with patch.object(self.service, 'health', return_value={'status': 'blocked'}), \
                patch.object(module.subprocess, 'Popen') as spawn:
            result = self.service.start('https://www.bilibili.com/video/BV1tuXaYrELq', [30])
        self.assertEqual(result['status'], 'blocked')
        spawn.assert_not_called()
        self.assertFalse(self.service.jobs.exists())

    def test_subprocesses_never_inherit_mcp_protocol_stdin(self):
        with patch.object(module.subprocess, 'run', return_value=Mock(stdout='{"status":"ready"}')) as run:
            self.service.health()
        self.assertEqual(run.call_args.kwargs['stdin'], module.subprocess.DEVNULL)

    def test_health_timeout_reports_stage_instead_of_unhandled_tool_error(self):
        error = module.subprocess.TimeoutExpired('doctor', 50, stderr='环境检查：导入依赖 av'.encode())
        with patch.object(module.subprocess, 'run', side_effect=error):
            result = self.service.health()
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['stage'], 'environment_timeout')
        self.assertIn('av', result['message'])

    def test_health_reports_the_running_server_version(self):
        with patch.object(self.service, 'run_reader', return_value={'status': 'ready'}):
            result = self.service.health()
        self.assertEqual(result['plugin_version'], module.PLUGIN_VERSION)

    def test_read_description_uses_public_video_reader(self):
        with patch.object(self.service, 'run_reader', return_value={'status': 'ready'}) as run_reader:
            result = self.service.read_description('https://www.bilibili.com/video/BV1tuXaYrELq?p=2')
        self.assertEqual(result['status'], 'ready')
        run_reader.assert_called_once_with([
            'https://www.bilibili.com/video/BV1tuXaYrELq', '--read-description'])

    def test_repeated_request_reuses_running_job_and_other_job_queues(self):
        worker = Mock(pid=123, poll=Mock(return_value=None))
        with patch.object(self.service, 'health', return_value={'status': 'ready'}), \
                patch.object(module.subprocess, 'Popen', return_value=worker) as spawn:
            first = self.service.start('https://www.bilibili.com/video/BV1tuXaYrELq', [30])
            repeated = self.service.start('https://www.bilibili.com/video/BV1tuXaYrELq?p=30')
            other = self.service.start('https://www.bilibili.com/video/BV1tuXaYrELq', [31])
        self.assertEqual(first['task_id'], repeated['task_id'])
        self.assertEqual(other['status'], 'queued')
        self.assertEqual(spawn.call_count, 1)
        self.assertEqual(spawn.call_args.kwargs['stdin'], module.subprocess.DEVNULL)

    def test_reconnection_preserves_running_job_without_respawning(self):
        worker = Mock(pid=123, poll=Mock(return_value=None))
        with patch.object(self.service, 'health', return_value={'status': 'ready'}), \
                patch.object(module.subprocess, 'Popen', return_value=worker):
            first = self.service.start('https://www.bilibili.com/video/BV1tuXaYrELq', [30])
        reconnected = module.VideoService(self.service.settings)
        with patch.object(module, 'process_alive', return_value=True), \
                patch.object(module.subprocess, 'Popen') as spawn:
            result = reconnected.status(first['task_id'])
        self.assertEqual(result['status'], 'running')
        spawn.assert_not_called()

    def test_inflight_requests_reuse_tasks_when_health_is_blocked(self):
        url = 'https://www.bilibili.com/video/BV1tuXaYrELq'
        worker = Mock(pid=123, poll=Mock(return_value=None))
        with patch.object(self.service, 'health', return_value={'status': 'ready'}), \
                patch.object(module.subprocess, 'Popen', return_value=worker):
            running = self.service.start(url, [30])
            queued = self.service.start(url, [31])
        with patch.object(self.service, 'health', return_value={'status': 'blocked'}) as health, \
                patch.object(module.subprocess, 'Popen') as spawn:
            self.assertEqual(self.service.start(url, [30]), running)
            self.assertEqual(self.service.start(url, [31]), queued)
        health.assert_not_called()
        spawn.assert_not_called()

    def test_failed_worker_launch_is_recorded_and_queue_can_continue(self):
        url = 'https://www.bilibili.com/video/BV1tuXaYrELq'
        worker = Mock(pid=123, poll=Mock(return_value=None))
        with patch.object(self.service, 'health', return_value={'status': 'ready'}), \
                patch.object(module.subprocess, 'Popen', side_effect=[OSError('cannot start'), worker]) as spawn:
            failed = self.service.start(url, [30])
            self.assertEqual(failed['status'], 'failed')
            self.assertEqual(failed['result']['stage'], 'worker_startup')
            following = self.service.start(url, [31])
            self.assertEqual(following['status'], 'running')
            self.assertEqual(self.service.status(failed['task_id'])['status'], 'failed')
        self.assertEqual(spawn.call_count, 2)

    def test_cleanup_rejection_does_not_block_following_worker(self):
        url = 'https://www.bilibili.com/video/BV1tuXaYrELq'
        first = Mock(pid=123, poll=Mock(return_value=None))
        second = Mock(pid=124, poll=Mock(return_value=None))
        with patch.object(self.service, 'health', return_value={'status': 'ready'}), \
                patch.object(module.subprocess, 'Popen', side_effect=[first, second]):
            running = self.service.start(url, [30])
            queued = self.service.start(url, [31])
            first.poll.return_value = 1
            with patch.object(self.service, 'cleanup_media', side_effect=ValueError('invalid cache directory')):
                finished = self.service.status(running['task_id'])
            self.assertEqual(finished['status'], 'failed')
            self.assertEqual(finished['cleanup_error'], 'invalid cache directory')
            self.assertEqual(self.service.status(queued['task_id'])['status'], 'running')

    def test_worker_completion_cleans_media_but_keeps_transcript(self):
        worker = Mock(pid=123, poll=Mock(return_value=None))
        with patch.object(self.service, 'health', return_value={'status': 'ready'}), \
                patch.object(module.subprocess, 'Popen', return_value=worker):
            job = self.service.start('https://www.bilibili.com/video/BV1tuXaYrELq', [30])
        folder = self.service.cache / 'BV1tuXaYrELq-p30-full'
        folder.mkdir(parents=True)
        (folder / 'audio.m4a').write_bytes(b'audio')
        (folder / 'transcript.md').write_text('source', encoding='utf-8')
        (folder / 'metadata.json').write_text('{}', encoding='utf-8')
        (self.service.jobs / job['task_id'] / 'result.json').write_text(
            json.dumps({'status': 'ready', 'parts': [{'metadata': str(folder / 'metadata.json'),
                                                    'transcript': str(folder / 'transcript.md')}]}), encoding='utf-8')
        worker.poll.return_value = 0
        result = self.service.status(job['task_id'])
        self.assertEqual(result['status'], 'completed')
        self.assertFalse((folder / 'audio.m4a').exists())
        self.assertTrue((folder / 'transcript.md').exists())
        self.assertEqual(self.service.finish(job['task_id'])['status'], 'cleaned')
        self.assertTrue((folder / 'transcript.md').exists())
        self.assertTrue(self.service.status(job['task_id'])['artifacts_cleaned'])

    def test_worker_cannot_claim_completion_without_result_files(self):
        worker = Mock(pid=123, poll=Mock(return_value=None))
        with patch.object(self.service, 'health', return_value={'status': 'ready'}), \
                patch.object(module.subprocess, 'Popen', return_value=worker):
            job = self.service.start('https://www.bilibili.com/video/BV1tuXaYrELq', [30])
        (self.service.jobs / job['task_id'] / 'result.json').write_text('{"status":"ready","parts":[]}', encoding='utf-8')
        worker.poll.return_value = 0
        self.assertEqual(self.service.status(job['task_id'])['status'], 'failed')

    def test_interrupted_worker_is_failed_and_can_resume_on_explicit_retry(self):
        worker = Mock(pid=123, poll=Mock(return_value=None))
        with patch.object(self.service, 'health', return_value={'status': 'ready'}), \
                patch.object(module.subprocess, 'Popen', return_value=worker) as spawn:
            job = self.service.start('https://www.bilibili.com/video/BV1tuXaYrELq', [30])
            worker.poll.return_value = 1
            self.assertEqual(self.service.status(job['task_id'])['status'], 'failed')
            worker.poll.return_value = None
            resumed = self.service.start('https://www.bilibili.com/video/BV1tuXaYrELq', [30])
            self.assertEqual(resumed['status'], 'running')
            self.assertEqual(spawn.call_count, 2)

    def test_cleanup_never_deletes_active_job(self):
        worker = Mock(pid=123, poll=Mock(return_value=None))
        with patch.object(self.service, 'health', return_value={'status': 'ready'}), \
                patch.object(module.subprocess, 'Popen', return_value=worker):
            job = self.service.start('https://www.bilibili.com/video/BV1tuXaYrELq', [30])
        self.assertEqual(self.service.finish(job['task_id'])['status'], 'in_use')


if __name__ == '__main__':
    unittest.main()
