"""Device settings dialog of the Design tab (one window per device of a circuit module).

Top: the first and second scaling parameter of an array device (binary scaling changes only these per bit; Auto
lets the array construction decide). Below: every CDF parameter of the bound master (name, prompt and units from
the CDF, the value the generator writes for bit 0, editable). Edited fields are the device's fixed parameters
(project ``device_parameters``, device_params.py): every bit of the module gets them. The PDK's CDF callbacks run
on the edited values in a background Virtuoso job when a workspace is attached; the dialog shows the values the PDK
keeps and any clamp as a warning. Nothing here blocks: the PDK value is used. Apply / OK store the settings in the
project; Cancel drops them. docs/UI.md "Side panel".
"""
import queue
import threading
import tkinter as tk
from tkinter import ttk

from ..kernel import pdk, pdkparams
from ..kernel.vendored import fieldwork_tk as fw
from ..kernel.common import si_text
from .ui_widgets import dialog_header

HIDDEN = ('lxComponentType',)         # layout-extraction metadata, not a device setting
PROBE_DELAY_MS = 700
# CDF unit kinds as a short unit
UNITS = {'lengthMetric': 'm', 'capacitance': 'F', 'resistance': 'Ohm', 'inductance': 'H', 'voltage': 'V',
         'current': 'A', 'time': 's', 'frequency': 'Hz', 'power': 'W', 'temperature': 'C', 'area': 'm^2'}


def _units(kind):
    return UNITS.get(kind, kind) if kind else ''


def _text(value):
    if isinstance(value, bool):
        return 't' if value else 'nil'
    return '' if value is None else si_text(value)


def _is_bool(info):
    return (info or {}).get('type') == 'boolean'


def _truth(text):
    return str(text).strip().lower() not in ('', 'nil', 'none', 'false', '0', 'f')


