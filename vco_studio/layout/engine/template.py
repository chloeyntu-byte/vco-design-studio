"""Template v2 (``vco.layout_template.v2``): JSON schema, validation, engine switch.

A template file (layout pack ``templates/<variant>.json``) carries both engines: the v1 keys (``inductor`` /
``transformer``, ``stack``, ``sources``, ``tail``, ``sides`` ...) read by the plugins and the plan checks, and the v2
sections (``blocks``, ``anchors``, ``place``, ``frame``, ``connect``, ``symmetry``, ``groups``, ``hooks``) read by
the engine. ``engine`` picks one: ``"v2"`` (engine/core.py) or ``"v1"`` (plugins stack / aux / xfmr). ``--set
engine=v1`` switches a run back.

The JSON schema (:data:`SCHEMA_DOC`, also written to data/layout/schema/layout_template.v2.json by
``launch layout schema --template``) is checked by :func:`validate` with a small built-in validator (no jsonschema
dependency): types, required keys, enums, additionalProperties, items, oneOf, patterns.
"""
import copy
import json
import re
from pathlib import Path

SCHEMA = 'vco.layout_template.v2'
ENGINES = ('v1', 'v2')
GENS = ('magnetic', 'sca', 'gm', 'gm_single', 'fixed_cap', 'source_row', 'decap', 'bias', 'group', 'split_cap')
STYLES = ('auto', 'strap', 'stack', 'channel', 'trunk')
CLASSES = ('tank', 'rf', 'dc', 'power', 'ground', 'ctrl', 'bias')
ROOT = Path(__file__).resolve().parents[3]


class TemplateError(ValueError):
    pass


_VALUE = {'description': 'number | registry path | "=expression" | list of terms (summed)',
          'oneOf': [{'type': 'number'}, {'type': 'string'}, {'type': 'array'}]}
_REF = {'description': 'reference: block name (its frame), dotted path (CT_MAIN.port.VSS, legs.P, ring.bottom), '
                       '"=expression" or a 4-value box', 'oneOf': [{'type': 'string'}, {'type': 'array'}, {'type': 'number'}]}
_TERM = {'description': 'route terminal: a reference string or {ref, span: frame, edge: top|bottom, into, layer, point}',
         'oneOf': [{'type': 'string'}, {'type': 'object', 'required': ['ref']}]}
