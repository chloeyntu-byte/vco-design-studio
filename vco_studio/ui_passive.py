"""Studio dialog "Passive structures" (docs/PASSIVE.md): choose the Flux structure of every magnetic cell of the current VCO structure.

One tab per magnet (L_TANK, L_TAIL, L_XFMR, L_HEAD): class (fixed by the graph), structure (registered Flux structures
of that class), size mode, the parameter form generated from the Flux catalog (enum = combobox, bool = check,
number = spinbox with min / max / step; groups coil body / legs / centre tap / PGS / GND ring; a field whose ``applies`` /
``enabled_when`` condition does not hold is disabled), the port layout of the legs, live offline validation with the
Flux reason codes, reset to the stock magnet, and an outline sketch (``flux_api.sketch`` when Flux has it, else the
symbol-shape outline of :func:`outline`). OK / Apply write ``magnetics`` into the Studio project (only values that
differ from the stock magnet) and mark the design changed; Cancel discards. Without Flux the dialog says
``Flux structure library not found`` and the pack's default magnets stay.
"""
from __future__ import annotations

import copy
import math
import tkinter as tk
from tkinter import ttk

from . import fieldwork_tk as fw

GROUP_TITLES = {'body': 'Coil body', 'legs': 'Legs (side / position / gap)', 'tap': 'Centre tap', 'pgs': 'PGS shield',
                'ring': 'GND ring', 'advanced': 'Advanced'}
MODE_LABELS = {'footprint': 'Fit the stock footprint (footprint)', 'mean_diameter': 'Keep the mean diameter (mean_diameter)',
               'exact': 'Given parameters (exact)'}
CLASS_LABELS = {'inductor': 'Inductor (P / N / CT)', 'transformer': 'Transformer (P1 P2 / S1 S2 / PCT SCT)'}
_S = fw.SERIES          # dark plot palette of the kit (cyan, yellow, magenta, green, violet, orange, blue, light grey)
PORT_COLOR = {'P': _S[2], 'N': _S[0], 'CT': _S[4], 'P1': _S[2], 'P2': _S[5], 'PCT': _S[4],
              'S1': _S[0], 'S2': _S[3], 'SCT': _S[4]}


# ------------------------------------------------------------------------------------------------ outline (pure)
def _octagon(r, cx=0.0, cy=0.0, shape='octagon'):
    if shape == 'square':
        return [(cx - r, cy - r), (cx + r, cy - r), (cx + r, cy + r), (cx - r, cy + r)]
    n = 32 if shape == 'circle' else 8
    off = 0 if shape == 'circle' else math.pi / 8
    return [(cx + r * math.cos(off + 2 * math.pi * k / n) / (1 if shape == 'circle' else math.cos(math.pi / 8)),
             cy + r * math.sin(off + 2 * math.pi * k / n) / (1 if shape == 'circle' else math.cos(math.pi / 8)))
            for k in range(n)]


def _f(v, d):
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def outline(lib, structure, values, layout=None):
    """Symbol-shape outline of a design in um (no Flux geometry): list of primitives
    {kind: poly | line | text, points, color, dash, width, text}. Coils by ``symbol_shape`` (concentric octagons per
    turn; coplanar = interleaved primary / secondary; stacked = secondary dashed, offset), legs from the port layout
    (side and order of every main port), PGS and ring at their extents."""
    shape = lib.symbol_shape(structure) or ''
    v = values or {}
    rid = _f(v.get('inner_diameter'), 100) / 2
    prims = []
    if shape.startswith('transformer'):
        tp, ts = _f(v.get('primary_turns'), 1), _f(v.get('secondary_turns'), 1)
        wp, ws = _f(v.get('primary_width'), 8), _f(v.get('secondary_width'), 8)
        sp = _f(v.get('spacing'), 8)
        gap = _f(v.get('coupling_gap'), 8)
        rings = []
        r = rid
        if shape == 'transformer_stacked':
            for k in range(int(max(tp, 1))):
                rings.append((r + wp / 2, 'P', wp))
                r += wp + sp
            outer = r
            r = rid + gap
            for k in range(int(max(ts, 1))):
                rings.append((r + ws / 2, 'S', ws))
                r += ws + sp
            outer = max(outer, r)
        else:
            seq = []
            for k in range(int(max(tp, ts, 1))):
                if k < tp:
                    seq.append(('P', wp))
                if k < ts:
                    seq.append(('S', ws))
            for who, w in seq:
                rings.append((r + w / 2, who, w))
                r += w + gap
            outer = r
        for rr, who, w in rings:
            prims.append({'kind': 'poly', 'points': _octagon(rr), 'color': _S[2] if who == 'P' else _S[0],
                          'width': max(1.0, w), 'dash': (4, 3) if (who == 'S' and shape == 'transformer_stacked') else None,
                          'scale_width': True})
    else:
        turns = _f(v.get('turns'), 1)
        w, sp = _f(v.get('width'), 8), _f(v.get('spacing'), 8)
        r = rid
        for k in range(int(math.ceil(max(turns, 1)))):
            prims.append({'kind': 'poly', 'points': _octagon(r + w / 2), 'color': _S[1], 'width': max(1.0, w),
                          'scale_width': True, 'dash': None if shape == 'inductor_symmetric' or k == 0 else (6, 2)})
            r += w + sp
        outer = r - sp
    if v.get('pgs_enabled'):
        prims.append({'kind': 'poly', 'points': _octagon(_f(v.get('pgs_extent'), outer), shape=v.get('pgs_shape') or 'octagon'),
                      'color': fw.DIM, 'width': 1, 'dash': (2, 3)})
    if v.get('ring_enabled'):
        prims.append({'kind': 'poly', 'points': _octagon(_f(v.get('ring_extent'), outer + 20), shape=v.get('ring_shape') or 'square'),
                      'color': fw.MUTED, 'width': max(1.0, _f(v.get('ring_width'), 5)), 'scale_width': True})
    ring_out = max([outer] + [_f(v.get('ring_extent'), 0) for _ in [0] if v.get('ring_enabled')])
    leg_len = max(_f(v.get('leg_length'), 20), 0.45 * outer) + (ring_out - outer)
    pitch = max(_f(v.get('terminal_gap'), 12), 6)
    for port, (side, order) in ((layout or {}).get('ports') or {}).items():
        x = order * pitch / 2
        if side in ('bottom', 'top'):
            sy = -1 if side == 'bottom' else 1
            a, b = (x, sy * outer), (x, sy * (outer + leg_len))
        else:
            sx = -1 if side == 'left' else 1
            a, b = (sx * outer, x), (sx * (outer + leg_len), x)
        prims.append({'kind': 'line', 'points': [a, b], 'color': PORT_COLOR.get(port, fw.TEXT), 'width': 3})
        tx = (b[0], b[1] - 0.12 * outer) if side == 'bottom' else (b[0], b[1] + 0.12 * outer) if side == 'top' else b
        prims.append({'kind': 'text', 'points': [tx], 'text': port, 'color': PORT_COLOR.get(port, fw.TEXT)})
    return prims


