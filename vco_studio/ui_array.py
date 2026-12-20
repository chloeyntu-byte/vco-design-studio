"""Design controls for tuning bank sizing and ideal tank passives."""

import json
import tkinter as tk
from tkinter import ttk

from . import array_scaling, generator, ideal_passive, modules, tailres
from .common import format_number


def _nh(henry):
    return '%.4g' % (float(henry) * 1e9)

STYLE_LABELS = {'replicate_mcap': 'replicate-mcap'}
SLOT_LABELS = {'switch': 'MOS switch', 'switch_p': 'PMOS switch', 'cap': 'Capacitor', 'res': 'Bias resistor'}


def _summary(slot, style, inst):
    p = inst['parameters']
    if style == 'replicate':
        return ('m' if not inst.get('ideal') or 'm' in p else 'r' if slot == 'res' else 'c',
                'Identical units')
    if slot.startswith('switch'):
        return ('w', 'Width') if inst.get('ideal') else ('nf', 'Fingers first')
    if slot == 'res':
        return ('r', 'Resistance ÷ 2^k') if 'r' in p else ('w', 'Width first')
    if style == 'replicate_mcap':
        return ('c', 'Capacitance') if 'c' in p and 'm' not in p else ('m', 'Multiplier')
    if {'nv', 'nh'} <= p.keys():
        return 'nh', 'Fingers first'
    if 'l' in p:
        return 'l', 'Length first'
    return 'c', 'Capacitance'


