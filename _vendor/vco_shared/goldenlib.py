"""Helpers shared by tools/check_vendor.py and the tests: materialise cds.lib golden cases, load golden files.
Standard library only (the Touchstone checks import numpy lazily)."""
import json
import os

ROOT_TOKEN = '<root>'


def materialize(case, root):
    """Create the case's directories, files and symbolic links under ``root``; returns (entry path, env)."""
    for d in case['dirs']:
        os.makedirs(os.path.join(root, d), exist_ok=True)
        with open(os.path.join(root, d, 'cdsinfo.tag'), 'w') as fh:
            fh.write('DMTYPE none\n')
    for rel, text in case['files'].items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w') as fh:
            fh.write(text.replace(ROOT_TOKEN, root))
    for rel, target in case['links'].items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        os.symlink(target, path)
    env = {k: v.replace(ROOT_TOKEN, root) for k, v in case['env'].items()}
    return os.path.join(root, case['entry']), env


def relativize(value, root):
    """Replace the materialisation root by ``<root>`` in strings, recursively."""
    if isinstance(value, str):
        return value.replace(root, ROOT_TOKEN)
    if isinstance(value, dict):
        return {k: relativize(v, root) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [relativize(v, root) for v in value]
    return value


def load_json(path):
    with open(path, encoding='utf-8') as fh:
        return json.load(fh)


def golden_files(golden, sub):
    d = os.path.join(golden, sub)
    return sorted(os.path.join(d, n) for n in os.listdir(d) if n.endswith('.json'))
