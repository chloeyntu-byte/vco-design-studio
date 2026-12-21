"""Design controls for tuning bank sizing and ideal tank passives."""

import json
import queue
import threading
import tkinter as tk
from tkinter import ttk

from . import array_scaling, cdfprobe, fabrication, generator, ideal_passive, modules, pdk, tailres
from . import fieldwork_tk as fw
from .common import format_number, si_text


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


def _device_value(slot, value):
    return '%.4g fF' % (value * 1e15) if slot == 'cap' else '%.4g Ω' % value


def _source_label(sources):
    pdk_sources = sorted(source for source in sources if source.startswith('PDK '))
    if pdk_sources and len(pdk_sources) == len(sources):
        return ' / '.join(pdk_sources)
    return 'estimate' + (' · ' + ' / '.join(sorted(sources)) if sources else '')


def explicit_note(edits):
    """UI text when explicit unit values decide the bits (they override the array construction)."""
    explicit = sorted({SLOT_LABELS.get(slot, slot) for (module, slot), (param, _, _) in edits.items() if param})
    if not explicit:
        return ''
    return ('Explicit sizing (%s): the value is bit 0 and every bit scales it by its weight, so it overrides the '
            'array construction (replicate / scaled). Choose Auto to let the construction decide.' % ', '.join(explicit))


