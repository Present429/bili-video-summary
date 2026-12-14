"""Read selected Bilibili parts; produce timestamped sources without LLM calls."""
import argparse
import html
import http.cookiejar
import importlib
import json
import math
import re
import sys
import time
import tempfile
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from video_library import range_suffix, validate_range
from cache_integrity import IncompleteCacheError, read_cache, write_cache
SETTINGS = json.loads((Path(__file__).resolve().parents[3] / 'settings.json').read_text(encoding='utf-8-sig'))
sys.path.insert(0, SETTINGS['runtime'])
HEADERS = {'User-Agent': 'Mozilla/5.0', 'Referer': 'https://www.bilibili.com/'}


def progress(message):
    print(message, file=sys.stderr, flush=True)


def error_message(error):
    if isinstance(error, HTTPError):
        return f'平台 HTTP {error.code}；请核对平台响应，不要与本机联网权限拦截混淆。'
    if isinstance(error, URLError):
        reason = error.reason
        if isinstance(reason, PermissionError) or getattr(reason, 'winerror', None) == 10013:
            return ('本机网络访问被拒绝（network_permission_denied），尚未收到平台响应；'
                    '请按执行工具的权限流程获准联网后重试，不能据此判定视频权限或字幕状态。')
        return f'网络连接失败（{type(reason).__name__}），尚不能判定视频权限或字幕状态。'
    if isinstance(error, PermissionError):
        return ('本地文件访问被拒绝（file_permission_denied）；请用执行工具对报错路径申请所需访问权限，'
                '获准后重试同一命令一次。不要据此判定无字幕、缓存缺失或依赖损坏。')
    if isinstance(error, ImportError):
        return ('依赖导入失败；请先检查同一解释器是否获准读取依赖目录，再核对缺失或不兼容问题。'
                '不要仅凭 ImportError 自动重装依赖或改成按标题总结。')
    if isinstance(error, ValueError):
        return str(error)
    return f'{type(error).__name__}：视频处理失败；请检查实际失败阶段。'


def error_details(error, context):
    details = {'error': type(error).__name__, 'message': error_message(error), **context}
    system_error = error.reason if isinstance(error, URLError) and isinstance(error.reason, OSError) else error
    filename = str(getattr(system_error, 'filename', '') or '')
    if filename and not filename.lower().startswith(('http:', 'https:')):
        details['path'] = filename
    for field in ('errno', 'winerror'):
        if getattr(system_error, field, None) is not None:
            details[field] = getattr(system_error, field)
    if isinstance(system_error, PermissionError):
        details['requires_permission'] = True
        details['recovery'] = 'request_execution_tool_permission_then_retry_same_command_once'
    if isinstance(error, ImportError):
        details['import_name'] = error.name
        details['import_reason'] = str(error)[:300]
    return details


def cache_root(output=None):
    return (output if output is not None else Path.cwd() / '.bili-video-cache').resolve()


def require_runtime_package(name):
    # Python may treat an unreadable package as an empty namespace and raise ImportError.
    path = Path(SETTINGS['runtime']) / name / '__init__.py'
    with path.open('rb') as source:
        source.read(1)


def check_environment(root):
    context = {}
    try:
        for name in ('yt_dlp', 'av'):
            context.update(stage='check_runtime_access', path=str(Path(SETTINGS['runtime']) / name / '__init__.py'))
            progress(f'环境检查：读取依赖 {name}')
            require_runtime_package(name)
            progress(f'环境检查：导入依赖 {name}')
            module = importlib.import_module(name)
            if name == 'yt_dlp' and not hasattr(module, 'YoutubeDL'):
                raise ImportError('YoutubeDL is unavailable', name=name)
            if name == 'av' and not hasattr(module, 'open'):
                raise ImportError('av.open is unavailable', name=name)
        context.update(stage='check_cache_write', path=str(root))
        progress('环境检查：检查专用缓存读写')
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=root) as probe:
            probe.write(b'check')
        return {'status': 'ready', 'python': sys.executable, 'runtime': SETTINGS['runtime'], 'cache': str(root)}
    except Exception as error:
        return {'status': 'blocked', **error_details(error, context)}


