from pathlib import Path
import ast, hashlib, json, math, operator, os, tempfile

ROOT = Path(__file__).resolve().parents[2]

def read_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))

def write_json(path, data):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', dir=str(path.parent), delete=False, encoding='utf-8') as out:
        json.dump(data, out, ensure_ascii=False, indent=2, allow_nan=False); out.write('\n'); tmp = out.name
    # NamedTemporaryFile creates 0600; give the file the mode a plain open() would (0666 & ~umask) so another user
    # (e.g. the EDA account) can read generated design directories
    os.chmod(tmp, 0o666 & ~_umask())
    os.replace(tmp, path)


LAYERS = ('measure', 'studio', 'autodesign', 'delivery')      # folders a host may lack (data/ownership.json)


def find(name):
    """(the module ``vco_studio.<name>``, None), or (None, the part that is not installed): ``name`` itself, or the layer
    it is built on, for example ``autodesign`` for a module of the delivery chain."""
    import importlib
    full = 'vco_studio.' + name
    try:
        return importlib.import_module(full), None
    except ModuleNotFoundError as exc:
        if exc.name and (full + '.').startswith(exc.name + '.'):
            return None, name
        if exc.name in ['vco_studio.' + layer for layer in LAYERS]:
            return None, exc.name[len('vco_studio.'):]
        raise


def optional(name):
    """The module ``vco_studio.<name>`` (``folder.module`` for a part with a folder), or None when that part of Design
    Studio, or a layer it needs, is not installed."""
    return find(name)[0]


def _umask():
    mask = os.umask(0)
    os.umask(mask)
    return mask

def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()

_HASH_IGNORED = {'position', 'orientation', 'notes', 'provenance', 'description', 'reference_data'}
_INSTANCE_ANNOTATIONS = {'note', 'resistance_target_ohm'}


def _electrical_hash(graph, *, legacy):
    def strip(obj):
        if isinstance(obj, dict):
            ignore = _HASH_IGNORED
            if not legacy and {'role', 'nodes', 'parameters'}.issubset(obj):
                ignore = ignore | _INSTANCE_ANNOTATIONS
            return {k: strip(v) for k, v in obj.items() if k not in ignore}
        if isinstance(obj, list):
            return [strip(v) for v in obj]
        return obj
    return hashlib.sha256(json.dumps(strip(graph), sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def electrical_hash(graph):
    return _electrical_hash(graph, legacy=False)


def legacy_electrical_hash(graph):
    return _electrical_hash(graph, legacy=True)


def evaluate_expression(expr, parameters=None):
    if isinstance(expr,(float,int)): return expr
    parameters = parameters or {}
    import re
    text=str(expr).strip()
    units={'T':1e12,'G':1e9,'M':1e6,'Meg':1e6,'K':1e3,'k':1e3,'m':1e-3,'u':1e-6,'n':1e-9,'p':1e-12,'f':1e-15}
    match=re.fullmatch(r'([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)(Meg|[TGMKkmunpf])?',text)
    if match: return float(match[1])*units.get(match[2],1)
    tree=ast.parse(text,mode='eval')
    ops={ast.Add:operator.add,ast.Sub:operator.sub,ast.Mult:operator.mul,ast.Div:operator.truediv,ast.Pow:operator.pow}
    def ev(n):
        if isinstance(n,ast.Constant) and isinstance(n.value,(float,int)):return n.value
        if isinstance(n,ast.Name) and n.id in parameters:return evaluate_expression(parameters[n.id],{})
        if isinstance(n,ast.UnaryOp) and isinstance(n.op,(ast.USub,ast.UAdd)):return (-1 if isinstance(n.op,ast.USub) else 1)*ev(n.operand)
        if isinstance(n,ast.BinOp) and type(n.op) in ops:
            a,b=ev(n.left),ev(n.right)
            if isinstance(n.op,ast.Pow) and abs(b)>16:raise ValueError('Exponent exceeds bounded expression domain')
            return ops[type(n.op)](a,b)
        raise ValueError('Unsupported numeric expression: '+text)
    value=ev(tree.body)
    if not math.isfinite(value): raise ValueError('Non-finite parameter')
    return value

_SI_PREFIX = ((1e-18, 'a'), (1e-15, 'f'), (1e-12, 'p'), (1e-9, 'n'), (1e-6, 'u'), (1e-3, 'm'))


def si_text(value, digits=12):
    """Clean SI text of a number for CDF fields, netlists and the UI: 6.000000000000001e-08 -> '60n', 1.8e-07 ->
    '180n', 4.04e-06 -> '4.04u', 17 -> '17', 0.6005 -> '600.5m' (``digits`` significant digits, so float noise in
    the last places disappears). Only the prefixes a f p n u m are used below one (no 'M', which SPICE reads as
    milli); larger values stay plain. Strings (expressions) are returned unchanged."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    v = float(value)
    if v == 0 or not math.isfinite(v):
        return '0' if v == 0 else format(v, 'g')
    v = float(format(v, '.%dg' % digits))
    if abs(v) >= 1 or abs(v) < _SI_PREFIX[0][0]:
        return format(v, '.%dg' % digits)
    scale, prefix = next(row for row in reversed(_SI_PREFIX) if abs(v) >= row[0] * (1 - 1e-12))
    return format(v / scale, '.%dg' % digits) + prefix


def format_number(value):
    """Netlist text of a number (15 significant digits; the Studio netlist and pack hashes keep this form). CDF
    writes and the UI use si_text."""
    return format(float(value),'.15g') if isinstance(value,(float,int)) else str(value)