class ArrayPanel:
    def __init__(self, app, parent):
        self.app = app
        self.pending = None
        self.quiet = False
        self.edits = {}
        self.rows = {}
        self.baseline = (None, None, None, None)
        self.analysis = (None, None)
        self.probe_cache = cdfprobe.ProbeCache()
        self.probe_job = None
        self.probe_poll = None
        self.probe_cancel = None
        self.probe_events = queue.SimpleQueue()
        self.probe_closing = False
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
        self.mom_fields = []
        for row, (key, label) in enumerate([
            ('nh', 'MOM vertical fingers nh'),
            ('aspect', 'MOM aspect ratio (instead of nh)'),
            ('nf_max', 'Switch unit max fingers nf_max'),
        ], start=2):
            var = app.array_vars[key]
            widgets = (ttk.Label(array, text=label), ttk.Entry(array, textvariable=var, width=9))
            widgets[0].grid(row=row, column=0, sticky='w', pady=2)
            widgets[1].grid(row=row, column=1, sticky='e', padx=(4, 0))
            if key in ('nh', 'aspect'):
                self.mom_fields.extend(widgets)
            var.trace_add('write', lambda *_: app._changed())
        self.devices = ttk.Frame(array)
        self.devices.bind('<Destroy>', lambda _event: self.stop_probes())
        self.devices.grid(row=5, column=0, columnspan=2, sticky='ew', pady=(4, 0))
        self.style_note = tk.StringVar()
        ttk.Label(array, textvariable=self.style_note, wraplength=318, style='Dim.TLabel').grid(
            row=6, column=0, columnspan=2, sticky='ew')
        self.tail_detail = ttk.Label(array, textvariable=self.tail_note, wraplength=318, style='Dim.TLabel')
        self.tail_detail.grid(row=7, column=0, columnspan=2, sticky='ew', pady=(4, 0))
        self.tail_detail.grid_remove()
        ttk.Label(array, textvariable=self.cap_note, wraplength=300, style='Dim.TLabel').grid(
            row=8, column=0, columnspan=2, sticky='ew', pady=(4, 0))
        self.explicit_note = tk.StringVar()
        ttk.Label(array, textvariable=self.explicit_note, wraplength=300, style='Dim.TLabel').grid(
            row=9, column=0, columnspan=2, sticky='ew', pady=(4, 0))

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
        self.edits = {(module, slot): (setting.param, format_number(setting.value) if setting.param else '',
                                       setting.second)
                      for module, slots in scaling.items() for slot, setting in slots.items()}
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

    def drop_module(self, module):
        """Forget the sizing edits of one module (the tail array when tail_r is switched off)."""
        for key in [k for k in self.edits if k[0] == module]:
            self.edits.pop(key, None)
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
            for (module, slot), (param, value, second) in self.edits.items():
                if module == tailres.MODULE and not project.get('tail_r'):
                    continue            # no tail array: stale tail sizing never reaches the project
                setting = {'param': param, 'value': value} if param else {}
                if second:
                    setting['second'] = {'param': second}
                edits.setdefault(module, {})[slot] = setting
            project['array_scaling'] = {
                mod: {slot: setting.record() for slot, setting in slots.items()}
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

    def stop_probes(self):
        self.probe_closing = True
        self.cancel_refresh()
        if self.probe_poll is not None:
            self.app.root.after_cancel(self.probe_poll)
            self.probe_poll = None
        if self.probe_cancel:
            self.probe_cancel.set()
        return self.probe_job is None or not self.probe_job.is_alive()

    def _probe(self, graph, binding):
        profile, identity = self._probe_profile(binding)
        if self.probe_closing or not profile:
            return
        cases = dict(cdfprobe.requests_for_graph(graph, binding))
        array_cases, sizing = cdfprobe.array_cases(graph, binding)
        cases.update(array_cases)
        missing = {req: device for req, device in cases.items() if req not in self.probe_cache.values}
        if not missing or self.probe_job is not None:
            return
        self.probe_cancel = cancel = threading.Event()
        runtime = self.app.runtime / 'cdf-probe'

        def work():
            try:
                values = cdfprobe.probe_many(binding, missing, profile=profile, runtime=runtime, cancel_event=cancel,
                                            sizing={req: sizing[req] for req in missing if req in sizing})
                error = None
            except Exception as exc:
                values = dict.fromkeys(missing)
                error = str(exc).splitlines()[0]
            self.probe_events.put((identity, values, error))

        self.probe_job = threading.Thread(target=work, name='vco-cdf-probe', daemon=True)
        self.probe_job.start()
        self.probe_poll = self.app.root.after(100, self._poll_probe)

    def _probe_binding(self, project, binding):
        library = project.get('work_library') or {}
        mapping = library.get('cds_lib') or cdfprobe.workspace(binding) or project.get('workspace')
        return dict(binding, cds_lib=str(pdk.workspace_mapping(mapping))) if mapping else binding

    def _probe_profile(self, binding):
        previous = self.probe_cache.identity
        mapping = binding.get('cds_lib') or binding.get('workspace')
        profile = (pdk.virtuoso_profile(fallback=binding.get('profile'))
                   if mapping and pdk.workspace_mapping(mapping).is_file() else None)
        identity = self.probe_cache.activate({key: value for key, value in binding.items() if key != 'cdf_limits'},
                                             profile)
        if identity != previous:
            self.analysis = (None, None)
        return profile, identity

    def _poll_probe(self):
        self.probe_poll = None
        if self.probe_closing:
            return
        try:
            identity, values, error = self.probe_events.get_nowait()
        except queue.Empty:
            self.probe_poll = self.app.root.after(100, self._poll_probe)
            return
        self.probe_job = None
        if identity == self.probe_cache.identity:
            self.probe_cache.values.update(values)
            limits = cdfprobe.merge_limits(self.app.binding, values)
            if limits != self.app.binding.get('cdf_limits', {}):
                self.app.binding['cdf_limits'] = limits
                self.app._changed()
            self.analysis = (None, None)
            if error:
                self.app._log('WARN', 'PDK value probe: ' + error)
        self.schedule()

    def _device_values(self, graph, binding):
        cells = {cell['name']: cell for cell in graph['subcircuits']}
        groups = {array_scaling.module_for(reg): cells[array_scaling.bank_cells(graph, reg)[0]]['instances']
                  for reg in graph['bank_style']}
        tail = (graph.get('tail_r') or {}).get('sides', {})
        if tail:
            groups[tailres.MODULE] = [inst for side in tail.values() for inst in cells[side['cell']]['instances']
                                      if inst['name'].startswith('R0_')]
        for (module, slot), row in self.rows.items():
            text = ''
            if slot in ('cap', 'res'):
                insts = [inst for inst in groups.get(module, []) if inst['role'] == slot]
                readings, estimates = [], []
                for inst in insts:
                    device = binding['roles'].get(inst.get('binding_role') or inst['role'], {})
                    value, field = cdfprobe.value_for(inst, device, self.probe_cache.values)
                    if field:
                        readings.append('%s %s' % (field, _device_value(slot, value)))
                    elif slot == 'res':
                        nominal, _ = tailres._resistor_value(inst, device)
                        if nominal is not None:
                            estimates.append(_device_value(slot, nominal))
                if readings:
                    text = 'PDK ' + ', '.join(dict.fromkeys(readings))
                if estimates:
                    text += (' · ' if text else '') + ', '.join(dict.fromkeys(estimates)) + ' (estimate)'
                elif not text and slot == 'cap' and insts:
                    text = 'See array estimate'
            row['readback'].set(text)
        summaries = {key: [] for key in self.rows}
        for cell, inst, info in array_scaling.instances(graph):
            key = info['module'], info['slot']
            if key in summaries:
                summaries[key].append((cell, inst, info))
        for key, row in self.rows.items():
            active = []
            for cell, _, info in summaries[key]:
                second = info.get('second', {})
                if second.get('active'):
                    label = ('%s bit' % cell['side'].upper() if cell.get('side') else 'Bit')
                    line = '%s %d: %s=%s, %s=%s' % (
                        label, info['bit'], info['param'], si_text(info['value']),
                        second['param'], si_text(second['value']))
                    if second.get('series_copies'):
                        line += ' series copies'
                    active.append(line)
            if active:
                note = '\n'.join(dict.fromkeys(active)) + '\nOther bits use the first parameter.'
            elif not row['second_box'].cget('values'):
                note = 'No second count parameter is mapped.'
            else:
                primary = self._primary(row)
                known = any(info.get('limits_known') for _, _, info in summaries[key])
                if not known and primary:
                    actual = row['data'][3][primary][0]
                    known = any(array_scaling.bounds(inst, binding, primary, actual) != (None, None)
                                for _, inst, _ in summaries[key])
                note = 'All bits use the first parameter.' if known else 'No known PDK limit for the first parameter.'
            row['scaling_note'].set(note)
            warning = self._pdk_changes(summaries[key], binding)
            row['pdk_note'].set(warning)
            row['pdk_label'].grid() if warning else row['pdk_label'].grid_remove()

    def _pdk_changes(self, members, binding):
        """Warning text of the parameters the PDK's CDF callbacks changed on this row's devices (probe readback:
        requested != actual) or callback failures. Display only: such a change never blocks generation or export."""
        changes, failed = [], []
        for _, inst, info in members:
            if inst.get('ideal'):
                continue
            device = binding['roles'].get(inst.get('binding_role') or inst['role'], {})
            req = cdfprobe.request(inst['role'], device, inst['parameters'])
            result = self.probe_cache.values.get(req) if req is not None else None
            # only the scaling parameters (first / second) warn; a value the PDK fixes is used silently
            params = (result or {}).get('parameters') or {}
            scaling = cdfprobe.scaling_names(info, inst['role'], params, {cdfprobe.actual_name(device, 'l')} - {None})
            for name, pair in sorted(params.items()):
                if name in scaling and not cdfprobe.equal(pair.get('actual'), pair.get('requested')):
                    changes.append('%s %s → %s' % (name, pair.get('requested'), pair.get('actual')))
            failed.extend((result or {}).get('callback_errors') or [])
        lines = []
        if changes:
            lines.append('⚠ PDK changed ' + ', '.join(dict.fromkeys(changes)) + ' (warning; the PDK value is used)')
        if failed:
            lines.append('⚠ PDK callback failed: ' + ', '.join(dict.fromkeys(failed)))
        return '\n'.join(lines)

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
        self._probe_profile(self._probe_binding(resolved, resolved['binding']))
        result = ideal_passive.estimate(graph, resolved, reference, self.probe_cache.values)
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
            self._show_mom_fields(fabrication.uses_mom(base_graph))
            self.explicit_note.set(explicit_note(self.edits))
        except (ValueError, KeyError, OSError, ArithmeticError) as error:
            self.cap_note.set('Array preview unavailable. ' + str(error))
            return
        try:
            self.collect(project, include_ideal=False)
            graph, resolved = self._graph(project) if project.get('array_scaling') else (base_graph, base_project)
            self._probe(graph, self._probe_binding(resolved, resolved['binding']))
            self._device_values(graph, resolved['binding'])
            self._show_tail(graph, resolved['binding'])
            estimate = self._estimate(project, (graph, resolved))
        except (ValueError, KeyError, OSError, ArithmeticError) as error:
            if base_graph.get('tail_r') and not self.tail_detail.winfo_manager():
                self.tail_note.set('Tail estimate unavailable. ' + str(error))
                self.tail_detail.grid()
            # the edit that breaks (which bit, which limit) is named; the preview keeps the array without the edit
            note = 'Edit not applied: ' + str(error)
            try:
                plain = {k: v for k, v in project.items() if k != 'array_scaling'}
                estimate = self._estimate(plain) if project.get('array_scaling') else None
            except (ValueError, KeyError, OSError, ArithmeticError):
                estimate = None
            if estimate is None:
                self.cap_note.set('Capacitance estimate unavailable. ' + str(error))
                if not self.manual_l:
                    self._show_l('')
                return
            self._show_estimate(estimate, note + '\nPreview without the edit:')
            return
        # bits the PDK limits allow only approximately: the closest legal split and its bit-weight error
        approximate = ['Approximate bit: ' + info['warning'].split(': ', 1)[-1]
                       for _, _, info in array_scaling.instances(graph) if info.get('warning')]
        self._show_estimate(estimate, '\n'.join(dict.fromkeys(approximate)) or None)

    def _show_estimate(self, estimate, note=None):
        if not self.manual_l:
            self._show_l(_nh(estimate['inductance_h']))
        lines = ([note] if note else []) + ['%s LSB %.3g fF (%s)\nAll on %.3g fF (%s)' %
                 (name.capitalize(), bank['lsb_f'] * 1e15, _source_label(bank['sources']),
                  bank['all_on_f'] * 1e15, _source_label(bank['all_on_sources']))
                 for name, bank in estimate['banks'].items()]
        fixed = estimate.get('fixed_caps_f') or {}
        parts = ['arrays'] + (['fixed ' + ', '.join(sorted(fixed))] if fixed else []) + \
                (['specified parasitics'] if estimate['fixed_parasitic_f'] else [])
        lines.append('Tank differential C, all bits on (%s): %.3g fF at %.4g GHz (design frequency)' %
                     (' + '.join(parts), estimate['total_f'] * 1e15, estimate['frequency_hz'] / 1e9))
        lines.append('Arrays off the tank (e.g. tail node) are not counted; active-device parasitics are excluded.')
        self.cap_note.set('\n'.join(lines))

    def _show_tail(self, graph, binding):
        bank = tailres.estimate(graph, binding, self.probe_cache.values)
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
            lines.append('%s side · LSB %.4g Ω (%s)' % (label, lsb, _source_label(values['lsb_sources'])))
            if different_units:
                lines.append('Bit 0: ' + ', '.join('%s=%s' % (name, si_text(value))
                                                  for name, value in bit_zero[side].values()))
            code_values = ['%d: %s' % (code, '—' if value is None else '%.4g' % value)
                           for code, value in enumerate(values['code_ohm'])]
            lines.extend('   '.join(code_values[start:start + 2]) for start in range(0, len(code_values), 2))
        lines.append('Resistor network codes in Ω (%s).' %
                     _source_label({source for values in bank.values() for source in values['sources']}))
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
                rows[key] = (info['style'], default, description, choices, choices)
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
                        desc = 'Series copies'
                    else:
                        default = next(iter(choices.values()), None)
                        desc = 'Uniform in Auto; explicit sizing follows bit weight'
                    secondary = array_scaling.device_options(inst, project['binding'], slot, module,
                                                               series_copies=True)
                    rows[module, slot] = (tail['style'], default, desc, choices, secondary)
        return rows

    def _show_mom_fields(self, mom):
        """MOM finger / aspect fields only when the bound array capacitor is a MOM (not on a MIM PDK)."""
        for widget in self.mom_fields:
            if mom:
                widget.grid()
            else:
                widget.grid_remove()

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
            style, default, description, choices, _ = data
            if module != last_module:
                label = {'array': 'Main', 'aux_array': 'Auxiliary', tailres.MODULE: 'Tail resistor array'}[module]
                ttk.Label(self.devices, text=label + ' · ' + STYLE_LABELS.get(style, style),
                          style='Dim.TLabel').grid(row=line, column=0, columnspan=3, sticky='w', pady=(3, 0))
                line += 1
                last_module = module
            actual, unit = default or (description, '')
            auto = 'Auto · ' + actual
            labels = {name: param for param, (name, _) in choices.items()}
            param, stored, second = self.edits.get(key, (None, '', None))
            chosen = choices.get(param, (param, None))[0] if param else auto
            if chosen != auto and chosen not in labels:
                labels[chosen] = param
            selection = tk.StringVar(value=chosen)
            value = tk.StringVar(value=stored if param else si_text(unit))
            label = 'Tail resistor' if module == tailres.MODULE and slot == 'res' else SLOT_LABELS[slot]
            ttk.Label(self.devices, text=label).grid(row=line, column=0, sticky='w', padx=(0, 4))
            box = ttk.Combobox(self.devices, textvariable=selection, values=[auto, *labels], width=13, state='readonly')
            box.grid(row=line, column=1, sticky='ew')
            entry = ttk.Entry(self.devices, textvariable=value, width=9)
            entry.grid(row=line, column=2, sticky='ew', padx=(4, 0))
            if not default and not param:
                entry.configure(state='disabled')
            row = self.rows[key] = {'data': data, 'selection': selection, 'value': value, 'auto': auto,
                                     'labels': labels, 'box': box, 'entry': entry}
            box.bind('<<ComboboxSelected>>', lambda _event, key=key: self._select(key))
            value.trace_add('write', lambda *_, key=key: self._edit(key))
            line += 1
            ttk.Label(self.devices, text='Second').grid(row=line, column=0, sticky='w')
            row['second_selection'] = tk.StringVar()
            row['second_box'] = ttk.Combobox(self.devices, textvariable=row['second_selection'], width=13,
                                             state='readonly')
            row['second_box'].grid(row=line, column=1, columnspan=2, sticky='ew')
            row['second_box'].bind('<<ComboboxSelected>>', lambda _event, key=key: self._select_second(key))
            self._show_second(row, second)
            line += 1
            row['scaling_note'] = tk.StringVar()
            ttk.Label(self.devices, textvariable=row['scaling_note'], style='Dim.TLabel', wraplength=300).grid(
                row=line, column=0, columnspan=3, sticky='w')
            line += 1
            row['pdk_note'] = tk.StringVar()
            warn = ttk.Label(self.devices, textvariable=row['pdk_note'], foreground=fw.WARN, wraplength=300)
            warn.grid(row=line, column=0, columnspan=3, sticky='w')
            warn.grid_remove()
            row['pdk_label'] = warn
            line += 1
            readback = row['readback'] = tk.StringVar()
            if slot in ('res', 'cap'):
                ttk.Label(self.devices, textvariable=readback, style='Dim.TLabel', wraplength=300).grid(
                    row=line, column=0, columnspan=3, sticky='w')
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

    @staticmethod
    def _primary(row):
        selected = row['selection'].get()
        default = row['data'][1]
        return row['labels'].get(default[0] if selected == row['auto'] and default else selected)

    def _show_second(self, row, second):
        primary = self._primary(row)
        available = row['data'][4] if primary in array_scaling.SERIES else row['data'][3]
        choices = array_scaling.second_choices(available, primary)
        labels = row['second_labels'] = {name: param for param, (name, _) in choices.items()}
        if second and second not in choices:
            labels[row['data'][3].get(second, (second,))[0]] = second
        row['second_box'].configure(values=list(labels), state='readonly' if labels else 'disabled')
        row['second_selection'].set(next((name for name, param in labels.items() if param == second),
                                         next(iter(labels), 'Unavailable')))

    def _second(self, row):
        return row['second_labels'].get(row['second_selection'].get())

    def _select_second(self, key):
        row = self.rows[key]
        param = None if row['selection'].get() == row['auto'] else self._primary(row)
        self.edits[key] = (param, row['value'].get() if param else '', self._second(row))
        self.app._changed()

    def _select(self, key):
        row = self.rows[key]
        _, default, _, choices, _ = row['data']
        selected = row['selection'].get()
        param = row['labels'].get(selected)
        second = self.edits.get(key, (None, '', None))[2]
        if second == self._primary(row):
            second = None
        self._show_second(row, second if selected != row['auto'] else None)
        self.quiet = True
        try:
            if selected == row['auto']:
                self.edits.pop(key, None)
                row['entry'].configure(state='normal' if default else 'disabled')
                row['value'].set(si_text(default[1]) if default else '')
            elif param in choices:
                row['entry'].configure(state='normal')
                row['value'].set(si_text(choices[param][1]))
                self.edits[key] = (param, row['value'].get(), self._second(row))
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
            self.edits[key] = (param, row['value'].get(), self._second(row))
            self.app._changed()
