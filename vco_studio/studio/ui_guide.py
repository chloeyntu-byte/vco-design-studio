"""Structure notes: the variant's mechanism and qualification text (features, connections, calibration, reference
data with its conditions, provenance) as a formatted read-only dialog opened from the Topology page. It replaces the
former "Architecture guide" tab (whose concept diagram duplicated the topology drawing).

:func:`guide_rows` is pure (tested without a display); :func:`open_guide` shows it in a Text widget (headings,
paragraphs, bullet lists).
"""
from __future__ import annotations

import json

from .ui_widgets import size

SECTION_TITLES = (('features', 'Features'), ('connections', 'Connectivity'), ('calibration', 'Use and calibration'),
                  ('reference_data', 'Reference data (with conditions)'), ('provenance', 'Provenance'))
METRICS = {'fc_GHz': ('Centre frequency', '%.3f GHz'), 'TR_pct': ('Tuning range', '%.1f %%'),
           'max_total_power_mW': ('Maximum total power', '%.2f mW'), 'power_mW': ('Power', '%.2f mW')}
CONDITION_NAMES = {'pdk': 'PDK', 'analysis': 'Analysis', 'corner': 'Corner', 'temp_c': 'Temperature / °C',
                   'vdd_v': 'VDD / V', 'revision': 'Revision', 'adoption': 'Adoption', 'architecture': 'Architecture',
                   'evidence_level': 'Evidence level', 'metric_convention': 'FoM convention'}
FOOTNOTE = ('The PDK, supply, ports, control codes and measurement conditions of reference data belong to its source; '
            'they are not the performance of the binding in use. Synthetic examples are no performance evidence.')


def _num(value, fmt):
    try:
        return fmt % float(value)
    except (TypeError, ValueError):
        return str(value)


def _value_rows(value, indent=0):
    """Generic value -> rows: str -> paragraph, list -> bullets, dict -> key: value lines."""
    rows = []
    if value is None or value == {} or value == []:
        return [('Not supplied.\n', 'dim')]
    if isinstance(value, str):
        return [(value.strip() + '\n', 'body')]
    if isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                rows.append(('• ' + json.dumps(item, ensure_ascii=False) + '\n', 'bullet'))
            else:
                rows.append(('• ' + str(item).strip() + '\n', 'bullet'))
        return rows
    if isinstance(value, dict):
        for key, item in value.items():
            if isinstance(item, (dict, list)):
                rows.append(('%s%s\n' % ('  ' * indent, key), 'key'))
                rows.extend((text if tag != 'mono' else text, 'mono') for text, tag in _value_rows(item, indent + 1))
            else:
                rows.append(('%s%s\t%s\n' % ('  ' * indent, key, item), 'kv'))
        return rows
    return [(str(value) + '\n', 'body')]


def _reference_rows(data):
    if not data:
        return [('Not supplied.\n', 'dim')]
    rows = []
    data = dict(data)
    metrics = [(label, _num(data.pop(key), fmt)) for key, (label, fmt) in METRICS.items() if key in data]
    for label, text in metrics:
        rows.append(('• %s  %s\n' % (label, text), 'bullet'))
    fom = data.pop('worst_FoM', None)
    if isinstance(fom, dict):
        rows.append(('• Worst FoM (by offset)  %s\n' % '   '.join('%s %s' % (k, _num(v, '%.1f')) for k, v in fom.items()),
                     'bullet'))
    cond = data.pop('conditions', None)
    if isinstance(cond, dict):
        rows.append(('Measurement conditions\n', 'key'))
        for key, value in cond.items():
            rows.append(('%s\t%s\n' % (CONDITION_NAMES.get(key, key), value), 'kv'))
    cmap = data.pop('control_map', None)
    if isinstance(cmap, list) and cmap:
        rows.append(('Control map (%d rows; logical_sw -> main / aux)\n' % len(cmap), 'key'))
        line = []
        for row in cmap:
            if isinstance(row, dict):
                line.append('%s→%s/%s' % (row.get('logical_sw', '?'), row.get('main', '-'), row.get('aux', '-')))
        for k in range(0, len(line), 6):
            rows.append(('  ' + '   '.join(line[k:k + 6]) + '\n', 'mono'))
    if data:
        rows.extend(_value_rows(data))
    return rows


