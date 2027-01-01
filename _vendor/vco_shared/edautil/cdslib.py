"""cds.lib reading, run-local INCLUDE wrappers and duplicate repair. Standard library only.

Default rules = what Virtuoso IC 6.1.8 does (measured with ``ddGetObj(lib)~>readPath`` on probe files; see
docs/README.md "cds.lib rules" for the evidence):

* statements DEFINE, SOFTDEFINE, UNDEFINE, INCLUDE, SOFTINCLUDE, ASSIGN; keywords are case-insensitive; ASSIGN is
  accepted and ignored, unknown statements are skipped with a warning;
* only double quotes quote (``"./my lib"``, ``"Name"``); single quotes are ordinary characters;
* comments: a line whose first word starts with ``#`` or ``--``; further right a word that starts with ``--``
  always starts a comment, a word that starts with ``#`` starts one once the statement has all its arguments
  (``DEFINE L #models`` defines ``#models``; ``DEFINE L ./x #note`` is a comment); markers inside a word
  (``./lib#1``, ``./a--b``) or inside quotes are text;
* extra words after a complete statement are skipped with a warning (the statement still applies);
* ``$VAR`` / ``${VAR}`` expand from ``env`` (default ``os.environ``), then ``~``; an unset variable stays as written
  (warning);
* relative paths are relative to the directory of the cds.lib file *as it was named* -- a symlinked cds.lib is
  not resolved (``resolve_symlink=False``) -- and paths are normalised (``..`` collapsed);
* a later DEFINE of the same library replaces the earlier one (Virtuoso warns "redefines"); every redefinition is
  reported in ``duplicates``; UNDEFINE removes a library;
* SOFTDEFINE defines the library only when its directory exists;
* a missing INCLUDE file is skipped with a warning (``strict_include=True`` raises instead); a missing SOFTINCLUDE
  file is skipped (reported as a warning); an INCLUDE cycle is cut with a warning;
* an INCLUDE file that exists but cannot be read (permissions, a broken mount) is treated like a missing one: skipped
  with a warning, ``CdsLibError`` under ``strict_include`` (0.1.1); an unreadable top-level file raises CdsLibError.

``MODELPACK_RULES`` holds the options under which :func:`parse` reads a file as the model fitter does
``virtuoso.parse_cds_lib`` exactly (golden: golden/cdslib).
"""
import os
import re
import shlex
import tempfile
from pathlib import Path

KNOWN = ('DEFINE', 'SOFTDEFINE', 'UNDEFINE', 'INCLUDE', 'SOFTINCLUDE', 'ASSIGN')
_NARGS = {'DEFINE': 2, 'SOFTDEFINE': 2, 'UNDEFINE': 1, 'INCLUDE': 1, 'SOFTINCLUDE': 1, 'ASSIGN': 3}
_VAR = re.compile(r'\$(?:\{([^}]*)\}|(\w+))')

DEFAULTS = dict(strict_include=False, resolve_symlink=False, comments='cadence', unset='keep')
MODELPACK_RULES = dict(strict_include=True, resolve_symlink=True, comments='standalone', unset='keep')


class CdsLibError(ValueError):
    """A cds.lib that cannot be read (missing file, missing INCLUDE under strict_include, undefined library)."""


# ------------------------------------------------------------------------------------------------ tokenizing
def strip_standalone_comment(line):
    """rule of the model fitter: a '#' / '--' outside quotes ('...' or "...") starts a comment at the start of the
    line or when it stands alone as a word (blank before it, blank or end of line after it)."""
    quote = None
    for i, ch in enumerate(line):
        if quote:
            if ch == quote:
                quote = None
        elif ch in '"\'':
            quote = ch
        elif ch == '#' or line.startswith('--', i):
            n = 1 if ch == '#' else 2
            if i == 0 or (line[i - 1].isspace() and (len(line) == i + n or line[i + n].isspace())):
                return line[:i]
    return line


def split_cadence(line):
    """Words of one line under the Virtuoso rules (module doc). Raises ValueError on an unclosed double quote."""
    words, i, n = [], 0, len(line)
    while i < n:
        if line[i].isspace():
            i += 1
            continue
        if line.startswith('--', i):
            break
        if line[i] == '#':
            if not words or _NARGS.get(words[0].upper(), 0) - (len(words) - 1) <= 0:
                break
        buf, quoted = [], False
        while i < n and (quoted or not line[i].isspace()):
            if line[i] == '"':
                quoted = not quoted
            else:
                buf.append(line[i])
            i += 1
        if quoted:
            raise ValueError('No closing quotation')
        words.append(''.join(buf))
    return words