def video_url(value):
    p = urlparse(value)
    host = (p.hostname or '').lower()
    if p.scheme != 'https' or not (host == 'bilibili.com' or host.endswith('.bilibili.com') or host == 'b23.tv'):
        raise ValueError('请提供 HTTPS B站视频链接。')
    return value


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
    temporary.replace(path)


def request_json(url, cookies=None):
    jar = http.cookiejar.MozillaCookieJar()
    if cookies:
        jar.load(str(cookies), ignore_discard=True, ignore_expires=True)
    with build_opener(HTTPCookieProcessor(jar)).open(Request(url, headers=HEADERS), timeout=25) as response:
        return json.load(response)


def identity(url):
    if urlparse(url).hostname == 'b23.tv':
        with build_opener().open(Request(url, headers=HEADERS), timeout=20) as response:
            url = video_url(response.url)
    match = re.search(r'/video/(BV[0-9A-Za-z]{10})', url)
    if not match:
        raise ValueError('当前支持 BV 视频及其分P，不支持空间合集地址。')
    part = parse_qs(urlparse(url).query).get('p', [None])[-1]
    if part is not None and (not part.isdigit() or int(part) < 1):
        raise ValueError('分P编号必须为正整数。')
    return match[1], int(part) if part else None


def catalog(bvid, root, refresh=False, shared_root=None):
    path = root / 'catalog' / f'{bvid}.json'
    if path.exists() and not refresh:
        cached = json.loads(path.read_text(encoding='utf-8-sig'))
        if 'description' in cached:
            return cached
    if not refresh and shared_root and shared_root != root:
        shared = shared_root / 'catalog' / f'{bvid}.json'
        try:
            if shared.exists():
                cached = json.loads(shared.read_text(encoding='utf-8-sig'))
                if 'description' in cached:
                    return cached
        except (OSError, ValueError):
            progress('历史目录缓存不可读，将联网获取；新结果只写入当前工作区。')
    # Without cookies, this endpoint verifies public accessibility before online ASR.
    result = request_json('https://api.bilibili.com/x/web-interface/view?' + urlencode({'bvid': bvid}))
    if result.get('code') != 0:
        raise ValueError(f'公开视频目录不可访问（平台代码 {result.get("code")}）。')
    data = result['data']
    result = {'bvid': bvid, 'title': data['title'], 'description': data.get('desc', ''),
              'aid': data['aid'], 'public': True,
              'parts': [{'page': p['page'], 'cid': p['cid'], 'title': p['part'],
                         'duration_seconds': p['duration']} for p in data['pages']]}
    save_json(path, result)
    return result


def select_parts(parts, selection=None, keyword=None, url_part=None):
    if keyword:
        chosen = [p for p in parts if keyword.casefold() in p['title'].casefold()]
    else:
        numbers = set()
        if selection:
            for token in selection.split(','):
                bounds = token.strip().split('-')
                if len(bounds) > 2 or not all(s.isdigit() for s in bounds):
                    raise ValueError('使用 --parts 2,5,8-10 指定分P。')
                start, end = int(bounds[0]), int(bounds[-1])
                if not 1 <= start <= end <= len(parts):
                    raise ValueError('选择的分P超出目录范围。')
                numbers.update(range(start, end + 1))
        elif url_part:
            numbers.add(url_part)
        elif len(parts) == 1:
            numbers.add(1)
        chosen = [p for p in parts if p['page'] in numbers]
        if numbers - {p['page'] for p in chosen}:
            raise ValueError('指定分P不存在。')
    if (selection or keyword or url_part) and not chosen:
        raise ValueError('没有匹配的分P。')
    return chosen


def parse_subtitle(text, extension):
    if extension in ('json', 'json3'):
        data = json.loads(text)
        if 'body' in data:
            return [{'start': x['from'], 'end': x['to'], 'text': x['content']} for x in data['body'] if x.get('content')]
        return [{'start': x.get('tStartMs', 0) / 1000,
                 'end': (x.get('tStartMs', 0) + x.get('dDurationMs', 0)) / 1000,
                 'text': ''.join(y.get('utf8', '') for y in x.get('segs', []))}
                for x in data.get('events', []) if x.get('segs')]
    def seconds(stamp):
        return sum(float(x) * 60 ** i for i, x in enumerate(reversed(stamp.replace(',', '.').split(':'))))
    pattern = r'(\d{1,2}:\d{2}(?::\d{2})?[.,]\d+)\s*-->\s*(\d{1,2}:\d{2}(?::\d{2})?[.,]\d+)[^\n]*\n(.*?)(?=\n\s*\n|\Z)'
    return [{'start': seconds(m[1]), 'end': seconds(m[2]),
             'text': html.unescape(re.sub('<[^>]+>', '', m[3])).strip()}
            for m in re.finditer(pattern, text, re.S)]