def sketch_prims(sk):
    """Primitives of a ``flux_api.sketch`` result (flux.sketch.v1: ``shapes`` {layer: [{points, part}]} closed
    polygons, ``polylines`` {layer: [{points, width}]}, ``pins`` [{name, position}], um)."""
    out = []
    if not isinstance(sk, dict) or not sk.get('ok', True):
        return out
    part_color = {'body': _S[1], 'crossing': _S[4], 'legs': _S[5], 'tap': _S[4], 'pgs': fw.DIM,
                  'ring': fw.MUTED, 'ground_route': fw.MUTED}
    for layer, rows in (sk.get('shapes') or {}).items():
        for row in rows or []:
            pts = row.get('points') if isinstance(row, dict) else row
            if pts and len(pts) >= 2:
                out.append({'kind': 'poly', 'points': [tuple(p[:2]) for p in pts], 'width': 1,
                            'color': part_color.get((row or {}).get('part') if isinstance(row, dict) else None, fw.DIM)})
    for pin in sk.get('pins') or []:
        at = pin.get('position') or pin.get('center') or pin.get('at')
        if at:
            out.append({'kind': 'text', 'points': [tuple(at[:2])], 'text': pin.get('name', ''),
                        'color': PORT_COLOR.get(pin.get('name'), _S[2])})
    return out


