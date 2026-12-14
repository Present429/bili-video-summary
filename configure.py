"""Prepare local settings for the Bilibili video reader."""
import argparse
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def install(target, requirement_file):
    subprocess.run([sys.executable, '-m', 'pip', 'install', '--target', str(target),
                    '-r', str(ROOT / requirement_file)], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--install', action='store_true', help='Install MCP and media dependencies locally')
    parser.add_argument('--whisper', action='store_true', help='Also install the optional local Whisper runtime')
    parser.add_argument('--runtime', type=Path, default=ROOT / '.local' / 'runtime')
    parser.add_argument('--mcp-runtime', type=Path, default=ROOT / '.local' / 'mcp_runtime')
    parser.add_argument('--data-dir', type=Path, default=ROOT / '.local')
    args = parser.parse_args()
    if args.whisper and not args.install:
        parser.error('--whisper requires --install')
    local, runtime, mcp_runtime = (d.expanduser().resolve() for d in
                                    (args.data_dir, args.runtime, args.mcp_runtime))
    if args.install:
        install(mcp_runtime, 'requirements-mcp.txt')
        install(runtime, 'requirements-media.txt')
        if args.whisper:
            install(runtime, 'requirements-whisper.txt')
    for path in (runtime, mcp_runtime, local / 'models', local / 'cache'):
        path.mkdir(parents=True, exist_ok=True)
    python = str(Path(sys.executable).absolute())
    write_json(ROOT / 'settings.json', {
        'runtime': str(runtime), 'models': str(local / 'models'), 'cache': str(local / 'cache'),
        'default_engine': 'bcut', 'python': python, 'mcp_runtime': str(mcp_runtime),
    })
    write_json(ROOT / '.mcp.json', {'mcpServers': {'bili_video': {
        'type': 'stdio', 'command': python, 'args': [str(ROOT / 'server.py')], 'cwd': str(ROOT),
        'env': {'PYTHONUTF8': '1', 'PYTHONDONTWRITEBYTECODE': '1'},
    }}})
    print('Configured local STDIO server:', ROOT / 'server.py')


if __name__ == '__main__':
    main()
