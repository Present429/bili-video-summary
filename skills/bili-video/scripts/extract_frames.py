"""Download only the selected part, extract requested frames, then remove video media."""
import argparse
import json
import math
from pathlib import Path

from read_video import HEADERS, SETTINGS, cache_root, catalog, identity, require_runtime_package, video_url
from video_library import seconds_stamp


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('url', type=video_url)
    parser.add_argument('--times', required=True, help='Comma-separated timestamps in seconds')
    parser.add_argument('--output', type=Path)
    parser.add_argument('--cookies', type=Path)
    parser.add_argument('--keep-media', action='store_true')
    args = parser.parse_args()
    times = sorted(set(float(x) for x in args.times.split(',')))
    if not times or not all(math.isfinite(t) and t >= 0 for t in times):
        parser.error('timestamps must be finite and nonnegative')
    bvid, page = identity(args.url)
    data = catalog(bvid, cache_root(), shared_root=Path(SETTINGS['cache']).resolve())
    if page is None and len(data['parts']) > 1:
        parser.error('分P视频请先指定 ?p=编号，再截取该P画面。')
    page = page or 1
    part = next((p for p in data['parts'] if p['page'] == page), None)
    if not part or max(times) >= part['duration_seconds']:
        parser.error('分P不存在或截图时间超出该P时长。')
    folder = (args.output.resolve() if args.output else cache_root() / 'frames') / f'{bvid}-p{page}'
    folder.mkdir(parents=True, exist_ok=True)
    frames = [{'seconds': t, 'path': str(folder / f'frame-{seconds_stamp(t)}.png')} for t in times]
    missing = [frame for frame in frames if not Path(frame['path']).exists()]
    if missing:
        require_runtime_package('yt_dlp')
        require_runtime_package('av')
        from yt_dlp import YoutubeDL
        import av
        options = {'quiet': True, 'no_warnings': True, 'noprogress': True, 'noplaylist': True,
                   'socket_timeout': 20, 'retries': 2,
                   'format': 'bestvideo[height<=1080][vcodec^=avc1]/bestvideo[height<=1080]/best',
                   'outtmpl': str(folder / 'visual.%(ext)s'), 'http_headers': HEADERS}
        if args.cookies:
            options['cookiefile'] = str(args.cookies.resolve())
        with YoutubeDL(options) as downloader:
            info = downloader.extract_info(f'https://www.bilibili.com/video/{bvid}?p={page}', download=True)
            video = Path(downloader.prepare_filename(info))
        with av.open(str(video)) as container:
            stream = container.streams.video[0]
            for requested in missing:
                container.seek(int(requested['seconds'] / stream.time_base), stream=stream)
                for frame in container.decode(stream):
                    if frame.time is not None and frame.time >= requested['seconds']:
                        encoder = av.CodecContext.create('png', 'w')
                        encoder.width, encoder.height, encoder.pix_fmt = frame.width, frame.height, 'rgb24'
                        packets = encoder.encode(frame.reformat(format='rgb24')) + encoder.encode(None)
                        Path(requested['path']).write_bytes(b''.join(bytes(packet) for packet in packets))
                        break
                else:
                    raise ValueError(f'No video frame at {requested["seconds"]} seconds')
        if not args.keep_media:
            video.unlink()
    print(json.dumps({'source': args.url, 'page': page, 'cached': not missing, 'frames': frames}, ensure_ascii=False))


if __name__ == '__main__':
    main()