def platform_subtitles(bvid, part, cookies=None):
    try:
        data = request_json('https://api.bilibili.com/x/player/v2?' + urlencode({'bvid': bvid, 'cid': part['cid']}), cookies)
        if data.get('code') != 0:
            return [], None, f'platform_error_{data.get("code")}'
        subtitles = data['data'].get('subtitle', {}).get('subtitles', [])
        subtitles.sort(key=lambda s: (not s.get('lan', '').startswith(('zh', 'ai-zh')), not s.get('lan', '').startswith('en')))
        for entry in subtitles:
            url = entry['subtitle_url']
            body = request_json('https:' + url if url.startswith('//') else url, cookies)
            segments = parse_subtitle(json.dumps(body), 'json')
            if segments:
                return segments, entry.get('lan'), 'available'
        return [], None, 'none_or_login_required'
    except (OSError, ValueError, KeyError):
        return [], None, 'request_failed'


def timestamp(value):
    value = int(value)
    return f'{value // 3600:02}:{value // 60 % 60:02}:{value % 60:02}'


def assess_coverage(segments, duration, limit=0, start_seconds=0, end_seconds=None):
    """Flag suspicious timing; silence and missing speech cannot be distinguished here."""
    if end_seconds is not None:
        shifted = [{**s, 'start': s['start'] - start_seconds, 'end': s['end'] - start_seconds} for s in segments]
        check = assess_coverage(shifted, end_seconds - start_seconds)
        check['requested_interval'] = {'start_seconds': start_seconds, 'end_seconds': end_seconds}
        for key in ('first_speech_seconds', 'last_speech_end_seconds'):
            if check.get(key) is not None:
                check[key] += start_seconds
        for finding in check.get('findings', []):
            for key in ('from', 'to', 'end'):
                if key in finding:
                    finding[key] += start_seconds
        return check
    expected = min(duration, limit) if limit and duration else limit or duration
    if not expected or not math.isfinite(expected) or expected <= 0:
        return {'version': 1, 'status': 'unavailable', 'reason': 'duration_unavailable',
                'semantic_completeness_verified': False}
    edge_threshold = max(5, min(90, expected * 0.05))
    gap_threshold = max(30, min(120, expected * 0.1))
    intervals, findings = [], []
    previous_start = -1
    invalid = 0
    for index, segment in enumerate(segments):
        if not segment.get('text', '').strip():
            continue
        try:
            start, end = float(segment['start']), float(segment['end'])
            if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start:
                raise ValueError('invalid interval')
        except (ValueError, TypeError, KeyError):
            invalid += 1
            continue
        if start < previous_start - 1:
            findings.append({'code': 'non_monotonic_timestamps', 'segment': index + 1})
        previous_start = start
        if not limit and end > expected + 2:
            findings.append({'code': 'time_exceeds_video', 'segment': index + 1, 'end': round(end, 2)})
        if start < expected:
            intervals.append((start, min(end, expected)))
    if invalid:
        findings.append({'code': 'invalid_timestamps', 'count': invalid})
    intervals.sort()
    first = intervals[0][0] if intervals else None
    last = max(end for _, end in intervals) if intervals else None
    largest_gap = 0
    if not intervals:
        findings.append({'code': 'no_timed_speech'})
    else:
        if first > edge_threshold:
            findings.append({'code': 'late_first_speech', 'from': 0, 'to': round(first, 2)})
        cursor = intervals[0][1]
        for start, end in intervals[1:]:
            largest_gap = max(largest_gap, start - cursor)
            if start - cursor > gap_threshold:
                findings.append({'code': 'long_internal_gap', 'from': round(cursor, 2), 'to': round(start, 2)})
            cursor = max(cursor, end)
        if expected - last > edge_threshold:
            findings.append({'code': 'early_last_speech', 'from': round(last, 2), 'to': round(expected, 2)})
    return {'version': 1, 'status': 'needs_review' if findings else 'no_obvious_timing_anomaly',
            'basis': 'segment_timestamps_only', 'semantic_completeness_verified': False,
            'expected_duration_seconds': expected, 'first_speech_seconds': first,
            'last_speech_end_seconds': last, 'trailing_gap_seconds': round(expected - last, 2) if last is not None else None,
            'max_internal_gap_seconds': round(largest_gap, 2), 'edge_threshold_seconds': round(edge_threshold, 2),
            'internal_gap_threshold_seconds': round(gap_threshold, 2),
            'finding_count': len(findings), 'findings': findings[:10], 'invalid_timestamp_count': invalid}


