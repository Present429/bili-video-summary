"""Read one live page of public video comments. No cookies, media or disk cache."""
import json
import re
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

HEADERS = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://www.bilibili.com/'}


class CommentError(Exception):
    def __init__(self, stage, message, code=None):
        super().__init__(message)
        self.stage, self.code = stage, code


def api(path, params):
    try:
        request = Request('https://api.bilibili.com/' + path + '?' + urlencode(params), headers=HEADERS)
        with urlopen(request, timeout=20) as response:
            payload = json.load(response)
    except HTTPError as error:
        raise CommentError(path, f'HTTP {error.code}', error.code) from error
    except (URLError, OSError) as error:
        reason = getattr(error, 'reason', error)
        raise CommentError(path, type(reason).__name__, getattr(reason, 'winerror', None)) from error
    except ValueError as error:
        raise CommentError(path, 'Platform returned invalid JSON.') from error
    if payload.get('code') != 0:
        raise CommentError(path, payload.get('message') or 'Platform request failed.', payload.get('code'))
    if not isinstance(payload.get('data'), dict):
        raise CommentError(path, 'Platform returned no comment data.')
    return payload['data']


def comment_id(raw, field='rpid'):
    value = str(raw.get(field + '_str') or raw.get(field) or '0')
    if not re.fullmatch(r'[1-9][0-9]{0,24}', value):
        raise ValueError('Platform returned an invalid comment ID.')
    return value


def normalize(raw, bvid, owner, pinned=False, root=None):
    rpid = comment_id(raw)
    root = root or str(raw.get('root_str') or raw.get('root') or rpid)
    if root == '0':
        root = rpid
    member, content = raw.get('member') or {}, raw.get('content') or {}
    links = []
    for label, jump in (content.get('jump_url') or {}).items():
        target = (jump or {}).get('pc_url') or label
        if urlparse(target).scheme in ('http', 'https'):
            links.append({'label': label, 'url': target})
    result = {'id': rpid, 'root_id': root,
              'parent_id': str(raw.get('parent_str') or raw.get('parent') or '0'),
              'author': member.get('uname', ''),
              'is_uploader': str(member.get('mid', raw.get('mid', ''))) == owner,
              'pinned': pinned, 'created_at_unix': raw.get('ctime'), 'likes': raw.get('like', 0),
              'text': content.get('message', ''), 'links': links,
              'url': f'https://www.bilibili.com/video/{bvid}?comment_root_id={root}&comment_secondary_id={rpid}#reply{rpid}'}
    return result