_LINK = {
    'type': 'object',
    'properties': {
        'name': {'type': 'string'}, 'when': {'type': ['string', 'array']},
        'from': _TERM, 'to': {'oneOf': [_TERM, {'type': 'array'}]},
        'terminals': {'type': 'array', 'description': 'strap through every terminal (legs)'},
        'style': {'enum': list(STYLES)}, 'layer': {'type': 'string'}, 'layers': {'type': 'array', 'items': {'type': 'string'}},
        'width': _VALUE, 'track': _REF, 'land': {'type': 'object'}, 'columns': {'type': 'object'},
        'hv': {'type': 'array', 'description': '[horizontal layer, vertical layer] of a channel route'},
        'exit': {'enum': ['down', 'up', 'left', 'right']}, 'avoid': {'type': 'array'},
        'waypoints': {'type': 'array'}, 'for_each': {'type': 'string'}, 'max_r': {'type': 'number'},
        'pin': {'type': 'object'}, 'via': {'type': 'boolean'}, 'span': {'enum': ['union', 'gap']},
        'class': {'enum': list(CLASSES)}, 'axis': {'enum': ['x', 'y']}, 'inset': _VALUE,
        'lower_stop': _VALUE, 'width_v': _VALUE, 'width_h': _VALUE, 'extend': _VALUE,
        'leg': {'type': 'boolean', 'description': 'this strap is a leg (leg length report)'}, 'doc': {'type': 'string'},
        'optional': {'type': 'boolean'}, 'fixed': {'type': 'boolean', 'description': 'no widening / layer change on R overrun'},
        'alt_layers': {'type': 'array'}, 'align': {'enum': ['low', 'high', 'centre']}, 'plates': {'type': 'array'},
        'via_inset': _VALUE, 'join_box': {'type': 'array'}, 'box': {'type': 'array'}, 'trunk': {'type': 'boolean'},
        'avoid_magnetic': {'type': 'boolean'},
        'wide_space': {'type': 'boolean', 'description': 'channel: keep the wide-metal space of the wire width (rules.metal.wide_space)'},
        '_net': {'type': 'string'}},
    'required': [],
    'additionalProperties': False,
}
SCHEMA_DOC = {
    '$schema': 'https://json-schema.org/draft/2020-12/schema', '$id': SCHEMA, 'title': 'VCO layout template v2',
    'type': 'object',
    'required': ['schema', 'family', 'variant'],
    'properties': {
        'schema': {'enum': [SCHEMA, 'vco.layout_template.v1']},
        'skip_plan_checks': {'type': 'boolean'},
        'engine': {'enum': list(ENGINES), 'description': 'v2: template engine; v1: legacy plugins (default v1 when absent)'},
        'family': {'type': 'string'}, 'variant': {'type': 'string'},
        'checks': {'enum': ['plan', 'plan_aux', 'plan_xfmr', 'plan_same_side'], 'description': 'plan check run before Flux'},
        'blocks': {'type': 'object', 'additionalProperties': {
            'type': 'object', 'required': ['gen'],
            'properties': {'gen': {'enum': list(GENS)}, 'inst': {'type': 'string'}, 'instance': {'type': 'string'},
                           'opts': {'type': 'object'}, 'when': {'type': ['string', 'array']}, 'kind': {'type': 'string'},
                           'cell': {'type': 'string'}, 'request': {'type': ['string', 'object']}, 'ports': {'type': 'object'},
                           'role': {'type': 'string'}, 'count': {'type': ['string', 'integer']}, 'of': {'type': 'string'},
                           'ports_from': {'type': 'string'}, 'group': {'type': 'string'},
                           'flux_in_plan': {'type': 'boolean', 'description': 'plan: run Flux for exact pins (no Cadence)'},
                           'flux_check': {'type': 'boolean', 'description': 'plan: run Flux, keep the estimate, report its verdict'}},
            'additionalProperties': False}},
        'anchors': {'type': 'object', 'additionalProperties': {
            'type': 'object',
            'properties': {'of': {'type': 'string'}, 'ports': {'type': 'array'}, 'width': _VALUE, 'name': {'type': 'string'},
                           'values': {'type': 'object'}, 'bit_lines': {'type': 'object'},
                           'after': {'type': ['string', 'array'], 'items': {'type': 'string'}}},
            'additionalProperties': False}},
        'place': {'type': 'array', 'items': {
            'type': 'object', 'required': ['block'],
            'properties': {k: {} for k in ('block', 'name', 'at', 'between', 'below', 'above', 'top', 'bottom', 'left', 'right',
                                           'align_x', 'align_y', 'side', 'clear', 'mirror', 'gap', 'orient', 'fit', 'centre',
                                           'when', 'group', 'keepout', '_doc')},
            'additionalProperties': False}},
        'frame': {'type': 'object', 'properties': {'ring': {'type': 'object', 'required': ['box']},
                                                   'shield': {'type': 'object', 'required': ['of']},
                                                   'decap_target_pf': {'type': 'number'},
                                                   'decap_grow': {'type': 'object', 'properties': {
                                                       'step_um': {'type': 'number'}, 'max_um': {'type': 'number'}},
                                                       'additionalProperties': False}},
                  'additionalProperties': False},
        'connect': {'type': 'object', 'additionalProperties': {
            'type': 'object',
            'properties': {'class': {'enum': list(CLASSES)}, 'max_r': {'type': 'number'}, 'layers': {'type': 'array'},
                           'width': _VALUE, 'style': {'enum': list(STYLES)}, 'mirror': {'type': 'string'},
                           'links': {'type': 'array', 'items': _LINK}, 'trunks': {'type': 'object'},
                           'pins': {'type': 'array'}, 'when': {'type': ['string', 'array']}, 'net': {'type': 'string'},
                           'doc': {'type': 'string'}},
            'additionalProperties': False}},
        'symmetry': {'type': 'object', 'properties': {'axis': {'enum': ['x=0', 'y=0']}, 'pairs': {'type': 'array'},
                                                      'max_dr': {'type': 'number'}}, 'additionalProperties': False},
        'groups': {'type': 'object', 'additionalProperties': {'type': 'object'}},
        'hooks': {'type': 'array', 'items': {'oneOf': [{'type': 'string'}, {'type': 'object', 'required': ['hook']}]}},
    },
}


# ------------------------------------------------------------------------------------------ mini validator

