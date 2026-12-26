"""The layout estimate of a finished design beside what was measured after layout: `step layout --task T [--post RESULTS.csv]
[--layout-context FILE]`. Reads records only; nothing of the task or of any table is changed."""
from __future__ import annotations

from pathlib import Path

from ..kernel.common import read_json
from . import layout_estimate as L

SCHEMA = 'ds.layout_compare.v1'


def _here(path, work):
    """A folder of a record, in the task as it lies now (the task may be a copy)."""
    for part in reversed(Path(path).parts):
        if part[:1] == 'd' and part[1:4].isdigit() and (work / part).is_dir():
            return work / part
    return Path(path)


def after_layout(path):
    """{condition: {main code: Hz}} of the extracted view of a result table."""
    from ..measure import results
    out = {}
    for row in results.read(path):
        if row['metric'] == 'f0' and row['view'] == 'extracted' and row['value'] is not None:
            code = (row['state'] or {}).get('main')
            out.setdefault(row['corner'] or 'TT', {}).setdefault(code, float(row['value']))
    return out


def compare(task, post=None, layout_context=None):
    """What the estimate says about the design a task chose: per state the frequency before layout, after it by the estimate and
    as measured (``post``: the result table of the post-layout run), and the tuning ranges. The estimate is the one the task
    was judged with, else the general one; ``layout_context`` replaces it."""
    work = Path(task).resolve() / 'design' / 'work'
    record = read_json(work / 'autosize.json')
    ev, rows = record['evaluation'], sorted(record['evaluation']['rows'], key=lambda r: r['code'])
    folders = {r['code']: _here(r['result'], work) for r in rows}
    project = read_json(folders[rows[0]['code']] / 'project.json')
    cell = {k: record['cell'][k] for k in ('family', 'variant', 'pdk')}
    was = record['cell'].get(L.VIEW)
    given = dict(L.load_context(layout_context, '%s/%s' % (cell['family'], cell['variant']), cell['pdk']), source='annotated') \
        if layout_context else {'source': 'estimate'}
    if was and not layout_context:
        cell[L.VIEW] = dict(was, scan=None)
    else:
        L.attach(cell, project, given)
    # the tank from the loop-gain scans of the design itself (its end codes)
    ends = [dict(read_json(folders[r['code']] / 'gain' / 'loopgain.json'), f_hz=r['f_hz']) for r in (rows[0], rows[-1])]
    L.note_scan(cell, project, *ends)
    measured, states = after_layout(post) if post else {}, []

    def add(condition, points):
        after, layout = L.frequencies(cell, [(p['folder'], p['code'], p['f_hz'], p.get('typical')) for p in points])
        if after is None:
            raise ValueError('no layout estimate for this design: %s' % ((layout or {}).get('error') or 'nothing to estimate from'))
        for p, f in zip(points, after):
            real = (measured.get(p['at']) or {}).get(p['code'])
            states.append({'condition': p['at'], 'main': p['code'], 'before_hz': p['f_hz'], 'estimate_hz': f, 'after_hz': real,
                           'error_pct': None if real is None else round(100 * (f / real - 1), 2)})
        real = [s['after_hz'] for s in states[-len(points):]]
        tr = lambda fs: round(L.band(fs)['tr_pct'], 2) if all(fs) else None
        return dict(condition=condition, before_pct=tr([p['f_hz'] for p in points]), estimate_pct=tr(after), after_pct=tr(real)), layout

    typical, layout = add('typical', [{'at': 'TT', 'code': r['code'], 'f_hz': r['f_hz'], 'folder': folders[r['code']]} for r in rows])
    ranges, pvt = [typical], (ev.get('pvt') or {}).get('points') or {}
    edges = [dict(pvt[n], at=n, folder=_here(pvt[n]['generated'], work), typical=pvt[n].get('f_tt_hz')) for n in ('H3', 'H2')
             if (pvt.get(n) or {}).get('f_hz') and pvt[n].get('generated')]
    if len(edges) == 2:
        ranges.append(add('guaranteed (H3, H2)', edges)[0])
    for r in ranges:
        r['error_points'] = None if r['after_pct'] is None else round(r['estimate_pct'] - r['after_pct'], 2)
    return {'schema': SCHEMA, 'structure': '%s/%s' % (cell['family'], cell['variant']), 'pdk': cell['pdk'], 'layout_estimate': layout,
            'states': states, 'tuning_range': ranges, 'post': str(Path(post).resolve()) if post else None}
