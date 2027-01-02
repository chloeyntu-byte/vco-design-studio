"""Chain, capabilities, stage roles and window language, the same in every tool (tool contract v1.7; data/workflow.json).

    workflow.capabilities(profile, pack)     # {chain, magnets, leg_caps, wire_check, module_order, core_tune}
    workflow.language(site)                  # 'zh', 'en', or None: the tool's own default"""
import json
import os

CHAINS = ('split', 'core')
LANGUAGES = ('zh', 'en')
# what a pack without provides.capabilities can do
_OLD = {'split': ('leg_caps', 'module_order'), 'core': ('wire_check', 'core_tune')}

with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'workflow.json'), encoding='utf-8') as _fh:
    _DOC = json.load(_fh)
STAGE_ROLES = tuple(_DOC['stage_role'])
CAPABILITIES = tuple(_DOC['capability'])


class Unsupported(ValueError):
    """A valid document no tool can handle yet."""


def partition(profile):
    """The one partition of a run profile that is drawn: {id, cell, chain, magnets}. A profile without ``partitions`` (before
    contract v1.7) is read from what it has: a ``design.generate`` command is a core, anything else the split flow."""
    rows = profile.get('partitions')
    if rows is None:
        design = profile.get('design') or {}
        core = bool(design.get('generate'))
        return {'id': 'core' if core else 'top', 'cell': design.get('core_cell') or (profile.get('layout') or {}).get('cell'),
                'chain': 'core' if core else 'split', 'magnets': [] if core else None}
    if not isinstance(rows, list) or not rows:
        raise ValueError('partitions must be a list with at least one entry')
    if len(rows) > 1:
        raise Unsupported('%d partitions with a layout: exactly one is supported so far' % len(rows))
    row = rows[0]
    if row.get('chain') not in CHAINS:
        raise ValueError('partition %s: chain %r, known: %s' % (row.get('id'), row.get('chain'), ', '.join(CHAINS)))
    if not isinstance(row.get('magnets'), list):
        raise ValueError('partition %s: magnets must be a list' % row.get('id'))
    return {k: row.get(k) for k in ('id', 'cell', 'chain', 'magnets')}


def capabilities(profile, pack=None):
    """What can be done with the design of ``profile`` drawn by the layout pack ``pack`` (its manifest, or None).
    ``magnets`` is None when an old profile does not tell them."""
    part = partition(profile)
    words = ((pack or {}).get('provides') or {}).get('capabilities')
    unknown = sorted(set(words or []) - set(CAPABILITIES))
    if unknown:
        raise ValueError('layout pack %s: unknown capability %s' % ((pack or {}).get('id'), ', '.join(unknown)))
    able = set(_OLD[part['chain']] if words is None else words)
    if part['magnets'] == []:
        able.discard('leg_caps')
    out = {'chain': part['chain'], 'magnets': part['magnets']}
    out.update((word, word in able) for word in CAPABILITIES)
    return out


def language(site):
    """``ui.language`` of a site document; None when it does not say. ValueError for another word."""
    word = ((site or {}).get('ui') or {}).get('language')
    if word is not None and word not in LANGUAGES:
        raise ValueError('ui.language %r, known: %s' % (word, ', '.join(LANGUAGES)))
    return word