# ------------------------------------------------------------------------------------------------ dialog
class PassiveDialog:
    def __init__(self, app):
        self.app = app
        self.top = tk.Toplevel(app.root)
        self.top.title('VCO Design Studio — Passive structures')
        # fits a 1600 px screen with every header button visible (narrower screens: the screen width)
        self.top.geometry('%dx%d' % (min(1500, self.top.winfo_screenwidth() - 60),
                                     min(900, self.top.winfo_screenheight() - 80)))
        self.top.transient(app.root)
        from .ui_widgets import dialog_header
        dialog_header(self.top, 'Passive structures', 'Flux structure, geometry and pre-simulation model of each magnet').pack(fill='x')
        self.family, self.variant = app.family_id, app.variant_id.get()
        self.naming = app.extra_project.get('naming', 'v2')
        self.entries = copy.deepcopy(app.extra_project.get('magnetics') or {})
        # per-magnet pre-simulation models (simulation.passive_model; vco_studio/ui_passive_model.py)
        self.model_field = copy.deepcopy((app.extra_project.get('simulation') or {}).get('passive_model'))
        self.models = {}
        self.lib = None
        self.tabs = {}
        self._after = None
        frame = ttk.Frame(self.top, padding=16)
        frame.pack(fill='both', expand=True)
        self.status = tk.StringVar()
        ttk.Label(frame, textvariable=self.status, style='Dim.TLabel', wraplength=1100).pack(anchor='w')
        bar = ttk.Frame(frame)
        bar.pack(side='bottom', fill='x', pady=(8, 0))
        self.notebook = ttk.Notebook(frame)
        self.notebook.pack(fill='both', expand=True, pady=8)
        self.summary = tk.StringVar()
        ttk.Label(bar, textvariable=self.summary, style='Dim.TLabel', wraplength=820).pack(side='left')
        ttk.Button(bar, text='Cancel', command=self.cancel).pack(side='right')
        self.apply_button = ttk.Button(bar, text='Apply', command=self.apply)
        self.apply_button.pack(side='right', padx=4)
        self.ok_button = ttk.Button(bar, text='OK', command=self.ok, style='Primary.TButton')
        self.ok_button.pack(side='right')
        self.top.protocol('WM_DELETE_WINDOW', self.cancel)
        self.top.bind('<Destroy>', lambda e: self._stop() if e.widget is self.top else None, add='+')
        self._load()

    # ------------------------------------------------------------------ setup
    def _load(self):
        """Read the Flux library in the background (it starts a Flux child, a few seconds) and build the tabs when it
        is there; the dialog says so meanwhile."""
        import threading
        self.status.set('Loading the Flux structure library (background, a few seconds)…')
        for b in (self.ok_button, self.apply_button):
            b.configure(state='disabled')
        project = self._project_probe()
        box = {}

        def work():
            from . import fluxlink, passive_select
            try:
                st = fluxlink.status()
                box['st'] = st
                if st['ok']:
                    box['lib'] = passive_select.library_for(project) if project else fluxlink.library(
                        st['discovery']['path'])
            except Exception as exc:  # noqa: BLE001 - shown in the dialog
                box['error'] = exc
        thread = threading.Thread(target=work, daemon=True)
        thread.start()

        def poll():
            if thread.is_alive():
                try:
                    self.top.after(100, poll)
                except tk.TclError:
                    pass
                return
            try:
                self._loaded(box)
            except tk.TclError:          # the dialog was closed meanwhile
                pass
        poll()

    def _project_probe(self):
        try:
            return self.app.collect_project()
        except Exception:  # noqa: BLE001 - no project yet: the default technology
            return None

    def _loaded(self, box):
        from . import fluxlink, passive_select
        if box.get('error') is not None:
            st = {'ok': False, 'message': str(box['error']), 'discovery': {}}
        else:
            st = box['st']
        for b in (self.ok_button, self.apply_button):
            b.configure(state='normal')
        self.magnets = passive_select.magnets(self.family, self.variant, self.naming) if self.family else []
        self.pdk = passive_select._pdk(self._project_probe() or {})
        if not st['ok']:
            self.status.set('%s. Magnets keep the structure pack defaults: %s' % (st['message'], ', '.join(
                '%s=%s' % (m['name'], passive_select.stock(self.family, self.variant, m['name'])['structure'])
                for m in self.magnets) or 'none'))
            for b in (self.ok_button, self.apply_button):
                b.configure(state='disabled')
            self.summary.set(passive_select.summary(self.entries))
            self._ready = True
            return
        self.lib = box.get('lib') or fluxlink.library(st['discovery']['path'])
        self.status.set('Structure library: ' + st['message'] + ' · ' + st['discovery']['path'] +
                        ' · catalog ' + self.lib.catalog_sha256[:12] + ' · structure %s/%s' % (self.family, self.variant))
        if not self.magnets:
            self.status.set(self.status.get() + ' · this structure has no magnets')
        for m in self.magnets:
            self._build_tab(m)
        self._refresh_summary()
        self.schedule_check()
        self._ready = True

    def wait_loaded(self, timeout=120):
        """Pump the event loop until the background library load has built the tabs (tests, scripted use)."""
        import time
        end = time.time() + timeout
        while not getattr(self, '_ready', False) and time.time() < end:
            self.top.update()
            time.sleep(0.02)
        return self

    def _stock(self, m):
        from . import passive_select
        return passive_select.stock(self.family, self.variant, m['name'], m['class'], self.lib)

    def _entry(self, m):
        e = self.entries.get(m['name'])
        if not e:
            e = {'class': m['class'], 'structure': self._stock(m)['structure']}
        return dict(e, **{'class': m['class']})

    def _build_tab(self, m):
        tab = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(tab, text='%s · %s' % (m['name'], 'inductor' if m['class'] == 'inductor' else 'transformer'))
        st = self._stock(m)
        t = {'magnet': m, 'frame': tab, 'vars': {}, 'rows': {}, 'labels': {}}
        self.tabs[m['name']] = t
        head = ttk.Frame(tab)
        head.pack(fill='x')
        ttk.Label(head, text='Class').grid(row=0, column=0, sticky='w')
        ttk.Label(head, text=CLASS_LABELS[m['class']] + ' (fixed by the circuit graph)', style='Dim.TLabel').grid(
            row=0, column=1, sticky='w', padx=8)
        ttk.Label(head, text='Structure').grid(row=1, column=0, sticky='w', pady=4)
        ids = self.lib.structures(m['class'])
        t['structure'] = tk.StringVar(value=self._entry(m)['structure'])
        box = ttk.Combobox(head, textvariable=t['structure'], values=ids, state='readonly', width=28)
        box.grid(row=1, column=1, sticky='w', padx=8)
        box.bind('<<ComboboxSelected>>', lambda e, n=m['name']: self._structure_changed(n))
        t['structure_box'] = box
        t['title'] = tk.StringVar()
        ttk.Label(head, textvariable=t['title'], style='Dim.TLabel', wraplength=520).grid(row=1, column=2, sticky='w')
        ttk.Label(head, text='Size mode').grid(row=2, column=0, sticky='w')
        t['mode'] = tk.StringVar(value=MODE_LABELS[self._entry(m).get('mode', 'footprint')])
        mb = ttk.Combobox(head, textvariable=t['mode'], values=list(MODE_LABELS.values()), state='readonly', width=28)
        mb.grid(row=2, column=1, sticky='w', padx=8)
        mb.bind('<<ComboboxSelected>>', lambda e: self.schedule_check())
        ttk.Button(head, text='Reset to default', command=lambda n=m['name']: self.reset(n),
                   style='Ghost.TButton').grid(row=1, column=3, padx=8)
        ttk.Label(head, text='Default: %s (%s)' % (st['structure'], st['source']), style='Dim.TLabel').grid(
            row=2, column=2, columnspan=2, sticky='w')
        model_box = ttk.Frame(tab)
        model_box.pack(side='bottom', fill='x')
        body = ttk.Panedwindow(tab, orient='horizontal')
        body.pack(fill='both', expand=True, pady=(8, 0))
        left = ttk.Frame(body)
        right = ttk.Frame(body, width=380)
        body.add(left, weight=1)
        body.add(right, weight=0)
        canvas = tk.Canvas(left, highlightthickness=0, background=fw.BG)
        scroll = ttk.Scrollbar(left, command=canvas.yview)
        scroll.pack(side='right', fill='y')
        canvas.pack(side='left', fill='both', expand=True)
        canvas.configure(yscrollcommand=scroll.set)
        inner = ttk.Frame(canvas)
        win = canvas.create_window((0, 0), window=inner, anchor='nw')
        inner.bind('<Configure>', lambda e, c=canvas: c.configure(scrollregion=c.bbox('all')))
        canvas.bind('<Configure>', lambda e, c=canvas, w=win: c.itemconfigure(w, width=e.width))
        t['form'] = inner
        t['sketch'] = tk.Canvas(right, width=370, height=330, bg=fw.tk_plot_colors()['bg'], highlightthickness=1,
                                highlightbackground=fw.LINE)
        t['sketch'].pack(fill='x')
        t['sketch_note'] = tk.StringVar()
        ttk.Label(right, textvariable=t['sketch_note'], style='Dim.TLabel', wraplength=360).pack(anchor='w', pady=(4, 0))
        t['messages'] = tk.Text(right, height=14, width=48, wrap='word', font='TkDefaultFont', padx=8, pady=4)
        t['messages'].pack(fill='both', expand=True, pady=(4, 0))
        t['messages'].tag_configure('error', foreground=fw.ERR)
        t['messages'].tag_configure('warning', foreground=fw.WARN)
        t['messages'].tag_configure('ok', foreground=fw.OK)
        self._build_form(m['name'])
        from .ui_passive_model import ModelGroup
        self.models[m['name']] = ModelGroup(self, m['name'], model_box)

    def _base(self, name, structure):
        """Full design values of the stock entry for ``structure`` (what the form shows before any user value)."""
        from . import passive_select
        m = self.tabs[name]['magnet']
        return passive_select.flux_design(self.family, self.variant, name,
                                          {'class': m['class'], 'structure': structure}, self.lib)['parameters']

    def _build_form(self, name):
        from . import passive_select
        t = self.tabs[name]
        for w in t['form'].winfo_children():
            w.destroy()
        t['vars'], t['rows'], t['labels'], t['widgets'] = {}, {}, {}, {}
        structure = t['structure'].get()
        t['taps'] = passive_select.tap_policy(self.family, self.variant, name, self.lib)
        t['tap_switches'] = {passive_select._tap_switch(self.lib, structure, p) for p in t['taps']} - {None}
        notes = self.lib.exceptions(structure) if hasattr(self.lib, 'exceptions') else (
            (self.lib.semantics(structure).get('exceptions') or []) if hasattr(self.lib, 'semantics') else [])
        title = self.lib.title(structure)
        t['title'].set(title + ('\n' + '; '.join(notes) if notes else ''))
        t['shown_structure'] = structure
        entry = self._entry(t['magnet'])
        if entry['structure'] != structure:
            entry = {'class': entry['class'], 'structure': structure}
        values = passive_select.flux_design(self.family, self.variant, name, entry, self.lib)['parameters']
        t['base'] = self._base(name, structure)
        groups = passive_select.form(self.lib, structure)
        layouts = self.lib.port_layouts(structure)
        titles = dict(self.lib.form_groups()) if hasattr(self.lib, 'form_groups') else GROUP_TITLES
        order = [g for g, _ in self.lib.form_groups()] if hasattr(self.lib, 'form_groups') else list(GROUP_TITLES)
        for g in order + [g for g in passive_select.GROUPS if g not in order]:
            rows = groups.get(g) or []
            if not rows and not (g == 'legs' and layouts):
                continue
            lf = ttk.LabelFrame(t['form'], text=titles.get(g) or GROUP_TITLES.get(g, g), padding=8)
            lf.pack(fill='x', pady=4)
            r0 = 0
            if g == 'legs' and layouts:
                ttk.Label(lf, text='Port layout (side / order)').grid(row=0, column=0, sticky='w')
                cur = passive_select.layout_of(self.lib, structure, values)
                lay_var = tk.StringVar(value=(entry.get('legs') or {}).get('layout') or (cur or {}).get('id') or '')
                labels = [x['id'] for x in layouts]
                feasible = passive_select.feasible_layout_ids(self.lib, self.family, self.variant, name, structure)
                if feasible is not None:
                    # Flux feasible_layouts: only the layouts that keep the Active legs (set not null)
                    labels = [x for x in labels if x in feasible]
                cb = ttk.Combobox(lf, textvariable=lay_var, values=labels, state='readonly', width=30)
                cb.grid(row=0, column=1, sticky='w', padx=4)
                cb.bind('<<ComboboxSelected>>', lambda e, n=name: self._layout_changed(n))
                t['layout'] = lay_var
                t['layout_default'] = (cur or {}).get('id')
                t['layout_text'] = tk.StringVar(value=self._layout_text(structure, lay_var.get()))
                ttk.Label(lf, textvariable=t['layout_text'], style='Dim.TLabel', wraplength=520).grid(
                    row=1, column=0, columnspan=3, sticky='w')
                r0 = 2
            if g == 'tap':
                # the DS structure decides the centre taps (read-only); tap geometry is editable when there is one
                sup = passive_select.tap_support(self.lib, structure, t['taps'])
                cond = ('; condition: ' + passive_select.condition_text(sup['condition'])) if sup.get('condition') else ''
                if cond and sup.get('info'):
                    cond += ' (also: %s)' % passive_select.info_text(sup['info'])
                if sup.get('undetermined'):
                    cond = '; Flux could not decide (%s): the structure is allowed, please confirm' % sup.get('reason')
                t['tap_label'] = ttk.Label(lf, text='Centre taps: ' + passive_select.tap_text(t['taps'])
                                           + ' (fixed by the circuit topology)' + cond,
                                           wraplength=560, style='Dim.TLabel')
                t['tap_label'].grid(row=0, column=0, columnspan=3, sticky='w')
                r0 = 1
                need = [q for q, x in t['taps'].items() if x['on']]
                if len(need) > 1 and hasattr(self.lib, 'tap_offsets') and not sup.get('condition'):
                    # the stacked PCT+SCT offset lower bound (coupling_gap >= g_min) is a ~20 s Flux bisection: on demand
                    t['gmin'] = tk.StringVar(value='')
                    ttk.Button(lf, text='Compute tap lower bound g_min (about 20 s)',
                               command=lambda n=name, st=structure, nd=need: self._tap_offsets(n, st, nd)).grid(
                        row=1, column=0, sticky='w', pady=4)
                    ttk.Label(lf, textvariable=t['gmin'], foreground=fw.WARN, wraplength=420).grid(
                        row=1, column=1, columnspan=2, sticky='w')
                    r0 = 2
            for i, row in enumerate(rows):
                self._field(name, lf, r0 + i, row, values.get(row['name']))
        self._update_enabled(name)

    def _tap_offsets(self, name, structure, need):
        """Flux tap_capability with offsets for one structure (the dialog's g_min button)."""
        from . import passive_select
        t = self.tabs[name]
        t['gmin'].set('Computing…')
        self.top.update_idletasks()
        try:
            case = self.lib.tap_offsets(structure, need) or {}
            cond = case.get('condition')
            t['gmin'].set(('Required lower bound: ' + passive_select.condition_text(cond)) if cond else
                          ('No lower-bound condition (%s)' % (', '.join(case.get('codes') or []) or case.get('reason') or '-')))
        except Exception as exc:  # noqa: BLE001 - shown
            t['gmin'].set('Failed: %s' % exc)

    def _layout_text(self, structure, lay_id):
        row = next((x for x in self.lib.port_layouts(structure) if x['id'] == lay_id), None)
        if not row:
            return ''
        sides = {}
        for port, (side, order) in row['ports'].items():
            sides.setdefault(side, []).append((order, port))
        txt = '; '.join('%s: %s' % (s, ' '.join(p for _, p in sorted(v))) for s, v in sides.items())
        if row.get('set'):
            txt += ' (sets %s)' % ', '.join('%s=%s' % kv for kv in row['set'].items())
        return txt

    def _field(self, name, parent, r, row, value):
        t = self.tabs[name]
        label = row.get('label') or row.get('label_zh') or row['name']
        unit = row.get('unit')
        text = '%s%s' % (label, ' / %s' % unit if unit and unit not in ('turns',) else '')
        lab = ttk.Label(parent, text=text)
        lab.grid(row=r, column=0, sticky='w', pady=2)
        typ = row.get('type')
        if typ == 'bool':
            var = tk.BooleanVar(value=bool(value))
            w = ttk.Checkbutton(parent, variable=var)
        elif typ == 'enum':
            var = tk.StringVar(value='' if value is None else str(value))
            shown = [str(o) for o in row.get('options') or []]
            w = ttk.Combobox(parent, textvariable=var, values=shown, state='readonly', width=26)
        elif typ in ('float', 'int'):
            var = tk.StringVar(value='' if value is None else ('%g' % value if isinstance(value, (int, float)) else str(value)))
            kw = {}
            if row.get('min') is not None and row.get('max') is not None:
                kw = dict(from_=row['min'], to=row['max'], increment=row.get('step') or (1 if typ == 'int' else 0.1))
            w = ttk.Spinbox(parent, textvariable=var, width=12, **kw)
        else:
            var = tk.StringVar(value='' if value is None else str(value))
            w = ttk.Entry(parent, textvariable=var, width=14)
        w.grid(row=r, column=1, sticky='w', padx=4)
        rng = ''
        if row.get('min') is not None and row.get('max') is not None:
            rng = '[%g, %g]' % (row['min'], row['max'])
        if row.get('optional'):
            rng += ' optional'
        ttk.Label(parent, text=row['name'] + ('  ' + rng if rng else ''), style='Dim.TLabel').grid(
            row=r, column=2, sticky='w')
        tip = row.get('help') or row.get('help_zh')
        if tip:
            from .ui_widgets import Tooltip as _Tooltip
            _Tooltip(lab, lambda tip=tip: tip)
        var.trace_add('write', lambda *a, n=name: self._edited(n))
        t['vars'][row['name']] = var
        t['rows'][row['name']] = row
        t['labels'][row['name']] = lab
        t['widgets'][row['name']] = w

    # ------------------------------------------------------------------ values
    def _value(self, row, var):
        from . import passive_select
        raw = var.get()
        typ = row.get('type')
        if typ == 'bool':
            return bool(raw)
        if typ in ('float', 'int'):
            # as Flux check() reads it ("2" -> 2, '' -> null); a non-number stays a string and check() reports it
            return passive_select.normalize_value(str(raw).strip(), typ)
        if typ == 'enum' and isinstance(raw, str):
            raw = raw.split(' · ')[0]          # tolerate an "<option> · <label>" display form
        return raw if raw != '' else None

    def values(self, name):
        """Current full design values of a tab (invalid numbers raise ValueError)."""
        t = self.tabs[name]
        out = {}
        for pname, var in t['vars'].items():
            out[pname] = self._value(t['rows'][pname], var)
        return out

    def collect(self, name):
        """The tab's ``magnetics`` entry: structure, mode and the values that differ from the stock magnet."""
        from . import passive_select
        t = self.tabs[name]
        m = t['magnet']
        structure = t['structure'].get()
        mode = next(k for k, v in MODE_LABELS.items() if v == t['mode'].get())
        entry = {'class': m['class'], 'structure': structure, 'mode': mode, 'params': {}, 'legs': {}, 'pgs': {}, 'ring': {}}
        base = t['base']
        vals = self.values(name)
        if t.get('layout') is not None and t['layout'].get() and t['layout'].get() != t.get('layout_default'):
            entry['legs']['layout'] = t['layout'].get()
            row = next((x for x in self.lib.port_layouts(structure) if x['id'] == t['layout'].get()), {})
            for k in (row.get('set') or {}):
                vals.pop(k, None)          # the layout sets them
        for pname, v in vals.items():
            row = t['rows'][pname]
            b = base.get(pname)
            if pname in t.get('tap_switches', ()):
                continue                                     # never stored: the structure decides
            if v == b or (isinstance(v, (int, float)) and isinstance(b, (int, float)) and abs(v - b) < 1e-9):
                continue
            if v is None and b is None:
                continue
            # a hidden field keeps its value (never reset to the default; a legacy_implicit 1:1 keeps its turns): it
            # is stored like any other value that differs from the stock magnet
            entry[row['store']][row['key']] = v
        # metal roles set outside the form (magnetics.<M>.layers, CLI) are kept for the same structure
        old = self.entries.get(name) or {}
        if old.get('layers') and old.get('structure') == entry.get('structure'):
            entry['layers'] = dict(old['layers'])
        return passive_select._clean(entry)

    def collect_all(self):
        from . import passive_select
        out = {}
        for name, t in self.tabs.items():
            e = self.collect(name)
            if not passive_select.is_stock(e, self._stock(t['magnet'])['structure']):
                out[name] = e
        return out

    # ------------------------------------------------------------------ events
    def _structure_changed(self, name):
        from . import passive_select
        t = self.tabs[name]
        why = passive_select.tap_problem(self.lib, t['structure'].get(), t.get('taps') or {})
        if why:
            # the topology's taps are not negotiable: back to the previous structure
            t['structure'].set(t.get('shown_structure') or self._entry(t['magnet'])['structure'])
            self.refused = why
            try:
                from tkinter import messagebox
                messagebox.showwarning('Passive structures', why, parent=self.top)
            except tk.TclError:
                pass
            return False
        self.entries.pop(name, None)
        self._build_form(name)
        self.schedule_check()

    def _layout_changed(self, name):
        t = self.tabs[name]
        structure = t['structure'].get()
        t['layout_text'].set(self._layout_text(structure, t['layout'].get()))
        row = next((x for x in self.lib.port_layouts(structure) if x['id'] == t['layout'].get()), {})
        for k, v in (row.get('set') or {}).items():
            if k in t['vars']:
                t['vars'][k].set(v)
        self.schedule_check()

    def _edited(self, name):
        self._update_enabled(name)
        self.schedule_check()

    def _update_enabled(self, name):
        from . import passive_select
        t = self.tabs[name]
        try:
            vals = self.values(name)
        except ValueError:
            return
        any_tap = any(r['on'] for r in t.get('taps', {}).values())
        for pname, w in t['widgets'].items():
            on = passive_select.applies(t['rows'][pname], vals, self.lib.defaults(t['structure'].get()),
                                        self.lib.types(t['structure'].get()))
            if pname in t.get('tap_switches', ()):
                on = False                                   # fixed by the topology
            elif t['rows'][pname].get('group') == 'tap' and not any_tap:
                on = False                                   # no tap: hidden, sent at its default
            try:
                w.configure(state=('readonly' if isinstance(w, ttk.Combobox) else 'normal') if on else 'disabled')
            except tk.TclError:
                pass

    def adopt_entry(self, name, entry):
        """Adopt Flux geometry: show an adopted entry (structure, exact size mode, values, metals) in the tab."""
        t = self.tabs[name]
        if entry:
            self.entries[name] = copy.deepcopy(entry)
        else:
            self.entries.pop(name, None)
        t['structure'].set((entry or {}).get('structure') or self._stock(t['magnet'])['structure'])
        t['mode'].set(MODE_LABELS[(entry or {}).get('mode', 'footprint')])
        self._build_form(name)
        self.schedule_check()

    def reset(self, name):
        t = self.tabs[name]
        self.entries.pop(name, None)
        t['structure'].set(self._stock(t['magnet'])['structure'])
        t['mode'].set(MODE_LABELS['footprint'])
        self._build_form(name)
        self.schedule_check()

    def schedule_check(self):
        self._stop()
        try:
            self._after = self.top.after(300, self.validate)
        except tk.TclError:          # the dialog is being destroyed
            self._after = None

    def validate(self):
        """Offline Flux check of every tab; messages, field highlights and the sketch. Returns {magnet: result}."""
        from . import passive_select
        self._stop()              # a direct call replaces the pending debounced one
        res = {}
        if self.lib is None:
            return res
        sel, bad = {}, {}
        for name in self.tabs:
            try:
                e = self.collect(name)
                # the form's full values go to Flux (stock values included)
                sel[name] = e
            except ValueError as exc:
                bad[name] = str(exc)
        try:
            res = passive_select.check(self.family, self.variant, sel, self.lib, pdk=getattr(self, 'pdk', None)) if sel else {}
        except Exception as exc:  # noqa: BLE001 - shown in the dialog
            res = {n: {'ok': False, 'errors': [{'code': 'flux_failed', 'message': str(exc)}], 'warnings': []} for n in sel}
        for name, t in self.tabs.items():
            r = res.get(name) or {'ok': False, 'errors': [{'code': 'invalid_number', 'message': bad.get(name, '')}],
                                  'warnings': []}
            self._show(name, r)
            self._draw(name, r)
        for g in self.models.values():
            g.refresh()                 # a changed selection makes the stored models stale (shown in red)
        self._refresh_summary()
        self.last_check = res
        return res

    def _show(self, name, r):
        t = self.tabs[name]
        txt = t['messages']
        txt.configure(state='normal')
        txt.delete('1.0', 'end')
        fields = set()
        if r.get('ok') and not r.get('warnings'):
            txt.insert('end', 'Flux offline check passed (options, ranges, combination rules)\n', 'ok')
        elif r.get('ok'):
            txt.insert('end', 'Flux offline check passed, with notes:\n', 'ok')
        for kind in ('errors', 'warnings'):
            for e in r.get(kind) or []:
                fields |= set(e.get('fields') or [])
                line = '%s %s: %s' % ('✗' if kind == 'errors' else '!', e.get('code'),
                                      e.get('message') or e.get('message_zh'))
                if e.get('reason') and e.get('reason') != e.get('message'):
                    line += '\n    ' + e['reason']
                txt.insert('end', line + '\n', 'error' if kind == 'errors' else 'warning')
        g = r.get('ground')
        if g:
            txt.insert('end', 'GND pin: %s (when any of %s is on)\n' % ('present, tied to VSS' if g['on'] else 'none',
                                                                     '/'.join(g['switch_any'])))
        if r.get('layout'):
            txt.insert('end', 'Port layout %s (default %s; orientation move %s)\n' % (r['layout'], r.get('stock_layout'), r.get('move')))
        txt.configure(state='disabled')
        for pname, lab in t['labels'].items():
            lab.configure(foreground=fw.ERR if pname in fields else '')

    def _draw(self, name, r=None):
        from . import passive_select
        t = self.tabs[name]
        c = t['sketch']
        c.delete('all')
        structure = t['structure'].get()
        try:
            vals = {k: v for k, v in self.values(name).items() if v is not None}
        except ValueError:
            return
        prims = None
        sk = self.lib.sketch({'model': structure, 'parameters': vals}) if 'sketch' in self.lib.features else None
        if sk:
            prims = sketch_prims(sk)
            t['sketch_note'].set('Flux sketch (%s)%s' % (structure, ': illustration on the nominal stack, not the real layers' if sk.get('nominal') else ''))
        if not prims:
            lay = passive_select.layout_of(self.lib, structure, vals)
            prims = outline(self.lib, structure, vals, lay)
            why = ('Flux sketch not drawn (%s); ' % ', '.join(sorted({e.get('code') for e in sk.get('errors') or []}) or ['?'])
                   if isinstance(sk, dict) else '')
            t['sketch_note'].set('%soutline (%s, symbol shape scaled by the parameters, not the real geometry%s)'
                                 % (why, self.lib.symbol_shape(structure) or structure,
                                    '' if 'sketch' in self.lib.features else '; a real preview needs Flux sketch'))
        render(c, prims)

    def _refresh_summary(self):
        from . import passive_select
        try:
            self.summary.set(passive_select.summary(self.collect_all() if self.lib is not None else self.entries,
                                                self.family, self.variant))
        except ValueError as exc:
            self.summary.set(str(exc))

    # ------------------------------------------------------------------ pre-simulation models
    def working_project(self):
        """The Studio project with this dialog's current selection and model records (a copy for the model
        actions; nothing is written into the Studio before OK / Apply)."""
        from . import passive_select
        p = self.app.collect_project()
        sel = self.collect_all() if self.lib is not None else self.entries
        probe = {'family': self.family, 'variant': self.variant, 'naming': self.naming, 'magnetics': sel}
        sel = passive_select.normalize(probe, self.lib, strict=False) if sel else {}
        if sel:
            p['magnetics'] = sel
        else:
            p.pop('magnetics', None)
        sim = p.setdefault('simulation', {})
        if self.model_field:
            sim['passive_model'] = copy.deepcopy(self.model_field)
        else:
            sim.pop('passive_model', None)
        return p

    def model_path(self):
        """Path whose folder holds passive-models/: the recorded base, else the saved project, else the runtime."""
        from pathlib import Path
        if self.model_field and self.model_field.get('base'):
            return Path(self.model_field['base']) / 'project.json'
        if getattr(self.app, 'project_file', None):
            return Path(self.app.project_file)
        base = Path(self.app.runtime) / 'passive-models-base'
        base.mkdir(parents=True, exist_ok=True)
        return base / 'project.json'

    def _models_for_apply(self, sel):
        """simulation.passive_model with the chosen kinds; raises ValueError when a chosen kind cannot be used."""
        from . import passive_model as pm
        if not self.models:
            return self.model_field
        field = copy.deepcopy(self.model_field) if self.model_field else None
        kinds = {n: g.kind_value() for n, g in self.models.items()}
        if field is None:
            if any(k != 'ideal' for k in kinds.values()):
                raise ValueError('No model record yet: run the quick model or import an EM result first')
            return None
        for n, k in kinds.items():
            field['magnets'].setdefault(n, {'kind': 'ideal'})['kind'] = k
        p = self.working_project()
        if sel:
            p['magnetics'] = sel
        p['simulation']['passive_model'] = field
        bad = ['%s: %s' % (n, '; '.join(pm.problems(p, n))) for n, k in kinds.items() if k != 'ideal' and pm.problems(p, n)]
        if bad:
            raise ValueError('Electrical model cannot be enabled: ' + ' | '.join(bad))
        if (p['simulation'].get('passive_nport') and any(k != 'ideal' for k in kinds.values())):
            raise ValueError('simulation.passive_nport (whole-Passive EM) excludes per-magnet models')
        return field

    # ------------------------------------------------------------------ buttons
    def apply(self):
        """Write the selection into the Studio project; returns it (None when a value is invalid)."""
        from . import passive_select
        try:
            sel = self.collect_all()
            probe = {'family': self.family, 'variant': self.variant, 'naming': self.naming, 'magnetics': sel}
            sel = passive_select.normalize(probe, self.lib)
            models = self._models_for_apply(sel)
        except ValueError as exc:
            from tkinter import messagebox
            messagebox.showerror('Passive structures', str(exc), parent=self.top)
            return None
        self.entries = copy.deepcopy(sel)
        sim = self.app.extra_project.setdefault('simulation', {})
        if models:
            self.model_field = copy.deepcopy(models)
            sim['passive_model'] = copy.deepcopy(models)
        else:
            sim.pop('passive_model', None)
        self.app.set_magnetics(sel)
        return sel

    def ok(self):
        if self.apply() is not None:
            self._stop()
            self.top.destroy()

    def _stop(self):
        if self._after is not None:
            try:
                self.top.after_cancel(self._after)
            except tk.TclError:
                pass
            self._after = None

    def cancel(self):
        self._stop()
        self.top.destroy()


