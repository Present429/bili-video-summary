import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError

SCRIPTS = Path(__file__).resolve().parents[1] / 'skills' / 'bili-video' / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import read_video as reader
import bcut_asr


class ReaderTests(unittest.TestCase):
    def test_real_import_error_keeps_module_and_original_reason(self):
        error = ImportError("cannot import name 'YoutubeDL'", name='yt_dlp')
        details = reader.error_details(error, {'stage': 'load_downloader'})
        self.assertEqual(details['import_name'], 'yt_dlp')
        self.assertIn('YoutubeDL', details['import_reason'])
        self.assertNotIn('requires_permission', details)

    def test_runtime_entrypoint_read_distinguishes_denial_from_missing_file(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(reader.SETTINGS, {'runtime': temp}):
            path = Path(temp) / 'yt_dlp/__init__.py'
            with self.assertRaises(FileNotFoundError):
                reader.require_runtime_package('yt_dlp')
            path.parent.mkdir()
            path.write_text('# package', encoding='utf-8')
            reader.require_runtime_package('yt_dlp')
            with patch.object(Path, 'open', side_effect=PermissionError(13, 'denied', str(path))):
                with self.assertRaises(PermissionError):
                    reader.require_runtime_package('yt_dlp')

    def test_first_extraction_reports_dependency_read_permission_before_import(self):
        with tempfile.TemporaryDirectory() as temp:
            root, context = Path(temp), {}
            denied_path = str(Path(reader.SETTINGS['runtime']) / 'yt_dlp/__init__.py')
            with patch.object(reader, 'platform_subtitles', return_value=([], None, 'none_or_login_required')), \
                    patch.object(reader, 'require_runtime_package', side_effect=PermissionError(13, 'denied', denied_path)):
                with self.assertRaises(PermissionError) as caught:
                    reader.process_part({'bvid': 'BV1bK411W797', 'title': '课程'}, self.parts[1], root,
                                        'bcut', context=context)
            details = reader.error_details(caught.exception, context)
            self.assertEqual(details['stage'], 'check_runtime_access')
            self.assertEqual(details['path'], denied_path)
            self.assertTrue(details['requires_permission'])
            self.assertEqual(details['error'], 'PermissionError')
            self.assertFalse((root / 'BV1bK411W797-p2-full/metadata.json').exists())

    def test_timing_check_flags_premature_end_instead_of_full_coverage(self):
        check = reader.assess_coverage([{'start': 0, 'end': 100, 'text': '前半段'}], 600)
        self.assertEqual(check['status'], 'needs_review')
        self.assertIn('early_last_speech', [f['code'] for f in check['findings']])
        self.assertEqual(check['trailing_gap_seconds'], 500)
        self.assertIn('requires review', reader.coverage_description(check))

    def test_timing_check_flags_long_internal_gap_as_question_not_proven_omission(self):
        check = reader.assess_coverage([
            {'start': 0, 'end': 80, 'text': '开头'},
            {'start': 400, 'end': 599, 'text': '结尾'}], 600)
        self.assertIn('long_internal_gap', [f['code'] for f in check['findings']])
        self.assertFalse(check['semantic_completeness_verified'])

    def test_overlapping_segments_do_not_create_false_gaps(self):
        check = reader.assess_coverage([
            {'start': 0, 'end': 300, 'text': '长段'},
            {'start': 100, 'end': 150, 'text': '重叠段'},
            {'start': 200, 'end': 600, 'text': '后段'}], 600)
        self.assertEqual(check['status'], 'no_obvious_timing_anomaly')
        self.assertEqual(check['max_internal_gap_seconds'], 0)
        self.assertFalse(check['semantic_completeness_verified'])

    def test_sample_is_checked_against_requested_sample_duration(self):
        check = reader.assess_coverage([{'start': 0, 'end': 12.2, 'text': '样本'}], 3600, 12)
        self.assertEqual(check['expected_duration_seconds'], 12)
        self.assertEqual(check['status'], 'no_obvious_timing_anomaly')
        self.assertIn('first 12 seconds', reader.coverage_description(check, 12))

    def test_invalid_timestamp_and_missing_duration_never_pass(self):
        check = reader.assess_coverage([{'start': float('nan'), 'end': 60, 'text': '无效'}], 60)
        self.assertEqual(check['status'], 'needs_review')
        self.assertEqual(check['invalid_timestamp_count'], 1)
        self.assertEqual(reader.assess_coverage([], 0)['status'], 'unavailable')

    def test_cached_truncation_is_reported_without_network_or_retranscription(self):
        import io
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            folder = root / 'BV1bK411W797-p2-full'
            reader.save_json(folder / 'metadata.json', {'cid': 102, 'source': 'bcut_online', 'coverage': 'full video'})
            reader.save_json(folder / 'segments.json', [{'start': 0, 'end': 10, 'text': '提前结束'}])
            (folder / 'transcript.md').write_text('旧转写', encoding='utf-8')
            with patch.object(reader, 'platform_subtitles', side_effect=AssertionError('network')):
                result = reader.process_part({'bvid': 'BV1bK411W797', 'title': '课程'}, self.parts[1], root, 'bcut')
            self.assertEqual(result['status'], 'cached')
            self.assertEqual(result['coverage_check']['status'], 'needs_review')
            self.assertEqual((folder / 'transcript.md').read_text(encoding='utf-8'), '旧转写')
            reader.save_json(root / 'catalog/BV1bK411W797.json', {
                'bvid': 'BV1bK411W797', 'title': '课程', 'description': '简介', 'parts': self.parts})
            output = io.StringIO()
            with patch.object(sys, 'argv', ['read_video.py', 'https://www.bilibili.com/video/BV1bK411W797',
                                           '--parts', '2', '--output', str(root)]), redirect_stdout(output), \
                    patch.object(reader, 'request_json', side_effect=AssertionError('network')):
                reader.main()
            self.assertEqual(json.loads(output.getvalue())['status'], 'needs_review')

    def test_sample_does_not_silently_drop_invalid_timestamp_before_checking(self):
        with tempfile.TemporaryDirectory() as temp:
            root, context = Path(temp), {}
            with patch.object(reader, 'platform_subtitles', return_value=([
                    {'start': 0, 'end': 12, 'text': '有效文字'},
                    {'start': float('nan'), 'end': 13, 'text': '无效时间'}], 'zh', 'available')):
                with self.assertRaises(ValueError):
                    reader.process_part({'bvid': 'BV1bK411W797', 'title': '课程'}, self.parts[1], root,
                                        'bcut', limit=12, context=context)
            self.assertEqual(context['stage'], 'assess_coverage')
            self.assertFalse((root / 'BV1bK411W797-p2-sample-12/metadata.json').exists())

    def test_network_error_does_not_expose_signed_upload_url(self):
        with HTTPError('https://upload.example/audio?token=secret', 403, 'forbidden', {}, None) as error:
            details = reader.error_details(error, {'stage': 'upload_audio', 'path': 'asr.mp3'})
        self.assertEqual(details['path'], 'asr.mp3')
        self.assertNotIn('token=secret', json.dumps(details))

    def test_network_permission_denial_is_not_reported_as_video_restriction(self):
        reason = PermissionError(13, 'blocked')
        reason.winerror = 10013
        error = URLError(reason)
        message = reader.error_message(error)
        self.assertIn('network_permission_denied', message)
        self.assertIn('尚未收到平台响应', message)
        details = reader.error_details(error, {'stage': 'fetch_subtitles'})
        self.assertEqual(details['errno'], 13)
        self.assertEqual(details['winerror'], 10013)

    def test_http_rejection_and_file_denial_remain_distinct(self):
        with HTTPError('https://example.com', 403, 'forbidden', {}, None) as error:
            message = reader.error_message(error)
        self.assertIn('HTTP 403', message)
        self.assertNotIn('network_permission_denied', message)
        self.assertIn('本地文件访问', reader.error_message(PermissionError(13, 'blocked')))

    def setUp(self):
        self.parts = [{'page': i, 'cid': 100 + i, 'title': f'课程{i}', 'duration_seconds': 60}
                      for i in range(1, 6)]

    def test_default_work_files_belong_to_current_workspace(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(Path, 'cwd', return_value=Path(temp)):
            self.assertEqual(reader.cache_root(), Path(temp).resolve() / '.bili-video-cache')

    def test_first_catalog_needs_no_existing_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            root, shared = Path(temp) / 'project', Path(temp) / 'old-chat'
            response = {'code': 0, 'data': {'title': '课程', 'desc': '这是视频简介', 'aid': 1,
                        'pages': [{'page': 1, 'cid': 101, 'part': '第一P', 'duration': 60}]}}
            with patch.object(reader, 'request_json', return_value=response):
                data = reader.catalog('BV1bK411W797', root, shared_root=shared)
            self.assertEqual(data['parts'][0]['cid'], 101)
            self.assertEqual(data['description'], '这是视频简介')
            self.assertTrue((root / 'catalog/BV1bK411W797.json').exists())
            self.assertFalse(shared.exists())

    def test_read_description_refreshes_catalog_without_transcribing(self):
        import io
        from contextlib import redirect_stdout
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            reader.save_json(root / 'catalog/BV1bK411W797.json', {
                'bvid': 'BV1bK411W797', 'title': '旧标题', 'parts': self.parts})
            response = {'code': 0, 'data': {'title': '新标题', 'desc': '新简介', 'aid': 1,
                        'pages': [{'page': 1, 'cid': 101, 'part': '第一P', 'duration': 60}]}}
            output = io.StringIO()
            with patch.object(reader, 'request_json', return_value=response) as fetch, \
                    patch.object(reader, 'process_part', side_effect=AssertionError('transcription')), \
                    patch.object(sys, 'argv', ['read_video.py', 'https://www.bilibili.com/video/BV1bK411W797',
                                               '--read-description', '--output', str(root)]), \
                    redirect_stdout(output):
                reader.main()
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(json.loads(output.getvalue()), {
                'status': 'ready', 'bvid': 'BV1bK411W797', 'title': '新标题', 'description': '新简介'})

    def test_legacy_catalog_without_description_is_refetched(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            reader.save_json(root / 'catalog/BV1bK411W797.json', {
                'bvid': 'BV1bK411W797', 'title': '旧目录', 'parts': self.parts})
            response = {'code': 0, 'data': {'title': '课程', 'desc': '视频简介', 'aid': 1,
                        'pages': [{'page': 1, 'cid': 101, 'part': '第一P', 'duration': 60}]}}
            with patch.object(reader, 'request_json', return_value=response) as fetch:
                data = reader.catalog('BV1bK411W797', root)
            self.assertEqual(data['description'], '视频简介')
            fetch.assert_called_once()

    def test_shared_cache_is_reused_without_writing_to_either_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root, shared = Path(temp) / 'project', Path(temp) / 'old-chat'
            data = {'bvid': 'BV1bK411W797', 'title': '课程', 'description': '简介', 'parts': self.parts}
            reader.save_json(shared / 'catalog/BV1bK411W797.json', data)
            folder = shared / 'BV1bK411W797-p2-full'
            reader.save_json(folder / 'metadata.json', {'cid': 102, 'source': 'bcut_online'})
            (folder / 'transcript.md').write_text('完整转写', encoding='utf-8')
            before = {p: p.read_bytes() for p in shared.rglob('*') if p.is_file()}
            with patch.object(reader, 'request_json', side_effect=AssertionError('network')):
                cached = reader.catalog(data['bvid'], root, shared_root=shared)
                result = reader.process_part(cached, self.parts[1], root, 'bcut', shared_root=shared)
            self.assertEqual(result['status'], 'cached')
            self.assertFalse(root.exists())
            self.assertEqual(before, {p: p.read_bytes() for p in shared.rglob('*') if p.is_file()})

    def test_unreadable_shared_cache_does_not_prevent_fresh_extraction(self):
        with tempfile.TemporaryDirectory() as temp:
            root, shared = Path(temp) / 'project', Path(temp) / 'old-chat'
            metadata = shared / 'BV1bK411W797-p2-full/metadata.json'
            reader.save_json(metadata, {'cid': 102, 'source': 'bcut_online'})
            metadata.with_name('transcript.md').write_text('旧文字', encoding='utf-8')
            original_read = Path.read_bytes
            def read(path, *args, **kwargs):
                if path == metadata:
                    raise PermissionError(13, 'denied', str(path))
                return original_read(path, *args, **kwargs)
            with patch.object(Path, 'read_bytes', read), patch.object(reader, 'platform_subtitles', return_value=([
                    {'start': 0, 'end': 2, 'text': '重新取得的文字'}], 'zh', 'available')):
                result = reader.process_part({'bvid': 'BV1bK411W797', 'title': '课程'}, self.parts[1],
                                             root, 'bcut', shared_root=shared)
            self.assertEqual(result['status'], 'ready')
            self.assertIn('重新取得的文字', Path(result['transcript']).read_text(encoding='utf-8'))
            self.assertEqual(metadata.with_name('transcript.md').read_text(encoding='utf-8'), '旧文字')

    def test_directory_denial_records_exact_stage_and_path_before_subtitle_request(self):
        with tempfile.TemporaryDirectory() as temp:
            root, context = Path(temp), {}
            folder = root / 'BV1bK411W797-p2-full'
            error = PermissionError(13, 'denied', str(folder))
            with patch.object(Path, 'mkdir', side_effect=error), patch.object(reader, 'platform_subtitles') as subtitles:
                with self.assertRaises(PermissionError) as caught:
                    reader.process_part({'bvid': 'BV1bK411W797', 'title': '课程'}, self.parts[1],
                                        root, 'bcut', context=context)
            details = reader.error_details(caught.exception, context)
            self.assertEqual(details['stage'], 'prepare_work_directory')
            self.assertEqual(details['path'], str(folder))
            self.assertEqual(details['errno'], 13)
            subtitles.assert_not_called()

    def test_no_subtitles_downloads_audio_transcribes_and_removes_media(self):
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            folder = root / 'BV1bK411W797-p2-full'
            audio = folder / 'audio.m4a'
            class Downloader:
                def __init__(self, options):
                    self.options = options
                def __enter__(self):
                    return self
                def __exit__(self, *args):
                    pass
                def extract_info(self, url, download):
                    if not url.endswith('?p=2') or download:
                        raise AssertionError('wrong part or duplicated download')
                    return {'title': '第二P', 'subtitles': {}, 'automatic_captions': {}}
                def process_info(self, info):
                    audio.write_bytes(b'audio')
                def prepare_filename(self, info):
                    return str(audio)
            with patch.dict(sys.modules, {'yt_dlp': SimpleNamespace(YoutubeDL=Downloader)}), \
                    patch.object(reader, 'require_runtime_package'), \
                    patch.object(reader, 'platform_subtitles', return_value=([], None, 'none_or_login_required')), \
                    patch.object(bcut_asr, 'transcribe', return_value=([
                        {'start': 0, 'end': 59, 'text': '完整音频转写内容'}], 'zh')) as asr:
                result = reader.process_part({'bvid': 'BV1bK411W797', 'title': '课程'}, self.parts[1], root, 'bcut')
            asr.assert_called_once()
            self.assertEqual(asr.call_args.args[0], audio)
            self.assertEqual(result['source'], 'bcut_online')
            self.assertFalse(audio.exists())
            metadata = json.loads(Path(result['metadata']).read_text(encoding='utf-8'))
            self.assertEqual(metadata['requested_scope'], 'full video')
            self.assertEqual(metadata['coverage_check']['status'], 'no_obvious_timing_anomaly')
            self.assertFalse(metadata['coverage_check']['semantic_completeness_verified'])
            self.assertFalse(metadata['external_llm_api'])
            self.assertIn('完整音频转写内容', Path(result['transcript']).read_text(encoding='utf-8'))

    def test_catalog_does_not_silently_transcribe_first_part(self):
        self.assertEqual(reader.select_parts(self.parts), [])

    def test_parts_ranges_and_duplicate_selection_preserve_course_order(self):
        chosen = reader.select_parts(self.parts, '5,2-3,2')
        self.assertEqual([p['page'] for p in chosen], [2, 3, 5])

    def test_url_part_and_title_selection(self):
        self.assertEqual(reader.select_parts(self.parts, url_part=3)[0]['cid'], 103)
        self.assertEqual(reader.select_parts(self.parts, keyword='课程4')[0]['page'], 4)
        self.assertEqual(reader.identity('https://www.bilibili.com/video/BV1bK411W797?p=3&vd_source=test'), ('BV1bK411W797', 3))

    def test_invalid_parts_are_rejected(self):
        for value in ['0', '6', '4-2', '../2', '1-999999999']:
            with self.subTest(value=value), self.assertRaises(ValueError):
                reader.select_parts(self.parts, value)

    def test_readable_subtitles_preserve_content_and_timing(self):
        text = 'WEBVTT\n\n00:01.000 --> 00:03.500\n<c>第一条</c>\n\n00:04.000 --> 00:06.000\n第二条\n'
        segments = reader.parse_subtitle(text, 'vtt')
        self.assertEqual([s['text'] for s in segments], ['第一条', '第二条'])
        self.assertEqual(segments[0]['start'], 1)
        self.assertEqual(segments[-1]['end'], 6)

    def test_compaction_drops_only_adjacent_repetition(self):
        segments = [{'start': i, 'end': i + 1, 'text': t} for i, t in enumerate(['概念A', '概念A', '例子B', '概念A'])]
        result = reader.compact_segments(segments)
        self.assertIn('概念A 例子B 概念A', result)
        self.assertLess(len(result), sum(len(s['text']) + 12 for s in segments))

    def test_repeated_request_needs_no_network_or_asr(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            data = {'bvid': 'BV1bK411W797', 'title': '课程', 'description': '简介', 'parts': self.parts}
            reader.save_json(root / 'catalog' / 'BV1bK411W797.json', data)
            folder = root / 'BV1bK411W797-p2-full'
            reader.save_json(folder / 'metadata.json', {'cid': 102, 'source': 'platform_subtitles'})
            (folder / 'transcript.md').write_text('已缓存内容', encoding='utf-8')
            with patch.object(reader, 'request_json', side_effect=AssertionError('unexpected network')):
                cached_catalog = reader.catalog(data['bvid'], root)
                result = reader.process_part(cached_catalog, self.parts[1], root, 'bcut')
            self.assertEqual(result['status'], 'cached')
            self.assertEqual((folder / 'transcript.md').read_text(encoding='utf-8'), '已缓存内容')

    def test_public_subtitle_path_does_not_import_downloader_or_asr(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch.object(reader, 'platform_subtitles', return_value=([
                    {'start': 0, 'end': 2, 'text': '课程内容'}], 'zh', 'available')):
                result = reader.process_part({'bvid': 'BV1bK411W797', 'title': '课程'}, self.parts[1], Path(temp), 'bcut')
            self.assertEqual(result['source'], 'platform_subtitles')
            metadata = json.loads(Path(result['metadata']).read_text(encoding='utf-8'))
            self.assertEqual(metadata['page'], 2)
            self.assertFalse(metadata['external_llm_api'])

    def test_online_task_resume_does_not_upload_audio_again(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            reader.save_json(root / 'bcut-task.json', {'task_id': 'test-task'})
            result = {'state': 4, 'result': json.dumps({'utterances': [
                {'start_time': 1000, 'end_time': 2000, 'transcript': '已完成内容'}]})}
            with patch.object(bcut_asr, 'call', return_value=result) as call:
                segments, _ = bcut_asr.transcribe(None, root)
            self.assertEqual(call.call_count, 1)
            self.assertTrue(call.call_args[0][0].startswith('/task/result?'))
            self.assertEqual(segments[0]['start'], 1)

    def test_local_checkpoint_keeps_finished_segments_and_resumes_at_end(self):
        from types import SimpleNamespace
        segment = SimpleNamespace(start=35, end=40, text='后半段')
        class FakeModel:
            def __init__(self, *args, **kwargs):
                pass
            def transcribe(self, audio, **kwargs):
                self.asserted_clips = kwargs['clip_timestamps']
                if self.asserted_clips != '35':
                    raise AssertionError(self.asserted_clips)
                return iter([segment]), SimpleNamespace(language='zh')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            reader.save_json(root / 'checkpoint.json', {
                'segments': [{'start': 0, 'end': 35, 'text': '前半段'}], 'end': 35})
            with patch.dict(sys.modules, {'faster_whisper': SimpleNamespace(WhisperModel=FakeModel)}), \
                    patch.object(reader, 'require_runtime_package'):
                segments, _ = reader.local_transcribe('audio', root, '标题', 0)
            self.assertEqual([s['text'] for s in segments], ['前半段', '后半段'])


if __name__ == '__main__':
    unittest.main()
