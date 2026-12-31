"""Studio dialog "Passive structures" (docs/PASSIVE.md): choose the Flux structure of every magnetic cell of the current VCO structure.

One tab per magnet (L_TANK, L_TAIL, L_XFMR, L_HEAD): class (fixed by the graph), structure (registered Flux structures
of that class), the port layout of the legs (leg direction / terminal side), the PGS shield and GND ring switches, the
centre taps the topology sets (read-only) and the cell's ports and roles: only what changes the magnet cell's symbol
and pin count. Sizes (turns, widths, diameters, metals), size modes and footprint fitting are Flux's job and are not
edited here; the hand-off package to Flux carries no geometry. Live offline validation with the Flux reason codes,
reset to the stock magnet, and an outline sketch of the structure at its default size (``flux_api.sketch`` when Flux
has it, else the symbol-shape outline of :func:`outline`). OK / Apply write ``magnetics`` into the Studio project
(only values that differ from the stock magnet) and mark the design changed; Cancel discards. Without Flux the dialog
says ``Flux structure library not found`` and the pack's default magnets stay.
"""
from __future__ import annotations

import copy
import math
import tkinter as tk
from tkinter import ttk

from ..kernel.vendored import fieldwork_tk as fw
from .ui_widgets import size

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
    # an empty extent follows the winding, by the margins Flux draws with (its parameters pgs_extent and ring_extent)
    pgs, ring = _f(v.get('pgs_extent'), outer + 10), _f(v.get('ring_extent'), outer + 30)
    if v.get('pgs_enabled'):
        prims.append({'kind': 'poly', 'points': _octagon(pgs, shape=v.get('pgs_shape') or 'octagon'),
                      'color': fw.DIM, 'width': 1, 'dash': (2, 3)})
    if v.get('ring_enabled'):
        prims.append({'kind': 'poly', 'points': _octagon(ring, shape=v.get('ring_shape') or 'square'),
                      'color': fw.MUTED, 'width': max(1.0, _f(v.get('ring_width'), 5)), 'scale_width': True})
    ring_out = max(outer, ring) if v.get('ring_enabled') else outer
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
        size(self.top, 1080, 860, minimum=(860, 560))
        self.top.transient(app.root)
        from .ui_widgets import dialog_header
        dialog_header(self.top, 'Passive structures', 'Flux structure, shield / ring, leg side and ports of each '
                      'magnet; sizes are set in Flux').pack(fill='x')
        self.family, self.variant = app.family_id, app.variant_id.get()
        self.naming = app.extra_project.get('naming', 'v2')
        self.entries = copy.deepcopy(app.extra_project.get('magnetics') or {})
        # per-magnet pre-simulation models (simulation.passive_model; vco_studio/studio/ui_passive_model.py)
        self.model_field = copy.deepcopy((app.extra_project.get('simulation') or {}).get('passive_model'))
        self.models = {}
        # the EM model of the whole Passive_TOP with every Active contact (simulation.passive_nport)
        self.whole = copy.deepcopy((app.extra_project.get('simulation') or {}).get('passive_nport'))
        self.lib = None
        self.tabs = {}
        self._after = None
        frame = ttk.Frame(self.top, padding=16)
        frame.pack(fill='both', expand=True)
        self.status = tk.StringVar()
        ttk.Label(frame, textvariable=self.status, style='Dim.TLabel', wraplength=1000).pack(anchor='w')
        bar = ttk.Frame(frame)
        bar.pack(side='bottom', fill='x', pady=(8, 0))
        whole = ttk.Frame(frame)
        whole.pack(side='bottom', fill='x', pady=(8, 0))
        ttk.Label(whole, text='Whole Passive_TOP').pack(side='left')
        ttk.Button(whole, text='Use EM result…', command=self.choose_whole).pack(side='left', padx=8)
        self.whole_clear = ttk.Button(whole, text='Clear', command=self.clear_whole, style='Ghost.TButton')
        self.whole_clear.pack(side='left')
        self.whole_text = tk.StringVar()
        ttk.Label(whole, textvariable=self.whole_text, style='Dim.TLabel', wraplength=720).pack(side='left', padx=8)
        self._show_whole()
        self.notebook = ttk.Notebook(frame)
        self.notebook.pack(fill='both', expand=True, pady=8)
        self.summary = tk.StringVar()
        ttk.Label(bar, textvariable=self.summary, style='Dim.TLabel', wraplength=720).pack(side='left')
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
            from ..kernel import fluxlink, passive_select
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
        from ..kernel import fluxlink, passive_select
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
        from ..kernel import passive_select
        return passive_select.stock(self.family, self.variant, m['name'], m['class'], self.lib)

    def _entry(self, m):
        from ..kernel import passive_select
        e = self.entries.get(m['name'])
        if not e:
            e = {'class': m['class'], 'structure': self._stock(m)['structure']}
        return dict(passive_select.strip_geometry(e)[0], **{'class': m['class']})

    def _build_tab(self, m):
        tab = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(tab, text='%s · %s' % (m['name'], 'inductor' if m['class'] == 'inductor' else 'transformer'))
        st = self._stock(m)
        t = {'magnet': m, 'frame': tab, 'vars': {}, 'rows': {}, 'labels': {}, 'widgets': {}}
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
        ttk.Button(head, text='Reset to default', command=lambda n=m['name']: self.reset(n),
                   style='Ghost.TButton').grid(row=1, column=2, padx=8)
        t['title'] = tk.StringVar()
        ttk.Label(head, textvariable=t['title'], style='Dim.TLabel', wraplength=640).grid(
            row=2, column=1, columnspan=2, sticky='w', padx=8)
        ttk.Label(head, text='Default: %s (%s)' % (st['structure'], st['source']), style='Dim.TLabel').grid(
            row=3, column=1, columnspan=2, sticky='w', padx=8)
        ttk.Label(head, text='Sizes (turns, widths, diameter, metals) are set in Flux: this dialog keeps what changes the '
                             'cell symbol and its pins.', foreground=fw.WARN, wraplength=900).grid(
            row=4, column=0, columnspan=3, sticky='w', pady=(4, 0))
        model_box = ttk.Frame(tab)
        model_box.pack(side='bottom', fill='x')
        body = ttk.Frame(tab)
        body.pack(fill='both', expand=True, pady=(8, 0))
        body.columnconfigure(0, weight=1)
        left = ttk.Frame(body)
        left.grid(row=0, column=0, sticky='nsew')
        right = ttk.Frame(body)
        right.grid(row=0, column=1, sticky='ns', padx=(12, 0))
        t['form'] = left
        t['sketch'] = tk.Canvas(right, width=280, height=220, bg=fw.tk_plot_colors()['bg'], highlightthickness=1,
                                highlightbackground=fw.LINE)
        t['sketch'].pack(fill='x')
        t['sketch_note'] = tk.StringVar()
        ttk.Label(right, textvariable=t['sketch_note'], style='Dim.TLabel', wraplength=300).pack(anchor='w', pady=(4, 0))
        t['messages'] = tk.Text(left, height=6, width=60, wrap='word', font='TkDefaultFont', padx=8, pady=4)
        t['messages'].tag_configure('error', foreground=fw.ERR)
        t['messages'].tag_configure('warning', foreground=fw.WARN)
        t['messages'].tag_configure('ok', foreground=fw.OK)
        self._build_form(m['name'])
        from .ui_passive_model import ModelGroup
        self.models[m['name']] = ModelGroup(self, m['name'], model_box)

    def _base(self, name, structure):
        """Full design values of the stock entry for ``structure`` (what the form shows before any user value)."""
        from ..kernel import passive_select
        m = self.tabs[name]['magnet']
        return passive_select.flux_design(self.family, self.variant, name,
                                          {'class': m['class'], 'structure': structure}, self.lib)['parameters']

    def _build_form(self, name):
        from ..kernel import passive_select
        t = self.tabs[name]
        for w in t['form'].winfo_children():
            if w is not t['messages']:
                w.destroy()
        t['messages'].pack_forget()
        t['vars'], t['rows'], t['labels'], t['widgets'] = {}, {}, {}, {}
        t.pop('layout', None)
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
        # leg direction / terminal side: the registry port layouts of the structure
        layouts = self.lib.port_layouts(structure)
        if layouts:
            lf = ttk.LabelFrame(t['form'], text='Legs (direction / terminal side)', padding=8)
            lf.pack(fill='x', pady=4)
            ttk.Label(lf, text='Port layout').grid(row=0, column=0, sticky='w')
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
            # the default of the structure, not of the entry: an entry's own layout must be kept by collect()
            t['layout_default'] = (passive_select.layout_of(self.lib, structure, t['base']) or {}).get('id')
            t['layout_text'] = tk.StringVar(value=self._layout_text(structure, lay_var.get()))
            ttk.Label(lf, textvariable=t['layout_text'], style='Dim.TLabel', wraplength=560).grid(
                row=1, column=0, columnspan=3, sticky='w')
        # PGS shield / GND ring switches (they add or remove the cell's GND pin)
        groups = passive_select.form(self.lib, structure)
        sw = ttk.LabelFrame(t['form'], text='Shield and ground ring', padding=8)
        sw.pack(fill='x', pady=4)
        r = 0
        for grp, label in (('pgs', 'PGS shield'), ('ring', 'GND ring')):
            for row in groups.get(grp) or []:
                if row.get('store') != grp or row.get('key') not in passive_select.TOPOLOGY_KEYS[grp]:
                    continue
                self._field(name, sw, r, row, values.get(row['name']), prefix=label)
                r += 1
        if not r:
            ttk.Label(sw, text='This structure has no PGS / GND ring switch', style='Dim.TLabel').grid(row=0, column=0, sticky='w')
        # centre taps (topology) and the ports / roles of the cell (read-only)
        pf = ttk.LabelFrame(t['form'], text='Centre taps and ports', padding=8)
        pf.pack(fill='x', pady=4)
        sup = passive_select.tap_support(self.lib, structure, t['taps'])
        cond = ('; condition: ' + passive_select.condition_text(sup['condition'])) if sup.get('condition') else ''
        if sup.get('undetermined'):
            cond = '; Flux could not decide (%s): the structure is allowed, please confirm' % sup.get('reason')
        t['tap_label'] = ttk.Label(pf, text='Centre taps: ' + passive_select.tap_text(t['taps'])
                                   + ' (fixed by the circuit topology)' + cond, wraplength=600, style='Dim.TLabel')
        t['tap_label'].grid(row=0, column=0, sticky='w')
        t['ports_text'] = tk.StringVar()
        ttk.Label(pf, textvariable=t['ports_text'], wraplength=600).grid(row=1, column=0, sticky='w', pady=(4, 0))
        t['messages'].pack(in_=t['form'], fill='both', expand=True, pady=(4, 0))
        self._update_ports(name)

    def _update_ports(self, name):
        """Ports and roles of the magnet cell (the EM import maps a Touchstone to these roles)."""
        from ..kernel import passive_em, passive_model as pm
        t = self.tabs[name]
        m = t['magnet']
        roles = pm.MAIN_LEGS[m['class']] + [p for p, r in (t.get('taps') or {}).items() if r.get('on')]
        pins = {'inductor': {'P': 'L1', 'N': 'L2', 'CT': 'CTAP'}}.get(m['class'], {})
        try:
            vals = self.values(name)
        except ValueError:
            vals = {}
        ground = any(vals.get(k, True) for k in ('pgs_enabled', 'ring_enabled') if k in vals) if vals else True
        t['ports_text'].set('Ports (role = layout pin): %s; GND pin %s (GND_PGS / GND_RING are ground pins, not EM '
                            'ports)' % (', '.join('%s = %s' % (r, pins.get(r, r)) for r in roles),
                                        'present (to VSS)' if ground else 'none'))
        return roles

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

    def _field(self, name, parent, r, row, value, prefix=''):
        """One switch of the form (a bool check box; another type shows a read-only value)."""
        t = self.tabs[name]
        label = row.get('label') or row['name']
        lab = ttk.Label(parent, text=('%s: %s' % (prefix, label)) if prefix else label)
        lab.grid(row=r, column=0, sticky='w', pady=2)
        if row.get('type') == 'bool':
            var = tk.BooleanVar(value=bool(value))
            w = ttk.Checkbutton(parent, variable=var)
        else:
            var = tk.StringVar(value='' if value is None else str(value))
            w = ttk.Combobox(parent, textvariable=var, values=[str(o) for o in row.get('options') or []],
                             state='readonly', width=16)
        w.grid(row=r, column=1, sticky='w', padx=4)
        ttk.Label(parent, text=row['name'], style='Dim.TLabel').grid(row=r, column=2, sticky='w')
        tip = row.get('help')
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
        raw = var.get()
        if row.get('type') == 'bool':
            return bool(raw)
        return raw if raw != '' else None

    def values(self, name):
        """Full design values of a tab: the structure's default design with the selected switches and layout."""
        from ..kernel import passive_select
        t = self.tabs[name]
        out = dict(t.get('base') or {})
        if t.get('layout') is not None and t['layout'].get():
            row = next((x for x in self.lib.port_layouts(t['structure'].get()) if x['id'] == t['layout'].get()), {})
            out.update(row.get('set') or {})
        for pname, var in t['vars'].items():
            out[pname] = self._value(t['rows'][pname], var)
        for sw in t.get('tap_switches', ()):
            port = next((p for p in t['taps'] if passive_select._tap_switch(self.lib, t['structure'].get(), p) == sw), None)
            if port and sw in out:
                out[sw] = bool(t['taps'][port]['on'])
        return out

    def collect(self, name):
        """The tab's ``magnetics`` entry: structure, port layout and the switches that differ from the stock magnet."""
        from ..kernel import passive_select
        t = self.tabs[name]
        m = t['magnet']
        structure = t['structure'].get()
        entry = {'class': m['class'], 'structure': structure, 'legs': {}, 'pgs': {}, 'ring': {}}
        base = t['base']
        if t.get('layout') is not None and t['layout'].get() and t['layout'].get() != t.get('layout_default'):
            entry['legs']['layout'] = t['layout'].get()
        for pname, var in t['vars'].items():
            row = t['rows'][pname]
            v = self._value(row, var)
            if v is None or v == base.get(pname):
                continue
            entry[row['store']][row['key']] = v
        return passive_select._clean(entry)

    def collect_all(self):
        from ..kernel import passive_select
        out = {}
        for name, t in self.tabs.items():
            e = self.collect(name)
            if not passive_select.is_stock(e, self._stock(t['magnet'])['structure']):
                out[name] = e
        return out

    # ------------------------------------------------------------------ events
    def _structure_changed(self, name):
        from ..kernel import passive_select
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
        t['layout_text'].set(self._layout_text(t['structure'].get(), t['layout'].get()))
        self.schedule_check()

    def _edited(self, name):
        self._update_ports(name)
        self.schedule_check()

    def adopt_entry(self, name, entry):
        """Adopt Flux structure: show an adopted entry (structure, switches, port layout) in the tab."""
        t = self.tabs[name]
        if entry:
            self.entries[name] = copy.deepcopy(entry)
        else:
            self.entries.pop(name, None)
        t['structure'].set((entry or {}).get('structure') or self._stock(t['magnet'])['structure'])
        self._build_form(name)
        self.schedule_check()

    def reset(self, name):
        t = self.tabs[name]
        self.entries.pop(name, None)
        t['structure'].set(self._stock(t['magnet'])['structure'])
        self._build_form(name)
        self.schedule_check()

    def schedule_check(self):
        self._stop()
        try:
            self._after = self.top.after(300, self.validate)
        except tk.TclError:          # the dialog is being destroyed
            self._after = None

    def validate(self):
        """Offline Flux check of every tab (the structure at its default size with the selected switches); messages
        and the sketch. Returns {magnet: result}."""
        from ..kernel import passive_select
        self._stop()              # a direct call replaces the pending debounced one
        res = {}
        if self.lib is None:
            return res
        sel = {name: self.collect(name) for name in self.tabs}
        try:
            res = passive_select.check(self.family, self.variant, sel, self.lib, pdk=getattr(self, 'pdk', None)) if sel else {}
        except Exception as exc:  # noqa: BLE001 - shown in the dialog
            res = {n: {'ok': False, 'errors': [{'code': 'flux_failed', 'message': str(exc)}], 'warnings': []} for n in sel}
        for name, t in self.tabs.items():
            r = res.get(name) or {'ok': False, 'errors': [], 'warnings': []}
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
            txt.insert('end', 'Flux offline check passed (structure, switches and port layout at the default size)\n', 'ok')
        elif r.get('ok'):
            txt.insert('end', 'Flux offline check passed, with notes:\n', 'ok')
        for kind in ('errors', 'warnings'):
            for e in r.get(kind) or []:
                fields |= set(e.get('fields') or [])
                line = '%s %s: %s' % ('✗' if kind == 'errors' else '!', e.get('code'), e.get('message'))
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
        from ..kernel import passive_select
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
            t['sketch_note'].set('Flux sketch of %s at its default size (illustration; the size is set in Flux)' % structure)
        if not prims:
            lay = passive_select.layout_of(self.lib, structure, vals)
            prims = outline(self.lib, structure, vals, lay)
            t['sketch_note'].set('Outline of %s at its default size: leg sides and shield / ring only (the size is set '
                                 'in Flux)' % (self.lib.symbol_shape(structure) or structure))
        render(c, prims)

    def _refresh_summary(self):
        from ..kernel import passive_select
        try:
            self.summary.set(passive_select.summary(self.collect_all() if self.lib is not None else self.entries,
                                                self.family, self.variant))
        except ValueError as exc:
            self.summary.set(str(exc))

    # ------------------------------------------------------------------ pre-simulation models
    def working_project(self):
        """The Studio project with this dialog's current selection and model records (a copy for the model
        actions; nothing is written into the Studio before OK / Apply)."""
        from ..kernel import passive_select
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

    def _show_whole(self):
        from pathlib import Path
        em = self.whole
        self.whole_text.set('%s · every magnet and Active contact in one S-parameter model' % Path(em['touchstone']).name
                            if em else 'Not used. Takes the interface JSON and .sNp that Flux writes on its Passive_TOP page.')
        self.whole_clear.configure(state='normal' if em else 'disabled')

    def clear_whole(self):
        self.whole = None
        self._show_whole()

    def choose_whole(self, interface=None, touchstone=None):
        """Take the EM result of the whole Passive_TOP: the layout interface it was solved for, and the Touchstone file it
        records (asked for when it records none). Checked against the current design before it is kept."""
        from pathlib import Path
        from tkinter import filedialog, messagebox
        from ..kernel import generator, nport_presim
        from ..kernel.common import read_json
        try:
            if interface is None:
                interface = filedialog.askopenfilename(title='Choose the Passive_TOP interface', parent=self.top,
                                                       filetypes=[('Layout interface', '*.json')])
            if not interface:
                return None
            document = read_json(Path(interface))
            if document.get('schema') != 'vco.interface.v1':
                raise ValueError('Choose the interface JSON of the Passive_TOP layout (vco.interface.v1): %s' % Path(interface).name)
            if touchstone is None and not ((document.get('passive') or {}).get('em') or {}).get('touchstone'):
                touchstone = filedialog.askopenfilename(title='Choose the EM result of the whole Passive_TOP (.sNp)', parent=self.top,
                                                        initialdir=str(Path(interface).parent), filetypes=[('Touchstone', '*.s*p')])
                if not touchstone:
                    return None
            project = self.working_project()
            nport_presim.select(project, interface, touchstone)
            chosen = project['simulation']['passive_nport']
            graph, _ = generator.make_graph(project)
            nport_presim.attach(graph, chosen)
        except (ValueError, KeyError, OSError) as exc:
            messagebox.showerror('Whole Passive_TOP', 'This EM result does not fit the design: %s' % exc, parent=self.top)
            return None
        self.whole = dict(chosen, cell=document['top']['cell'])
        self._show_whole()
        return self.whole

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
        from ..kernel import passive_model as pm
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
        if self.whole and any(k != 'ideal' for k in kinds.values()):
            raise ValueError('The EM model of the whole Passive_TOP replaces the per-magnet models: set every magnet to '
                             'Ideal, or clear the whole Passive_TOP')
        return field

    # ------------------------------------------------------------------ buttons
    def apply(self):
        """Write the selection into the Studio project; returns it (None when a value is invalid)."""
        from ..kernel import passive_select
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
        if self.whole:
            em = dict(self.whole)
            cell = em.pop('cell', None)
            sim['passive_nport'] = em
            if cell and self.app.target_cell.get() != cell:
                self.app._log('INFO', 'Target cell %s: the cell of the Passive_TOP interface.' % cell)
                self.app.target_cell.set(cell)
        else:
            sim.pop('passive_nport', None)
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