def coverage_description(check, limit=0):
    interval = check.get('requested_interval')
    scope = (f'{interval["start_seconds"]:g}-{interval["end_seconds"]:g} seconds' if interval
             else f'first {limit} seconds' if limit else 'full video')
    result = 'no obvious timing anomaly' if check['status'] == 'no_obvious_timing_anomaly' else 'timing requires review'
    return f'{scope} requested; {result}'


def compact_segments(segments):
    blocks = []
    previous = None
    for segment in segments:
        text = ' '.join(segment['text'].split())
        if not text or text == previous:
            continue
        previous = text
        if blocks and segment['start'] - blocks[-1]['start'] < 30 and len(blocks[-1]['text']) + len(text) <= 450:
            blocks[-1]['text'] += ' ' + text
        else:
            blocks.append({'start': segment['start'], 'text': text})
    return '\n'.join(f'[{timestamp(b["start"])}] {b["text"]}' for b in blocks)


def local_transcribe(audio, folder, title, limit):
    require_runtime_package('faster_whisper')
    from faster_whisper import WhisperModel
    checkpoint = folder / 'checkpoint.json'
    saved = json.loads(checkpoint.read_text(encoding='utf-8')) if checkpoint.exists() else {'segments': [], 'end': 0}
    segments, start = saved['segments'], saved['end']
    progress(f'本地转写，从 {timestamp(start)} 继续。')
    model = WhisperModel('base', device='cpu', compute_type='int8', download_root=SETTINGS['models'])
    clips = f'{start},{limit}' if limit else str(start)
    result, detected = model.transcribe(str(audio), beam_size=5, initial_prompt=title, clip_timestamps=clips)
    last_checkpoint = start
    for segment in result:
        segments.append({'start': segment.start, 'end': segment.end, 'text': segment.text.strip()})
        if segment.end - last_checkpoint >= 30:
            save_json(checkpoint, {'segments': segments, 'end': segment.end})
            last_checkpoint = segment.end
            progress(f'已转写至 {timestamp(segment.end)}')
    return segments, detected.language


def clip_audio(audio, folder, start, end):
    """Write only requested PCM samples; ASR timestamps are relative to this clip."""
    import wave
    require_runtime_package('av')
    import av
    target = folder / 'interval.wav'
    written = 0
    with av.open(str(audio)) as source, wave.open(str(target), 'wb') as output:
        output.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        stream = source.streams.audio[0]
        origin = float((stream.start_time or 0) * stream.time_base)
        resampler = av.AudioResampler(format='s16', layout='mono', rate=16000)
        for frame in source.decode(audio=0):
            if frame.time is None:
                raise ValueError('Audio timestamps unavailable for interval extraction.')
            for converted in resampler.resample(frame):
                position = converted.time - origin
                first = max(0, round((start - position) * 16000))
                last = min(converted.samples, round((end - position) * 16000))
                if last > first:
                    output.writeframesraw(bytes(converted.planes[0])[first*2:last*2])
                    written += last-first
            if frame.time - origin >= end:
                break
        else:
            for converted in resampler.resample(None):
                position = converted.time - origin
                first = max(0, round((start-position)*16000))
                last = min(converted.samples, round((end-position)*16000))
                if last > first:
                    output.writeframesraw(bytes(converted.planes[0])[first*2:last*2])
                    written += last-first
    if not written:
        raise ValueError('No audio samples in the requested interval.')
    return target


