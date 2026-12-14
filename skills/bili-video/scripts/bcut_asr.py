"""Bcut ASR protocol; no dependency on BiliNote or another LLM API.

Protocol reference: JefferyHcool/BiliNote, backend/app/transcriber/bcut.py (MIT).
"""
import json
import time
from pathlib import Path
from urllib.request import Request, urlopen

BASE = 'https://member.bilibili.com/x/bcut/rubick-interface'


def call(path, data=None):
    payload = json.dumps(data).encode() if data is not None else None
    request = Request(BASE + path, data=payload, headers={
        'User-Agent': 'Bilibili/1.0.0 (https://www.bilibili.com)', 'Content-Type': 'application/json'})
    with urlopen(request, timeout=40) as response:
        result = json.load(response)
    if result.get('code') != 0:
        raise ValueError(f'必剪接口返回错误代码 {result.get("code")}；未切换其他转写服务。')
    return result['data']


def transcribe(audio, folder, limit=0, context=None):
    from read_video import SETTINGS, progress, require_runtime_package, save_json
    context = context if context is not None else {}
    task_file = folder / 'bcut-task.json'
    if task_file.exists():
        context.update(stage='asr_resume', path=str(task_file))
        task = json.loads(task_file.read_text(encoding='utf-8'))
    else:
        context.update(stage='check_runtime_access', path=str(Path(SETTINGS['runtime']) / 'av' / '__init__.py'))
        require_runtime_package('av')
        context.update(stage='convert_audio', path=str(folder / 'asr.mp3'))
        import av
        mp3 = folder / 'asr.mp3'
        progress('转换为单声道音频，准备上传必剪。')
        with av.open(str(audio)) as source, av.open(str(mp3), 'w') as target:
            stream = target.add_stream('libmp3lame', rate=16000)
            stream.layout, stream.bit_rate = 'mono', 64000
            resampler = av.AudioResampler(format='fltp', layout='mono', rate=16000)
            for frame in source.decode(audio=0):
                if limit and frame.time is not None and frame.time >= limit:
                    break
                for converted in resampler.resample(frame):
                    for packet in stream.encode(converted):
                        target.mux(packet)
            for converted in resampler.resample(None):
                for packet in stream.encode(converted):
                    target.mux(packet)
            for packet in stream.encode(None):
                target.mux(packet)
        context.update(stage='upload_audio', path=str(mp3))
        upload = call('/resource/create', {'type': 2, 'name': 'audio.mp3', 'size': mp3.stat().st_size,
                                          'ResourceFileType': 'mp3', 'model_id': '8'})
        etags = []
        with mp3.open('rb') as source:
            for url in upload['upload_urls']:
                # Signed upload URLs stay in memory and are never printed or passed to GPT.
                with urlopen(Request(url, data=source.read(upload['per_size']), method='PUT',
                                     headers={'Content-Type': 'application/octet-stream'}), timeout=60) as response:
                    etags.append(response.headers.get('Etag', '').strip('"'))
        completed = call('/resource/create/complete', {'InBossKey': upload['in_boss_key'],
                         'ResourceId': upload['resource_id'], 'Etags': ','.join(etags),
                         'UploadId': upload['upload_id'], 'model_id': '8'})
        context.update(stage='create_asr_task', path=str(task_file))
        created = call('/task', {'resource': completed['download_url'], 'model_id': '8'})
        task = {'task_id': created['task_id']}
        save_json(task_file, task)
        mp3.unlink(missing_ok=True)
    progress('等待必剪转写；中断后可复用任务编号继续查询。')
    context.update(stage='poll_asr_task', path=str(task_file))
    for attempt in range(150):
        result = call('/task/result?model_id=7&task_id=' + task['task_id'])
        if result['state'] == 4:
            body = json.loads(result['result']) if isinstance(result['result'], str) else result['result']
            segments = [{'start': u['start_time'] / 1000, 'end': u['end_time'] / 1000,
                         'text': u.get('transcript', '').strip()} for u in body.get('utterances', [])]
            if not any(s['text'] for s in segments):
                raise ValueError('必剪任务完成但没有有效文字；请核对音频语言及内容。')
            return segments, body.get('language', 'zh')
        if result['state'] == 3:
            task_file.unlink(missing_ok=True)
            raise ValueError('必剪转写任务失败；再次调用会重新创建任务。')
        if attempt % 10 == 0:
            progress(f'必剪转写等待 {attempt * 2} 秒。')
        time.sleep(2)
    raise ValueError('必剪转写超时，保留任务编号，下次继续查询。')
