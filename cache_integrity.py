"""Commit and verify a transcript cache without exposing interrupted writes as hits."""
import hashlib
import json
import tempfile
from pathlib import Path


class IncompleteCacheError(ValueError):
    pass


def read_cache(folder):
    folder = Path(folder)
    marker = folder / '.cache-writing'
    if marker.exists():
        raise IncompleteCacheError('Transcript cache has an unfinished commit.')
    metadata_bytes = (folder / 'metadata.json').read_bytes()
    metadata = json.loads(metadata_bytes.decode('utf-8-sig'))
    if not isinstance(metadata, dict):
        raise IncompleteCacheError('Invalid cache metadata.')
    transcript = (folder / 'transcript.md').read_bytes()
    segment_path = folder / 'segments.json'
    segments = segment_path.read_bytes() if segment_path.exists() else None
    hashes = metadata.get('cache_sha256', {})
    if not isinstance(hashes, dict) or hashes and set(hashes) != {'transcript.md', 'segments.json'}:
        raise IncompleteCacheError('Invalid cache checksum manifest.')
    for name, expected in hashes.items():
        content = {'transcript.md': transcript, 'segments.json': segments}.get(name)
        if content is None or hashlib.sha256(content).hexdigest() != expected:
            raise IncompleteCacheError('Transcript cache content does not match its commit.')
    if marker.exists() or (folder / 'metadata.json').read_bytes() != metadata_bytes:
        raise IncompleteCacheError('Transcript cache changed while being read.')
    return metadata, transcript.decode('utf-8-sig'), json.loads(segments.decode('utf-8-sig')) if segments is not None else None


def write_cache(folder, metadata, segments, transcript):
    folder = Path(folder)
    contents = {'transcript.md': transcript.encode('utf-8'),
                'segments.json': json.dumps(segments, ensure_ascii=False).encode('utf-8')}
    committed = {**metadata, 'cache_sha256': {name: hashlib.sha256(data).hexdigest()
                                            for name, data in contents.items()}}
    contents['metadata.json'] = json.dumps(committed, ensure_ascii=False).encode('utf-8')
    # All files are staged first. A crash during replacement leaves the marker,
    # so every plugin reader rejects the unfinished cache until explicit retry.
    with tempfile.TemporaryDirectory(prefix='.cache-stage-', dir=folder) as temp:
        staging = Path(temp)
        for name, data in contents.items():
            (staging / name).write_bytes(data)
        marker = folder / '.cache-writing'
        marker.touch()
        for name in contents:
            (staging / name).replace(folder / name)
        marker.unlink()
