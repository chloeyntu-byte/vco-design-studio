"""Guard the public source, pack data and documentation against design-rule identifiers (rule-ID shaped tokens).
Vendor-specific names are checked by the release gate outside this repository."""
from pathlib import Path
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
ALLOW = ROOT / '.hygiene-allow'
RULE_ID = re.compile(r'\b[A-Z]{2,4}\.[A-Z]{1,2}\.[0-9]+\b')


def _unpublished():
    """Paths that tools/publish_public.py never exports: private/ and private/publish.json ``exclude``."""
    import json
    out = ['private/']
    f = ROOT / 'private' / 'publish.json'
    if f.is_file():
        out += [str(x) for x in json.loads(f.read_text(encoding='utf-8')).get('exclude') or []]
    return out


def _published(path):
    rel = path.relative_to(ROOT).as_posix()
    return not any((rel + '/').startswith(p) if p.endswith('/') else rel == p for p in _unpublished())


def files():
    if not (ROOT / '.git').exists():
        return (path for path in ROOT.rglob('*') if path.is_file() and '__pycache__' not in path.parts and _published(path))
    names = subprocess.check_output(
        ['git', 'ls-files', '--cached', '--others', '--exclude-standard', '-z'], cwd=ROOT)
    return (ROOT / name for name in set(names.decode().split('\0')) if name and _published(ROOT / name))


class PublicHygiene(unittest.TestCase):
    def test_no_design_rule_ids(self):
        allowed = {tuple(line.split('\t', 1)) for line in ALLOW.read_text(encoding='utf-8').splitlines()
                   if line and not line.startswith('#')}
        findings = []
        for path in sorted(files()):
            if path in (ALLOW, Path(__file__)) or not path.is_file():
                continue
            try:
                source = path.read_text(encoding='utf-8')
            except UnicodeDecodeError:
                continue
            relative = path.relative_to(ROOT).as_posix()
            for number, line in enumerate(source.splitlines(), start=1):
                matches = {m.group() for pattern in (RULE_ID,) for m in pattern.finditer(line)}
                if matches and (relative, line.strip()) not in allowed:
                    findings.append('%s:%d: %s' % (relative, number, ', '.join(sorted(matches))))
        self.assertEqual(findings, [], '\n'.join(findings))
