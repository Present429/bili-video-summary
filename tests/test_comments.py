import importlib.util
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('video_comments', Path(__file__).resolve().parents[1] / 'comments.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
BV = 'BV1ySLc6QEcB'
VIDEO = {'aid': 123, 'title': 'Course', 'owner': {'mid': 42}}


def reply(rpid, text, children=None, count=0, mid=7):
    return {'rpid_str': str(rpid), 'root': 0, 'parent': 0, 'member': {'uname': 'Author', 'mid': mid},
            'content': {'message': text}, 'rcount': count, 'replies': children or [], 'like': 12, 'ctime': 100}


def listing(roots, end=False, nxt=2, mode=3):
    return {'cursor': {'is_end': end, 'next': nxt, 'mode': mode, 'all_count': 100}, 'replies': roots}


class CommentTests(unittest.TestCase):
    def read(self, data, **kwargs):
        with patch.object(module, 'api', side_effect=[VIDEO, data]) as api:
            result = module.read_comments(BV, **kwargs)
        return result, api

    def test_pins_previews_and_duplicate_ids_keep_original_text(self):
        root = reply(100, '资料在 https://example.com/course', [reply(101, '谢谢')], count=8, mid=42)
        data = listing([root])
        data['upper'] = {'top': root}
        result, _ = self.read(data)
        self.assertEqual([r['id'] for r in result['comments']], ['100', '101'])
        self.assertTrue(result['comments'][0]['pinned'])
        self.assertTrue(result['comments'][0]['is_uploader'])
        self.assertEqual(result['comments'][1]['root_id'], '100')
        self.assertEqual(result['threads_not_fully_read'][0]['reported_replies'], 8)
        self.assertEqual(len(result['threads_not_fully_read']), 1)
        self.assertFalse(result['exhaustive'])

    def test_keywords_match_replies_and_return_parent_context(self):
        result, _ = self.read(listing([reply(100, '看这个', [reply(101, 'Python course')])]),
                              keywords=['python', '教材'])
        self.assertEqual([r['id'] for r in result['comments']], ['101'])
        self.assertEqual(result['context'][0]['id'], '100')
        self.assertEqual(result['scanned_comments'], 2)

    def test_no_match_is_explicitly_not_global_search(self):
        result, _ = self.read(listing([reply(100, '无关内容')]), keywords=['教材'])
        self.assertEqual(result['comments'], [])
        self.assertEqual(result['next_cursor'], 2)
        self.assertFalse(result['exhaustive'])
        self.assertEqual(result['filter'], 'local_case_insensitive_any_term')

    def test_large_ids_are_strings_and_links_preserved(self):
        raw = reply(123456789012345678, '下载')
        raw['content']['jump_url'] = {'短链接': {'pc_url': 'https://example.com/resource'}}
        result, _ = self.read(listing([raw], end=True))
        item = result['comments'][0]
        self.assertEqual(item['id'], '123456789012345678')
        self.assertIn('comment_root_id=123456789012345678', item['url'])
        self.assertEqual(item['links'][0]['url'], 'https://example.com/resource')

    def test_new_sort_and_cursor_are_forwarded(self):
        result, api = self.read(listing([reply(100, 'new')], nxt=4, mode=2), sort='new', cursor=2)
        self.assertEqual(api.call_args.args[1]['mode'], 2)
        self.assertEqual(api.call_args.args[1]['next'], 2)
        self.assertEqual(result['next_cursor'], 4)

    def test_valid_empty_end_page_does_not_claim_entire_section_read(self):
        result, _ = self.read(listing([], end=True))
        self.assertEqual(result['status'], 'ready')
        self.assertTrue(result['listing_end'])
        self.assertFalse(result['exhaustive'])

    def test_partial_api_errors_keep_code_without_automatic_retries(self):
        with patch.object(module, 'api', side_effect=[VIDEO, module.CommentError('x/v2/reply/main', 'risk', -352)]) as api:
            result = module.read_comments(BV)
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['platform_code'], -352)
        self.assertEqual(api.call_count, 2)

    def test_success_without_pagination_is_not_an_empty_comment_section(self):
        result, _ = self.read({'replies': []})
        self.assertEqual(result['status'], 'blocked')

    def test_repeated_cursor_and_unhonored_sort_are_blocked(self):
        for data in [listing([], nxt=0), listing([reply(100, 'x')], mode=2), listing([], nxt=2)]:
            with self.subTest(data=data):
                result, _ = self.read(data)
                self.assertEqual(result['status'], 'blocked')

    def test_thread_pagination_keeps_root_context_and_next_page(self):
        root = reply(100, '资源汇总', count=42)
        result, api = self.read({'root': root, 'replies': [reply(105, '课件链接')],
                                 'page': {'num': 2, 'size': 20, 'count': 42}},
                                root_id='100', cursor=2, keywords=['课件'])
        self.assertEqual(api.call_args.args[0], 'x/v2/reply/reply')
        self.assertEqual(result['next_cursor'], 3)
        self.assertEqual(result['comments'][0]['root_id'], '100')
        self.assertEqual(result['context'][0]['text'], '资源汇总')

    def test_thread_root_and_page_must_match_request(self):
        for data in [{'root': reply(999, 'other')},
                     {'root': reply(100, 'root'), 'page': {'num': 0, 'size': 0}}]:
            result, _ = self.read(data, root_id='100')
            self.assertEqual(result['status'], 'blocked')

    def test_invalid_input_never_reaches_network(self):
        with patch.object(module, 'api') as api:
            for kwargs in [{'cursor': -1}, {'cursor': True}, {'sort': 'invalid'},
                           {'root_id': '../file'}, {'keywords': ['']}, {'keywords': ['x'] * 13}]:
                with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                    module.read_comments(BV, **kwargs)
            with self.assertRaises(ValueError):
                module.read_comments('../../file')
            api.assert_not_called()

    def test_api_reports_platform_code(self):
        with patch.object(module, 'urlopen', return_value=io.BytesIO(b'{"code":-403,"message":"denied"}')):
            with self.assertRaises(module.CommentError) as error:
                module.api('x/v2/reply/main', {})
        self.assertEqual(error.exception.code, -403)

    def test_api_preserves_network_failure_type(self):
        with patch.object(module, 'urlopen', side_effect=PermissionError('denied')):
            with self.assertRaises(module.CommentError) as error:
                module.api('x/v2/reply/main', {})
        self.assertEqual(str(error.exception), 'PermissionError')

    def test_invalid_json_is_reported_as_a_read_failure(self):
        with patch.object(module, 'urlopen', return_value=io.BytesIO(b'not JSON')):
            with self.assertRaises(module.CommentError) as error:
                module.api('x/v2/reply/main', {})
        self.assertIn('invalid JSON', str(error.exception))

    def test_empty_nonterminal_thread_is_not_reported_as_no_replies(self):
        result, _ = self.read({'root': reply(100, 'root'), 'replies': [],
                               'page': {'num': 1, 'size': 20, 'count': 42}}, root_id='100')
        self.assertEqual(result['status'], 'blocked')


if __name__ == '__main__':
    unittest.main()