def render(canvas, prims, pad=18):
    """Draw primitives (um) fitted into the canvas, y up."""
    pts = [p for pr in prims for p in pr['points']]
    if not pts:
        return
    w = int(canvas.cget('width'))
    h = int(canvas.cget('height'))
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    span = max(max(xs) - min(xs), max(ys) - min(ys), 1e-6)
    s = (min(w, h) - 2 * pad) / span
    cx, cy = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2

    def tr(p):
        return (w / 2 + (p[0] - cx) * s, h / 2 - (p[1] - cy) * s)
    placed = []
    for pr in sorted(prims, key=lambda q: q['kind'] == 'text'):
        width = pr.get('width', 1)
        if pr.get('scale_width'):
            width = max(1.0, width * s)
        if pr['kind'] == 'poly':
            flat = [c for p in pr['points'] + pr['points'][:1] for c in tr(p)]
            canvas.create_line(*flat, fill=pr['color'], width=width, dash=pr.get('dash') or '')
        elif pr['kind'] == 'line':
            flat = [c for p in pr['points'] for c in tr(p)]
            canvas.create_line(*flat, fill=pr['color'], width=width)
        elif pr['kind'] == 'text':
            x, y = tr(pr['points'][0])
            # labels at (nearly) the same spot (CTAP and GND_RING on one edge) are stacked instead of overlapping
            while any(abs(x - a) < 34 and abs(y - b) < 12 for a, b in placed):
                y += 12
            placed.append((x, y))
            canvas.create_text(x, y, text=pr['text'], fill=pr['color'], anchor='center', font=('TkDefaultFont', 9, 'bold'))
