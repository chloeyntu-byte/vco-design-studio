"""Transitive model-file closure of a binding's model includes (docs/NEW_PDK.md "Model identity").

A binding lists top model files with a section (``models.lib`` section ``res_tt``); the simulator also reads
what those sections include (``res_models.mdl``). ``closure(binding)`` follows, from each listed file and
section, the includes that are actually reachable:

* Spectre ``include "f" [section=s]`` and ``ahdl_include "f"`` (read, not followed);
* SPICE ``.include`` / ``.inc "f"`` and ``.lib "f" s`` (with a file; ``.lib s`` ... ``.endl`` is a section);
* sections ``section s`` ... ``endsection`` (and ``.lib s`` ... ``.endl``): a file loaded with a section contributes only
  the lines of that section, a file loaded without one only the lines outside any section;
* relative paths resolve against the directory of the including file (as Spectre does), names compare
  case-insensitively for sections.

Each dependency is keyed by its path relative to the directory of the listed top file (``external:<name>`` for an
include written with an absolute path), never by an absolute path, so the closure is the same under another model
root. A cycle is cut (visited file+section), the depth is limited, and a file / section that cannot be read is
listed under ``unresolved`` (never skipped silently).
"""

import hashlib
import os
import posixpath
import re
from pathlib import Path

MAX_DEPTH = 24
_CACHE = {}

_SPECTRE_INC = re.compile(r'^(ahdl_include|include)\s+(?:"([^"]+)"|\'([^\']+)\'|(\S+))(?:\s+section\s*=\s*(\S+))?', re.I)
_SPICE_INC = re.compile(r'^\.(include|inc)\s+(?:"([^"]+)"|\'([^\']+)\'|(\S+))', re.I)
_SPICE_LIB = re.compile(r'^\.lib\s+(?:"([^"]+)"|\'([^\']+)\'|(\S+))(?:\s+(\S+))?', re.I)
_SECTION = re.compile(r'^section\s+(\S+)', re.I)
_END = re.compile(r'^(endsection|\.endl)\b', re.I)
_DEFINITION = re.compile(r'^(?:inline\s+)?\.?(?:model|subckt)\s+([^\s({]+)', re.I)
_KEYS = ('include', 'ahdl_include', '.inc', '.lib', 'section', 'endsection', '.endl',
         'model', '.model', 'subckt', '.subckt', 'inline')