def guide_rows(variant, variant_id=''):
    """[(text, tag)] of the structure description (tags: h1, sub, h2, body, bullet, key, mono, dim, note)."""
    v = variant or {}
    rows = [((v.get('name') or variant_id or 'No structure selected') + '\n', 'h1')]
    fam = v.get('family') or (v.get('graph') or {}).get('family')
    if fam or v.get('id') or variant_id:
        rows.append(('%s / %s\n' % (fam or '-', v.get('id') or variant_id), 'sub'))
    if v.get('description'):
        rows += [('Overview\n', 'h2'), (v['description'].strip() + '\n', 'body')]
    for key, title in SECTION_TITLES:
        value = v.get(key)
        if key == 'connections' and value is not None and value == v.get('features'):
            continue                    # the catalog often repeats the features: show them once
        rows.append((title + '\n', 'h2'))
        rows.extend(_reference_rows(value) if key == 'reference_data' else _value_rows(value))
    rows.append(('\n' + FOOTNOTE + '\n', 'note'))
    return rows


def open_guide(app):
    """Dialog "Structure notes" of the current variant (one window per Studio; reused and refreshed)."""
    import tkinter as tk
    from tkinter import ttk
    from ..kernel.vendored import fieldwork_tk as fw
    win = getattr(app, 'guide_window', None)
    if win is not None and win.winfo_exists():
        refresh_guide(app)
        win.deiconify()
        win.lift()
        return win
    win = tk.Toplevel(app.root)
    win.title('Structure notes - mechanism and qualification')
    size(win, 760, 620)
    family = getattr(app, 'font_family', 'TkDefaultFont')
    frame = ttk.Frame(win, padding=12)
    frame.pack(fill='both', expand=True)
    text = tk.Text(frame, wrap='word', relief='flat', padx=16, pady=12, background=fw.RAISED, foreground=fw.TEXT,
                   spacing1=2, spacing2=4, spacing3=2, font=(family, 10))
    scroll = ttk.Scrollbar(frame, command=text.yview)
    text.configure(yscrollcommand=scroll.set)
    scroll.pack(side='right', fill='y')
    text.pack(side='left', fill='both', expand=True)
    text.tag_configure('h1', font=(family, 16, 'bold'), foreground=fw.TEXT, spacing3=2)
    text.tag_configure('sub', foreground=fw.DIM, spacing3=6)
    text.tag_configure('h2', font=(family, 11, 'bold'), foreground=fw.accent('vco'), spacing1=14, spacing3=4)
    text.tag_configure('body', lmargin1=2, lmargin2=2)
    text.tag_configure('bullet', lmargin1=8, lmargin2=22)
    text.tag_configure('key', font=(family, 10, 'bold'), foreground=fw.TEXT, spacing1=6)
    text.tag_configure('mono', font=('TkFixedFont', 9), foreground=fw.TEXT, lmargin1=8, lmargin2=8)
    text.tag_configure('dim', foreground=fw.DIM)
    text.tag_configure('kv', lmargin1=16, lmargin2=16, tabs=(170,), foreground=fw.TEXT)
    text.tag_configure('note', foreground=fw.WARN, spacing1=8)
    bar = ttk.Frame(win, padding=(12, 0, 12, 12))
    bar.pack(fill='x')
    ttk.Button(bar, text='Close', command=win.destroy).pack(side='right')
    app.guide_window, app.guide_text = win, text
    refresh_guide(app)
    return win


def refresh_guide(app):
    text = getattr(app, 'guide_text', None)
    win = getattr(app, 'guide_window', None)
    if text is None or win is None or not win.winfo_exists():
        return
    rows = guide_rows(getattr(app, 'current_variant', {}), app.variant_id.get())
    text.configure(state='normal')
    text.delete('1.0', 'end')
    for chunk, tag in rows:
        text.insert('end', chunk, tag)
    text.configure(state='disabled')
    win.title('Structure notes - %s' % (getattr(app, 'current_variant', {}).get('name') or app.variant_id.get()))
