"""Per-structure coefficients of the automatic design: one number (or record) per PDK and structure.

    {pdk | "*": {"<family>/<variant>" | "<family>" | "default": {key: value}}}       ("*": the same on every PDK)

Where they come from, a later source replacing an earlier one for the same entry:

1. the core table ``data/coefficients.json`` of the repository or the private overlay root (docs/OVERLAY.md): the
   numbers measured on a PDK, per structure and PDK-wide (``default``);
2. ``coefficients.json`` of a structure pack written before the pack kind ``autodesign`` (``family`` = the pack's own);
3. ``coefficients.json`` of the usable autodesign packs: technology-neutral entries only (``"*"``).

Without any of them the caller's own defaults hold.
"""
from __future__ import annotations

import json
from collections.abc import Mapping

from ..kernel import overlay, packs

ANY_PDK = packs.ANY_PDK


def _own(pack):
    """{pdk: {structure: {key: value}}} of one pack's coefficient file: the entries of its own family."""
    out = {}
    for pdk, by in sorted(pack.coefficients().items()):
        if pdk.startswith('_') or not isinstance(by, dict):
            continue
        for struct, vals in by.items():
            if isinstance(vals, dict) and (struct == 'family' or struct.split('/')[0] == pack.family):
                out.setdefault(pdk, {})[pack.family if struct == 'family' else struct] = vals
    return out


def table(key):
    """{pdk: {'<family>/<variant>' | '<family>' | 'default': value}} of one coefficient. Cached until the installed
    pack set changes."""
    def build():
        from . import recipes
        out = {}
        core = overlay.path('data/coefficients.json')
        for pdk, by in sorted((json.loads(core.read_text(encoding='utf-8')) if core.is_file() else {}).items()):
            if pdk.startswith('_') or not isinstance(by, dict):
                continue
            for struct, vals in by.items():
                if isinstance(vals, dict) and key in vals:
                    out.setdefault(pdk, {})[struct] = vals[key]
        own = sorted(packs.installed('schematic'), key=lambda p: p.id)
        own += [p for p in sorted(packs.installed(recipes.KIND), key=lambda p: p.id) if not recipes.problems(p)]
        for p in own:
            for pdk, by in _own(p).items():
                if p.kind == recipes.KIND and pdk != ANY_PDK:
                    continue                    # a number of one technology is not the pack's to give (`pack verify`)
                for struct, vals in by.items():
                    if key in vals:
                        out.setdefault(pdk, {})[struct] = vals[key]
        return out
    return packs.derived('autodesign.coefficients:' + key, build)


class CoefficientTable(Mapping):
    """Read-only, live view of one per-structure coefficient: the caller's values (defaults, what holds without any
    table) updated with table(). ``pdk=None``: ``{pdk: {structure: value}}``; ``pdk='*'`` (PDK-independent):
    ``{structure: value}``. Re-read when the installed pack set changes."""

    def __init__(self, key, core=None, pdk=None):
        self.key, self.core, self.pdk = key, dict(core or {}), pdk

    def _data(self):
        def build():
            t = table(self.key)
            if self.pdk is not None:
                return dict(self.core, **t.get(self.pdk, {}))
            out = {k: dict(v) if isinstance(v, dict) else v for k, v in self.core.items()}
            for pdk, by in t.items():
                if isinstance(out.get(pdk), dict):
                    out[pdk].update(by)
                else:
                    out[pdk] = dict(by)
            return out
        return packs.derived(('autodesign.coefficient-view', self.key, self.pdk, json.dumps(self.core, sort_keys=True)), build)

    def __getitem__(self, k):
        return self._data()[k]

    def __iter__(self):
        return iter(self._data())

    def __len__(self):
        return len(self._data())

    def __repr__(self):
        return 'CoefficientTable(%s: %r)' % (self.key, self._data())