def _sha(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
    return h.hexdigest()


def _parse(path):
    """{'sha256', 'top': [(kind, text, section)], 'sections': {name_lower: [...]}} of one file (cached by stat)."""
    st = os.stat(path)
    key = (path, st.st_size, st.st_mtime_ns)
    hit = _CACHE.get(key)
    if hit is not None:
        return hit
    top, sections, definitions, current = [], {}, {}, None
    with open(path, 'r', errors='replace') as f:
        for raw in f:
            line = raw.strip()
            if not line:
                continue
            low = line.lower()
            if not low.startswith(_KEYS):
                continue
            line = re.sub(r'\s//.*$', '', line)
            target = top if current is None else sections[current]
            model = _DEFINITION.match(line)
            if model:
                definitions.setdefault(current, set()).add(model.group(1).lower())
                continue
            m = _END.match(line)
            if m:
                current = None
                continue
            m = _SECTION.match(line)
            if m and not low.startswith('section='):
                current = m.group(1).lower()
                sections.setdefault(current, [])
                continue
            m = _SPECTRE_INC.match(line)
            if m:
                kind = 'ahdl' if m.group(1).lower() == 'ahdl_include' else 'include'
                target.append((kind, m.group(2) or m.group(3) or m.group(4), m.group(5)))
                continue
            m = _SPICE_INC.match(line)
            if m:
                target.append(('include', m.group(2) or m.group(3) or m.group(4), None))
                continue
            m = _SPICE_LIB.match(line)
            if m:
                name = m.group(1) or m.group(2) or m.group(3)
                if m.group(4):                       # .lib FILE SECTION
                    target.append(('include', name, m.group(4)))
                else:                                # .lib SECTION ... .endl
                    current = name.lower()
                    sections.setdefault(current, [])
    out = {'sha256': _sha(path), 'top': top, 'sections': sections, 'definitions': definitions}
    if len(_CACHE) > 64:
        _CACHE.clear()
    _CACHE[key] = out
    return out


def nominal_sections(path, sections, models):
    """Choose nominal sections covering known CDF models, following their nested includes."""
    def reachable(file, section, seen):
        node = (file, section)
        if node in seen or len(seen) >= MAX_DEPTH:
            return set()
        seen.add(node)
        try:
            deck = _parse(file)
        except OSError:
            return set()
        found = set(deck['definitions'].get(section, ()))
        items = deck['sections'].get(section, ()) if section else deck['top']
        for kind, name, child_section in items:
            if kind == 'include':
                child = os.path.normpath(os.path.join(os.path.dirname(file), name))
                found.update(reachable(child, child_section.lower() if child_section else None, seen))
        return found

    wanted = {m.lower() for m in models if m}
    selected = []
    for section in sorted(sections, key=lambda name: (name.lower() != 'tt', len(name), name)):
        if not re.search(r'(?:^|[_-])tt(?:$|[_-])', section, re.I):
            continue
        hit = wanted & reachable(str(path), section.lower(), set())
        if hit:
            selected.append(section)
            wanted -= hit
        if not wanted:
            break
    return selected


def _key(text, absolute, top_dir):
    if os.path.isabs(text):
        return 'external:' + posixpath.basename(text.replace('\\', '/'))
    return posixpath.normpath(os.path.relpath(absolute, top_dir).replace(os.sep, '/'))


def closure_of(path, section=None):
    """(dependencies, unresolved) reachable from one top file + section, keyed relative to the top file's directory."""
    path = os.path.normpath(os.path.abspath(str(path)))
    top_dir = os.path.dirname(path)
    deps, unresolved, seen = {}, {}, set()

    def visit(p, sec, depth, key):
        node = (p, (sec or '').lower())
        if node in seen:
            return
        seen.add(node)
        if depth > MAX_DEPTH:
            unresolved[(key, sec or '')] = 'include depth limit %d' % MAX_DEPTH
            return
        try:
            info = _parse(p)
        except OSError as e:
            unresolved[(key, sec or '')] = 'unreadable: %s' % (e.strerror or e.__class__.__name__)
            return
        if depth:
            deps[(key, sec or '')] = info['sha256']
        if sec:
            items = info['sections'].get(sec.lower())
            if items is None:
                unresolved[(key, sec)] = 'section not found'
                return
        else:
            items = info['top']
        for kind, text, s in items:
            child = os.path.normpath(text if os.path.isabs(text) else os.path.join(os.path.dirname(p), text))
            ckey = _key(text, child, top_dir)
            if kind == 'ahdl':
                try:
                    deps[(ckey, '')] = _sha(child)
                except OSError as e:
                    unresolved[(ckey, '')] = 'unreadable: %s' % (e.strerror or e.__class__.__name__)
                continue
            visit(child, s, depth + 1, ckey)

    visit(path, section, 0, posixpath.basename(path))
    return ([{'file': f, 'section': s or None, 'sha256': h} for (f, s), h in sorted(deps.items())],
            [{'file': f, 'section': s or None, 'reason': r} for (f, s), r in sorted(unresolved.items())])


def closure(binding):
    """Ordered [{model, section, dependencies, unresolved}] of the binding's model includes (the top files' own
    content is in identities.model_identity). Empty when the binding has no model includes."""
    from .identities import model_ref
    rows = {}
    incs = (binding or {}).get('model_includes') or [] if isinstance(binding, dict) else []
    for inc in incs:
        p = str(inc.get('path'))
        ref = model_ref(p, inc)
        sec = inc.get('section') or None
        if (ref, sec or '') in rows:
            continue
        if not Path(p).is_file():
            rows[(ref, sec or '')] = {'model': ref, 'section': sec, 'dependencies': [],
                                      'unresolved': [{'file': posixpath.basename(p), 'section': sec, 'reason': 'top model file missing'}]}
            continue
        deps, bad = closure_of(p, sec)
        rows[(ref, sec or '')] = {'model': ref, 'section': sec, 'dependencies': deps, 'unresolved': bad}
    return [rows[k] for k in sorted(rows)]


def unresolved(rows):
    """Flat list of 'model[section]: file[section]: reason' of a closure (for warnings)."""
    return ['%s[%s]: %s%s: %s' % (r['model'], r['section'] or '', u['file'], '[%s]' % u['section'] if u['section'] else '',
                                  u['reason']) for r in rows or [] for u in r.get('unresolved') or []]


def changed(stored, binding):
    """Model references whose transitive closure (dependencies or unresolved) differs between a stored closure and the
    binding's model files on disk now. [] when nothing changed (or no closure was stored)."""
    if not stored:
        return []
    now = {(r['model'], r['section'] or ''): r for r in closure(binding)}
    old = {(r['model'], r['section'] or ''): r for r in stored}
    out = []
    for k in sorted(set(now) | set(old)):
        a, b = old.get(k), now.get(k)
        if a is None or b is None or a.get('dependencies') != b.get('dependencies') or a.get('unresolved') != b.get('unresolved'):
            out.append('%s[%s]' % k)
    return out
