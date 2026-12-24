"""Versioned schematic naming rules. Historical topology and pack data are v1."""
from functools import lru_cache
import re
import warnings

from .common import ROOT, read_json

ALIAS_PATH = ROOT / 'data/schematic/naming_aliases.json'
BIT = re.compile(r'(MAIN|AUX)_B(\d+)', re.IGNORECASE)
UNIT = re.compile(r'CT_R3(?:U|B\d+)_(main|aux)$')


def version(obj):
    value = obj.get('naming', 'v1')
    if value not in ('v1', 'v2'):
        raise ValueError('naming must be v1 or v2, got %r' % value)
    return value


@lru_cache(maxsize=1)
def aliases():
    return read_json(ALIAS_PATH)


def variant_rules(family, variant):
    return aliases().get(f'{family}/{variant}', {})


def single_ended_aux(sub):
    return not any(i['role'] == 'cap' and i['nodes'].get('p') == 'N' for i in sub['instances'])


def translate(name, family, variant, scope='top', reverse=False):
    """Translate one name in its scope: top, bank_diff, bank_se, instance, aux_unit or a cell suffix."""
    if not isinstance(name, str):
        return name
    rules = variant_rules(family, variant)
    common = aliases()['common']
    if scope == 'top':
        table = rules.get('nets', {})
        if BIT.fullmatch(name):
            for old in ('main_B', 'aux_B'):
                new = common[old]
                prefix, replacement = (new, old) if reverse else (old, new)
                if name.startswith(prefix):
                    return replacement + name[len(prefix):]
        old = '_m'
        new = common[old]
        suffix, replacement = (new, old) if reverse else (old, new)
        if name.endswith(suffix):
            return name[:-len(suffix)] + replacement
    elif scope in ('bank_diff', 'bank_se'):
        old, new = aliases()['bank_series']['suffixes']
        source, dest = (new, old) if reverse else (old, new)
        match = re.fullmatch(r'(.+)' + re.escape(source) + r'(\d+)', name)
        if match:
            return match[1] + dest + match[2]
        table = {k: v for k, v in common.items() if k.startswith('net')}
        if scope == 'bank_se':
            table = aliases()['single_ended']['nets']
    elif scope == 'instance':
        table = rules.get('instances', {})
    elif scope == 'aux_unit':
        table = rules.get('aux_unit_instances', aliases()['single_ended']['instances'])
    elif re.fullmatch(r'CT(?:U|B\d+)?_AUX(?:_SE)?', scope) and (
        scope.endswith('_SE') or f'{family}/{variant}' in aliases()['single_ended']['variants']
    ):
        table = aliases()['single_ended']['ports']
    else:
        table = rules.get('ports', {}).get(scope, {})
    return ({v: k for k, v in table.items()} if reverse else table).get(name, name)


def node_path(name, family, variant, scope='top', reverse=False):
    """Translate a node reference, retaining the Spectre DUT prefix when present."""
    if name.startswith(('DUT.', 'I22.')):
        prefix, name = name.split('.', 1)
        return prefix + '.' + translate(name, family, variant, scope, reverse)
    return translate(name, family, variant, scope, reverse)


def accept_alias(name, family, variant, scope='top'):
    current = node_path(name, family, variant, scope)
    if current != name:
        warnings.warn(f'{family}/{variant}: {name} is an alias for {current}', stacklevel=2)
    return current


def normalize_initial_conditions(project, warn=True):
    """Accept historical node references in incoming project/CLI initial conditions."""
    settings = project.get('simulation') or {}
    initial = settings.get('initial_conditions')
    if version(project) != 'v2' or not initial:
        return
    normalized = {}
    family, variant = project['family'], project['variant']
    for name, value in initial.items():
        fn = accept_alias if warn else node_path
        current = fn(name, family, variant)
        if current in normalized and normalized[current] != value:
            raise ValueError('Conflicting initial conditions for ' + current)
        normalized[current] = value
    settings['initial_conditions'] = normalized


def bit_name(reg, bit, obj):
    return (reg.upper() if version(obj) == 'v2' else reg) + '_B' + str(bit)


def rename_graph(graph, family, variant):
    """Apply graph-level aliases without changing instance paths or parameter order."""
    used = {}

    def rename(cell, scope, prefix):
        def mapped(old):
            new = translate(old, family, variant, scope)
            if new != old:
                used[prefix + old] = prefix + new
            return new
        for port in cell['ports']:
            port['name'] = mapped(port['name'])
        for inst in cell['instances']:
            inst['nodes'] = {term: mapped(net) for term, net in inst['nodes'].items()}

    rename(graph, 'top', '')
    for record in graph['registers']:
        record['pins_msb_first'] = [translate(p, family, variant) for p in record['pins_msb_first']]
    for sub in graph['subcircuits']:
        bank = UNIT.fullmatch(sub['name'])
        if bank:
            scope = 'bank_se' if bank[1] == 'aux' and single_ended_aux(sub) else 'bank_diff'
            rename(sub, scope, sub['name'] + '/')
    return used


def unrename_graph(graph, family, variant):
    """Inverse of :func:`rename_graph` on a copy: a v2 graph back to its v1 names (``naming`` dropped). v2 is a pure
    rename of v1, so packaging the result gives the v1 cells, instances and nets (layout builds on the v1 view)."""
    import copy
    g = copy.deepcopy(graph)

    def rename(cell, scope):
        for port in cell['ports']:
            port['name'] = translate(port['name'], family, variant, scope, reverse=True)
        for inst in cell['instances']:
            inst['nodes'] = {term: translate(net, family, variant, scope, reverse=True) for term, net in inst['nodes'].items()}

    rename(g, 'top')
    for record in g.get('registers', []):
        record['pins_msb_first'] = [translate(p, family, variant, reverse=True) for p in record['pins_msb_first']]
    for sub in g['subcircuits']:
        bank = UNIT.fullmatch(sub['name'])
        if bank:
            scope = 'bank_se' if bank[1] == 'aux' and single_ended_aux(sub) else 'bank_diff'
            rename(sub, scope)
    g.pop('naming', None)
    g.pop('aliases', None)
    return g


def rename_text(text, family, variant):
    """Translate whole net and packaged instance labels in a v1 drawing."""
    rules = variant_rules(family, variant)
    terms = dict(rules.get('nets', {}), **rules.get('instances', {}))
    return re.sub(r'[A-Za-z_][A-Za-z0-9_]*', lambda m: terms.get(m[0], translate(m[0], family, variant)), text)