def _words(line, comments):
    if comments == 'standalone':
        text = strip_standalone_comment(line).strip()
        return shlex.split(text, comments=False, posix=True) if text else []
    return split_cadence(line)


def _expand(text, env):
    missing = []

    def sub(m):
        name = m.group(1) if m.group(1) is not None else m.group(2)
        if name in env:
            return env[name]
        missing.append(name)
        return m.group(0)
    out = _VAR.sub(sub, text) if '$' in text else text
    return os.path.expanduser(out), missing


# ------------------------------------------------------------------------------------------------ reading
def read(path, env=None, strict_include=None, resolve_symlink=None, comments=None, unset=None):
    """Parse a cds.lib tree.

    Returns {'libs': {name: directory (str)}, 'files': [files read, in order], 'duplicates': [(name, old, new)],
    'warnings': [str]}. Options default to :data:`DEFAULTS` (Virtuoso behaviour):
    ``strict_include`` (missing INCLUDE raises CdsLibError), ``resolve_symlink`` (relative paths against the real
    file's directory instead of the directory of the path as named), ``comments`` ('cadence' | 'standalone'),
    ``unset`` ('keep': an unset variable stays literal | 'skip': the statement is skipped). Both choices warn.
    A missing top-level file always raises CdsLibError."""
    opts = dict(DEFAULTS)
    for key, value in (('strict_include', strict_include), ('resolve_symlink', resolve_symlink),
                       ('comments', comments), ('unset', unset)):
        if value is not None:
            opts[key] = value
    if opts['comments'] not in ('cadence', 'standalone') or opts['unset'] not in ('keep', 'skip'):
        raise ValueError('comments must be cadence|standalone and unset keep|skip')
    doc = {'libs': {}, 'files': [], 'duplicates': [], 'warnings': []}
    env = dict(os.environ if env is None else env)
    top = os.path.abspath(str(path))
    if not os.path.isfile(os.path.realpath(top)):
        raise CdsLibError('cds.lib %s does not exist' % path)
    _read(top, env, opts, doc, [], fmp=False)
    return doc


def _join(text, base, fmp):
    if fmp:
        p = Path(text)
        return str(p if p.is_absolute() else Path(base) / p)
    return os.path.normpath(text if os.path.isabs(text) else os.path.join(base, text))


def _read(named, env, opts, doc, chain, fmp):
    real = os.path.realpath(named)
    if real in chain:
        if not fmp:
            doc['warnings'].append('%s: INCLUDE cycle, skipped' % named)
        return
    base = os.path.dirname(real if opts['resolve_symlink'] else named)
    cadence = opts['comments'] == 'cadence'
    try:
        with open(real, encoding='utf-8', errors='replace') as fh:
            lines = fh.read().splitlines()
    except OSError as exc:
        if fmp:
            raise                       # as the model fitter does (golden vectors)
        if not chain:
            raise CdsLibError('cds.lib %s cannot be read: %s' % (named, exc))
        # an INCLUDE that exists but cannot be read (permissions, a broken mount): like a missing one
        if opts['strict_include']:
            raise CdsLibError('INCLUDE file %s cannot be read: %s' % (named, exc))
        doc['warnings'].append('INCLUDE file %s cannot be read (%s), skipped' % (named, exc.strerror or exc))
        return
    doc['files'].append(named)
    for n, raw in enumerate(lines, 1):
        where = '%s:%d' % (named, n)
        try:
            f = _words(raw, opts['comments'])
        except ValueError as e:
            shown = strip_standalone_comment(raw).strip() if opts['comments'] == 'standalone' else raw.strip()
            doc['warnings'].append('%s: skipped, cannot parse %r (%s)' % (where, shown, e))
            continue
        if not f:
            continue
        word = f[0].upper()
        if word not in KNOWN:
            doc['warnings'].append('%s: skipped, unknown cds.lib statement %r' % (where, f[0]))
            continue
        if word == 'ASSIGN':
            continue
        need = _NARGS[word]
        if len(f) < need + 1:
            doc['warnings'].append('%s: skipped, incomplete %s statement' % (where, word))
            continue
        if cadence and len(f) > need + 1:
            doc['warnings'].append('%s: extra words skipped: %s' % (where, ' '.join(f[need + 1:])))
        if word == 'UNDEFINE':
            doc['libs'].pop(f[1], None)
            continue
        text, missing = _expand(f[2] if word in ('DEFINE', 'SOFTDEFINE') else f[1], env)
        if missing:
            if opts['unset'] == 'skip':
                doc['warnings'].append('%s: %s unset, statement skipped' % (where, ','.join(missing)))
                continue
            if cadence:
                doc['warnings'].append('%s: %s unset, kept as written' % (where, ','.join(missing)))
        target = _join(text, base, fmp)
        if word in ('DEFINE', 'SOFTDEFINE'):
            if word == 'SOFTDEFINE' and not os.path.isdir(target):
                continue
            if cadence and word == 'DEFINE' and not os.path.isdir(target):
                doc['warnings'].append('%s: library %s directory %s does not exist' % (where, f[1], target))
            if f[1] in doc['libs']:
                doc['duplicates'].append((f[1], doc['libs'][f[1]], target))
                if cadence:
                    doc['warnings'].append('%s: DEFINE %s redefines %s (the later definition wins)'
                                           % (where, f[1], doc['libs'][f[1]]))
            doc['libs'][f[1]] = target
            continue
        # INCLUDE / SOFTINCLUDE
        if not os.path.isfile(os.path.realpath(target)):
            if word == 'SOFTINCLUDE':
                if cadence:
                    doc['warnings'].append('%s: SOFTINCLUDE %s not found, skipped' % (where, target))
                continue
            if opts['strict_include']:
                raise CdsLibError('%s: INCLUDE file %s does not exist' % (where, target))
            doc['warnings'].append('%s: INCLUDE file %s does not exist, skipped' % (where, target))
            continue
        _read(target, env, opts, doc, chain + [real], fmp)


