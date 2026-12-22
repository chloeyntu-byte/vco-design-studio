"""Touchstone v1 (classic ``.sNp``) reading and writing, passivity. Needs numpy.

Two reading modes:

* ``strict=True`` (default) -- the checks of Flux ``emx_adapter.read_touchstone`` (the EM producer's own reader):
  ASCII only; exactly one option line declaring ``S``, ``RI``/``MA``/``DB`` and a positive real ``R``; unit
  HZ/KHZ/MHZ/GHZ; no Touchstone 2 keywords (``[...]``); finite numbers (Fortran ``D`` exponents accepted); complete
  records; frequencies >= 0 and strictly increasing; with ``frequencies`` every requested point present, in order,
  within the printed precision of its token.
* ``strict=False`` -- flux-modelpack ``network.read_touchstone`` behaviour: Touchstone defaults (GHz, MA, R 50) when
  the option line or a field is missing, options taken from wherever they appear, no further checks (``D``
  exponents are accepted as an extension).

Both return ``Network(freq_hz [N], s [N, n, n] complex, z0)``; two-port data are read in the Touchstone v1 order
S11 S21 S12 S22. :func:`write` produces Flux's format (``# Hz S RI R <z0>``, ``%.17g``, four pairs per line for
n > 2), so a file round-trips bit for bit.

Passivity threshold (one value for every tool): the network is passive at a frequency when the smallest eigenvalue
of ``I - S^H S`` is >= ``-PASSIVITY_TOL`` with ``PASSIVITY_TOL = 1e-6``. This is Flux's ``nport_checks`` criterion,
used to accept every EM deliverable; consumers must not be looser than the producer. Public DS used
``max singular value <= 1 + 1e-6``, which is ``lambda_min >= -(2e-6 + 1e-12)``, twice as loose: the factor of two
between the two tools. In singular-value terms the shared rule is ``sigma_max <= sqrt(1 + 1e-6) ~= 1 + 5e-7``.
1e-6 is ~1e10 double-precision ulps of 1: far above rounding of the printed ``%.17g`` values, far below a
physically meaningful gain.
"""
import math
import os
import re
import tempfile
from collections import namedtuple
from decimal import Decimal, InvalidOperation

import numpy as np

SNP_RE = re.compile(r'\.s(\d+)p$', re.I)
UNITS = {'HZ': 1, 'KHZ': 1e3, 'MHZ': 1e6, 'GHZ': 1e9}
PASSIVITY_TOL = 1e-6

Network = namedtuple('Network', 'freq_hz s z0')


def port_count(path):
    """Port count from the ``.sNp`` file name; ValueError when the name has no such extension."""
    m = SNP_RE.search(os.path.basename(str(path)))
    if not m:
        raise ValueError('%s is not named .sNp' % path)
    return int(m.group(1))


def _ports(path, ports, strict):
    try:
        named = port_count(path)
    except ValueError:
        named = None
    if ports is None:
        if named is None:
            raise ValueError('port count unknown: pass ports= or use a .sNp file name')
        return named
    if strict and named is not None and named != ports:
        raise ValueError('%s: file name says %d ports, %d expected' % (path, named, ports))
    return int(ports)


def read(path, ports=None, strict=True, frequencies=None):
    """Network of a Touchstone v1 file (module doc for the two modes). ``ports``: expected port count (default: from
    the file name). ``frequencies`` (strict only): the exact requested frequencies in Hz."""
    n = _ports(path, ports, strict)
    if strict:
        return _read_strict(path, n, frequencies)
    if frequencies is not None:
        raise ValueError('frequencies= needs strict=True')
    return _read_lenient(path, n)


def _num(text):
    return float(text.replace('D', 'E').replace('d', 'e'))


def _read_lenient(path, n):
    unit, fmt, z0 = 1e9, 'MA', 50.0
    nums = []
    with open(str(path), errors='replace') as fh:
        for line in fh:
            line = line.split('!', 1)[0].strip()
            if not line:
                continue
            if line.startswith('#'):
                tok = line[1:].upper().split()
                for i, t in enumerate(tok):
                    if t in UNITS:
                        unit = UNITS[t]
                    elif t in ('MA', 'RI', 'DB'):
                        fmt = t
                    elif t == 'R':
                        z0 = float(tok[i + 1])
                continue
            nums.extend(_num(x) for x in line.split())
    per = 1 + 2 * n * n
    arr = np.array(nums, dtype=float).reshape(-1, per)
    return Network(arr[:, 0] * unit, _matrices(arr, fmt, n), z0)


def _matrices(arr, fmt, n):
    a, b = arr[:, 1::2], arr[:, 2::2]
    if fmt == 'RI':
        v = a + 1j * b
    elif fmt == 'MA':
        v = a * np.exp(1j * np.deg2rad(b))
    else:
        v = 10 ** (a / 20) * np.exp(1j * np.deg2rad(b))
    s = v.reshape(-1, n, n)
    if n == 2:                       # Touchstone v1 two-port order: S11 S21 S12 S22
        s = np.transpose(s, (0, 2, 1))
    return s


