"""Design controls for tuning bank sizing and ideal tank passives."""

import collections
import json
import queue
import threading
import tkinter as tk
from tkinter import ttk

from ..kernel import array_scaling, cdfprobe, fabrication, generator, ideal_passive, logic, pdk, tailres
from ..kernel import modules
from ..kernel.vendored import fieldwork_tk as fw
from ..kernel.common import format_number, si_text


def _nh(henry):
    return '%.4g' % (float(henry) * 1e9)

# scaling choice of one array device as the panel holds it: canonical first parameter (None = Auto) and its bit-zero
# text, canonical second parameter (None = the generated one) and its text, direction (None = automatic)
Edit = collections.namedtuple('Edit', 'param value second direction second_value', defaults=(None, ''))
NO_EDIT = Edit(None, '', None)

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


def _ff(farad):
    farad = float(farad)
    return '%.3g pF' % (farad * 1e12) if abs(farad) >= 1e-12 else '%.3g fF' % (farad * 1e15)


def _ohm(ohm):
    return '%.3g Ω' % float(ohm)


def _device_value(slot, value):
    return '%.4g fF' % (value * 1e15) if slot == 'cap' else '%.4g Ω' % value


def _source_label(sources):
    pdk_sources = sorted(source for source in sources if source.startswith('PDK '))
    if pdk_sources and len(pdk_sources) == len(sources):
        return ' / '.join(pdk_sources)
    return 'estimate' + (' · ' + ' / '.join(sorted(sources)) if sources else '')


def explicit_note(edits):
    """UI text when explicit unit values decide the bits (they override the array construction)."""
    explicit = sorted({SLOT_LABELS.get(slot, slot) for (module, slot), edit in edits.items() if edit[0]})
    if not explicit:
        return ''
    return ('Explicit sizing (%s): the value is bit 0 and every bit scales it by its weight, so it overrides the '
            'array construction (replicate / scaled). Choose Auto to let the construction decide.' % ', '.join(explicit))


class Section:
    """One collapsible sub-module of the Design tab: a header line ([+] / [-], name, key numbers on the right; the
    whole line toggles) and a body shown only when expanded. Collapsed by default."""

    def __init__(self, parent, title):
        self.title = title
        self.frame = ttk.Frame(parent)
        self.frame.pack(fill='x', pady=(2, 0))
        self.frame.columnconfigure(1, weight=1)
        self.is_open = False
        self.button = ttk.Label(self.frame, text='[+] ' + title, cursor='hand2')
        self.button.grid(row=0, column=0, sticky='w', pady=2)
        self.summary = tk.StringVar()
        self.summary_label = ttk.Label(self.frame, textvariable=self.summary, style='Dim.TLabel', anchor='e',
                                       justify='right', wraplength=220, cursor='hand2')
        self.summary_label.grid(row=0, column=1, sticky='e', padx=(6, 0))
        for widget in (self.button, self.summary_label):
            widget.bind('<Button-1>', lambda _e: self.toggle())
        self.body = ttk.Frame(self.frame, padding=(12, 2, 0, 6))
        self.shown = True

    def toggle(self, open_=None):
        self.is_open = (not self.is_open) if open_ is None else bool(open_)
        self.button.configure(text=('[-] ' if self.is_open else '[+] ') + self.title)
        if self.is_open:
            self.body.grid(row=1, column=0, columnspan=2, sticky='ew')
        else:
            self.body.grid_remove()

    def show(self, visible, before=None):
        if visible and not self.shown:
            self.frame.pack(fill='x', pady=(2, 0), **({'before': before} if before is not None else {}))
        elif not visible and self.shown:
            self.frame.pack_forget()
        self.shown = visible


MODULE_TITLES = {'gm': 'gm core', 'array': 'Main array', 'aux_array': 'Aux array',
                 tailres.MODULE: 'Tail R array', 'passive': 'Inductor'}
MODULE_NAMES = {'gm': 'gm core', 'array': 'Main capacitor array', 'aux_array': 'Aux capacitor array',
                tailres.MODULE: 'Tail resistor array'}
GM_LABELS = {'nmos': 'NMOS', 'pmos': 'PMOS'}


def device_label(module, slot):
    if module == 'gm':
        return GM_LABELS.get(slot, slot)
    if module == tailres.MODULE and slot == 'res':
        return 'Tail resistor'
    return SLOT_LABELS.get(slot, slot)


