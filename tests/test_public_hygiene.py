"""Guard the public source, pack data and documentation against process identifiers."""
from pathlib import Path
import re
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[1]
ALLOW = ROOT / '.layout-hygiene-allow'
RULE_ID = re.compile(r'\b[A-Z]{2,4}\.[A-Z]{1,2}\.[0-9]+\b')
LAYERS = re.compile(r'\b(?:CTM|CBM|RPO|DNW)\b', re.IGNORECASE)
DEVICE_PREFIX = re.compile(r'(?:\b(?:mimcap|nch_|pch_|rppoly|crtmom|rf_lvt)|_mac)', re.IGNORECASE)


def files():
    if not (ROOT / '.git').exists():
        return (path for path in ROOT.rglob('*') if path.is_file() and '__pycache__' not in path.parts)
    names = subprocess.check_output(
        ['git', 'ls-files', '--cached', '--others', '--exclude-standard', '-z'], cwd=ROOT)
    return (ROOT / name for name in set(names.decode().split('\0')) if name)


class PublicHygiene(unittest.TestCase):
    def test_no_process_rule_names_layers_or_device_prefixes(self):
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
                matches = {m.group() for pattern in (RULE_ID, LAYERS, DEVICE_PREFIX) for m in pattern.finditer(line)}
                if matches and (relative, line.strip()) not in allowed:
                    findings.append('%s:%d: %s' % (relative, number, ', '.join(sorted(matches))))
        self.assertEqual(findings, [], '\n'.join(findings))