def select_interval(segments, start, end):
    selected = []
    for s in segments:
        a, b = float(s['start']), float(s['end'])
        if not math.isfinite(a) or not math.isfinite(b) or not 0 <= a < b:
            raise ValueError('Invalid source timestamps; interval cannot be verified.')
        if a < end and b > start:
            selected.append({**s, 'start': max(a, start), 'end': min(b, end)})
    return selected


def process_part(data, part, root, engine, cookies=None, limit=0, keep_media=False,
                 shared_root=None, context=None, start_seconds=None, end_seconds=None, force_transcribe=False):
    interval = validate_range(start_seconds, end_seconds)
    if force_transcribe and not interval:
        raise ValueError('Force transcription requires a time interval.')
    if interval and (limit or end_seconds > part['duration_seconds']):
        raise ValueError('Interval exceeds video duration or conflicts with sample mode.')
    context = context if context is not None else {}
    def mark(stage, path):
        context.update(stage=stage, path=str(path))
    bvid, page = data['bvid'], part['page']
    suffix = range_suffix(*interval) if interval else 'sample-' + str(limit) if limit else 'full'
    folder = root / f'{bvid}-p{page}-{suffix}'
    metadata_file, transcript_file = folder / 'metadata.json', folder / 'transcript.md'
    candidates = [folder]
    if shared_root and shared_root != root:
        candidates.append(shared_root / folder.name)
    for candidate in ([] if force_transcribe else candidates):
        mark('read_cache', candidate)
        try:
            metadata, transcript = candidate / 'metadata.json', candidate / 'transcript.md'
            if metadata.exists() and transcript.exists():
                cached, _, saved_segments = read_cache(candidate)
                if interval and cached.get('requested_interval') != {
                        'start_seconds': start_seconds, 'end_seconds': end_seconds}:
                    continue  # Old rounded folder names may belong to a different interval.
                if cached.get('cid') == part['cid']:
                    try:
                        if saved_segments is None:
                            raise ValueError('No segment timestamps')
                        check = assess_coverage(saved_segments, part['duration_seconds'], limit,
                                                start_seconds or 0, end_seconds)
                    except (OSError, ValueError, TypeError, KeyError):
                        check = {'version': 1, 'status': 'unavailable', 'reason': 'timestamp_data_unavailable',
                                 'semantic_completeness_verified': False}
                        if interval:
                            check['requested_interval'] = {'start_seconds': start_seconds, 'end_seconds': end_seconds}
                    return {'page': page, 'title': part['title'], 'status': 'cached', 'source': cached['source'],
                            'metadata': str(metadata), 'transcript': str(transcript),
                            'coverage': coverage_description(check, limit), 'coverage_check': check}
        except IncompleteCacheError:
            continue
        except (OSError, ValueError):
            if candidate == folder:
                raise
            progress(f'P{page}：历史文字缓存不可读，将在当前工作区重新提取。')
    mark('prepare_work_directory', folder)
    folder.mkdir(parents=True, exist_ok=True)
    url = f'https://www.bilibili.com/video/{bvid}?p={page}'
    progress(f'P{page}：读取字幕。')
    pending = folder / 'bcut-task.json'
    segments = []
    if interval and not force_transcribe:
        for cache in [root, *([shared_root] if shared_root and shared_root != root else [])]:
            full = cache / f'{bvid}-p{page}-full'
            if all((full / name).is_file() for name in ('metadata.json', 'segments.json', 'transcript.md')):
                try:
                    saved, _, full_segments = read_cache(full)
                except IncompleteCacheError:
                    continue
                if saved.get('cid') == part['cid']:
                    segments = full_segments
                    language, source, subtitle_status = saved.get('language'), saved['source'], 'reused_full_transcript'
                    break
    relative_audio = False
    if not segments and engine == 'bcut' and pending.exists():
        mark('asr_resume', pending)
        from bcut_asr import transcribe
        segments, language = transcribe(None, folder, limit, context=context)
        relative_audio = bool(interval)
        subtitle_status, source = 'resumed_online_task', 'bcut_online'
    elif not segments:
        mark('fetch_subtitles', folder)
        segments, language, subtitle_status = (([], None, 'forced_interval_transcription') if force_transcribe
                                               else platform_subtitles(bvid, part, cookies))
        source = 'platform_subtitles'
    if not segments:
        mark('check_runtime_access', Path(SETTINGS['runtime']) / 'yt_dlp' / '__init__.py')
        require_runtime_package('yt_dlp')
        mark('load_downloader', SETTINGS['runtime'])
        from yt_dlp import YoutubeDL
        options = {'quiet': True, 'no_warnings': True, 'noprogress': True, 'noplaylist': True,
                   'socket_timeout': 20, 'retries': 2, 'format': 'bestaudio/best',
                   'outtmpl': str(folder / 'audio.%(ext)s'), 'http_headers': HEADERS}
        if cookies:
            options['cookiefile'] = str(cookies.resolve())
        with YoutubeDL(options) as downloader:
            mark('fetch_video_info', folder)
            info = downloader.extract_info(url, download=False)
            captions = {} if force_transcribe else {**(info.get('automatic_captions') or {}), **(info.get('subtitles') or {})}
            for lang, entries in captions.items():
                if lang == 'danmaku':
                    continue
                for entry in entries:
                    if entry.get('ext') not in ('json', 'json3', 'srt', 'vtt'):
                        continue
                    try:
                        mark('fetch_subtitle_text', folder)
                        text = entry.get('data') or downloader.urlopen(entry['url']).read().decode('utf-8-sig')
                        segments = parse_subtitle(text, entry['ext'])
                    except (OSError, ValueError):
                        continue
                    if segments:
                        language, subtitle_status = lang, 'available'
                        break
                if segments:
                    break
            if not segments:
                progress(f'P{page}：字幕状态 {subtitle_status}，下载音频并使用 {engine} 转写。')
                mark('download_audio', folder)
                downloader.process_info(info)
                audio = Path(downloader.prepare_filename(info))
        if not segments:
            if interval:
                mark('clip_audio', folder / 'interval.wav')
                audio = clip_audio(audio, folder, *interval)
                relative_audio = True
            if engine == 'bcut':
                mark('asr_online', folder)
                from bcut_asr import transcribe
                segments, language = transcribe(audio, folder, limit, context=context)
                source = 'bcut_online'
            else:
                mark('asr_local', audio)
                segments, language = local_transcribe(audio, folder, info.get('title', part['title']), limit)
                source = 'local_whisper_base'
    if interval:
        if relative_audio:
            segments = [{**s, 'start': s['start'] + start_seconds, 'end': s['end'] + start_seconds} for s in segments]
        segments = select_interval(segments, *interval)
    segments = [s for s in segments if s['text'].strip()]
    if not segments:
        raise ValueError('没有取得有效语音文字；没有生成笔记。')
    mark('assess_coverage', folder / 'segments.json')
    check = assess_coverage(segments, part['duration_seconds'], limit, start_seconds or 0, end_seconds)
    if check.get('invalid_timestamp_count'):
        raise ValueError('转写含无效时间戳，未将其标记为完整提取。')
    segments = [s for s in segments if not limit or s['start'] < limit]
    if not segments:
        raise ValueError('请求范围内没有取得有效语音文字。')
    mark('write_transcript', transcript_file)
    body = compact_segments(segments)
    metadata = {'title': data['title'], 'part_title': part['title'], 'page': page, 'bvid': bvid, 'cid': part['cid'],
                'url': url, 'source': source, 'subtitle_status': subtitle_status, 'language': language,
                'duration_seconds': part['duration_seconds'], 'requested_scope':
                    f'{start_seconds:g}-{end_seconds:g} seconds' if interval else f'first {limit} seconds' if limit else 'full video',
                'coverage': coverage_description(check, limit), 'coverage_check': check,
                'segments': len(segments), 'visual_analysis': False, 'external_llm_api': False,
                'compact_body_chars': len(body), 'segment_lines_chars': sum(len(s['text']) + 12 for s in segments)}
    if interval:
        metadata['requested_interval'] = {'start_seconds': start_seconds, 'end_seconds': end_seconds}
        metadata['boundary_text_may_extend'] = not relative_audio
    text = f'# {data["title"]} / P{page} {part["title"]}\n\n来源：{url}\n覆盖检查：{metadata["coverage"]}\n时间检查不能证明逐字无误或没有遗漏。\n\n{body}\n'
    mark('commit_cache', folder)
    write_cache(folder, metadata, segments, text)
    mark('cleanup_media', folder)
    (folder / 'checkpoint.json').unlink(missing_ok=True)
    (folder / 'bcut-task.json').unlink(missing_ok=True)
    if not keep_media:
        for path in folder.iterdir():
            if path.is_file() and (path.name.startswith('audio.') or path.name in ('asr.mp3', 'interval.wav')):
                path.unlink()
    return {'page': page, 'title': part['title'], 'status': 'ready', 'source': source,
            'metadata': str(metadata_file), 'transcript': str(transcript_file),
            'coverage': metadata['coverage'], 'coverage_check': check}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('url', type=video_url, nargs='?')
    parser.add_argument('--doctor', action='store_true', help='Check dependencies and cache without downloading media')
    parser.add_argument('--output', type=Path, help='Default: .bili-video-cache in the current workspace')
    parser.add_argument('--list-parts', action='store_true')
    parser.add_argument('--read-description', action='store_true', help='Read public video title and description only')
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--parts')
    selection.add_argument('--match', help='Match part title without downloading other parts')
    parser.add_argument('--refresh-catalog', action='store_true')
    parser.add_argument('--engine', choices=['local', 'bcut'])
    parser.add_argument('--cookies', type=Path)
    parser.add_argument('--sample-seconds', type=int, default=0)
    parser.add_argument('--start-seconds', type=float)
    parser.add_argument('--end-seconds', type=float)
    parser.add_argument('--force-transcribe', action='store_true', help='Retranscribe only the selected interval, bypassing cached text/subtitles')
    parser.add_argument('--keep-media', action='store_true')
    args = parser.parse_args()
    if args.sample_seconds < 0:
        parser.error('--sample-seconds 必须非负')
    interval = validate_range(args.start_seconds, args.end_seconds)
    if interval and args.sample_seconds:
        parser.error('区间处理不能与样本模式同时使用。')
    if args.force_transcribe and not interval:
        parser.error('--force-transcribe 仅用于指定时间区间。')
    started = time.monotonic()
    root = cache_root(args.output)
    if args.doctor:
        health = check_environment(root)
        print(json.dumps(health, ensure_ascii=False))
        if health['status'] != 'ready':
            sys.exit(1)
        return
    if not args.url:
        parser.error('请提供视频链接，或使用 --doctor 检查环境。')
    shared_root = Path(SETTINGS['cache']).resolve() if args.output is None else None
    bvid, url_part = identity(args.url)
    try:
        data = catalog(bvid, root, args.refresh_catalog or args.read_description, shared_root)
    except Exception as error:
        print(json.dumps({'status': 'failed', **error_details(error, {
            'stage': 'read_or_fetch_catalog', 'path': str(root / 'catalog' / f'{bvid}.json')})}, ensure_ascii=False))
        sys.exit(1)
    if args.read_description:
        print(json.dumps({'status': 'ready', 'bvid': bvid, 'title': data['title'],
                          'description': data.get('description', '')}, ensure_ascii=False))
        return
    chosen = select_parts(data['parts'], args.parts, args.match, url_part)
    if interval and len(chosen) != 1:
        raise ValueError('区间处理必须选择一个分P。')
    if args.list_parts or not chosen:
        print(json.dumps({'status': 'catalog', 'title': data['title'], 'bvid': bvid,
                          'description': data.get('description', ''),
                          'parts': [{k: p[k] for k in ('page', 'title', 'duration_seconds')} for p in data['parts']]}, ensure_ascii=False))
        return
    engine = args.engine or ('local' if args.cookies else SETTINGS.get('default_engine', 'local'))
    outputs, errors = [], []
    for part in chosen:
        context = {}
        try:
            outputs.append(process_part(data, part, root, engine, args.cookies, args.sample_seconds,
                                        args.keep_media, shared_root, context, args.start_seconds, args.end_seconds,
                                        args.force_transcribe))
        except Exception as error:
            errors.append({'page': part['page'], **error_details(error, context)})
    status = 'partial' if errors else ('needs_review' if any(
        p['coverage_check']['status'] != 'no_obvious_timing_anomaly' for p in outputs) else 'ready')
    print(json.dumps({'status': status, 'parts': outputs, 'errors': errors,
                      'elapsed_seconds': round(time.monotonic() - started, 2)}, ensure_ascii=False))
    if errors:
        sys.exit(1)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        progress(error_message(error))
        sys.exit(1)