class ArrayPanel:
    """The Design tab's circuit modules as collapsible sections (gm core, main / aux capacitor array, tail resistor
    array, inductor / ideal passives). A collapsed header shows the key numbers (C_LSB / C_total, R_LSB / R_total,
    L / Q); an expanded one lists the module's bound devices, one line each, with a Settings… button that opens the
    device settings dialog (ui_device_settings.py: first / second scaling parameter, every CDF parameter)."""

    def __init__(self, app, parent):
        from ..kernel import device_params
        self.app = app
        self.pending = None
        self.quiet = False
        self.edits = {}
        self.logic = {}                     # logic circuit sizes {module: {role: {field: value}}} (logic.py)
        self.logic_lines = {}
        self.logic_dialogs = {}
        self.fixed = {}                     # device_params settings {module: {slot: {cdf name: value}}}
        self.rows = {}
        self.gm_rows = {}
        self.dialogs = {}
        self.realized = (None, None)
        self.members = {}
        self.baseline = (None, None, None, None)
        self.analysis = (None, None)
        self.probe_cache = cdfprobe.ProbeCache()
        self.probe_job = None
        self.probe_poll = None
        self.probe_cancel = None
        self.probe_events = queue.SimpleQueue()
        self.probe_closing = False
        self.fins_failed = False
        self.read_asked = False             # the user asked for the values of the PDK although no work library is selected
        self.read_failed = False
        self.source_note = tk.StringVar()
        self.manual_l = False
        self.project_l = False      # an opened project without an L: its own windings stay until the user asks for another
        self.exact = {}
        self.style = tk.StringVar()
        self.l_h = tk.StringVar()
        self.q = tk.StringVar(value=str(ideal_passive.DEFAULT_Q))
        self.cfix = tk.StringVar()
        self.l_note = tk.StringVar()
        self.cap_note = tk.StringVar()
        self.tail_note = tk.StringVar()
        self._device_params = device_params

        box = ttk.LabelFrame(parent, text='Circuit modules', padding=(6, 4))
        box.pack(fill='x', pady=4)
        self.box = box
        source = ttk.Frame(box)
        source.pack(fill='x', pady=(0, 2))
        ttk.Label(source, textvariable=self.source_note, style='Dim.TLabel', wraplength=290, justify='left').pack(anchor='w')
        self.read_button = ttk.Button(source, text='Read device values from the PDK', command=self.read_values)
        self.sections = {key: Section(box, title) for key, title in MODULE_TITLES.items()}
        self.module_devices = {}
        for key in ('gm', 'array', 'aux_array', tailres.MODULE):
            frame = ttk.Frame(self.sections[key].body)
            frame.pack(fill='x')
            frame.columnconfigure(1, weight=1)
            self.module_devices[key] = frame
            if key in logic.MODULES:
                self._logic_line(key)
        self.devices = self.module_devices['array']
        self.devices.bind('<Destroy>', lambda _event: self.stop_probes())

        # main array: the construction (shared by every tuning bank) and its estimate notes
        array = ttk.Frame(self.sections['array'].body)
        array.pack(fill='x', pady=(4, 0))
        array.columnconfigure(0, weight=1)
        ttk.Label(array, text='Array construction (all banks)').grid(row=0, column=0, columnspan=2, sticky='w')
        styles = [STYLE_LABELS.get(style, style) for style in generator.BANK_STYLES]
        combo = ttk.Combobox(array, textvariable=self.style, values=styles, state='readonly', width=16)
        combo.grid(row=1, column=0, columnspan=2, sticky='ew', pady=(2, 4))
        combo.bind('<<ComboboxSelected>>', lambda _event: app.bank_style.set(self.style.get().replace('-', '_')))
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
        self.style_note = tk.StringVar()
        ttk.Label(array, textvariable=self.style_note, wraplength=290, style='Dim.TLabel').grid(
            row=6, column=0, columnspan=2, sticky='ew')
        ttk.Label(array, textvariable=self.cap_note, wraplength=290, style='Dim.TLabel').grid(
            row=8, column=0, columnspan=2, sticky='ew', pady=(4, 0))
        self.explicit_note = tk.StringVar()
        ttk.Label(array, textvariable=self.explicit_note, wraplength=290, style='Dim.TLabel').grid(
            row=9, column=0, columnspan=2, sticky='ew', pady=(4, 0))
        self.aux_note = tk.StringVar()
        ttk.Label(self.sections['aux_array'].body, textvariable=self.aux_note, wraplength=290,
                  style='Dim.TLabel').pack(fill='x', pady=(4, 0))
        self.tail_detail = ttk.Label(self.sections[tailres.MODULE].body, textvariable=self.tail_note, wraplength=290,
                                     style='Dim.TLabel')
        self.tail_detail.pack(fill='x', pady=(4, 0))
        self.tail_detail.pack_forget()

        # inductor / ideal passive configuration
        passive = ttk.Frame(self.sections['passive'].body)
        passive.pack(fill='x')
        passive.columnconfigure(0, weight=1)
        ttk.Label(passive, text='Differential L (nH)').grid(row=0, column=0, sticky='w')
        ttk.Entry(passive, textvariable=self.l_h, width=12).grid(row=0, column=1, sticky='ew', padx=(4, 0))
        ttk.Label(passive, text='Winding Q').grid(row=1, column=0, sticky='w', pady=3)
        ttk.Entry(passive, textvariable=self.q, width=8).grid(row=1, column=1, sticky='w', padx=(4, 0))
        ttk.Label(passive, text='Cfix, differential (fF)').grid(row=2, column=0, sticky='w', pady=3)
        ttk.Entry(passive, textvariable=self.cfix, width=8).grid(row=2, column=1, sticky='w', padx=(4, 0))
        ttk.Button(passive, text='Recompute L', command=self.recompute, style='Primary.TButton').grid(
            row=3, column=0, columnspan=2, sticky='ew', pady=(4, 0))
        ttk.Label(passive, textvariable=self.l_note, wraplength=290, style='Dim.TLabel', justify='left').grid(
            row=4, column=0, columnspan=2, sticky='w', pady=(4, 0))
        ttk.Label(passive, text='Ideal analogLib inductor; magnetic structures: Passive structures…', wraplength=290,
                  style='Dim.TLabel').grid(row=5, column=0, columnspan=2, sticky='w', pady=(4, 0))
        self.l_h.trace_add('write', self._set_manual)
        self.cfix.trace_add('write', self._cfix_changed)
        self.q.trace_add('write', lambda *_: app._changed())
        self.l_h.trace_add('write', lambda *_: self._passive_summary())
        self.q.trace_add('write', lambda *_: self._passive_summary())
        self.sections['aux_array'].show(False)
        self.sections[tailres.MODULE].show(False, before=self.sections['passive'].frame)
        self._passive_summary()

    def _passive_summary(self):
        l_nh, q = self.l_h.get().strip(), self.q.get().strip()
        self.sections['passive'].summary.set(
            ('L %s nH' % l_nh if l_nh else 'L —') + (' · Q %s' % q if q else ''))

    def _style_changed(self, *_):
        style = self.app.bank_style.get()
        self.style.set(STYLE_LABELS.get(style, style))
        self.app._changed()

    def _set_manual(self, *_):
        if not self.quiet:
            self.manual_l = bool(self.l_h.get().strip())
            self.project_l = False
            self.app._changed()

    def _cfix_changed(self, *_):
        if not self.quiet:
            self.project_l = False
            self.app._changed()

    def _cfix_f(self):
        text = self.cfix.get().strip()
        if not text:
            return None
        if self._kept('cfix_f', self.cfix) is not None:
            return self._kept('cfix_f', self.cfix)
        if text in ('0', '0.0'):
            return 0.0
        return float('%.12g' % (1e-15 * array_scaling.positive(text, 'Cfix (fF)')))

    # ------------------------------------------------------------------ logic circuits (switch drivers, logic.py)
    def _logic_line(self, module):
        frame = ttk.Frame(self.sections[module].body)
        frame.pack(fill='x', pady=(4, 0))
        frame.columnconfigure(0, weight=1)
        ttk.Label(frame, text='Inverters (switch drivers)').grid(row=0, column=0, sticky='w')
        ttk.Button(frame, text='Settings…', width=9, command=lambda: self.open_logic(module)).grid(
            row=0, column=1, sticky='e')
        text = tk.StringVar()
        ttk.Label(frame, textvariable=text, style='Dim.TLabel', wraplength=265, justify='left').grid(
            row=1, column=0, columnspan=2, sticky='w', padx=(8, 0))
        self.logic_lines[module] = {'frame': frame, 'text': text}

    def logic_info(self, module):
        graph, resolved = self.realized
        return logic.shown(graph, resolved['binding'], module) if graph else None

    def logic_notes(self, module):
        return [n for n in (self.realized[0] or {}).get('notes', ()) if n.startswith('%s.%s.' % (logic.KEY, module))]

    def _show_logic(self):
        from .ui_logic import summary
        for module, line in self.logic_lines.items():
            info = self.logic_info(module)
            if info is None:
                line['frame'].pack_forget()
                continue
            if not line['frame'].winfo_manager():
                line['frame'].pack(fill='x', pady=(4, 0))
            line['text'].set('\n'.join([summary(info, self.logic.get(module)), *self.logic_notes(module)]))

    def set_logic(self, module, values):
        """Store the sizes of a module's inverters ({} = the topology's) and redraw at once."""
        if values:
            self.logic[module] = values
        else:
            self.logic.pop(module, None)
        self.app._changed()
        self.refresh()

    def open_logic(self, module):
        from .ui_logic import LogicDialog
        dialog = self.logic_dialogs.get(module)
        if dialog is not None and dialog.alive():
            dialog.top.lift()
            return dialog
        try:
            dialog = self.logic_dialogs[module] = LogicDialog(self, module)
        except (ValueError, KeyError) as error:
            self.app._error(error)
            return None
        return dialog

    def _kept(self, key, var):
        """The value of the opened project while its field still shows it; None after an edit."""
        shown, value = self.exact.get(key, (None, None))
        return value if shown is not None and var.get() == shown else None

    def load(self, project):
        """Fields of an opened project; {} = a new design with the defaults of the window."""
        scaling = array_scaling.options(project)
        self.edits = {(module, slot): Edit(setting.param, format_number(setting.value) if setting.param else '',
                                           setting.second, setting.direction,
                                           '' if setting.second_value is None else format_number(setting.second_value))
                      for module, slots in scaling.items() for slot, setting in slots.items()}
        self.fixed = self._device_params.settings(project)
        self.logic = logic.settings(project)
        passive = ideal_passive.settings(project)
        # an L the Studio computed from Cfix stays automatic
        self.manual_l = 'inductance_h' in passive and passive.get('inductance_from') != 'cfix'
        # (a project the window saved before its estimate was ready has a Q and stays automatic)
        self.project_l = bool(project) and not passive
        # {field: (text shown, value of the project)}: the field shows fewer digits, the project keeps its value until it is edited
        self.exact = {}
        self.quiet = True
        try:
            self.l_h.set(_nh(passive['inductance_h']) if self.manual_l else '')
            # no Q in the project: the losses of the structure itself apply, a value here would change the circuit
            self.q.set(format_number(passive['q']) if 'q' in passive else '' if project else str(ideal_passive.DEFAULT_Q))
            self.cfix.set('%.6g' % (passive['cfix_f'] * 1e15) if 'cfix_f' in passive else '')
            self.exact = {key: (var.get(), passive[key]) for key, var in (('inductance_h', self.l_h), ('cfix_f', self.cfix))
                          if key in passive}
        finally:
            self.quiet = False
        self.read_asked = self.read_failed = False
        self._show_rows({})
        self.schedule()

    def drop_module(self, module):
        """Forget the sizing edits of one module (the tail array when tail_r is switched off)."""
        for key in [k for k in self.edits if k[0] == module]:
            self.edits.pop(key, None)
        self.fixed.pop(module, None)
        self.logic.pop(module, None)
        self.schedule()

    def cancel_refresh(self):
        if self.pending is not None:
            self.app.root.after_cancel(self.pending)
            self.pending = None

    def schedule(self):
        self.cancel_refresh()
        self.pending = self.app.root.after(300, self.refresh)

    def collect(self, project, include_ideal=True, include_scaling=True):
        for key in ('array_scaling', 'ideal_passive', self._device_params.KEY, logic.KEY):
            project.pop(key, None)
        sizes = {module: slots for module, slots in self.logic.items()
                 if module != tailres.MODULE or project.get('tail_r')}
        if sizes:
            project[logic.KEY] = json.loads(json.dumps(sizes))
        # fixed device parameters (device settings dialog): every bit of a module gets them (device_params.py)
        for module, slots in self.fixed.items():
            if module == tailres.MODULE and not project.get('tail_r'):
                continue
            for slot, values in slots.items():
                self._device_params.store(project, module, slot, values)
        if include_scaling and self.edits:
            edits = {}
            for (module, slot), edit in self.edits.items():
                param, value, second, direction, second_value = Edit(*edit)
                if module == tailres.MODULE and not project.get('tail_r'):
                    continue            # no tail array: stale tail sizing never reaches the project
                setting = {'param': param, 'value': value} if param else {}
                if param and direction:
                    setting['direction'] = direction
                if second:
                    setting['second'] = {'param': second, **({'value': second_value} if second_value else {})}
                edits.setdefault(module, {})[slot] = setting
            project['array_scaling'] = {
                mod: {slot: setting.record() for slot, setting in slots.items()}
                for mod, slots in array_scaling.options({'array_scaling': edits}).items()}
        if include_ideal:
            cfix = self._cfix_f()
            if cfix is not None:
                project['ideal_passive'] = {'cfix_f': cfix}
            if self.project_l:
                l_h = None
            elif self.manual_l:
                l_h = self._kept('inductance_h', self.l_h) or 1e-9 * array_scaling.positive(self.l_h.get(), 'Differential inductance L (nH)')
            elif project['binding'].get('roles'):
                try:
                    l_h = self._estimate(project)['inductance_h']
                except (ValueError, KeyError, OSError, ArithmeticError):
                    l_h = None
            else:
                l_h = None
            # An estimate may be unavailable for a binding. Keep the topology's template L in that case.
            if l_h is not None:
                project.setdefault('ideal_passive', {})['inductance_h'] = l_h
                if cfix is not None and not self.manual_l:
                    project['ideal_passive']['inductance_from'] = 'cfix'
            q = self.q.get().strip()
            if q and (project['binding'].get('roles') or q != format_number(ideal_passive.DEFAULT_Q)):
                project.setdefault('ideal_passive', {})['q'] = array_scaling.positive(q, 'Winding Q')

    def _graph(self, project):
        # Use the canonical bank subcircuit and pin names for both naming versions (their hierarchy is flat; the array
        # is the same cell in a split design).
        return generator.make_graph(dict(project, naming='v1', hierarchy='flat'))

    def stop_probes(self):
        self.probe_closing = True
        self.cancel_refresh()
        if self.probe_poll is not None:
            self.app.root.after_cancel(self.probe_poll)
            self.probe_poll = None
        if self.probe_cancel:
            self.probe_cancel.set()
        return self.probe_job is None or not self.probe_job.is_alive()

    def may_read(self):
        """Virtuoso is started for device values only with a work library or when the user asks: looking at a project starts
        nothing."""
        return self.read_asked or self.app.worklib.record is not None

    def read_values(self):
        self.read_asked, self.read_failed, self.fins_failed = True, False, False
        for req in [req for req, value in self.probe_cache.values.items() if value is None]:
            self.probe_cache.values.pop(req)            # not answered before: asked again
        self.refresh()

    def _show_source(self, possible, read, total):
        """Where the C and R values of the devices come from, and the button when they can be read but are not."""
        if self.probe_job is not None:
            text = 'reading the values of the PDK (Virtuoso)…'
        elif total and read == total:
            text = 'read from the PDK (CDF, Virtuoso)'
        else:
            text = 'estimated from the device binding'
            if read:
                text = '%d of %d read from the PDK, the others %s' % (read, total, text)
            if self.read_failed:
                text += '; reading the PDK failed (log)'
            elif not possible:
                text += '; no Virtuoso workspace to read them from'
            elif not self.may_read():
                text += '. Virtuoso is not started until a work library is selected or you ask for it'
        self.source_note.set('Device values: ' + text)
        if possible and self.probe_job is None and (self.read_failed or not self.may_read()) and read < total:
            self.read_button.pack(anchor='w', pady=(2, 2))
        else:
            self.read_button.pack_forget()

    def _probe(self, graph, binding):
        profile, identity = self._probe_profile(binding)
        if self.probe_closing:
            return
        cases = dict(cdfprobe.requests_for_graph(graph, binding))
        array_cases, sizing = cdfprobe.array_cases(graph, binding)
        cases.update(array_cases)
        missing = {req: device for req, device in cases.items() if req not in self.probe_cache.values}
        # MOS masters with a fin count and a finger width: how the PDK ties them (read once per binding)
        fins = cdfprobe.fin_candidates(self.app.binding) if not self.fins_failed else {}
        self._start_reading(binding, missing, fins, sizing, profile, identity)
        read = sum(self.probe_cache.values.get(req) is not None for req in cases)
        self._show_source(bool(profile), read, len(cases))

    def _start_reading(self, binding, missing, fins, sizing, profile, identity):
        if not profile or not self.may_read() or not (missing or fins) or self.probe_job is not None:
            return
        self.probe_cancel = cancel = threading.Event()
        runtime = self.app.runtime / 'cdf-probe'

        def work():
            rules = {}
            try:
                if fins:
                    rules = cdfprobe.probe_fins(binding, fins, profile=profile, runtime=runtime, cancel_event=cancel)
                values = cdfprobe.probe_many(binding, missing, profile=profile, runtime=runtime, cancel_event=cancel,
                                            sizing={req: sizing[req] for req in missing if req in sizing})
                error = None
            except Exception as exc:
                values = dict.fromkeys(missing)
                error = str(exc).splitlines()[0]
            self.probe_events.put((identity, values, error, fins if error and not rules else rules))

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
            identity, values, error, rules = self.probe_events.get_nowait()
        except queue.Empty:
            self.probe_poll = self.app.root.after(100, self._poll_probe)
            return
        self.probe_job = None
        if identity == self.probe_cache.identity:
            # What a probe found (values, limits) is a change of the design only when it changes the devices, the
            # automatic L included; else a running task and the generated design stay valid: the user changed nothing.
            current = self.app.busy or self.app.generated_revision == self.app.revision
            before = self._design_devices() if current else None
            self.probe_cache.values.update(values)
            limits = cdfprobe.merge_limits(self.app.binding, values)
            changed = limits != self.app.binding.get('cdf_limits', {})
            if changed:
                self.app.binding['cdf_limits'] = limits
            if rules and all(isinstance(rule, (dict, type(None))) for rule in rules.values()):
                self.app.binding.update(cdfprobe.with_fins(self.app.binding, rules))
                changed = True
            elif rules:
                self.fins_failed = True         # not asked again in this window; the export reads them itself
            self.analysis = (None, None)
            if self._design_devices() != before if current else changed:
                self.app._changed()
            self.read_failed = bool(error)
            if error:
                self.app._log('WARN', 'PDK value probe: ' + error)
        self.schedule()

    def _design_devices(self):
        """The devices of the design as the inputs are now, for comparison; None when they give no design."""
        try:
            graph, _ = self._graph(self.app.collect_project())
        except (ValueError, KeyError, OSError, ArithmeticError):
            return None
        return json.dumps([graph['instances'], graph['subcircuits']], sort_keys=True, default=str)

    def settled(self):
        """False while a preview or a PDK value probe is under way: the automatic L still rests on an estimate of C."""
        return self.probe_closing or (self.pending is None and self.probe_job is None)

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
            elif not self.second_options(key):
                note = 'No second count parameter is mapped.'
            else:
                primary = self.primary(key)
                known = any(info.get('limits_known') for _, _, info in summaries[key])
                if not known and primary:
                    actual = row['data'][3][primary][0]
                    known = any(array_scaling.bounds(inst, binding, primary, actual) != (None, None)
                                for _, inst, _ in summaries[key])
                note = 'All bits use the first parameter.' if known else 'No known PDK limit for the first parameter.'
            row['scaling_note'].set(note)
            warning = self._pdk_changes(summaries[key], binding)
            row['pdk_note'].set(warning)
            self._line(key)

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
            lines.append('Warning: PDK changed ' + ', '.join(dict.fromkeys(changes)) + ' (the PDK value is used)')
        if failed:
            lines.append('Warning: PDK callback failed: ' + ', '.join(dict.fromkeys(failed)))
        return '\n'.join(lines)

    def _estimate(self, project, realized=None):
        cfix = self._cfix_f()
        project = {k: value for k, value in project.items() if k != 'ideal_passive'}
        key = json.dumps([project, cfix], sort_keys=True)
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
        basis = dict(resolved, ideal_passive={} if cfix is None else {'cfix_f': cfix})
        result = ideal_passive.estimate(graph, basis, reference, self.probe_cache.values)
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
        if not self.app.binding.get('roles'):
            self._show_rows({})
            self.tail_detail.pack_forget()
            self._show_gm(None, None)
            for key in ('array', 'aux_array', tailres.MODULE):
                self.sections[key].summary.set('no binding')
            self.style_note.set('')
            self.cap_note.set('Load a device binding to see unit parameters and capacitance.')
            self.source_note.set('')
            self.read_button.pack_forget()
            return
        try:
            project = self.app.collect_project(include_ideal=False, include_scaling=False)
            base_graph, base_project, rows = self._baseline(project)
            self._show_sections(base_graph)
            self._show_rows(rows)
            if not base_graph.get('tail_r'):
                self.tail_detail.pack_forget()
            self._show_mom_fields(fabrication.uses_mom(base_graph))
            self.explicit_note.set(explicit_note(self.edits))
        except (ValueError, KeyError, OSError, ArithmeticError) as error:
            self.cap_note.set('Array preview unavailable. ' + str(error))
            return
        try:
            self.collect(project, include_ideal=False)
            graph, resolved = self._graph(project) if project.get('array_scaling') else (base_graph, base_project)
            self.realized = (graph, resolved)
            self.members = self._device_params.members(graph)
            self._show_gm(graph, resolved['binding'])
            self._probe(graph, self._probe_binding(resolved, resolved['binding']))
            self._device_values(graph, resolved['binding'])
            self._show_tail(graph, resolved['binding'])
            self._show_logic()
            for dialog in list(self.dialogs.values()):
                dialog.sync()
            estimate = self._estimate(project, (graph, resolved))
        except (ValueError, KeyError, OSError, ArithmeticError) as error:
            if base_graph.get('tail_r') and not self.tail_detail.winfo_manager():
                self.tail_note.set('Tail estimate unavailable. ' + str(error))
                self.tail_detail.pack(fill='x', pady=(4, 0))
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
        if self.project_l:
            try:
                self._show_l(_nh(ideal_passive.structure_inductance(self.realized[0])))
            except (ValueError, TypeError, KeyError, ArithmeticError):
                self._show_l('')
        elif not self.manual_l:
            self._show_l(_nh(estimate['inductance_h']))
        for name, bank in estimate['banks'].items():
            module = array_scaling.module_for(name)
            if module in self.sections:
                self.sections[module].summary.set('C_LSB %s · C_total %s' % (
                    _ff(bank['lsb_f']), _ff(bank['all_on_f'])))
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
        self.l_note.set(self._l_text(estimate))

    def _l_text(self, estimate):
        """What the differential L rests on, for the Inductor section."""
        graph = self.realized[0]
        scope = ideal_passive.windings(graph) if graph else None
        if graph and scope is None:
            return 'Not applicable: this design has no ideal winding on a main array port; Cfix is not used.'
        main, l_nh = estimate['banks']['main'], _nh(estimate['inductance_h'])
        f0 = '%.4g GHz' % (estimate['frequency_hz'] / 1e9)
        middle = 'main array at code %d: %s (%s)' % (main['middle_code'], _ff(main['middle_f']), _source_label(main['sources']))
        fixed = sum((estimate.get('fixed_caps_f') or {}).values())
        if 'cfix_f' in estimate:
            total = estimate['cfix_f'] + main['middle_f']
            lines = ['L = 1/((2π·f0)²·(Cfix + Cmain)) = %s nH; f0 %s (design frequency), Cfix %s + %s = %s, all differential.' % (
                l_nh, f0, _ff(estimate['cfix_f']) if estimate['cfix_f'] else '0', middle, _ff(total))]
            if self.manual_l:
                lines.append('The differential L above is your own value and is kept. Recompute L uses %s nH.' % l_nh)
        else:
            lines = ['Without Cfix the automatic L resonates the tank with all bits on at f0 %s.' % f0,
                     'With Cfix: L = 1/((2π·f0)²·(Cfix + Cmain)), ' + middle + '.']
        if self.project_l:
            lines.insert(0, 'The L and the losses are those of the opened project. Recompute L uses %s nH.' % l_nh)
        lines.append('Cfix is everything on the tank except the main array, as one capacitor from P to N (a capacitor '
                     'from each side to ground counts half): devices, wiring, off switches, an aux array' +
                     (' and the fixed capacitors already in the schematic (%s: %s).' % (
                         ', '.join(sorted(estimate['fixed_caps_f'])), _ff(fixed)) if fixed else '.'))
        if scope and scope['coupled']:
            lines.append('Coupled windings: this is the inductance seen at the main array port (%s), the others open. %s '
                         'scale by the same factor, coupling k unchanged. Capacitance on the other winding is not '
                         'counted unless you refer it to this port in Cfix.' % (
                             ', '.join(scope['main']), ', '.join(scope['coupled'])))
        if scope and scope['other']:
            lines.append('%s: a separate magnet, not computed from Cfix; it scales by the same factor as the tank.' %
                         ', '.join(scope['other']))
        return '\n'.join(lines)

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
            code_values = ['%d: %s' % (code, '—' if value is None else 'open' if value == float('inf') else '%.4g' % value)
                           for code, value in enumerate(values['code_ohm'])]
            lines.extend('   '.join(code_values[start:start + 2]) for start in range(0, len(code_values), 2))
        lines.append('Resistor network codes in Ω (%s).' %
                     _source_label({source for values in bank.values() for source in values['sources']}))
        self.tail_note.set('\n'.join(lines))
        if not self.tail_detail.winfo_manager():
            self.tail_detail.pack(fill='x', pady=(4, 0))
        first = bank.get('n') or next(iter(bank.values()))
        if first.get('lsb_ohm') is not None:
            if graph['tail_r'].get('connection') == 'parallel':
                usable = [v for v in first['code_ohm'] if v not in (None, float('inf'))]
                self.sections[tailres.MODULE].summary.set(
                    'parallel · R %s – %s' % (_ohm(min(usable)), _ohm(max(usable))) if usable else 'parallel')
                return
            total = next((v for v in reversed(first['code_ohm']) if v is not None), None)
            self.sections[tailres.MODULE].summary.set(
                'R_LSB %s · R_total %s' % (_ohm(first['lsb_ohm']), _ohm(total) if total is not None else '—'))

    def _show_l(self, value):
        self.quiet = True
        try:
            self.l_h.set(value)
        finally:
            self.quiet = False

    def recompute(self):
        self.manual_l = self.project_l = False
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
                    chain = tail.get('connection') != 'parallel'
                    if slot == 'res':
                        default = next((choices[key] for key in (('r', 'l', 'w', 'segments', 'm', 'parallel') if chain
                                                                 else ('m', 'parallel', 'r', 'l', 'w', 'segments'))
                                        if key in choices), None)
                        desc = 'Series copies' if chain else 'Parallel units'
                    else:
                        default = next(iter(choices.values()), None)
                        desc = 'Uniform in Auto; explicit sizing follows bit weight' if chain else 'Total width per bit'
                    secondary = array_scaling.device_options(inst, project['binding'], slot, module,
                                                               series_copies=chain)
                    rows[module, slot] = (tail['style'], default, desc, choices, secondary)
        return rows

    def _show_mom_fields(self, mom):
        """MOM finger / aspect fields only when the bound array capacitor is a MOM (not on a MIM PDK)."""
        for widget in self.mom_fields:
            if mom:
                widget.grid()
            else:
                widget.grid_remove()

    def _show_sections(self, graph):
        """Aux and tail sections only when the structure has them (an aux register, an enabled tail array)."""
        aux = any(array_scaling.module_for(reg) == 'aux_array' for reg in graph.get('bank_style', {}))
        self.sections['aux_array'].show(aux, before=self.sections['passive'].frame)
        self.sections[tailres.MODULE].show(bool(graph.get('tail_r')), before=self.sections['passive'].frame)

    def _device_line(self, module, key, label, row):
        """One device line in a module body: role and cell, the summary below, and Settings… on the right."""
        frame = self.module_devices[module]
        line = len(frame.grid_slaves(column=0))
        ttk.Label(frame, text=label).grid(row=line, column=0, sticky='nw', padx=(0, 6), pady=(3, 0))
        ttk.Label(frame, textvariable=row['cell'], style='Dim.TLabel', wraplength=150).grid(
            row=line, column=1, sticky='w', pady=(3, 0))
        button = ttk.Button(frame, text='Settings…', width=9, command=lambda k=key: self.open_settings(k))
        button.grid(row=line, column=2, sticky='e', pady=(3, 0))
        ttk.Label(frame, textvariable=row['line'], style='Dim.TLabel', wraplength=265, justify='left').grid(
            row=line + 1, column=0, columnspan=3, sticky='w', padx=(8, 0))
        row['button'] = button

    def _cell_text(self, key, binding):
        members = self.members.get(key) or []
        if not members or binding is None:
            return ''
        inst = members[0][1]
        device = self._device_params.device_of(inst, binding)
        return device.get('cell', '') or ''

    @staticmethod
    def _shape(data):
        """What a device line is built from: the construction and the names of its parameters, not their values."""
        style, default, description, choices, secondary = data
        return (style, default and default[0], description, {k: v[0] for k, v in choices.items()},
                {k: v[0] for k, v in secondary.items()})

    def _show_rows(self, rows):
        if rows and {key: self._shape(row['data']) for key, row in self.rows.items()} == \
                {key: self._shape(data) for key, data in rows.items()}:
            # an edit changed values only: the lines (and an open settings dialog) stay, their data follows
            for key, data in rows.items():
                self.rows[key]['data'] = data
            return
        if {key: row['data'] for key, row in self.rows.items()} != rows:
            for key, dialog in list(self.dialogs.items()):
                if key in self.rows and key not in rows:
                    dialog.close()          # the design has no such device any more
            for module in ('array', 'aux_array', tailres.MODULE):
                for child in self.module_devices[module].winfo_children():
                    child.destroy()
            self.rows.clear()
        if self.rows or not rows:
            return
        for key, data in sorted(rows.items(), key=lambda entry: (
                   array_scaling.MODULES.index(entry[0][0]), array_scaling.SLOTS.index(entry[0][1]))):
            module, slot = key
            row = self.rows[key] = {'data': data, 'readback': tk.StringVar(), 'scaling_note': tk.StringVar(),
                                    'pdk_note': tk.StringVar(), 'line': tk.StringVar(), 'cell': tk.StringVar()}
            self._device_line(module, key, device_label(module, slot), row)
            self._line(key)
        styles = {item[0] for item in rows.values()}
        if styles == {'replicate'}:
            self.style_note.set('Bit k uses 2^k identical units. Values are per device.')
        else:
            descriptions = [SLOT_LABELS[key[1]] + ': ' + row[2].lower() for key, row in rows.items()
                            if row[0] != 'replicate' and key[0] != tailres.MODULE]
            if (tailres.MODULE, 'res') in rows:
                descriptions.append('Tail: ' + ('parallel units, switch width by bit weight in Auto'
                                                if rows[tailres.MODULE, 'res'][2] == 'Parallel units' else
                                                'series copies and uniform switches in Auto'))
            descriptions.append('Values are for bit 0')
            self.style_note.set('. '.join(dict.fromkeys(descriptions)) + '.')

    def _show_gm(self, graph, binding):
        """gm core lines (NMOS / PMOS of the core) and the header's W / L."""
        frame = self.module_devices['gm']
        keys = sorted(key for key in (self.members if graph is not None else {}) if key[0] == 'gm')
        if sorted(self.gm_rows) != keys:
            for child in frame.winfo_children():
                child.destroy()
            self.gm_rows = {}
            for key in keys:
                row = self.gm_rows[key] = {'line': tk.StringVar(), 'cell': tk.StringVar()}
                self._device_line('gm', key, device_label(*key), row)
        parts = []
        for key, row in self.gm_rows.items():
            inst = self.members[key][0][1]
            p = inst['parameters']
            try:
                total = float(p.get('w', 0)) * float(p.get('nf', 1)) * float(p.get('m', 1))
                size = 'W %s · L %s' % (si_text(total), si_text(p['l'])) if total and 'l' in p else ''
            except (TypeError, ValueError):
                size = ''
            fixed = (self.fixed.get('gm') or {}).get(key[1]) or {}
            row['cell'].set(self._cell_text(key, binding))
            row['line'].set(', '.join('%s=%s' % (k, si_text(p[k])) for k in ('w', 'l', 'nf', 'm') if k in p) +
                            ('\nFixed: ' + ', '.join('%s=%s' % kv for kv in fixed.items()) if fixed else ''))
            if size:
                parts.append('%s %s' % (GM_LABELS.get(key[1], key[1]), size))
        self.sections['gm'].summary.set(' · '.join(parts[:1]) if parts else ('no binding' if graph is None else ''))

    def _line(self, key):
        """Summary of one array device: the first / second scaling parameter, the PDK value, fixed parameters."""
        row = self.rows.get(key)
        if row is None:
            return
        data = row['data']
        primary = self.primary(key)
        label = (data[3].get(primary) or (primary,))[0] if primary else None
        auto = key not in self.edits or not self.edits[key][0]
        edit = Edit(*self.edits.get(key, NO_EDIT))
        first = ('first %s%s' % (label, ' (Auto)' if auto else '=' + str(edit.value))) if label else 'Auto'
        if label and not auto:
            first += ' ↓ per bit' if self.direction(key) == 'down' else ' ↑ per bit'
        second = self.second(key)
        parts = [first] + (['second %s%s' % (data[4].get(second, data[3].get(second, (second,)))[0],
                                             '=' + edit.second_value if edit.second_value else '')] if second else [])
        if row['readback'].get():
            parts.append(row['readback'].get())
        text = ' · '.join(parts)
        fixed = (self.fixed.get(key[0]) or {}).get(key[1]) or {}
        if fixed:
            text += '\nFixed: ' + ', '.join('%s=%s' % kv for kv in fixed.items())
        if row['pdk_note'].get():
            text += '\n' + row['pdk_note'].get()
        row['line'].set(text)
        row['cell'].set(self._cell_text(key, (self.realized[1] or {}).get('binding')))

    # ------------------------------------------------------------------ scaling choice of one device (dialog API)
    def primary(self, key):
        """Canonical first parameter of an array device: the explicit choice, else the Auto default."""
        param = self.edits.get(key, NO_EDIT)[0]
        if param:
            return param
        data = self.rows[key]['data'] if key in self.rows else None
        if not data or not data[1]:
            return None
        return next((canon for canon, (actual, _) in data[3].items() if actual == data[1][0]), None)

    def second_options(self, key, primary=None):
        data = self.rows[key]['data']
        primary = primary or self.primary(key)
        available = data[4] if primary in array_scaling.SERIES else data[3]
        return array_scaling.second_choices(available, primary)

    def second(self, key):
        """Canonical second parameter: the explicit choice, else the first mapped count (as the generator)."""
        chosen = self.edits.get(key, NO_EDIT)[2]
        return chosen or next(iter(self.second_options(key)), None) if key in self.rows else chosen

    def chain(self, key):
        """The device is a resistor of a series tail array (its bit weight is the resistance itself)."""
        tail = (self.realized[0] or {}).get('tail_r') or {}
        return key == (tailres.MODULE, 'res') and tail.get('connection') != 'parallel'

    def automatic_direction(self, key, param):
        return array_scaling.automatic_direction(key[1], param, self.chain(key))

    def direction(self, key, param=None):
        """'up' | 'down': how the first parameter goes as the bit weight grows."""
        return Edit(*self.edits.get(key, NO_EDIT)).direction or self.automatic_direction(key, param or self.primary(key))

    def bit_values(self, key, param):
        """[(bit, value)] of a canonical parameter in the realized array (the P side and copies left out)."""
        values = {}
        for cell, inst, info in array_scaling.instances(self.realized[0]) if self.realized[0] else ():
            if (info['module'], info['slot']) == key and param in inst['parameters'] and cell.get('side') in (None, 'n'):
                values.setdefault(info['bit'], inst['parameters'][param])
        return sorted(values.items())

    def bits(self, key):
        """Number of bits of the array the device belongs to."""
        graph = self.realized[0] or {}
        if key[0] == tailres.MODULE:
            return len((graph.get('tail_r') or {}).get('control_pins') or ()) or 1
        return next((int(r['bits']) for r in graph.get('registers', ())
                     if r['name'] in graph.get('bank_style', {}) and array_scaling.module_for(r['name']) == key[0]), 1)

    def store_scaling(self, key, param, value, second, direction=None, second_value=''):
        """Store a device's scaling choice: ``param`` None = Auto (with an optional second)."""
        if param is None and not second:
            self.edits.pop(key, None)
        else:
            self.edits[key] = Edit(param, value if param else '', second, direction if param else None,
                                   second_value if second else '')

    def set_scaling(self, *choice):
        self.store_scaling(*choice)
        self.app._changed()

    def set_fixed(self, module, slot, values):
        """Store a device's fixed CDF parameters ({} removes them) and redraw."""
        if values:
            self.fixed.setdefault(module, {})[slot] = dict(values)
        else:
            (self.fixed.get(module) or {}).pop(slot, None)
            if module in self.fixed and not self.fixed[module]:
                self.fixed.pop(module)
        self.app._changed()

    def open_settings(self, key):
        """The device settings dialog of one device (one window per device)."""
        from .ui_device_settings import DeviceSettingsDialog
        dialog = self.dialogs.get(key)
        if dialog is not None and dialog.alive():
            dialog.top.lift()
            return dialog
        try:
            dialog = self.dialogs[key] = DeviceSettingsDialog(self, key)
        except (ValueError, KeyError) as error:
            self.app._error(error)
            return None
        return dialog