class DeviceSettingsDialog:
    def __init__(self, panel, key):
        from ..kernel import device_params
        from .ui_array import MODULE_NAMES, device_label
        self.panel, self.key = panel, key
        self.app = panel.app
        self.dp = device_params
        module, slot = key
        graph, resolved = panel.realized
        group = panel.members.get(key) or []
        if not group or resolved is None:
            raise ValueError('No realized device for %s.%s: load a binding first' % key)
        self.inst = group[0][1]
        self.binding = resolved['binding']
        self.device = device_params.device_of(self.inst, self.binding)
        self.owned = device_params.scaled_names(group, self.binding) if module in device_params.SCALED else set()
        self.written = device_params.written_values(self.inst, self.device)
        self.cdf = {name: info for name, info in pdkparams.cdf_parameters(self.device).items() if name not in HIDDEN}
        for name in self.written:
            self.cdf.setdefault(name, {'type': 'string'})
        self.fixed = dict((panel.fixed.get(module) or {}).get(slot) or {})
        self.events = queue.SimpleQueue()
        self.probe_after = None
        self.probe_thread = None
        self.probe_cancel = None
        self.result = None
        self.second_touched = False

        top = self.top = tk.Toplevel(self.app.root)
        top.title('Device settings — %s · %s' % (MODULE_NAMES.get(module, module), device_label(module, slot)))
        top.geometry('820x720+80+60')
        top.transient(self.app.root)
        master = '%s/%s/%s' % (self.device.get('library', ''), self.device.get('cell', ''),
                               self.device.get('view', 'symbol'))
        dialog_header(top, device_label(module, slot), '%s · %s' % (MODULE_NAMES.get(module, module), master)).pack(fill='x')
        body = ttk.Frame(top, padding=12)
        body.pack(fill='both', expand=True)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(2, weight=1)
        self.scaling = None
        if key in panel.rows:
            self._build_scaling(body)
        ttk.Label(body, text='CDF parameters (edited fields are fixed for every bit; ● = fixed)',
                  style='Section.TLabel').grid(row=1, column=0, sticky='w', pady=(8, 2))
        self._build_table(body)
        self.status = tk.StringVar()
        ttk.Label(body, textvariable=self.status, wraplength=720, style='Dim.TLabel', justify='left').grid(
            row=3, column=0, sticky='ew', pady=(6, 0))
        self.warning = tk.StringVar()
        ttk.Label(body, textvariable=self.warning, wraplength=720, foreground=fw.WARN, justify='left').grid(
            row=4, column=0, sticky='ew')
        buttons = ttk.Frame(body)
        buttons.grid(row=5, column=0, sticky='ew', pady=(8, 0))
        ttk.Button(buttons, text='Reset all to generated', command=self.reset_all).pack(side='left')
        ttk.Button(buttons, text='Cancel', command=self.cancel).pack(side='right')
        ttk.Button(buttons, text='OK', command=self.ok, style='Primary.TButton').pack(side='right', padx=4)
        ttk.Button(buttons, text='Apply', command=self.apply).pack(side='right')
        top.protocol('WM_DELETE_WINDOW', self.cancel)
        top.bind('<Destroy>', self._destroyed, add='+')
        self.refresh_scaling()
        self._schedule_probe(0)

    # ------------------------------------------------------------------ scaling
    def _build_scaling(self, parent):
        panel, key = self.panel, self.key
        style, default, description, choices, _ = panel.rows[key]['data']
        frame = ttk.LabelFrame(parent, text='Binary scaling (only these change per bit)', padding=8)
        frame.grid(row=0, column=0, sticky='ew')
        frame.columnconfigure(1, weight=1)
        actual, unit = default or (description, '')
        self.auto = 'Auto · ' + actual
        self.labels = {name: param for param, (name, _) in choices.items()}
        param, stored, second = panel.edits.get(key, (None, '', None))
        chosen = choices.get(param, (param, None))[0] if param else self.auto
        if chosen != self.auto and chosen not in self.labels:
            self.labels[chosen] = param
        self.first_var = tk.StringVar(value=chosen)
        self.value_var = tk.StringVar(value=stored if param else si_text(unit))
        self.second_var = tk.StringVar()
        ttk.Label(frame, text='First parameter').grid(row=0, column=0, sticky='w')
        self.first_box = ttk.Combobox(frame, textvariable=self.first_var, values=[self.auto, *self.labels],
                                      state='readonly', width=24)
        self.first_box.grid(row=0, column=1, sticky='w', padx=4)
        ttk.Label(frame, text='bit-0 value').grid(row=0, column=2, sticky='w', padx=(8, 4))
        self.value_entry = ttk.Entry(frame, textvariable=self.value_var, width=10)
        self.value_entry.grid(row=0, column=3, sticky='w')
        if not default and not param:
            self.value_entry.configure(state='disabled')
        ttk.Label(frame, text='Second parameter').grid(row=1, column=0, sticky='w', pady=(4, 0))
        self.second_box = ttk.Combobox(frame, textvariable=self.second_var, state='readonly', width=24)
        self.second_box.grid(row=1, column=1, sticky='w', padx=4, pady=(4, 0))
        self.scaling_note = tk.StringVar()
        ttk.Label(frame, textvariable=self.scaling_note, style='Dim.TLabel', wraplength=700, justify='left').grid(
            row=2, column=0, columnspan=4, sticky='w', pady=(4, 0))
        self.explicit_second = second
        self._fill_second(second)
        self.first_box.bind('<<ComboboxSelected>>', lambda _e: self._first_chosen())
        self.second_box.bind('<<ComboboxSelected>>', lambda _e: self._second_chosen())
        self.value_var.trace_add('write', lambda *_: self._value_edited())
        self.scaling = frame
        self._quiet = False

    def _primary(self):
        selected = self.first_var.get()
        if selected == self.auto:
            default = self.panel.rows[self.key]['data'][1]
            return self.labels.get(default[0]) if default else None
        return self.labels.get(selected)

    def _fill_second(self, second):
        primary = self._primary()
        options = self.panel.second_options(self.key, primary)
        data = self.panel.rows[self.key]['data']
        self.second_labels = {name: param for param, (name, _) in options.items()}
        if second and second not in options:
            self.second_labels[data[3].get(second, (second,))[0]] = second
        self.second_box.configure(values=list(self.second_labels),
                                  state='readonly' if self.second_labels else 'disabled')
        self.second_var.set(next((name for name, param in self.second_labels.items() if param == second),
                                 next(iter(self.second_labels), 'Unavailable')))

    def _first_chosen(self):
        data = self.panel.rows[self.key]['data']
        _, default, _, choices, _ = data
        selected = self.first_var.get()
        param = self.labels.get(selected)
        second = self.second_param() if self.second_touched else self.explicit_second
        if second == param or selected == self.auto:
            second = None                   # Auto restores the construction's sizing, second included
            self.explicit_second, self.second_touched = None, False
        self._fill_second(second)
        self._quiet = True
        try:
            if selected == self.auto:
                self.value_entry.configure(state='normal' if default else 'disabled')
                self.value_var.set(si_text(default[1]) if default else '')
            elif param in choices:
                self.value_entry.configure(state='normal')
                self.value_var.set(si_text(choices[param][1]))
        finally:
            self._quiet = False
        self._schedule_probe()

    def _second_chosen(self):
        self.second_touched = True
        self._schedule_probe()

    def _value_edited(self):
        if self._quiet:
            return
        default = self.panel.rows[self.key]['data'][1]
        if self.first_var.get() == self.auto and default:
            self.first_var.set(default[0])
        self._schedule_probe()

    def second_param(self):
        return self.second_labels.get(self.second_var.get())

    def scaling_choice(self):
        """(param or None for Auto, value text, second or None) as stored in the panel's edits."""
        if self.scaling is None:
            return None
        param = None if self.first_var.get() == self.auto else self.labels.get(self.first_var.get())
        # an explicit first parameter keeps the second shown with it; in Auto only a chosen second is stored
        second = self.second_param() if (param or self.second_touched or self.explicit_second) else None
        return param, (self.value_var.get() if param else ''), second

    def refresh_scaling(self):
        if self.scaling is None or not self.alive():
            return
        row = self.panel.rows.get(self.key)
        if row is not None:
            self.scaling_note.set('\n'.join(x for x in (row['scaling_note'].get(), row['readback'].get(),
                                                       row['pdk_note'].get()) if x))

    # ------------------------------------------------------------------ CDF table
    def _build_table(self, parent):
        outer = ttk.Frame(parent)
        outer.grid(row=2, column=0, sticky='nsew')
        canvas = tk.Canvas(outer, highlightthickness=0, background=fw.BG)
        bar = ttk.Scrollbar(outer, command=canvas.yview)
        bar.pack(side='right', fill='y')
        canvas.pack(side='left', fill='both', expand=True)
        canvas.configure(yscrollcommand=bar.set)
        table = ttk.Frame(canvas)
        window = canvas.create_window(0, 0, anchor='nw', window=table)
        table.bind('<Configure>', lambda _e: canvas.configure(scrollregion=canvas.bbox('all')))
        canvas.bind('<Configure>', lambda e: canvas.itemconfigure(window, width=e.width))
        for widget in (canvas, table):
            widget.bind('<Button-4>', lambda _e: canvas.yview_scroll(-3, 'units'))
            widget.bind('<Button-5>', lambda _e: canvas.yview_scroll(3, 'units'))
        for col, (text, weight) in enumerate((('', 0), ('Parameter', 1), ('Value', 0), ('Units', 0),
                                              ('PDK value', 0), ('', 0))):
            ttk.Label(table, text=text, style='Dim.TLabel').grid(row=0, column=col, sticky='w', padx=3)
            table.columnconfigure(col, weight=weight)
        self.fields = {}
        self.table = table
        self.empty_note = None
        for name, info in self.cdf.items():
            self._add_field(name, info)
        if not self.cdf:
            self.empty_note = ttk.Label(table, text='The binding has no CDF metadata for this master; the PDK callback '
                                        'preview lists its fields when a workspace is attached.', style='Dim.TLabel',
                                        wraplength=600)
            self.empty_note.grid(row=1, column=0, columnspan=6, sticky='w')

    def _add_field(self, name, info):
        table = self.table
        line = len(self.fields) + 1
        if self.empty_note is not None:
            self.empty_note.destroy()
            self.empty_note = None
        mark = tk.StringVar(value='●' if name in self.fixed else '')
        ttk.Label(table, textvariable=mark, foreground=fw.WARN, width=2).grid(row=line, column=0)
        prompt = info.get('prompt')
        ttk.Label(table, text=('%s (%s)' % (prompt, name)) if prompt and prompt != name else name,
                  wraplength=260).grid(row=line, column=1, sticky='w', padx=3)
        base = self.written.get(name, info.get('default'))
        value = self.fixed.get(name, base)
        owned = name in self.owned
        if _is_bool(info):
            var = tk.BooleanVar(value=value if isinstance(value, bool) else _truth(value))
            widget = ttk.Checkbutton(table, variable=var)
        else:
            var = tk.StringVar(value=_text(value))
            widget = ttk.Entry(table, textvariable=var, width=16)
        widget.grid(row=line, column=2, sticky='w', padx=3, pady=1)
        if owned:
            widget.configure(state='disabled')
        units = tk.StringVar(value=_units(info.get('units')))
        ttk.Label(table, textvariable=units, style='Dim.TLabel').grid(row=line, column=3, sticky='w', padx=3)
        pdk_value = tk.StringVar(value='per bit (scaling)' if owned else '')
        ttk.Label(table, textvariable=pdk_value, style='Dim.TLabel', wraplength=170).grid(
            row=line, column=4, sticky='w', padx=3)
        reset = ttk.Button(table, text='Reset', width=6, command=lambda n=name: self.reset(n))
        reset.grid(row=line, column=5, padx=3)
        if owned:
            reset.configure(state='disabled')
        self.fields[name] = {'var': var, 'mark': mark, 'units': units, 'pdk': pdk_value, 'widget': widget,
                             'info': info, 'base': base, 'owned': owned, 'prompt': prompt}
        var.trace_add('write', lambda *_, n=name: self.edited(n))

    def value(self, name):
        field = self.fields[name]
        raw = field['var'].get()
        return bool(raw) if _is_bool(field['info']) else str(raw).strip()

    def edited(self, name):
        if getattr(self, '_resetting', False):
            return
        field = self.fields[name]
        value = self.value(name)
        if value == '' and not _is_bool(field['info']):
            self.fixed.pop(name, None)
        else:
            self.fixed[name] = value
        field['mark'].set('●' if name in self.fixed else '')
        self._schedule_probe()

    def set_value(self, name, value):
        """Edit one CDF field as the user would (tests, scripts)."""
        self.fields[name]['var'].set(value)

    def reset(self, name):
        field = self.fields[name]
        self._resetting = True
        try:
            base = field['base']
            if _is_bool(field['info']):
                field['var'].set(base if isinstance(base, bool) else _truth(base))
            else:
                field['var'].set(_text(base))
        finally:
            self._resetting = False
        self.fixed.pop(name, None)
        field['mark'].set('')
        self._schedule_probe()

    def reset_all(self):
        for name in list(self.fields):
            if not self.fields[name]['owned']:
                self.reset(name)

    # ------------------------------------------------------------------ PDK callbacks (background, never blocking)
    def writes(self):
        """What the native export would write for bit 0 with this dialog's settings."""
        out = dict(self.written)
        for name, value in self.fixed.items():
            if name not in self.owned:
                out[name] = value
        return out

    def _probe_target(self):
        project_binding = self.panel._probe_binding(self.panel.realized[1], self.binding)
        mapping = project_binding.get('cds_lib') or project_binding.get('workspace')
        if not mapping or not pdk.workspace_mapping(mapping).is_file():
            return None, None
        profile = pdk.virtuoso_profile(fallback=self.binding.get('profile'))
        return project_binding, profile

    def _schedule_probe(self, delay=PROBE_DELAY_MS):
        if not self.alive():
            return
        if self.probe_after is not None:
            self.top.after_cancel(self.probe_after)
        self.probe_after = self.top.after(delay, self._start_probe)

    def _start_probe(self):
        self.probe_after = None
        if not self.alive():
            return
        binding, profile = self._probe_target()
        if binding is None or profile is None or not self.device.get('library') or self.inst.get('ideal'):
            self.status.set('PDK callbacks run when a Virtuoso workspace is attached (Device binding page). '
                            'Values are written as entered; the native export reports what the PDK keeps.')
            return
        if self.probe_thread is not None and self.probe_thread.is_alive():
            self._schedule_probe()          # one job at a time; the latest edit runs next
            return
        writes = self.writes()
        role = self.inst['role']
        self.probe_cancel = cancel = threading.Event()
        runtime = self.app.runtime / 'cdf-probe'
        self.status.set('Running the PDK CDF callbacks in the background…')

        def work():
            try:
                row = self.dp.probe_device(binding, self.device, role, writes, profile=profile, runtime=runtime,
                                           cancel_event=cancel)
                self.events.put((writes, row, None))
            except Exception as error:  # noqa: BLE001 - shown as a warning, never fatal
                self.events.put((writes, None, str(error).splitlines()[0] if str(error) else repr(error)))

        self.probe_thread = threading.Thread(target=work, name='vco-device-settings-probe', daemon=True)
        self.probe_thread.start()
        self.top.after(150, self._poll)

    def _poll(self):
        if not self.alive():
            return
        try:
            writes, row, error = self.events.get_nowait()
        except queue.Empty:
            self.top.after(150, self._poll)
            return
        if error:
            self.status.set('PDK callback preview unavailable: ' + error)
            self.app._log('WARN', 'Device settings PDK preview: ' + error)
            return
        self.show_result(writes, row)

    def show_result(self, writes, row):
        """Show a probe readback: the PDK's value of every field, prompts / units from the CDF, clamps as warnings."""
        self.result = row
        for name, entry in (row.get('fields') or {}).items():
            if name in HIDDEN:
                continue
            field = self.fields.get(name)
            if field is None:
                # a field the binding's CDF metadata did not list: the PDK's readback adds it (prompt, default)
                info = {'type': 'boolean' if entry.get('value') in ('t', 'nil', True, False) and
                        entry.get('default') in ('t', 'nil', True, False, None) else 'string',
                        'prompt': entry.get('prompt'), 'units': entry.get('units'), 'default': entry.get('value')}
                self.cdf[name] = info
                self._add_field(name, info)
                field = self.fields[name]
            elif entry.get('prompt') and not field['prompt']:
                field['prompt'] = entry['prompt']
            if entry.get('units'):
                field['units'].set(_units(entry['units']))
            if not field['owned']:
                field['pdk'].set(_text(entry.get('value')))
                if name not in self.written and name not in self.fixed and entry.get('value') is not None:
                    # a field the export does not write (a callback total, a PDK default): show the PDK's value
                    field['base'] = entry['value']
                    self._resetting = True
                    try:
                        field['var'].set(_truth(entry['value']) if _is_bool(field['info']) else _text(entry['value']))
                    finally:
                        self._resetting = False
        clamps = self.dp.clamps(row)
        lines = ['Warning: PDK changed %s %s → %s (the PDK value is used)' % (name, req, act)
                 for name, req, act in clamps]
        lines += ['Warning: PDK callback failed: ' + error for error in row.get('callback_errors') or []]
        self.warning.set('\n'.join(lines))
        if clamps or row.get('callback_errors'):
            self.app._log('WARN', 'Device settings %s.%s: %s' % (self.key[0], self.key[1], '; '.join(lines)))
        self.status.set('PDK values after the CDF callbacks (%d fields).' % len(row.get('fields') or {}))

    # ------------------------------------------------------------------ store
    def apply(self):
        module, slot = self.key
        choice = self.scaling_choice()
        if choice is not None:
            param, value, second = choice
            if param is None and not second:
                self.panel.edits.pop(self.key, None)
            else:
                self.panel.edits[self.key] = (param, value, second)
        fixed = {name: value for name, value in self.fixed.items() if name not in self.owned}
        self.panel.set_fixed(module, slot, fixed)
        self.app._log('INFO', 'Device settings %s.%s applied: %s' % (
            module, slot, ', '.join('%s=%s' % (k, _text(v)) for k, v in fixed.items()) or 'no fixed parameters'))

    def ok(self):
        self.apply()
        self.close()

    def cancel(self):
        self.close()

    def alive(self):
        try:
            return bool(self.top.winfo_exists())
        except tk.TclError:
            return False

    def close(self):
        if self.probe_cancel is not None:
            self.probe_cancel.set()
        if self.probe_after is not None and self.alive():
            self.top.after_cancel(self.probe_after)
            self.probe_after = None
        if self.panel.dialogs.get(self.key) is self:
            self.panel.dialogs.pop(self.key, None)
        if self.alive():
            self.top.destroy()

    def _destroyed(self, event):
        if event.widget is self.top and self.panel.dialogs.get(self.key) is self:
            self.panel.dialogs.pop(self.key, None)