class ArrayPanel:
    def __init__(self, app, parent):
        self.app = app
        self.pending = None
        self.quiet = False
        self.edits = {}
        self.rows = {}
        self.baseline = (None, None, None, None)
        self.analysis = (None, None)
        self.manual_l = False
        self.style = tk.StringVar()
        self.l_h = tk.StringVar()
        self.q = tk.StringVar(value=str(ideal_passive.DEFAULT_Q))
        self.cap_note = tk.StringVar()
        self.tail_note = tk.StringVar()

        array = ttk.LabelFrame(parent, text='Tuning array units', padding=8)
        array.pack(fill='x', pady=4)
        array.columnconfigure(0, weight=1)
        ttk.Label(array, text='Array construction').grid(row=0, column=0, columnspan=2, sticky='w')
        styles = [STYLE_LABELS.get(style, style) for style in generator.BANK_STYLES]
        box = ttk.Combobox(array, textvariable=self.style, values=styles, state='readonly', width=16)
        box.grid(row=1, column=0, columnspan=2, sticky='ew', pady=(2, 4))
        box.bind('<<ComboboxSelected>>', lambda _event: app.bank_style.set(self.style.get().replace('-', '_')))
        app.bank_style.trace_add('write', self._style_changed)
        for row, (key, label) in enumerate([
            ('nh', 'MOM vertical fingers nh'),
            ('aspect', 'MOM aspect ratio (instead of nh)'),
            ('nf_max', 'Switch unit max fingers nf_max'),
        ], start=2):
            var = app.array_vars[key]
            ttk.Label(array, text=label).grid(row=row, column=0, sticky='w', pady=2)
            ttk.Entry(array, textvariable=var, width=9).grid(row=row, column=1, sticky='e', padx=(4, 0))
            var.trace_add('write', lambda *_: app._changed())
        self.devices = ttk.Frame(array)
        self.devices.grid(row=5, column=0, columnspan=2, sticky='ew', pady=(4, 0))
        self.style_note = tk.StringVar()
        ttk.Label(array, textvariable=self.style_note, wraplength=318, style='Dim.TLabel').grid(
            row=6, column=0, columnspan=2, sticky='ew')
        self.tail_detail = ttk.Label(array, textvariable=self.tail_note, wraplength=318, style='Dim.TLabel')
        self.tail_detail.grid(row=7, column=0, columnspan=2, sticky='ew', pady=(4, 0))
        self.tail_detail.grid_remove()
        ttk.Label(array, textvariable=self.cap_note, wraplength=318, style='Dim.TLabel').grid(
            row=8, column=0, columnspan=2, sticky='ew', pady=(4, 0))

        passive = ttk.LabelFrame(parent, text='Ideal passive configuration', padding=8)
        passive.pack(fill='x', pady=4)
        passive.columnconfigure(0, weight=1)
        ttk.Label(passive, text='Differential L (nH)').grid(row=0, column=0, sticky='w')
        ttk.Entry(passive, textvariable=self.l_h, width=21).grid(row=0, column=1, sticky='ew', padx=(4, 0))
        ttk.Label(passive, text='Winding Q').grid(row=1, column=0, sticky='w', pady=3)
        ttk.Entry(passive, textvariable=self.q, width=8).grid(row=1, column=1, sticky='w', padx=(4, 0))
        ttk.Button(passive, text='Recompute L', command=self.recompute, style='Primary.TButton').grid(
            row=2, column=0, columnspan=2, sticky='ew', pady=(4, 0))
        self.l_h.trace_add('write', self._set_manual)
        self.q.trace_add('write', lambda *_: app._changed())

    def _style_changed(self, *_):
        style = self.app.bank_style.get()
        self.style.set(STYLE_LABELS.get(style, style))
        self.app._changed()

    def _set_manual(self, *_):
        if not self.quiet:
            self.manual_l = bool(self.l_h.get().strip())
            self.app._changed()

    def load(self, project):
        scaling = array_scaling.options(project)
        self.edits = {(module, slot): (param, format_number(value))
                      for module, slots in scaling.items() for slot, (param, value) in slots.items()}
        passive = ideal_passive.settings(project)
        self.manual_l = 'inductance_h' in passive
        self.quiet = True
        try:
            self.l_h.set(_nh(passive['inductance_h']) if self.manual_l else '')
            self.q.set(format_number(passive.get('q', ideal_passive.DEFAULT_Q)))
        finally:
            self.quiet = False
        self._show_rows({})
        self.schedule()

    def cancel_refresh(self):
        if self.pending is not None:
            self.app.root.after_cancel(self.pending)
            self.pending = None

    def schedule(self):
        self.cancel_refresh()
        self.pending = self.app.root.after(300, self.refresh)

    def collect(self, project, include_ideal=True, include_scaling=True):
        for key in ('array_scaling', 'ideal_passive'):
            project.pop(key, None)
        if include_scaling and self.edits:
            edits = {}
            for (module, slot), (param, value) in self.edits.items():
                edits.setdefault(module, {})[slot] = {'param': param, 'value': value}
            project['array_scaling'] = {
                mod: {slot: {'param': param, 'value': value} for slot, (param, value) in slots.items()}
                for mod, slots in array_scaling.options({'array_scaling': edits}).items()}
        if include_ideal:
            if self.manual_l:
                l_h = 1e-9 * array_scaling.positive(self.l_h.get(), 'Differential inductance L (nH)')
            elif project['binding'].get('roles'):
                try:
                    l_h = self._estimate(project)['inductance_h']
                except (ValueError, KeyError, OSError, ArithmeticError):
                    l_h = None
            else:
                l_h = None
            # An estimate may be unavailable for a binding. Keep the topology's template L in that case.
            if l_h is not None:
                project['ideal_passive'] = {'inductance_h': l_h}
            q = self.q.get().strip()
            if q and (project['binding'].get('roles') or q != format_number(ideal_passive.DEFAULT_Q)):
                project.setdefault('ideal_passive', {})['q'] = array_scaling.positive(q, 'Winding Q')

    def _graph(self, project):
        # Use the canonical bank subcircuit and pin names for both naming versions.
        return generator.make_graph(dict(project, naming='v1'))

    def _estimate(self, project, realized=None):
        key = json.dumps(project, sort_keys=True)
        if key == self.analysis[0]:
            return self.analysis[1]
        reference = None
        if project.get('array_scaling'):
            base = {k: value for k, value in project.items() if k != 'array_scaling'}
            reference, _, _ = self._baseline(base)
            graph, resolved = realized or self._graph(project)
        else:
            graph, resolved, _ = self._baseline(project)
        result = ideal_passive.estimate(graph, resolved, reference)
        self.analysis = (key, result)
        return result

    def _baseline(self, project):
        key = json.dumps(project, sort_keys=True)
        if key != self.baseline[0]:
            graph, resolved = self._graph(project)
            self.baseline = (key, graph, resolved, self._available(graph, resolved))
        return self.baseline[1:]

    def refresh(self):
        self.cancel_refresh()
        self.tail_detail.grid_remove()
        if not self.app.binding.get('roles'):
            self._show_rows({})
            self.style_note.set('')
            self.cap_note.set('Load a device binding to see unit parameters and capacitance.')
            return
        try:
            project = self.app.collect_project(include_ideal=False, include_scaling=False)
            base_graph, base_project, rows = self._baseline(project)
            self._show_rows(rows)
        except (ValueError, KeyError, OSError, ArithmeticError) as error:
            self.cap_note.set('Array preview unavailable. ' + str(error))
            return
        try:
            self.collect(project, include_ideal=False)
            graph, resolved = self._graph(project) if project.get('array_scaling') else (base_graph, base_project)
            self._show_tail(graph, resolved['binding'])
            estimate = self._estimate(project, (graph, resolved))
        except (ValueError, KeyError, OSError, ArithmeticError) as error:
            if base_graph.get('tail_r') and not self.tail_detail.winfo_manager():
                self.tail_note.set('Tail estimate unavailable. ' + str(error))
                self.tail_detail.grid()
            self.cap_note.set('Capacitance estimate unavailable. ' + str(error))
            if not self.manual_l:
                self._show_l('')
            return
        if not self.manual_l:
            self._show_l(_nh(estimate['inductance_h']))
        lines = ['%s LSB %.3g fF (%s)' % (name.capitalize(), bank['lsb_f'] * 1e15, ', '.join(bank['sources']))
                 for name, bank in estimate['banks'].items()]
        fixed = estimate.get('fixed_caps_f') or {}
        parts = ['arrays'] + (['fixed ' + ', '.join(sorted(fixed))] if fixed else []) + \
                (['specified parasitics'] if estimate['fixed_parasitic_f'] else [])
        lines.append('Tank differential C, all bits on (%s): %.3g fF at %.4g GHz (design frequency)' %
                     (' + '.join(parts), estimate['total_f'] * 1e15, estimate['frequency_hz'] / 1e9))
        lines.append('Arrays off the tank (e.g. tail node) are not counted; active-device parasitics are excluded.')
        self.cap_note.set('\n'.join(lines))

    def _show_tail(self, graph, binding):
        bank = tailres.estimate(graph, binding)
        if not bank:
            return
        lines = []
        sides = graph['tail_r']['sides']
        cells = {cell['name']: cell for cell in graph['subcircuits']}
        bit_zero = {side: array_scaling.device_options(
            cells[data['cell']]['instances'][0], binding, 'res', tailres.MODULE) for side, data in sides.items()}
        different_units = len(bit_zero) > 1 and bit_zero['n'] != bit_zero['p']
        for side, values in bank.items():
            lsb = values['lsb_ohm']
            label = side.upper()
            if lsb is None:
                lines.append(label + ' side · resistance unavailable')
                continue
            lines.append('%s side · LSB %.4g Ω (%s)' % (label, lsb, ', '.join(values['sources'])))
            if different_units:
                lines.append('Bit 0: ' + ', '.join('%s=%s' % (name, format_number(value))
                                                  for name, value in bit_zero[side].values()))
            code_values = ['%d: %s' % (code, '—' if value is None else '%.4g' % value)
                           for code, value in enumerate(values['code_ohm'])]
            lines.extend('   '.join(code_values[start:start + 4]) for start in (0, 4))
        lines.append('Code resistance in Ω, estimated with switch on-resistance.')
        self.tail_note.set('\n'.join(lines))
        self.tail_detail.grid()

    def _show_l(self, value):
        self.quiet = True
        try:
            self.l_h.set(value)
        finally:
            self.quiet = False

    def recompute(self):
        self.manual_l = False
        self._show_l('')
        self.refresh()
        self.app._changed()

    def _available(self, graph, project):
        rows = {}
        parts = {s['name']: s for s in graph['subcircuits']}
        for reg, info in graph['bank_style'].items():
            module = array_scaling.module_for(reg)
            unit = parts[array_scaling.bank_cells(graph, reg)[0]]
            for inst in unit['instances']:
                slot = modules.slot_for(module, inst['role'])
                key = (module, slot)
                if slot not in SLOT_LABELS or key in rows:
                    continue
                choices = array_scaling.device_options(inst, project['binding'], slot)
                param, description = _summary(slot, info['style'], inst)
                if param not in choices and slot == 'cap' and info['style'] == 'replicate_mcap':
                    if 'c' in choices:
                        param, description = 'c', 'Capacitance'
                    else:
                        description = 'Parallel copies'
                default = choices.get(param)
                rows[key] = (info['style'], default, description, choices)
        tail = graph.get('tail_r')
        if tail:
            module = array_scaling.module_for('tail')
            for data in tail['sides'].values():
                for inst in parts[data['cell']]['instances']:
                    slot = modules.slot_for(module, inst['role'])
                    if slot is None or (module, slot) in rows:
                        continue
                    choices = array_scaling.device_options(inst, project['binding'], slot, module)
                    if slot == 'res':
                        default = next((choices[key] for key in ('r', 'l', 'w', 'segments', 'm', 'parallel')
                                        if key in choices), None)
                        desc = 'Series copies; r, l or segments can carry bit weight'
                    else:
                        default = next(iter(choices.values()), None)
                        desc = 'Uniform in Auto; explicit sizing follows bit weight'
                    rows[module, slot] = (tail['style'], default, desc, choices)
        return rows

    def _show_rows(self, rows):
        if {key: row['data'] for key, row in self.rows.items()} != rows:
            for child in self.devices.winfo_children():
                child.destroy()
            self.rows.clear()
        if self.rows or not rows:
            return
        self.devices.columnconfigure(1, weight=1)
        last_module = None
        line = 0
        for key, data in sorted(rows.items(), key=lambda entry: (
                   array_scaling.MODULES.index(entry[0][0]), array_scaling.SLOTS.index(entry[0][1]))):
            module, slot = key
            style, default, description, choices = data
            if module != last_module:
                label = {'array': 'Main', 'aux_array': 'Auxiliary', tailres.MODULE: 'Tail resistor array'}[module]
                ttk.Label(self.devices, text=label + ' · ' + STYLE_LABELS.get(style, style),
                          style='Dim.TLabel').grid(row=line, column=0, columnspan=3, sticky='w', pady=(3, 0))
                line += 1
                last_module = module
            actual, unit = default or (description, '')
            auto = 'Auto · ' + actual
            labels = {name: param for param, (name, _) in choices.items()}
            param, stored = self.edits.get(key, (None, ''))
            chosen = choices.get(param, (param, None))[0] if param else auto
            if chosen != auto and chosen not in labels:
                labels[chosen] = param
            selection = tk.StringVar(value=chosen)
            value = tk.StringVar(value=stored if param else format_number(unit))
            label = 'Tail resistor' if module == tailres.MODULE and slot == 'res' else SLOT_LABELS[slot]
            ttk.Label(self.devices, text=label).grid(row=line, column=0, sticky='w', padx=(0, 4))
            box = ttk.Combobox(self.devices, textvariable=selection, values=[auto, *labels], width=13, state='readonly')
            box.grid(row=line, column=1, sticky='ew')
            entry = ttk.Entry(self.devices, textvariable=value, width=9)
            entry.grid(row=line, column=2, sticky='ew', padx=(4, 0))
            if not default and not param:
                entry.configure(state='disabled')
            self.rows[key] = {'data': data, 'selection': selection, 'value': value, 'auto': auto,
                              'labels': labels, 'box': box, 'entry': entry}
            box.bind('<<ComboboxSelected>>', lambda _event, key=key: self._select(key))
            value.trace_add('write', lambda *_, key=key: self._edit(key))
            line += 1
        styles = {item[0] for item in rows.values()}
        if styles == {'replicate'}:
            self.style_note.set('Bit k uses 2^k identical units. Values are per device.')
        else:
            descriptions = [SLOT_LABELS[key[1]] + ': ' + row[2].lower() for key, row in rows.items()
                            if row[0] != 'replicate' and key[0] != tailres.MODULE]
            if (tailres.MODULE, 'res') in rows:
                descriptions.append('Tail: series copies and uniform switches in Auto')
            descriptions.append('Values are for bit 0')
            self.style_note.set('. '.join(dict.fromkeys(descriptions)) + '.')

    def _select(self, key):
        row = self.rows[key]
        _, default, _, choices = row['data']
        selected = row['selection'].get()
        param = row['labels'].get(selected)
        self.quiet = True
        try:
            if selected == row['auto']:
                self.edits.pop(key, None)
                row['entry'].configure(state='normal' if default else 'disabled')
                row['value'].set(format_number(default[1]) if default else '')
            elif param in choices:
                row['entry'].configure(state='normal')
                row['value'].set(format_number(choices[param][1]))
                self.edits[key] = (param, row['value'].get())
        finally:
            self.quiet = False
        self.app._changed()

    def _edit(self, key):
        if self.quiet:
            return
        row = self.rows[key]
        selected = row['selection'].get()
        param = row['labels'].get(selected)
        if selected == row['auto'] and row['data'][1]:
            selected = row['data'][1][0]
            param = row['labels'][selected]
            row['selection'].set(selected)
        if param:
            self.edits[key] = (param, row['value'].get())
            self.app._changed()
