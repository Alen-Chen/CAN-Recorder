"""Print every tr('...') msgid used in the package, for catalog maintenance."""
import io
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PAT = re.compile(r"tr\(\s*'((?:[^'\\]|\\.)*)'")


def main() -> int:
    ids = set()
    for base, dirs, files in os.walk(os.path.join(ROOT, 'canrecorder')):
        dirs[:] = [d for d in dirs if d != 'locales']
        for name in files:
            if not name.endswith('.py'):
                continue
            text = io.open(os.path.join(base, name), encoding='utf-8').read()
            ids.update(PAT.findall(text))
    for i in sorted(ids):
        print(i)
    print(f'# {len(ids)} msgids', file=sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