def read_comments(bvid, sort='hot', cursor=0, root_id=None, keywords=None):
    if not re.fullmatch(r'BV[0-9A-Za-z]{10}', bvid):
        raise ValueError('A valid BV ID is required.')
    if sort not in ('hot', 'new') or type(cursor) is not int or not 0 <= cursor <= 100000:
        raise ValueError('Use hot/new sorting and a nonnegative cursor returned by this tool.')
    if root_id is not None and not re.fullmatch(r'[1-9][0-9]{0,24}', root_id):
        raise ValueError('root_id must be a comment ID string returned by this tool.')
    if keywords is not None and (not isinstance(keywords, list) or len(keywords) > 12
                                or any(not isinstance(k, str) or not k.strip() or len(k) > 80 for k in keywords)):
        raise ValueError('Use at most 12 nonempty search terms, each at most 80 characters.')
    keywords = [k.strip() for k in (keywords or [])]
    result = {'bvid': bvid, 'scope': 'video_comments_shared_across_parts',
              'sort': 'thread_default' if root_id else sort,
              'cursor': cursor, 'root_id': root_id, 'keywords': keywords,
              'fetched_at': datetime.now(timezone.utc).isoformat(), 'comments': [],
              'exhaustive': False, 'filter': 'local_case_insensitive_any_term' if keywords else 'none'}
    try:
        video = api('x/web-interface/view', {'bvid': bvid})
        owner = str(video['owner']['mid'])
        common = {'type': 1, 'oid': video['aid'], 'ps': 20}
        if root_id:
            page = cursor or 1
            data = api('x/v2/reply/reply', {**common, 'root': root_id, 'pn': page})
            root = data.get('root')
            if not root or comment_id(root) != root_id:
                raise CommentError('read_thread', 'Requested root was not returned; cannot verify this thread.')
            roots = [(root, False)]
            replies = data.get('replies') or []
            page_info = data.get('page') or {}
            if not page_info.get('size') or page_info.get('num') != page:
                raise CommentError('read_thread', 'Missing or inconsistent pagination; not evidence of no comments.')
            total = page_info.get('count', 0)
            next_cursor = page + 1 if page * page_info['size'] < total and replies else None
            listing_end = page * page_info['size'] >= total
            if not replies and not listing_end:
                raise CommentError('read_thread', 'Empty nonterminal reply page; access may be restricted.')
        else:
            data = api('x/v2/reply/main', {**common, 'mode': 3 if sort == 'hot' else 2, 'next': cursor})
            position = data.get('cursor') or {}
            if not isinstance(position.get('is_end'), bool):
                raise CommentError('read_comments', 'Missing pagination; not evidence of an empty comment section.')
            if position.get('mode') not in (None, 3 if sort == 'hot' else 2):
                raise CommentError('read_comments', 'Platform did not honor the requested sort order.')
            listing_end = position['is_end']
            next_cursor = position.get('next') if not listing_end else None
            if not listing_end and (type(next_cursor) is not int or next_cursor <= cursor):
                raise CommentError('read_comments', 'Platform returned a repeated or invalid cursor.')
            total = position.get('all_count')
            top = data.get('top') or {}
            roots = [(r, True) for r in [(data.get('upper') or {}).get('top'), top.get('upper'), top.get('admin')] if r]
            roots += [(r, False) for r in (data.get('hots') or []) + (data.get('replies') or [])]
            replies = []
            if not roots and not listing_end:
                raise CommentError('read_comments', 'Empty nonterminal page; comment access may be restricted.')
        seen, seen_roots, records, incomplete_threads = set(), set(), [], []
        def add(raw, pinned=False, root=None):
            item = normalize(raw, bvid, owner, pinned, root)
            if item['id'] in seen:
                return
            seen.add(item['id'])
            records.append(item)
            if not keywords or any(k.casefold() in item['text'].casefold() for k in keywords):
                result['comments'].append(item)
        for raw, pinned in roots:
            root = comment_id(raw)
            if root in seen_roots:
                continue
            seen_roots.add(root)
            add(raw, pinned)
            preview = replies if root_id else (raw.get('replies') or [])
            expected = raw.get('rcount', raw.get('count', 0)) or 0
            if root_id:
                expected = total
            for child in preview:
                add(child, root=root)
            if expected > len(preview):
                incomplete_threads.append({'root_id': root, 'reported_replies': expected,
                                           'replies_on_this_page': len(preview)})
        # Preserve parent context when a matching reply needs interpretation.
        matched_roots = {r['root_id'] for r in result['comments'] if r['id'] != r['root_id']}
        context = [r for r in records if r['id'] in matched_roots and r not in result['comments']]
        result.update(status='ready', title=video['title'], scanned_comments=len(records),
                      returned_comments=len(result['comments']), context=context,
                      platform_reported_count=total, next_cursor=next_cursor, listing_end=listing_end,
                      threads_not_fully_read=incomplete_threads,
                      limitations=['Live public API page only; deleted, hidden or login-only comments may be unavailable.',
                                   'Keyword filtering applies only to text read in this call, not a platform-wide search.',
                                   'Thread previews are partial; use root_id and its returned cursor to read more.',
                                   'No match in this page does not establish absence in the entire comment section.'])
    except CommentError as error:
        result.update(status='blocked', stage=error.stage, platform_code=error.code,
                      message=str(error), next_cursor=None,
                      recovery='Stop this scan; do not treat access/rate-limit failures as no matches. Do not automatically retry or read browser cookies.')
    return result