def parse(path, strict_include=None, resolve_symlink=None, env=None, comments=None, unset=None):
    """(libs {name: directory str}, warnings [str]) of a cds.lib tree; options as :func:`read`."""
    doc = read(path, env=env, strict_include=strict_include, resolve_symlink=resolve_symlink, comments=comments,
               unset=unset)
    return doc['libs'], doc['warnings']


def parse_fmp(path, env=None):
    """exactly what ``parse_cds_lib`` of the model fitter does: (libs {name: str}, warnings) -- real-directory
    base, both quote kinds, standalone comment markers, missing INCLUDE raises, ``Path`` joining without ``..``
    collapsing, no informational warnings."""
    opts = dict(MODELPACK_RULES)
    doc = {'libs': {}, 'files': [], 'duplicates': [], 'warnings': []}
    env = dict(os.environ if env is None else env)
    real = os.path.realpath(str(path))
    if not os.path.isfile(real):
        raise CdsLibError('cds.lib %s does not exist' % path)
    _read(str(path), env, opts, doc, [], fmp=True)
    return doc['libs'], doc['warnings']


def lib_path(path, lib, env=None, **options):
    """Directory of ``lib`` in the cds.lib tree at ``path``; CdsLibError when it is not defined."""
    libs = read(path, env=env, **options)['libs']
    if lib not in libs:
        raise CdsLibError('library %s not DEFINEd in %s (INCLUDEs followed)' % (lib, path))
    return libs[lib]


# ------------------------------------------------------------------------------------------------ writing
WRAPPER_HEADER = '-- run-local cds.lib wrapper; library definitions live in the included file'


def _quote(text):
    if '"' in text or '\n' in text:
        raise CdsLibError('cannot write %r into a cds.lib (double quote or newline)' % text)
    return '"%s"' % text


def include_wrapper_text(source, defines=None, env=None, header=WRAPPER_HEADER):
    """Text of a wrapper: ``INCLUDE "<abs source>"``, then for each (name, directory) of ``defines`` an
    ``UNDEFINE name`` when the source tree already defines it (the form Virtuoso recommends; the mapping is the same,
    without the redefinition warning) and ``DEFINE name "<abs directory>"``."""
    src = os.path.abspath(str(source))
    known = read(src, env=env)['libs'] if defines else {}
    lines = [header, 'INCLUDE %s' % _quote(src)]
    for name, directory in (defines or {}).items():
        if name in known:
            lines.append('UNDEFINE %s' % name)
        lines.append('DEFINE %s %s' % (name, _quote(os.path.abspath(str(directory)))))
    return '\n'.join(lines) + '\n'


