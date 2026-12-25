"""Role vocabulary of the design files and the shape check of ``slots[]`` (contract v1.6 K5 / K6; data/roles.json).

    table = roles.load()                     # or roles.merge(roles.load(), {'slot_role': {...}}) with a block pack's words
    roles.check(packaged, table)             # words the table does not know, malformed slots; [] = consistent"""
import json
import os
import re

SECTIONS = ('register_role', 'register_encoding', 'register_polarity', 'module_kind', 'magnet_role', 'net_class',
            'slot_role', 'part_role', 'supply_role', 'result_flag')
SLOT_FIELDS = ('slot', 'role', 'interface', 'impl', 'params', 'registers', 'modules', 'nets')


def load():
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'roles.json'), encoding='utf-8') as fh:
        doc = json.load(fh)
    return {name: dict(doc[name]) for name in SECTIONS}


def merge(table, extra):
    """The table with a block pack's words added. A word that is already defined keeps its meaning."""
    unknown = sorted(set(extra) - set(SECTIONS))
    if unknown:
        raise ValueError('unknown role section %s' % ', '.join(unknown))
    return {name: dict(extra.get(name) or {}, **table[name]) for name in SECTIONS}


def _slot_errors(slot, table, modules):
    if not isinstance(slot, dict):
        return ['not an object']
    out = ['field %s missing' % f for f in SLOT_FIELDS if f not in slot]
    if out:
        return out
    role = slot['role']
    if role not in table['slot_role']:
        out.append('unknown role %r' % (role,))
    if not re.match(r'^%s@[0-9]+$' % re.escape(str(role)), str(slot['interface'])):
        out.append('interface %r must be %s@<number>' % (slot['interface'], role))
    if slot['impl'] is not None and not re.match(r'^%s\.[A-Za-z][A-Za-z0-9_]*$' % re.escape(str(role)), str(slot['impl'])):
        out.append('impl %r must be %s.<name>, or null for a slot that is off' % (slot['impl'], role))
    for reg in slot['registers'] or []:
        for field, section in (('encoding', 'register_encoding'), ('polarity', 'register_polarity')):
            if reg.get(field) not in table[section]:
                out.append('register %s: unknown %s %r' % (reg.get('name'), field, reg.get(field)))
    out += ['module %r is not in modules[]' % m for m in slot['modules'] or [] if m not in modules]
    return out


def check(packaged, table=None):
    """Problems of the role words and slots of a ``ds.packaged.v1`` document, as text. Parts a document does not have yet
    are not problems."""
    table = table or load()
    out = []

    def words(where, rows, field, section):
        out.extend('%s %s: unknown %s %r' % (where, r.get('name'), field, r[field])
                   for r in rows or [] if r.get(field) is not None and r[field] not in table[section])
    words('register', (packaged.get('packaged') or {}).get('registers'), 'role', 'register_role')
    words('module', packaged.get('modules'), 'kind', 'module_kind')
    words('module', packaged.get('modules'), 'magnet_role', 'magnet_role')
    words('net', (packaged.get('names') or {}).get('nets'), 'class', 'net_class')
    modules = {m.get('name') for m in packaged.get('modules') or []}
    names = [s.get('slot') for s in packaged.get('slots') or [] if isinstance(s, dict)]
    out += ['slot %s appears twice' % n for n in sorted({str(n) for n in names if names.count(n) > 1})]
    for slot in packaged.get('slots') or []:
        out += ['slot %s: %s' % (slot.get('slot') if isinstance(slot, dict) else '?', e)
                for e in _slot_errors(slot, table, modules)]
    return out
