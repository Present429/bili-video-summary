"""Explicit runtime smoke check: synthetic audio, MCP discovery."""
import asyncio
import json
import struct
import sys
import tempfile
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'skills/bili-video/scripts'))
import read_video as reader


def audio_check():
    with tempfile.TemporaryDirectory() as temp:
        folder = Path(temp)
        original = b''.join(struct.pack('<h', i % 30000) for i in range(16000*5))
        audio = folder / 'synthetic.wav'
        with wave.open(str(audio), 'wb') as out:
            out.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
            out.writeframes(original)
        clip = reader.clip_audio(audio, folder, 1.25, 2.75)
        with wave.open(str(clip), 'rb') as source:
            assert source.getnframes() == 24000, source.getnframes()
            assert source.readframes(24000) == original[20000*2:44000*2]
        print('PASS: real PyAV clip preserves exactly the requested 24000 PCM samples')
        stereo = folder / 'stereo.wav'
        with wave.open(str(stereo), 'wb') as out:
            out.setparams((2, 2, 44100, 0, 'NONE', 'not compressed'))
            out.writeframes(struct.pack('<hh', 1000, 2000) * (44100*3))
        clip = reader.clip_audio(stereo, folder, 1.25, 2.75)
        with wave.open(str(clip), 'rb') as source:
            assert source.getnframes() == 24000, source.getnframes()
            assert source.getnchannels() == 1
        # End-of-stream flush must also preserve a range ending at the source boundary.
        clip = reader.clip_audio(stereo, folder, 2.5, 3)
        with wave.open(str(clip), 'rb') as source:
            assert source.getnframes() == 8000, source.getnframes()
        print('PASS: stereo 44.1 kHz resampling and end-of-stream boundary')


async def protocol_check():
    sys.path.insert(0, reader.SETTINGS['mcp_runtime'])
    import site
    site.addsitedir(reader.SETTINGS['mcp_runtime'])
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    config = json.loads((ROOT / '.mcp.json').read_text(encoding='utf-8-sig'))['mcpServers']['bili_video']
    assert Path(config['cwd']).is_dir(), f"Configured cwd is unavailable: {config['cwd']}"
    assert Path(config['args'][0]).is_file(), f"Configured entry point is unavailable: {config['args'][0]}"
    async with stdio_client(StdioServerParameters(command=config['command'], args=config['args'],
                            cwd=config['cwd'], env=config.get('env'))) as streams:
        async with ClientSession(*streams) as session:
            await session.initialize()
            listing = await session.list_tools()
            tools = {t.name: t for t in listing.tools}
            assert {'search_transcripts', 'list_collection', 'start_task', 'read_transcript'} <= tools.keys()
            for name in ('start_task', 'read_transcript'):
                assert {'start_seconds', 'end_seconds'} <= tools[name].inputSchema['properties'].keys()
            assert 'include_progress' in tools['list_collection'].inputSchema['properties']
            result = await session.call_tool('search_transcripts', {'keywords': ['__smoke_no_match__']})
            assert not result.isError, result
            payload = json.loads(result.content[0].text)
            assert payload['scope'] == 'cached_transcripts_only'
            invalid = await session.call_tool('list_collection', {'url': 'https://example.com/private'})
            assert invalid.isError
            print(f'PASS: actual .mcp.json startup discovered {len(tools)} tools; search and restricted-URL calls verified')


if __name__ == '__main__':
    audio_check()
    asyncio.run(protocol_check())
