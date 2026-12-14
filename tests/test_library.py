import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'skills/bili-video/scripts'))
import video_library as library
import read_video as reader
import server
from cache_integrity import write_cache

BV = 'BV1bK411W797'
URL = f'https://www.bilibili.com/video/{BV}'


class LibraryTests(unittest.TestCase):
    def test_search_multiple_videos_parts_pagination_and_duplicate_caches(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for bv, page, suffix in [(BV, 1, 'full'), (BV, 2, 'full'),
                                      ('BV1tuXaYrELq', 1, 'full'), (BV, 1, 'range-10-20')]:
                folder = root / f'{bv}-p{page}-{suffix}'
                reader.save_json(folder / 'metadata.json', {'title': '课程', 'source': 'platform_subtitles'})
                reader.save_json(folder / 'segments.json', [
                    {'start': 0, 'end': 5, 'text': '前文'},
                    {'start': 10, 'end': 20, 'text': '负反馈 negative feedback'},
                    {'start': 25, 'end': 30, 'text': '后文'}])
                (folder / 'transcript.md').write_text('text', encoding='utf-8')
            result = library.search_transcripts(root, ['负反馈', 'feedback'], limit=2)
            self.assertEqual(result['total_matches'], 3)
            self.assertEqual(result['next_offset'], 2)
            self.assertIn('前文', result['results'][0]['context'])
            self.assertIn('&t=10', result['results'][0]['url'])
            rest = library.search_transcripts(root, ['FEEDBACK'], offset=2)
            self.assertEqual(len(rest['results']), 1)
            self.assertIsNone(rest['next_offset'])
            self.assertEqual(library.search_transcripts(root, ['反馈'], bvid=BV)['total_matches'], 2)

    def test_search_missing_or_invalid_cache_and_bad_inputs(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            self.assertEqual(library.search_transcripts(root, ['词'])['total_matches'], 0)
            folder = root / f'{BV}-p1-full'
            folder.mkdir()
            (folder / 'metadata.json').write_text('{', encoding='utf-8')
            self.assertEqual(len(library.search_transcripts(root, ['词'])['skipped']), 1)
            for words in ([], [''], ['x'*101], '反馈'):
                with self.assertRaises(ValueError):
                    library.search_transcripts(root, words)
            with self.assertRaises(ValueError):
                library.search_transcripts(root, ['词'], bvid='../secret')

    def test_collection_season_and_series_pagination(self):
        for url, endpoint in [('https://space.bilibili.com/123/lists/456?type=season', 'seasons_archives_list'),
                              ('https://space.bilibili.com/123/channel/seriesdetail?sid=456', 'series/archives')]:
            with patch.object(library, 'fetch_json', return_value={
                    'archives': [{'bvid': BV, 'title': '第一课', 'duration': 120}],
                    'page': {'total': 31}, 'meta': {'name': '课程'}}) as fetch:
                result = library.list_collection(url)
            self.assertEqual(result['next_page'], 2)
            self.assertEqual(result['entries'][0]['url'], URL)
            self.assertFalse(result['transcription_started'])
            self.assertIn(endpoint, fetch.call_args.args[0])
        with patch.object(library, 'fetch_json', return_value={
                'archives': [{'bvid': BV}], 'page': {'total': 31}}):
            result = library.list_collection('https://space.bilibili.com/123/lists/456', 2)
            self.assertEqual(result['entries'][0]['index'], 31)
            self.assertIsNone(result['next_page'])

    def test_collection_from_video_and_rejections(self):
        with patch.object(library, 'fetch_json', return_value={'ugc_season': {
                'title': '课程', 'sections': [{'episodes': [{'bvid': BV, 'title': '课一'}]}]}}):
            self.assertEqual(library.list_collection(URL)['entries'][0]['bvid'], BV)
        with patch.object(library, 'fetch_json', return_value={}):
            self.assertEqual(library.list_collection(URL)['status'], 'no_collection')
        for url in ('https://example.com/123/lists/456', 'file:///secret',
                    'https://user:pass@space.bilibili.com/123/lists/456',
                    'https://space.bilibili.com/123/lists/456?type=invalid'):
            with self.assertRaises(ValueError):
                library.list_collection(url)
        with patch.object(library, 'fetch_json', side_effect=ValueError('platform code -412')):
            with self.assertRaisesRegex(ValueError, '-412'):
                library.list_collection(URL)
        with patch.object(library, 'fetch_json', return_value={'archives': [], 'page': {'total': 40}}):
            with self.assertRaisesRegex(ValueError, 'empty page'):
                library.list_collection('https://space.bilibili.com/123/lists/456')

    def test_collection_progress_uses_local_full_parts_and_saved_tasks(self):
        other = 'BV1tuXaYrELq'
        entries = [{'bvid': BV}, {'bvid': other}]
        catalog = {'status': 'catalog', 'entries': entries, 'next_page': 2, 'transcription_started': False}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / 'cache'
            service = server.VideoService({'cache': str(root), 'python': sys.executable})
            reader.save_json(root / 'catalog' / f'{BV}.json', {'bvid': BV, 'parts': [
                {'page': 1, 'cid': 11}, {'page': 2, 'cid': 12}, {'page': 3, 'cid': 13}]})
            for name, metadata in (
                    (f'{BV}-p1-full', {'cid': 11, 'notes_path': r'C:\old\视频笔记\课一.md',
                                       'coverage_check': {'status': 'needs_review'}}),
                    (f'{BV}-p2-range-10-20', {'requested_scope': '10-20 seconds'}),
                    (f'{BV}-p3-full', {'cid': 130}),
                    (f'{other}-p1-full', {'coverage_check': {'status': 'no_obvious_timing_anomaly'}}),
            ):
                folder = root / name
                folder.mkdir()
                write_cache(folder, metadata, [{'start': 0, 'end': 1, 'text': 'word'}], 'word')
            service.jobs.mkdir()
            queued = service.request(URL, [2])
            failed = service.request(URL, [3], engine='local', start_seconds=10, end_seconds=20)
            frames = service.request(URL, [1], frame_times=[10])
            for i, (request, status) in enumerate(((queued, 'queued'), (failed, 'failed'), (frames, 'queued'))):
                task_id = f'{i:032x}'
                job = {'id': task_id, 'created': i, 'request': request, 'status': status}
                if status == 'failed':
                    job['result'] = {'stage': 'worker_startup'}
                service.save(service.job_path(task_id), job)
            with patch.object(server, 'list_course', return_value=catalog) as fetch, \
                    patch.object(service, 'pump', side_effect=AssertionError('progress must not launch work')):
                self.assertNotIn('progress', service.collection(URL)['entries'][0])
                result = service.collection(URL, include_progress=True)
                fetch.assert_called_with(URL, 1)
            self.assertEqual(result['next_page'], 2)
            self.assertFalse(result['transcription_started'])
            progress = result['entries'][0]['progress']
            self.assertEqual(progress['parts_total'], 3)
            self.assertEqual(progress['remaining_parts'], [2, 3])
            self.assertEqual(progress['unreadable_parts'], [3])
            self.assertEqual(progress['transcribed_parts'], [
                {'page': 1, 'needs_review': True, 'note_name_hint': '课一.md'}])
            self.assertEqual([task['status'] for task in progress['tasks']], ['failed', 'queued'])
            self.assertEqual(progress['tasks'][0]['stage'], 'worker_startup')
            self.assertEqual(progress['tasks'][0]['start_seconds'], 10)
            unknown = result['entries'][1]['progress']
            self.assertIsNone(unknown['parts_total'])
            self.assertIsNone(unknown['remaining_parts'])
            self.assertEqual(unknown['transcribed_parts'], [{'page': 1, 'needs_review': False}])


class IntervalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.data = {'bvid': BV, 'title': '课程'}
        self.part = {'cid': 1, 'page': 1, 'title': '第一课', 'duration_seconds': 600}

    def tearDown(self):
        self.temp.cleanup()

    def process(self, **kwargs):
        return reader.process_part(self.data, self.part, self.root, 'bcut',
                                   start_seconds=100, end_seconds=120, **kwargs)

    def test_old_rounded_cache_cannot_be_reused_for_different_interval(self):
        folder = self.root / f'{BV}-p1-range-100-120'
        reader.save_json(folder/'metadata.json', {'cid': 1, 'source': 'old',
                         'requested_interval': {'start_seconds': 100.000001, 'end_seconds': 120.000001}})
        (folder/'transcript.md').write_text('错误区间', encoding='utf-8')
        with patch.object(reader, 'platform_subtitles', return_value=([
                {'start': 100, 'end': 120, 'text': '正确区间'}], 'zh', 'available')):
            result = self.process()
        self.assertEqual(result['status'], 'ready')
        self.assertIn('正确区间', (folder/'transcript.md').read_text(encoding='utf-8'))
        service = server.VideoService({'cache': str(self.root), 'python': sys.executable})
        request = service.request(URL, [1], start_seconds=100.000001, end_seconds=120.000001)
        self.assertFalse(service.artifacts_exist({'request': request, 'result': {'status': 'ready',
                         'parts': [{'page': 1, 'metadata': str(folder/'metadata.json'),
                                    'transcript': str(folder/'transcript.md')}]}}))

    def test_interval_subtitles_clipped_with_original_timestamps_and_cache(self):
        segments = [{'start': 90, 'end': 105, 'text': '跨过起点'},
                    {'start': 105, 'end': 115, 'text': '范围内'},
                    {'start': 115, 'end': 130, 'text': '跨过终点'},
                    {'start': 130, 'end': 140, 'text': '范围外'}]
        with patch.object(reader, 'platform_subtitles', return_value=(segments, 'zh', 'available')):
            result = self.process()
        folder = Path(result['metadata']).parent
        saved = json.loads((folder / 'segments.json').read_text(encoding='utf-8'))
        self.assertEqual((saved[0]['start'], saved[-1]['end']), (100, 120))
        self.assertEqual(len(saved), 3)
        self.assertEqual(result['coverage_check']['expected_duration_seconds'], 20)
        self.assertEqual(result['coverage_check']['first_speech_seconds'], 100)
        self.assertNotIn('范围外', Path(result['transcript']).read_text(encoding='utf-8'))
        self.assertFalse((self.root / f'{BV}-p1-full').exists())
        with patch.object(reader, 'platform_subtitles', side_effect=AssertionError('network')):
            self.assertEqual(self.process()['status'], 'cached')
        service = server.VideoService({'cache': str(self.root), 'python': sys.executable})
        self.assertIn('[00:01:40]', service.transcript(BV, 1, 100, 120)['transcript'])

    def test_interval_reuses_full_cache_without_overwriting(self):
        full = self.root / f'{BV}-p1-full'
        reader.save_json(full / 'metadata.json', {'cid': 1, 'source': 'bcut_online'})
        reader.save_json(full / 'segments.json', [{'start': 100, 'end': 120, 'text': '已缓存'}])
        (full / 'transcript.md').write_text('全片缓存', encoding='utf-8')
        before = (full / 'segments.json').read_bytes()
        with patch.object(reader, 'platform_subtitles', side_effect=AssertionError('network')):
            self.process()
        self.assertEqual(before, (full / 'segments.json').read_bytes())

    def test_range_validation_and_job_identity(self):
        service = server.VideoService({'cache': str(self.root), 'python': sys.executable})
        for start, end in [(None, 20), (10, None), (-1, 20), (20, 10), (10, 10),
                           (float('nan'), 20), (0, float('inf')), (True, 20)]:
            with self.subTest(start=start, end=end), self.assertRaises(ValueError):
                service.request(URL, [1], start_seconds=start, end_seconds=end)
        with self.assertRaises(ValueError):
            service.request(URL, [1, 2], start_seconds=10, end_seconds=20)
        full = service.request(URL, [1])
        interval = service.request(URL, [1], start_seconds=100, end_seconds=120)
        self.assertNotEqual(full, interval)
        with self.assertRaises(ValueError):
            reader.process_part(self.data, self.part, self.root, 'bcut', start_seconds=500, end_seconds=700)

    def test_interval_gap_uses_absolute_findings(self):
        check = reader.assess_coverage([{'start': 160, 'end': 180, 'text': '缺开头'}], 600,
                                      start_seconds=100, end_seconds=200)
        self.assertEqual(check['status'], 'needs_review')
        self.assertEqual(check['findings'][0]['from'], 100)
        self.assertIn('100-200 seconds', reader.coverage_description(check))

    def test_resumed_online_interval_offsets_once(self):
        folder = self.root / f'{BV}-p1-range-100-120'
        reader.save_json(folder / 'bcut-task.json', {'task_id': 'saved'})
        with patch('bcut_asr.transcribe', return_value=([
                {'start': 0, 'end': 20, 'text': '续传的区间'}], 'zh')) as asr:
            result = self.process()
        self.assertIsNone(asr.call_args.args[0])
        segments = json.loads((folder / 'segments.json').read_text(encoding='utf-8'))
        self.assertEqual((segments[0]['start'], segments[0]['end']), (100, 120))
        self.assertEqual(result['coverage_check']['status'], 'no_obvious_timing_anomaly')

    def test_forced_interval_clips_before_asr_and_bypasses_subtitles(self):
        from types import SimpleNamespace
        folder = self.root / f'{BV}-p1-range-100-120'
        reader.save_json(folder / 'metadata.json', {'cid': 1, 'source': 'old'})
        (folder / 'transcript.md').write_text('旧内容', encoding='utf-8')
        audio = folder / 'audio.m4a'
        clipped = folder / 'interval.wav'
        class Downloader:
            def __init__(self, options):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def extract_info(self, url, download):
                return {'title': '课', 'subtitles': {'zh': [{'ext': 'json', 'url': 'unused'}]}}
            def process_info(self, info):
                audio.write_bytes(b'audio')
            def prepare_filename(self, info):
                return str(audio)
        def clip(*args):
            clipped.write_bytes(b'interval')
            return clipped
        with patch.dict(sys.modules, {'yt_dlp': SimpleNamespace(YoutubeDL=Downloader)}), \
                patch.object(reader, 'require_runtime_package'), \
                patch.object(reader, 'platform_subtitles', side_effect=AssertionError('subtitles')), \
                patch.object(reader, 'clip_audio', side_effect=clip) as trim, \
                patch('bcut_asr.transcribe', return_value=([
                    {'start': 0, 'end': 20, 'text': '修补后的文字'}], 'zh')) as asr:
            result = self.process(force_transcribe=True)
        self.assertEqual(trim.call_args.args[2:], (100, 120))
        self.assertEqual(asr.call_args.args[0], clipped)
        self.assertFalse(audio.exists())
        self.assertFalse(clipped.exists())
        metadata = json.loads(Path(result['metadata']).read_text(encoding='utf-8'))
        self.assertFalse(metadata['boundary_text_may_extend'])
        self.assertIn('[00:01:40]', Path(result['transcript']).read_text(encoding='utf-8'))

    def test_queue_passes_interval_flags_and_cleans_only_its_interval(self):
        from unittest.mock import Mock
        service = server.VideoService({'cache': str(self.root), 'python': sys.executable})
        service.jobs = self.root/'jobs'
        worker = Mock(pid=123, poll=Mock(return_value=None))
        with patch.object(service, 'health', return_value={'status': 'ready'}), \
                patch.object(server.subprocess, 'Popen', return_value=worker) as spawn:
            job = service.start(URL, [1], start_seconds=100, end_seconds=120, force_transcribe=True)
            repeat = service.start(URL, [1], start_seconds=100, end_seconds=120, force_transcribe=True)
        self.assertEqual(job['task_id'], repeat['task_id'])
        self.assertIn('--force-transcribe', spawn.call_args.args[0])
        self.assertIn('--start-seconds', spawn.call_args.args[0])
        for suffix in ('full', 'range-100-120', 'range-200-220'):
            folder = self.root / f'{BV}-p1-{suffix}'
            folder.mkdir()
            (folder / 'interval.wav').write_bytes(b'temporary')
        service.cleanup_media({'request': job['request']})
        self.assertFalse((self.root / f'{BV}-p1-range-100-120/interval.wav').exists())
        self.assertTrue((self.root / f'{BV}-p1-full/interval.wav').exists())
        self.assertTrue((self.root / f'{BV}-p1-range-200-220/interval.wav').exists())


if __name__ == '__main__':
    unittest.main()
