"""Local transcript search and public course catalogs; no model API or media download."""
import json
import math
import re
from decimal import Decimal
from pathlib import Path, PureWindowsPath
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen
from cache_integrity import read_cache


def validate_range(start=None, end=None):
    if start is None and end is None:
        return None
    if (type(start) not in (int, float) or type(end) not in (int, float)
            or not math.isfinite(start) or not math.isfinite(end) or not 0 <= start < end):
        raise ValueError('Provide finite seconds with 0 <= start_seconds < end_seconds.')
    return float(start) or 0.0, float(end)


def seconds_stamp(value):
    text = format(Decimal(str(float(value) or 0.0)), 'f')
    return text.rstrip('0').rstrip('.') if '.' in text else text


def range_suffix(start, end):
    return f'range-{seconds_stamp(start)}-{seconds_stamp(end)}'


def search_transcripts(root, keywords, limit=20, offset=0, bvid=None):
    if (not isinstance(keywords, list) or not 1 <= len(keywords) <= 20
            or any(not isinstance(k, str) or not k.strip() or len(k) > 100 for k in keywords)):
        raise ValueError('Provide 1-20 nonempty keywords (up to 100 characters each).')
    if type(limit) is not int or not 1 <= limit <= 50 or type(offset) is not int or offset < 0:
        raise ValueError('Use limit 1-50 and a nonnegative offset.')
    if bvid is not None and not re.fullmatch(r'BV[0-9A-Za-z]{10}', bvid):
        raise ValueError('Invalid BV ID.')
    root = Path(root).resolve()
    words = list(dict.fromkeys(k.strip().casefold() for k in keywords))
    hits, seen, skipped = [], set(), []
    scanned = 0
    for folder in sorted(root.glob(f'{bvid or "BV*"}-p*')):
        match = re.fullmatch(r'(BV[0-9A-Za-z]{10})-p(\d+)-(?:full|sample-\d+|range-[\d.]+-[\d.]+)', folder.name)
        if not match or bvid and match[1] != bvid:
            continue
        files = [folder / name for name in ('metadata.json', 'segments.json', 'transcript.md')]
        if any(not p.resolve().is_relative_to(root) for p in files):
            skipped.append({'cache': folder.name, 'reason': 'linked_outside_cache'})
            continue
        try:
            metadata, _, segments = read_cache(folder)
            if not isinstance(segments, list):
                raise ValueError('Incomplete cache')
            cache_hits = {}
            for i, segment in enumerate(segments):
                if not isinstance(segment, dict) or not isinstance(segment.get('text'), str):
                    raise ValueError('Invalid transcript segment')
                text = segment['text']
                start, end = float(segment['start']), float(segment['end'])
                if not math.isfinite(start) or not math.isfinite(end) or not 0 <= start < end:
                    continue
                folded = text.casefold()
                score = sum(w in folded for w in words)
                key = (match[1], int(match[2]), start, end, text)
                if not score or key in seen or key in cache_hits:
                    continue
                context = ' '.join(s['text'] for s in segments[max(0, i-1):i+2]
                                   if isinstance(s, dict) and isinstance(s.get('text'), str))
                cache_hits[key] = {'bvid': match[1], 'page': int(match[2]), 'title': metadata.get('title'),
                                   'part_title': metadata.get('part_title'), 'start_seconds': start, 'end_seconds': end,
                                   'text': text, 'context': context,
                                   'url': f'https://www.bilibili.com/video/{match[1]}?p={match[2]}&t={int(start)}',
                                   'source': metadata.get('source'), 'requested_scope': metadata.get('requested_scope'),
                                   'coverage_check': metadata.get('coverage_check'), 'score': score}
        except (OSError, ValueError, TypeError, KeyError) as error:
            skipped.append({'cache': folder.name, 'reason': type(error).__name__})
            continue
        scanned += 1
        seen.update(cache_hits)
        hits.extend(cache_hits.values())
    hits.sort(key=lambda h: (-h['score'], h['bvid'], h['page'], h['start_seconds']))
    next_offset = offset + limit if offset + limit < len(hits) else None
    return {'status': 'ready', 'scope': 'cached_transcripts_only', 'match': 'any_keyword',
            'scanned_parts': scanned, 'skipped': skipped, 'total_matches': len(hits),
            'results': hits[offset:offset+limit], 'next_offset': next_offset}


