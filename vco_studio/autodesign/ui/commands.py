"""The commands behind the buttons, as argument lists (no Tk, nothing is run here).

A control console can start the same lists. Two kinds of task (model.Task.kind):

    task  a design task of ``launch flow-init`` (vco.task.v2); needs the delivery chain to create, runs the full chain
    cell  the output of ``autodesign autosize``; what is offered without the delivery chain: the design steps only
"""
from __future__ import annotations

import re

from ...kernel.common import ROOT

TOOL, LAUNCH = str(ROOT / 'autodesign'), str(ROOT / 'launch')
# the delivery buttons: (key, the step the run stops after)
DELIVERY = (('freeze', 'freeze'), ('verify', 'verify'), ('deliver', 'deliver'))


def describe():
    return [TOOL, 'describe', '--json']


def packs():
    return [TOOL, 'pack', 'list', '--json']


def steps(family=None, variant=None, chain='full'):
    """The flow table; with a structure also the strategy of every slot."""
    return [TOOL, 'step', 'list', '--chain', chain] + (['--family', family] if family else []) + (['--variant', variant] if variant else [])


def spec(form):
    """The spec document of a new task (``launch spec-fields``) from the values of the form (model.check_form)."""
    return {'pdk': form['pdk'], 'center_hz': form['f0_ghz'] * 1e9, 'tr_min_pct': form['tr_pct'],
            'center_tolerance': form['tol_pct'] / 100.0, 'power_max_mw': form['power_mw']}


def create(task, form):
    """Create a task: the task from its spec file, then its design state with the chosen structure. A cell has nothing to
    create, autosize starts from its options."""
    if task.kind == 'cell':
        return []
    return [[LAUNCH, 'flow-init', '--spec', str(task.spec), '--workspace', str(task.root)],
            [TOOL, 'step', 'init', '--task', str(task.root), '--family', form['family'], '--variant', form['variant']]]


def settings(skip, use, was_skip=(), was_use=None):
    """The options that change the skip list and the strategies from what the design state has; nothing when they are the
    same. ``use``: {slot: name}, a slot that is not named goes back to the structure's own choice."""
    out, was_use = [], was_use or {}
    if set(skip) != set(was_skip):
        out += ['--skip', ','.join(skip) if skip else 'none']
    for slot in sorted(set(use) | set(was_use)):
        if use.get(slot) != was_use.get(slot):
            out += ['--use', '%s=%s' % (slot, use.get(slot) or 'default')]
    return out


def start(task, until=None, skip=(), use=None, was_skip=(), was_use=None):
    """Start or continue a task."""
    changed = settings(skip, use or {}, was_skip, was_use)
    if task.kind == 'cell' and not task.state_file.is_file():
        f = task.request
        return [TOOL, 'autosize', '--pdk', f['pdk'], '--family', f['family'], '--variant', f['variant'], '--f0-ghz', number(f['f0_ghz']),
                '--power-mw', number(f['power_mw']), '--tr', number(f['tr_pct'] / 100.0), '--output', str(task.output)] + changed
    where = ['--task', str(task.root)] if task.kind == 'task' else ['--design', str(task.design)]
    return [TOOL, 'run'] + where + (['--until', until] if until else []) + changed


def open_studio(project):
    return [LAUNCH, 'gui', '--project', str(project)]


def open_delivery(task):
    return [LAUNCH, 'deliver', str(task.root), '--ui']


def number(x):
    return '%.12g' % x


def name_of(form):
    """The directory name offered for a new task: demo_a_du_autotracking_f10_p5."""
    return re.sub(r'[^\w.-]+', '-', '%s_%s_%s_f%s_p%s' % (form['pdk'], form['family'], form['variant'],
                                                          number(form['f0_ghz']), number(form['power_mw'])))