def _read_strict(path, n, frequencies):
    option, values, tokens = None, [], []
    with open(str(path), encoding='ascii') as fh:
        text = fh.read()
    for line in text.splitlines():
        line = line.split('!', 1)[0].strip()
        if not line:
            continue
        if line.startswith('#'):
            if option is not None:
                raise ValueError('Touchstone options changed inside the result.')
            option = line[1:].upper().split()
            continue
        if line.startswith('['):
            raise ValueError('Touchstone 2 keywords are not supported; classic Touchstone required.')
        try:
            numbers = [_num(v) for v in line.split()]
        except ValueError as exc:
            raise ValueError('Invalid numeric Touchstone output.') from exc
        if any(not math.isfinite(v) for v in numbers):
            raise ValueError('Non-finite Touchstone output.')
        values.extend(numbers)
        tokens.extend(line.split())
    if not option or len(option) < 5 or option[1] != 'S' or option[2] not in ('RI', 'MA', 'DB') or option[3] != 'R':
        raise ValueError('Touchstone must declare S RI/MA/DB and a real reference impedance.')
    if option[0] not in UNITS:
        raise ValueError('Unsupported Touchstone frequency unit.')
    z0 = float(option[4])
    if not math.isfinite(z0) or z0 <= 0:
        raise ValueError('Touchstone reference impedance must be positive.')
    per = 1 + 2 * n * n
    if not values or len(values) % per:
        raise ValueError('Touchstone is empty/header-only or has incomplete network records.')
    arr = np.array(values, dtype=float).reshape(-1, per)
    freq = arr[:, 0] * UNITS[option[0]]
    if (freq < 0).any():
        raise ValueError('Touchstone frequencies must not be negative.')
    if frequencies is not None:
        scale = Decimal(str(UNITS[option[0]]))
        if len(frequencies) != len(freq):
            raise ValueError('Touchstone point count differs from the requested frequencies.')
        requested = [Decimal(format(float(f), '.17g')) for f in frequencies]
        for index, start in enumerate(range(0, len(values), per)):
            token = tokens[start]
            try:
                printed = Decimal(token.replace('D', 'E').replace('d', 'e'))
            except (InvalidOperation, ValueError) as exc:
                raise ValueError('Invalid Touchstone frequency precision.') from exc
            value = printed * scale
            half = Decimal(1).scaleb(printed.as_tuple().exponent) * scale / 2
            matches = [i for i, r in enumerate(requested) if abs(r - value) <= half]
            if len(matches) > 1:
                raise ValueError('Ambiguous Touchstone frequency %s.' % token)
            if not matches or matches[0] != index:
                raise ValueError('Requested frequencies missing or out of order at printed frequency %s.' % token)
        freq = np.array([float(f) for f in frequencies])
    elif len(freq) > 1 and (np.diff(freq) <= 0).any():
        raise ValueError('Touchstone frequencies must be strictly increasing.')
    return Network(freq, _matrices_exact(arr, option[2], n), z0)


def _matrices_exact(arr, fmt, n):
    """Strict mode: the per-value conversion of Flux (math.cos / math.sin / 10 ** (dB / 20)), bit-identical to it."""
    rows = []
    for rec in arr:
        flat = []
        for k in range(1, len(rec), 2):
            a, b = float(rec[k]), float(rec[k + 1])
            if fmt == 'RI':
                flat.append(complex(a, b))
            else:
                mag = 10 ** (a / 20) if fmt == 'DB' else a
                flat.append(mag * complex(math.cos(math.radians(b)), math.sin(math.radians(b))))
        rows.append([[flat[j * n + i] if n == 2 else flat[i * n + j] for j in range(n)] for i in range(n)])
    return np.array(rows, dtype=complex).reshape(-1, n, n)


def format_lines(freq_hz, s, z0=50.0, comment=None):
    """Lines (with newlines) of Flux's writer format."""
    s = np.asarray(s)
    n = s.shape[1]
    out = []
    if comment is not None:
        out.append('! %s\n' % comment)
    out.append('# Hz S RI R %.17g\n' % float(z0))
    for f, m in zip(freq_hz, s):
        prefix = '%.17g' % float(f)
        mat = m.T if n == 2 else m
        rows = [mat.reshape(-1)] if n <= 2 else list(mat)
        for values in rows:
            for start in range(0, len(values), 4):
                chunk = values[start:start + 4]
                out.append(' '.join([prefix] + ['%.17g %.17g' % (float(v.real), float(v.imag)) for v in chunk])
                           + '\n')
                prefix = ''
    return out


def write(path, freq_hz, s, z0=50.0, comment=None):
    """Write a classic RI Touchstone (Flux format) atomically; returns the path. The port count must match the
    ``.sNp`` name when the name has one."""
    s = np.asarray(s)
    if s.ndim != 3 or s.shape[1] != s.shape[2] or len(freq_hz) != s.shape[0]:
        raise ValueError('s must be [N, n, n] with one matrix per frequency')
    m = SNP_RE.search(os.path.basename(str(path)))
    if m and int(m.group(1)) != s.shape[1]:
        raise ValueError('%s: name says %s ports, data has %d' % (path, m.group(1), s.shape[1]))
    text = ''.join(format_lines(freq_hz, s, z0, comment))
    path = str(path)
    fd, tmp = tempfile.mkstemp(prefix='.%s.' % os.path.basename(path), suffix='.tmp',
                               dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, 'w', encoding='ascii') as fh:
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
    return path


def passivity(s, tol=PASSIVITY_TOL):
    """{'min_eig': [N] smallest eigenvalue of I - S^H S, 'max_singular': [N], 'worst_index', 'passive': bool}.
    Passive when every min_eig >= -tol (module doc for the threshold)."""
    s = np.asarray(s, dtype=complex)
    if s.ndim == 2:
        s = s[None]
    eye = np.eye(s.shape[-1])
    mats = eye - np.conj(np.transpose(s, (0, 2, 1))) @ s
    mats = (mats + np.conj(np.transpose(mats, (0, 2, 1)))) / 2
    min_eig = np.array([np.linalg.eigvalsh(m)[0] for m in mats])
    max_sv = np.array([np.linalg.svd(m, compute_uv=False)[0] for m in s])
    worst = int(np.argmin(min_eig)) if len(min_eig) else None
    return {'min_eig': min_eig, 'max_singular': max_sv, 'worst_index': worst,
            'passive': bool(len(min_eig) and min_eig.min() >= -tol)}