def course_progress(root, bvid, jobs):
    catalog_path = root / 'catalog' / f'{bvid}.json'
    expected = {}
    try:
        if catalog_path.resolve().is_relative_to(root):
            catalog = json.loads(catalog_path.read_text(encoding='utf-8-sig'))
            if catalog['bvid'] == bvid:
                parts = catalog['parts']
                if all(type(part['page']) is int and part['page'] > 0 for part in parts):
                    expected = {part['page']: part.get('cid') for part in parts}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass  # No usable local part list. Keep the total unknown.

    transcribed, unreadable = [], []
    for folder in root.glob(f'{bvid}-p*-full'):
        match = re.fullmatch(rf'{bvid}-p([1-9]\d*)-full', folder.name)
        if not match:
            continue
        page = int(match[1])
        if expected and page not in expected:
            continue
        try:
            if any(not (folder / name).resolve().is_relative_to(root)
                   for name in ('metadata.json', 'transcript.md', 'segments.json')):
                raise ValueError('Linked cache file')
            metadata, transcript, _ = read_cache(folder)
            if (not transcript.strip() or metadata.get('bvid', bvid) != bvid
                    or metadata.get('page', page) != page or metadata.get('requested_interval') is not None
                    or metadata.get('requested_scope', 'full video') != 'full video'
                    or expected.get(page) is not None and metadata.get('cid', expected[page]) != expected[page]):
                raise ValueError('Cache does not match the full part')
        except (OSError, ValueError):
            unreadable.append(page)
            continue
        coverage = metadata.get('coverage_check')
        review = not isinstance(coverage, dict) or coverage.get('status') != 'no_obvious_timing_anomaly'
        part = {'page': page, 'needs_review': review}
        note = metadata.get('notes_path')
        if isinstance(note, str) and (name := PureWindowsPath(note).name) not in ('', '.', '..'):
            part['note_name_hint'] = name
        transcribed.append(part)

    remaining = sorted(expected.keys() - {part['page'] for part in transcribed}) if expected else None
    tasks = []
    for job in jobs:
        request = job['request']
        item = {'task_id': job['id'], 'status': job['status'], 'parts': request['parts'], 'engine': request['engine']}
        if 'start_seconds' in request:
            item.update(start_seconds=request['start_seconds'], end_seconds=request['end_seconds'],
                        force_transcribe=request.get('force_transcribe', False))
        result = job.get('result', {})
        if job['status'] == 'failed' and isinstance(result.get('stage'), str):
            item['stage'] = result['stage']
        tasks.append(item)
    return {'parts_total': len(expected) if expected else None,
            'transcribed_parts': sorted(transcribed, key=lambda part: part['page']),
            'remaining_parts': remaining, 'unreadable_parts': sorted(unreadable), 'tasks': tasks}


def fetch_json(url):
    with urlopen(Request(url, headers={'User-Agent': 'Mozilla/5.0',
                                     'Referer': 'https://www.bilibili.com/'}), timeout=25) as response:
        result = json.load(response)
    if result.get('code') != 0:
        raise ValueError(f'Public collection unavailable (platform code {result.get("code")}).')
    return result['data']


def list_collection(url, page=1):
    if type(page) is not int or page < 1:
        raise ValueError('Page must be a positive integer.')
    parsed = urlparse(url)
    if (parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port not in (None, 443)
            or parsed.hostname not in ('space.bilibili.com', 'www.bilibili.com', 'bilibili.com')):
        raise ValueError('Provide a public HTTPS Bilibili collection or BV link.')
    query = parse_qs(parsed.query)
    size = 30
    video = re.fullmatch(r'/video/(BV[0-9A-Za-z]{10})/?', parsed.path)
    if video:
        data = fetch_json('https://api.bilibili.com/x/web-interface/view?' + urlencode({'bvid': video[1]}))
        season = data.get('ugc_season')
        if not season:
            return {'status': 'no_collection', 'entries': [], 'next_page': None}
        entries = [e for s in season.get('sections', []) for e in s.get('episodes', [])]
        title, total = season.get('title'), len(entries)
        entries = entries[(page-1)*size:page*size]
    else:
        modern = re.fullmatch(r'/(\d+)/lists/(\d+)/?', parsed.path)
        old = re.fullmatch(r'/(\d+)/channel/(collectiondetail|seriesdetail)/?', parsed.path)
        if parsed.hostname != 'space.bilibili.com' or not (modern or old):
            raise ValueError('Use a space lists/collectiondetail/seriesdetail URL, or a BV in the collection.')
        if modern:
            mid, sid = modern.groups()
            kind = query.get('type', ['season'])[-1]
        else:
            mid, style = old.groups()
            sid = query.get('sid', [''])[-1]
            kind = 'series' if style == 'seriesdetail' else 'season'
        if not sid.isdigit() or kind not in ('season', 'series'):
            raise ValueError('Invalid collection ID or type.')
        # Endpoint shapes verified against yt-dlp's Bilibili collection extractors.
        if kind == 'season':
            endpoint = 'x/polymer/web-space/seasons_archives_list'
            params = {'mid': mid, 'season_id': sid, 'page_num': page, 'page_size': size}
        else:
            endpoint = 'x/series/archives'
            params = {'mid': mid, 'series_id': sid, 'pn': page, 'ps': size, 'sort': 'asc'}
        data = fetch_json('https://api.bilibili.com/' + endpoint + '?' + urlencode(params))
        entries, total = data['archives'], int(data['page']['total'])
        title = data.get('meta', {}).get('name')
    result = []
    for index, entry in enumerate(entries, (page-1)*size+1):
        bv = entry.get('bvid') or entry.get('arc', {}).get('bvid')
        if not isinstance(bv, str) or not re.fullmatch(r'BV[0-9A-Za-z]{10}', bv):
            raise ValueError('Collection entry lacks a valid BV ID; catalog is incomplete.')
        result.append({'index': index, 'bvid': bv, 'title': entry.get('title'),
                       'duration_seconds': entry.get('duration', entry.get('arc', {}).get('duration')),
                       'url': f'https://www.bilibili.com/video/{bv}'})
    if not result and (page-1)*size < total:
        raise ValueError('Collection pagination returned an unexpected empty page.')
    return {'status': 'catalog', 'title': title, 'total': total, 'page': page, 'page_size': size,
            'entries': result, 'next_page': page+1 if page*size < total else None,
            'scope': 'public_catalog_only', 'transcription_started': False}
