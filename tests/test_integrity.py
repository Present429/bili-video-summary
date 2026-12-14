import hashlib
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT/'skills/bili-video/scripts'))
import cache_integrity as cache
import read_video as reader
import server
import video_library as library
import extract_frames

BV = 'BV1bK411W797'
URL = f'https://www.bilibili.com/video/{BV}'


class IntegrityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.folder = self.root/f'{BV}-p1-full'
        self.folder.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def test_every_interrupted_commit_is_rejected_by_all_readers_then_repairable(self):
        original = Path.replace
        for failure in ('transcript.md', 'segments.json', 'metadata.json'):
            with self.subTest(failure=failure):
                cache.write_cache(self.folder, {'source': 'old'}, [{'start':0,'end':1,'text':'old'}], 'old')
                def replace(path, destination):
                    if path.name == failure:
                        raise OSError('simulated interrupted replacement')
                    return original(path, destination)
                with patch.object(Path, 'replace', replace), self.assertRaises(OSError):
                    cache.write_cache(self.folder, {'source':'new'}, [{'start':0,'end':1,'text':'new'}], 'new')
                with self.assertRaises(cache.IncompleteCacheError):
                    cache.read_cache(self.folder)
                self.assertEqual(library.search_transcripts(self.root, ['old','new'])['results'], [])
                service = server.VideoService({'cache':str(self.root), 'python':sys.executable})
                with self.assertRaises(cache.IncompleteCacheError):
                    service.transcript(BV,1)
                cache.write_cache(self.folder, {'source':'new'}, [{'start':0,'end':1,'text':'new'}], 'new')
                metadata, text, segments = cache.read_cache(self.folder)
                self.assertEqual((metadata['source'],text,segments[0]['text']), ('new','new','new'))
                self.assertFalse(list(self.folder.glob('.cache-stage-*')))

    def test_staging_failure_preserves_previous_commit(self):
        cache.write_cache(self.folder, {}, [{'start':0,'end':1,'text':'old'}], 'old')
        original = Path.write_bytes
        def write(path, data):
            if path.name == 'segments.json' and '.cache-stage-' in str(path):
                raise OSError('staging failed')
            return original(path,data)
        with patch.object(Path, 'write_bytes', write), self.assertRaises(OSError):
            cache.write_cache(self.folder, {}, [], 'new')
        self.assertEqual(cache.read_cache(self.folder)[1], 'old')

    def test_checksums_reject_modified_content_even_without_marker(self):
        cache.write_cache(self.folder, {}, [{'start':0,'end':1,'text':'old'}], 'old')
        (self.folder/'transcript.md').write_text('tampered')
        with self.assertRaises(cache.IncompleteCacheError):
            cache.read_cache(self.folder)

    def test_reader_reextracts_incomplete_commit(self):
        (self.folder/'metadata.json').write_text('{"cid":1,"source":"old"}')
        (self.folder/'transcript.md').write_text('old')
        (self.folder/'.cache-writing').touch()
        with patch.object(reader,'platform_subtitles',return_value=([
                {'start':0,'end':60,'text':'new'}], 'zh','available')):
            result = reader.process_part({'bvid':BV,'title':'test'},
                      {'page':1,'cid':1,'title':'part','duration_seconds':60},self.root,'bcut')
        self.assertEqual(result['status'], 'ready')
        self.assertIn('new',cache.read_cache(self.folder)[1])

    def test_malformed_segments_do_not_break_other_search_results(self):
        for index, segments in enumerate(([{'start':0,'end':1,'text':None}], [None],
                                         [{'start':0,'end':1,'text':'keyword'}]), 1):
            folder = self.root/f'{BV}-p{index}-full'
            folder.mkdir(exist_ok=True)
            cache.write_cache(folder, {}, segments, 'text')
        result = library.search_transcripts(self.root, ['keyword'])
        self.assertEqual(result['total_matches'],1)
        self.assertEqual(result['results'][0]['page'],3)
        self.assertEqual(len(result['skipped']),2)

    def test_late_corruption_cannot_publish_hits_or_hide_valid_duplicates(self):
        match = {'start': 0, 'end': 1, 'text': 'keyword'}
        cache.write_cache(self.folder, {'source': 'broken'}, [match, None], 'broken')
        sample = self.root / f'{BV}-p1-sample-5'
        sample.mkdir()
        cache.write_cache(sample, {'source': 'valid'}, [match], 'valid')
        result = library.search_transcripts(self.root, ['keyword'])
        self.assertEqual(result['scanned_parts'], 1)
        self.assertEqual(result['total_matches'], 1)
        self.assertEqual(result['results'][0]['source'], 'valid')
        self.assertEqual([item['cache'] for item in result['skipped']], [self.folder.name])

    def test_completed_cache_reused_without_dependency_probe_or_worker(self):
        cache.write_cache(self.folder, {}, [{'start':0,'end':1,'text':'old'}], 'old')
        service = server.VideoService({'cache':str(self.root),'python':sys.executable})
        request = service.request(URL,[1])
        task_id = hashlib.sha256(json.dumps(request,sort_keys=True).encode()).hexdigest()[:32]
        service.jobs = self.root/'jobs'
        service.jobs.mkdir()
        service.save(service.job_path(task_id), {'id':task_id,'request':request,'status':'completed',
                     'created':time.time(),'result':{'status':'ready','parts':[
                     {'metadata':str(self.folder/'metadata.json'),'transcript':str(self.folder/'transcript.md')}]}})
        with patch.object(service,'health',side_effect=AssertionError('dependency probe')), \
                patch.object(server.subprocess,'Popen') as spawn:
            self.assertEqual(service.start(URL,[1])['status'],'completed')
        spawn.assert_not_called()

    def test_invalid_records_do_not_block_queue_and_are_reported(self):
        service = server.VideoService({'cache':str(self.root),'python':sys.executable})
        service.jobs = self.root/'jobs'
        service.jobs.mkdir()
        for i, text in enumerate(('{}','[]','null','{','{"status":"running"}')):
            (service.jobs/f'{i:032x}.json').write_text(text)
        with patch.object(service,'health',return_value={'status':'ready'}), \
                patch.object(server.subprocess,'Popen',return_value=Mock(pid=123,poll=Mock(return_value=None))):
            result = service.start(URL,[1])
            self.assertEqual(result['status'],'running')
            service.tick()
        with patch.object(service,'run_reader',return_value={'status':'ready'}):
            health = service.health()
        self.assertEqual(len(health['invalid_task_records']),5)
        self.assertTrue(health['automatic_cleanup_paused'])
        self.assertEqual(len(list(service.jobs.glob('*.json'))),6)

    def test_frame_names_preserve_distinct_seconds(self):
        times = [10000.01,10000.04]
        for t in times:
            (self.folder/f'frame-{library.seconds_stamp(t)}.png').write_bytes(b'png')
        output = self.root/'frames'/f'{BV}-p1'
        output.mkdir(parents=True)
        for t in times:
            (output/f'frame-{library.seconds_stamp(t)}.png').write_bytes(b'png')
        import io
        from contextlib import redirect_stdout
        text = io.StringIO()
        with patch.object(sys,'argv',['frames',URL,'--times',','.join(map(str,times)),'--output',str(self.root/'frames')]), \
                patch.object(extract_frames,'catalog',return_value={'parts':[{'page':1,'duration_seconds':20000}]}), \
                redirect_stdout(text):
            extract_frames.main()
        frames = json.loads(text.getvalue())['frames']
        self.assertNotEqual(frames[0]['path'],frames[1]['path'])
        self.assertTrue(all(Path(frame['path']).is_file() for frame in frames))


if __name__ == '__main__':
    unittest.main()