def _atomic_text(path, text):
    d = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix='.' + os.path.basename(path) + '.', suffix='.tmp', dir=d)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as fh:
            fh.write(text)
        mask = os.umask(0)
        os.umask(mask)
        os.chmod(tmp, 0o666 & ~mask)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_wrapper(run, source, defines=None, env=None, name='cds.lib', header=WRAPPER_HEADER):
    """Write ``<run>/<name>`` = :func:`include_wrapper_text` and return its path. Never copies ``source`` (relative
    DEFINEs keep working); idempotent: an existing wrapper that starts with the same text is kept, so lines Virtuoso
    appended (dbCreateLib) survive. ``source`` must exist."""
    os.makedirs(str(run), exist_ok=True)
    dst = os.path.join(str(run), name)
    src = os.path.abspath(str(source))
    if not os.path.isfile(src):
        raise CdsLibError('cds.lib not found: %s' % source)
    if os.path.abspath(dst) == src:
        return dst
    text = include_wrapper_text(src, defines, env=env, header=header)
    if os.path.exists(dst):
        with open(dst, encoding='utf-8', errors='replace') as fh:
            if fh.read().startswith(text):
                return dst
    _atomic_text(dst, text)
    return dst


def write_include_wrapper(src, defines=None, run='.', **kw):
    """Alias of :func:`write_wrapper` with the source first."""
    return write_wrapper(run, src, defines, **kw)


def dedupe(path, env=None, keep='first'):
    """Repair repeated DEFINEs in ``path`` (only that file is rewritten; INCLUDEd files are read, never changed).

    keep='first' (default): DEFINE lines for a library already defined earlier (in this file or through its
    INCLUDEs) are removed, so the first definition becomes the effective one -- the repair for the line dbCreateLib
    appends to the cds.lib Virtuoso was started with. keep='last': the effective (last) definition is kept; earlier
    DEFINE lines of the same file are removed and an ``UNDEFINE name`` is put before a DEFINE that redefines an
    INCLUDEd library (Virtuoso's mapping unchanged, warning gone). Returns the removed / neutralised
    [(name, line number)]; empty when nothing changed."""
    if keep not in ('first', 'last'):
        raise ValueError("keep must be 'first' or 'last'")
    env = dict(os.environ if env is None else env)
    path = os.path.abspath(str(path))
    base = os.path.dirname(path)
    with open(path, encoding='utf-8', errors='replace') as fh:
        lines = fh.readlines()
    rows = []                         # (index, kind, name) per line
    for i, raw in enumerate(lines):
        try:
            f = split_cadence(raw.rstrip('\n'))
        except ValueError:
            f = []
        kw = f[0].upper() if f else ''
        if kw in ('INCLUDE', 'SOFTINCLUDE') and len(f) >= 2:
            text, missing = _expand(f[1], env)
            inc = _join(text, base, False)
            names = []
            if not missing and os.path.isfile(inc):
                try:
                    names = list(read(inc, env=env)['libs'])
                except CdsLibError:
                    names = []
            rows.append((i, 'include', names))
        elif kw in ('DEFINE', 'SOFTDEFINE') and len(f) >= 3:
            rows.append((i, 'define', f[1]))
        elif kw == 'UNDEFINE' and len(f) >= 2:
            rows.append((i, 'undefine', f[1]))
    drop, undefine_before, changed = set(), set(), []
    origin = {}                       # name -> ('file', index) | ('include', index)
    for i, kind, name in rows:
        if kind == 'include':
            for n in name:
                origin[n] = ('include', i)
        elif kind == 'undefine':
            origin.pop(name, None)
        elif name in origin:
            if keep == 'first':
                drop.add(i)
                changed.append((name, i + 1))
                continue
            where, j = origin[name]
            if where == 'file':
                drop.add(j)
                changed.append((name, j + 1))
            else:
                undefine_before.add((i, name))
                changed.append((name, i + 1))
            origin[name] = ('file', i)
        else:
            origin[name] = ('file', i)
    if not changed:
        return []
    out = []
    pre = dict(undefine_before)
    for i, raw in enumerate(lines):
        if i in drop:
            continue
        if i in pre:
            out.append('UNDEFINE %s\n' % pre[i])
        out.append(raw)
    _atomic_text(path, ''.join(out))
    return changed