def _type_ok(v, t):
    if isinstance(t, list):
        return any(_type_ok(v, x) for x in t)
    return {'object': isinstance(v, dict), 'array': isinstance(v, list), 'string': isinstance(v, str),
            'number': isinstance(v, (int, float)) and not isinstance(v, bool), 'integer': isinstance(v, int) and not isinstance(v, bool),
            'boolean': isinstance(v, bool), 'null': v is None}.get(t, True)


def check(v, s, where='$'):
    """[(where, text)] of schema violations (subset of JSON schema)."""
    out = []
    if 'oneOf' in s:
        if not any(not check(v, alt, where) for alt in s['oneOf']):
            out.append((where, 'matches none of the allowed forms (%s)' % s.get('description', 'oneOf')))
        return out
    if 'enum' in s and v not in s['enum']:
        return [(where, '%r not in %s' % (v, s['enum']))]
    if 'type' in s and not _type_ok(v, s['type']):
        return [(where, 'expected %s, got %s' % (s['type'], type(v).__name__))]
    if isinstance(v, dict):
        for k in s.get('required', []):
            if k not in v:
                out.append((where, 'missing key %r' % k))
        props = s.get('properties')
        for k, x in v.items():
            if props is not None and k in props:
                out += check(x, props[k], '%s.%s' % (where, k))
            elif isinstance(s.get('additionalProperties'), dict):
                out += check(x, s['additionalProperties'], '%s.%s' % (where, k))
            elif s.get('additionalProperties') is False and not k.startswith('_'):
                out.append((where, 'unknown key %r' % k))
    if isinstance(v, list) and 'items' in s:
        for k, x in enumerate(v):
            out += check(x, s['items'], '%s[%d]' % (where, k))
    if isinstance(v, str) and 'pattern' in s and not re.match(s['pattern'], v):
        out.append((where, '%r does not match %s' % (v, s['pattern'])))
    return out


def engine_of(template):
    return template.get('engine') or ('v2' if template.get('schema') == SCHEMA and template.get('place') else 'v1')


def is_v2(template):
    return engine_of(template) == 'v2'


def validate(template):
    """[(where, text)]: schema + cross references (blocks named in place / anchors, hooks registered)."""
    out = check(template, SCHEMA_DOC)
    if out or not is_v2(template):
        return out
    names = set(template.get('blocks') or {})
    for k, e in enumerate(template.get('place') or []):
        if e['block'] not in names:
            out.append(('$.place[%d].block' % k, 'unknown block %r' % e['block']))
        m = e.get('mirror')
        if m and m.get('of') not in names:
            out.append(('$.place[%d].mirror' % k, 'unknown block %r' % m.get('of')))
    for k, a in (template.get('anchors') or {}).items():
        if a.get('of') and a['of'] not in names:
            out.append(('$.anchors.%s.of' % k, 'unknown block %r' % a['of']))
        after = a.get('after')
        if isinstance(after, list) and (not after or set(after) - names):
            out.append(('$.anchors.%s.after' % k, 'expected one or more placed blocks'))
    placed = {e['block'] for e in template.get('place') or []}
    for g in (template.get('groups') or {}).values():
        placed |= {e['block'] for e in g.get('place') or []}
        names |= set(g.get('blocks') or {})
    for b in names - placed:
        out.append(('$.blocks.%s' % b, 'block is never placed'))
    from . import hooks
    for k, h in enumerate(template.get('hooks') or []):
        hn = h if isinstance(h, str) else h['hook']
        if hn not in hooks.REGISTRY:
            out.append(('$.hooks[%d]' % k, 'hook %r not registered (known: %s)' % (hn, ', '.join(sorted(hooks.REGISTRY)))))
    for net, spec in (template.get('connect') or {}).items():
        if spec.get('mirror') and spec['mirror'] not in template['connect']:
            out.append(('$.connect.%s.mirror' % net, 'mirror of unknown net %r' % spec['mirror']))
    return out


def expand(template, phys=None):
    """Copy of the template for one run (v2 sections untouched; defaults filled)."""
    T = copy.deepcopy(template)
    T.setdefault('blocks', {})
    T.setdefault('connect', {})
    return T


def write_schema(path=None):
    p = Path(path) if path else ROOT / 'data' / 'layout' / 'schema' / 'layout_template.v2.json'
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(SCHEMA_DOC, indent=1) + '\n')
    return p
