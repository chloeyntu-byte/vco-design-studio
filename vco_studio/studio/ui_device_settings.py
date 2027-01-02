"""Device settings dialog of the Design tab (one window per device of a circuit module).

Top: the first and second scaling parameter of an array device (binary scaling changes only these per bit; Auto
lets the array construction decide) and whether the first grows or shrinks as the bit weight grows. Below: every CDF
parameter of the bound master (name, prompt and units from the CDF, the value the generator writes for bit 0,
editable). The first and second parameter are edited in their own rows, marked 1st / 2nd: that is the value of bit 0.
The other edited fields are the device's fixed parameters
(project ``device_parameters``, device_params.py): every bit of the module gets them.

An edit changes nothing but its own field. Apply (or OK) stores all edits in the project at once; the design, its
summary and diagram follow, and the PDK's CDF callbacks run on the new values in a background Virtuoso job when a
workspace is attached: the window then shows the values the PDK keeps and any clamp as a warning. Nothing here blocks:
the PDK value is used. A field the PDK computes from others (the width of a FinFET finger from its fins, a total) is
shown and cannot be edited. Cancel, or closing the window, drops the edits. docs/UI.md "Side panel".
"""
import queue
import threading
import tkinter as tk
from tkinter import ttk

from ..kernel import array_scaling, pdk, pdkparams
from ..kernel.vendored import fieldwork_tk as fw
from ..kernel.common import evaluate_expression, si_text
from .ui_widgets import dialog_header, size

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
        for table in panel.rows[key]['data'][3:] if key in panel.rows else ():
            for name, _value in table.values():
                self.cdf.setdefault(name, {'type': 'string'})
        self.fixed = dict((panel.fixed.get(module) or {}).get(slot) or {})
        self.events = queue.SimpleQueue()
        self.probe_after = None
        self.probe_thread = None
        self.probe_cancel = None
        self.result = None
        self.last_writes = None
        self.dirty = False                      # edits that Apply has not stored yet
        self.computed = {}                      # {field: [fields the PDK computes it from]}
        fin = self.device.get('fin') or {}
        if fin.get('width'):
            self.computed[fin['width']] = [fin.get('parameter')]

        top = self.top = tk.Toplevel(self.app.root)
        top.title('Device settings — %s · %s' % (MODULE_NAMES.get(module, module), device_label(module, slot)))
        size(top, 820, 720, at='+80+60')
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
        ttk.Label(body, text='CDF parameters (● = fixed for every bit; 1st / 2nd = scaling, the value is bit 0)',
                  style='Section.TLabel').grid(row=1, column=0, sticky='w', pady=(8, 2))
        self._build_table(body)
        self.opened_roles = set(self.roles())
        self._show_roles()
        self._lock_computed()
        self._show_preview()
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
        self.edit_note = tk.StringVar()
        ttk.Label(buttons, textvariable=self.edit_note, foreground=fw.WARN).pack(side='right', padx=8)
        top.protocol('WM_DELETE_WINDOW', self.cancel)
        top.bind('<Destroy>', self._destroyed, add='+')
        self.refresh_scaling()
        self._schedule_probe(0)

    # ------------------------------------------------------------------ scaling
    def _build_scaling(self, parent):
        """First / second parameter and direction. Their bit-0 values are edited in their own rows of the table."""
        frame = ttk.LabelFrame(parent, text='Binary scaling (only these change per bit)', padding=8)
        frame.grid(row=0, column=0, sticky='ew')
        frame.columnconfigure(3, weight=1)
        self.first_var, self.second_var, self.direction_var = tk.StringVar(), tk.StringVar(), tk.StringVar()
        self.labels, self.second_labels = {}, {}
        ttk.Label(frame, text='First parameter').grid(row=0, column=0, sticky='w')
        self.first_box = ttk.Combobox(frame, textvariable=self.first_var, state='readonly', width=24)
        self.first_box.grid(row=0, column=1, sticky='w', padx=4)
        ttk.Label(frame, text='as the bit grows').grid(row=0, column=2, sticky='w', padx=(8, 4))
        self.direction_box = ttk.Combobox(frame, textvariable=self.direction_var, state='readonly', width=30)
        self.direction_box.grid(row=0, column=3, sticky='w')
        ttk.Label(frame, text='Second parameter').grid(row=1, column=0, sticky='w', pady=(4, 0))
        self.second_box = ttk.Combobox(frame, textvariable=self.second_var, state='readonly', width=24)
        self.second_box.grid(row=1, column=1, sticky='w', padx=4, pady=(4, 0))
        ttk.Label(frame, text='takes over when the first reaches a PDK limit', style='Dim.TLabel').grid(
            row=1, column=2, columnspan=2, sticky='w', padx=(8, 0), pady=(4, 0))
        self.preview = tk.StringVar()
        ttk.Label(frame, textvariable=self.preview, wraplength=760, justify='left').grid(
            row=2, column=0, columnspan=4, sticky='w', pady=(6, 0))
        self.scaling_note = tk.StringVar()
        ttk.Label(frame, textvariable=self.scaling_note, style='Dim.TLabel', wraplength=760, justify='left').grid(
            row=3, column=0, columnspan=4, sticky='w', pady=(4, 0))
        self.scaling = frame
        self._load_scaling()
        self.first_box.bind('<<ComboboxSelected>>', lambda _e: self._first_chosen())
        self.second_box.bind('<<ComboboxSelected>>', lambda _e: self._second_chosen())
        self.direction_box.bind('<<ComboboxSelected>>', lambda _e: self._direction_chosen())

    def _load_scaling(self):
        """The panel's stored choice in the three boxes; the bit-0 texts wait for their table rows."""
        from .ui_array import NO_EDIT, Edit
        _style, default, description, choices, _ = self.panel.rows[self.key]['data']
        edit = Edit(*self.panel.edits.get(self.key, NO_EDIT))
        self.auto = 'Auto · ' + (default or (description, ''))[0]
        self.labels = {name: param for param, (name, _) in choices.items()}
        chosen = choices.get(edit.param, (edit.param, None))[0] if edit.param else self.auto
        if chosen != self.auto and chosen not in self.labels:
            self.labels[chosen] = edit.param
        self.first_box.configure(values=[self.auto, *self.labels])
        self.first_var.set(chosen)
        self.first_text = edit.value if edit.param else None        # None = the generated value
        self.second_text = edit.second_value or None
        self.explicit_second, self.second_touched = edit.second, False
        self._fill_second(edit.second)
        self._fill_direction(edit.direction)
        self.stored_choice = self.scaling_choice()

    def _primary(self):
        selected = self.first_var.get()
        if selected == self.auto:
            default = self.panel.rows[self.key]['data'][1]
            return self.labels.get(default[0]) if default else None
        return self.labels.get(selected)

    def first_name(self):
        """CDF name of the first parameter (Auto: the one the construction starts from), or None."""
        param = self._primary()
        return next((name for name, canon in self.labels.items() if canon == param), None) if param else None

    def second_name(self):
        name = self.second_var.get()
        return name if name in self.second_labels else None

    def roles(self):
        """{CDF name: 'first' | 'second'} of the rows that carry the scaling."""
        if self.scaling is None:
            return {}
        return {name: role for name, role in ((self.second_name(), 'second'), (self.first_name(), 'first')) if name}

    @property
    def value_var(self):
        """The entry of the first parameter (its own row in the table)."""
        return self.fields[self.first_name()]['var']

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

    def _fill_direction(self, direction):
        param = self._primary()
        words = {'up': 'larger (×2 per bit)', 'down': 'smaller (÷2 per bit)'}
        auto = self.panel.automatic_direction(self.key, param) if param else 'up'
        self.directions = {'Auto · ' + words[auto]: None, words['up']: 'up', words['down']: 'down'}
        self.direction_box.configure(values=list(self.directions), state='readonly' if param else 'disabled')
        self.direction_var.set(next(k for k, v in self.directions.items() if v == direction))

    def direction(self):
        return self.directions.get(self.direction_var.get())

    def _first_chosen(self):
        selected = self.first_var.get()
        param = self.labels.get(selected)
        second = self.second_param() if self.second_touched else self.explicit_second
        if second == param or selected == self.auto:
            second = None                   # Auto restores the construction's sizing, second included
            self.explicit_second, self.second_touched, self.second_text = None, False, None
        self.first_text = None
        self._fill_second(second)
        self._fill_direction(None)
        self._show_roles()
        self._edited()

    def _second_chosen(self):
        self.second_touched = True
        self.second_text = None
        self._show_roles()
        self._edited()

    def _direction_chosen(self):
        if self.direction() and self.first_var.get() == self.auto:
            self._make_explicit()
        self._edited()

    def _make_explicit(self):
        """An edit of the first parameter's value or direction leaves Auto: the same parameter, chosen explicitly."""
        name, direction = self.first_name(), self.direction()
        if name:
            self.first_var.set(name)
            self._fill_direction(direction)

    def second_param(self):
        return self.second_labels.get(self.second_var.get())

    def _generated(self, name):
        """Generated bit-0 value of a scaling parameter as text."""
        data = self.panel.rows[self.key]['data']
        for table in (data[3], data[4]):
            for actual, value in table.values():
                if actual == name:
                    return si_text(value)
        return ''

    def scaling_choice(self):
        """(param or None for Auto, value text, second or None, direction or None, second value text) as stored in the
        panel's edits."""
        if self.scaling is None:
            return None
        param = None if self.first_var.get() == self.auto else self.labels.get(self.first_var.get())
        # an explicit first parameter keeps the second shown with it; in Auto only a chosen second is stored
        second = self.second_param() if (param or self.second_touched or self.explicit_second or self.second_text) else None
        value = (self.first_text if self.first_text is not None else self._generated(self.first_name())) if param else ''
        return param, value, second, self.direction() if param else None, (self.second_text or '') if second else ''

    def refresh_scaling(self):
        if self.scaling is None or not self.alive():
            return
        row = self.panel.rows.get(self.key)
        if row is not None:
            self.scaling_note.set('\n'.join(x for x in (row['scaling_note'].get(), row['readback'].get(),
                                                       row['pdk_note'].get()) if x))
        if not self.dirty:
            self._show_preview()

    def _show_preview(self):
        """Which way the first parameter goes, bit by bit (as applied)."""
        if self.scaling is None:
            return
        name, param = self.first_name(), self._primary()
        if not param:
            self.preview.set('')
            return
        realized = self.panel.bit_values(self.key, param)
        if self.scaling_choice() == self.stored_choice and realized:
            values = realized                       # as generated, PDK limits and the second parameter included
        else:
            value = pdkparams._number(self.scaling_choice()[1] or self._generated(name))
            if value is None:
                self.preview.set('')
                return
            down = (self.direction() or self.panel.automatic_direction(self.key, param)) == 'down'
            bits = self.panel.bits(self.key)
            values = [(k, value / 2 ** k if down else value * 2 ** k) for k in range(bits)]
        texts = [si_text(v) for _, v in values]
        if len(values) < 2:
            self.preview.set('%s = %s in the unit cell; bit k uses 2^k units.' % (name, texts[0]))
        elif len(set(texts)) == 1:
            self.preview.set('%s = %s in every bit: the array construction carries the weight.' % (name, texts[0]))
        else:
            self.preview.set('%s, bit 0 to bit %d: %s' % (name, values[-1][0], '  →  '.join(texts)))

    def _show_roles(self):
        """Marks and states of the table rows for the current first / second choice. A row that stops being one of them
        shows its generated value again."""
        roles = self.roles()
        for name, field in self.fields.items():
            role, was = roles.get(name), field['role']
            field['role'] = role
            blocked = role is None and name in self.owned and name not in self.opened_roles
            if role:
                self.fixed.pop(name, None)
                text = {'first': self.first_text, 'second': self.second_text}[role]
                if text is None and was != role:
                    text = self._generated(name)
                if text is not None and text != field['var'].get():
                    self._put(name, text)
            elif was:
                self._put(name, field['base'])
            if blocked != field['blocked']:
                field['blocked'] = blocked
                field['widget'].configure(state='disabled' if blocked else 'normal')
                field['reset'].configure(state='disabled' if blocked else 'normal')
                field['pdk'].set('per bit (scaling)' if blocked else '')
            self._mark(name)

    def _mark(self, name):
        field = self.fields[name]
        field['mark'].set({'first': '1st', 'second': '2nd'}.get(field['role']) or ('●' if name in self.fixed else ''))

    def _put(self, name, value):
        """Show a value without taking it for an edit."""
        field = self.fields[name]
        self._resetting = True
        try:
            field['var'].set((value if isinstance(value, bool) else _truth(value)) if _is_bool(field['info'])
                             else _text(value))
        finally:
            self._resetting = False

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
        ttk.Label(table, textvariable=mark, foreground=fw.WARN, width=4).grid(row=line, column=0)
        prompt = info.get('prompt')
        ttk.Label(table, text=('%s (%s)' % (prompt, name)) if prompt and prompt != name else name,
                  wraplength=260).grid(row=line, column=1, sticky='w', padx=3)
        base = self.written.get(name, self._pdk_width().get(name, info.get('default')))
        value = self.fixed.get(name, base)
        if _is_bool(info):
            var = tk.BooleanVar(value=value if isinstance(value, bool) else _truth(value))
            widget = ttk.Checkbutton(table, variable=var)
        else:
            var = tk.StringVar(value=_text(value))
            widget = ttk.Entry(table, textvariable=var, width=16)
        widget.grid(row=line, column=2, sticky='w', padx=3, pady=1)
        units = tk.StringVar(value=_units(info.get('units')))
        ttk.Label(table, textvariable=units, style='Dim.TLabel').grid(row=line, column=3, sticky='w', padx=3)
        shown = ttk.Frame(table)
        shown.grid(row=line, column=4, sticky='w', padx=3)
        pdk_value, note = tk.StringVar(), tk.StringVar()
        ttk.Label(shown, textvariable=pdk_value, style='Dim.TLabel', wraplength=170).pack(side='left')
        ttk.Label(shown, textvariable=note, style='Dim.TLabel', wraplength=170).pack(side='left')
        reset = ttk.Button(table, text='Reset', width=6, command=lambda n=name: self.reset(n))
        reset.grid(row=line, column=5, padx=3)
        self.fields[name] = {'var': var, 'mark': mark, 'units': units, 'pdk': pdk_value, 'widget': widget,
                             'info': info, 'base': base, 'role': None, 'blocked': False, 'reset': reset, 'prompt': prompt,
                             'computed': False, 'note': note}
        var.trace_add('write', lambda *_, n=name: self.edited(n))

    def _pdk_width(self):
        """{width field: text} of a FinFET device: the finger width the PDK computes for the fins of the design."""
        name = (self.device.get('fin') or {}).get('width')
        return {name: si_text(self.inst['parameters']['w'])} if name and 'w' in self.inst['parameters'] else {}

    def value(self, name):
        field = self.fields[name]
        raw = field['var'].get()
        return bool(raw) if _is_bool(field['info']) else str(raw).strip()

    def edited(self, name):
        if getattr(self, '_resetting', False):
            return
        field = self.fields[name]
        value = self.value(name)
        if field['role']:
            # the value of a scaling parameter: bit 0, not a value fixed for every bit
            text = str(value) or None
            if field['role'] == 'first':
                self.first_text = text
                if text and self.first_var.get() == self.auto:
                    self._make_explicit()
            else:
                self.second_text = text
            self._edited()
            return
        if value == '' and not _is_bool(field['info']):
            self.fixed.pop(name, None)
        else:
            self.fixed[name] = value
            fin = self.device.get('fin') or {}
            if name in (fin.get('parameter'), fin.get('width')):
                other = fin['width'] if name == fin.get('parameter') else fin['parameter']
                if other and self.fixed.pop(other, None) is not None:
                    self._mark(other)               # one of the two decides: the last one edited
        self._mark(name)
        self._edited()

    def _edited(self):
        """Something in the window differs from the design: nothing else moves until Apply."""
        self.dirty = True
        self.edit_note.set('Edited, not applied')

    def _applied(self):
        self.dirty = False
        self.edit_note.set('')

    def _lock_computed(self):
        """Fields the PDK computes cannot be edited; a value an earlier project fixed for one is dropped."""
        for name, drivers in self.computed.items():
            field = self.fields.get(name)
            if field is None or field['role'] or field['computed']:
                continue
            field['computed'] = True
            field['widget'].configure(state='disabled')
            field['reset'].configure(state='disabled')
            field['note'].set(' · set by the PDK' + (' from ' + ', '.join(filter(None, drivers)) if any(drivers or ()) else ''))
            if self.fixed.pop(name, None) is not None:
                self.app._log('WARN', 'Device settings %s.%s: %s is computed by the PDK; its fixed value is dropped with '
                              'the next Apply' % (*self.key, name))
                self._edited()
            self._mark(name)

    def set_value(self, name, value):
        """Edit one CDF field as the user would (tests, scripts)."""
        self.fields[name]['var'].set(value)

    def reset(self, name):
        field = self.fields[name]
        if field['role']:
            if field['role'] == 'first':
                self.first_text = None
            else:
                self.second_text = None
            self._put(name, self._generated(name))
        else:
            self._put(name, field['base'])
            self.fixed.pop(name, None)
            self._mark(name)
        self._edited()

    def reset_all(self):
        for name in list(self.fields):
            if not self.fields[name]['blocked'] and not self.fields[name]['computed']:
                self.reset(name)

    # ------------------------------------------------------------------ PDK callbacks (background, never blocking)
    def writes(self):
        """What the native export would write for bit 0 with this dialog's settings."""
        out = dict(self.written)
        # the scaling parameters through the canonical values, so that a field derived from them follows
        inst = dict(self.inst, parameters=dict(self.inst['parameters']))
        choice = self.scaling_choice()
        changed = False
        for param, text in ((choice[0], choice[1]), (choice[2], choice[4])) if choice else ():
            number = pdkparams._number(text) if param and text else None
            if number is not None:
                array_scaling._write(inst, self.device, param, number)
                changed = True
        if changed:
            out.update(self.dp.written_values(inst, self.device))
        out.update({name: value for name, value in self.fixed.items() if not self._scaled(name)})
        return out

    def _scaled(self, name):
        """The scaling sets this field (per bit): it takes no fixed value."""
        field = self.fields.get(name)
        return bool(field and (field['blocked'] or field['role']))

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
        if profile is not None and binding is not None and not self.panel.may_read():
            self.status.set('PDK callbacks run after a work library is selected (Device binding page) or after Read device '
                            'values from the PDK. Values are written as entered; the native export reports what the PDK keeps.')
            return
        if binding is None or profile is None or not self.device.get('library') or self.inst.get('ideal'):
            self.status.set('PDK callbacks run when a Virtuoso workspace is attached (Device binding page). '
                            'Values are written as entered; the native export reports what the PDK keeps.')
            return
        if self.probe_thread is not None and self.probe_thread.is_alive():
            self._schedule_probe()          # one job at a time; the latest edit runs next
            return
        writes = self.writes()
        if writes == self.last_writes:
            return                                  # these values are on screen already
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
        self.last_writes = writes
        self.show_result(writes, row)
        if not self.dirty and self.writes() != writes and self.probe_after is None:
            self._schedule_probe()                  # applied while the callbacks ran

    def show_result(self, writes, row):
        """Show a probe readback: the PDK's value of every field, prompts / units from the CDF, clamps as warnings."""
        self.result = row
        edited = {name for name, field in self.fields.items() if self.dirty and field['mark'].get()}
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
            if not field['blocked']:
                field['pdk'].set(_text(entry.get('value')))
                if (not field['role'] and name not in self.fixed and name not in edited
                        and entry.get('value') is not None):
                    # a field nobody set here (a callback result such as the total C or R, a PDK default, a generated
                    # value the PDK snapped): show what the PDK makes of the current edits
                    if name not in self.written:
                        field['base'] = entry['value']
                    self._put(name, entry['value'])
        for name in row.get('locked') or ():
            self.computed.setdefault(name, [])
        self.computed.update({name: list(drivers) for name, drivers in (row.get('computed') or {}).items()})
        self._lock_computed()
        clamps = self.dp.clamps(row)
        lines = ['Warning: PDK changed %s %s → %s (the PDK value is used)' % (name, req, act)
                 for name, req, act in clamps]
        lines += ['Warning: PDK callback failed: ' + error for error in row.get('callback_errors') or []]
        self.warning.set('\n'.join(lines))
        if clamps or row.get('callback_errors'):
            self.app._log('WARN', 'Device settings %s.%s: %s' % (self.key[0], self.key[1], '; '.join(lines)))
        self.status.set('PDK values of the applied settings, after the CDF callbacks (%d fields).' % len(row.get('fields') or {}))

    # ------------------------------------------------------------------ after the panel redrew the design
    def sync(self):
        """Follow the design the panel just realized. The window stays as it is: only values the generator changed are
        shown again, nothing the user set is touched, and the PDK callbacks run only when the values differ from those
        already shown."""
        if not self.alive():
            return
        graph, resolved = self.panel.realized
        group = self.panel.members.get(self.key) or []
        if not group or resolved is None:
            return
        device = self.dp.device_of(group[0][1], resolved['binding'])
        if any(device.get(k) != self.device.get(k) for k in ('library', 'cell', 'view')):
            self.close()                            # another master is bound: other parameters
            return
        self.inst, self.binding, self.device = group[0][1], resolved['binding'], device
        self.owned = self.dp.scaled_names(group, self.binding) if self.key[0] in self.dp.SCALED else set()
        before, self.written = self.written, self.dp.written_values(self.inst, self.device)
        for name, value in self.written.items():
            field = self.fields.get(name)
            if field is None:
                self.cdf.setdefault(name, {'type': 'string'})
                self._add_field(name, self.cdf[name])
            elif value != before.get(name):
                field['base'] = value
                if name not in self.fixed and not field['role']:
                    self._put(name, value)
        for name, value in self._pdk_width().items():
            if name in self.fields and value != self.fields[name]['base']:
                self.fields[name]['base'] = value
                self._put(name, value)
        if self.scaling is not None and self.key in self.panel.rows:
            if self.scaling_choice() == self.stored_choice:
                self.opened_roles = set(self.roles())
            self._show_roles()
        self.refresh_scaling()
        if not self.dirty and self.last_writes is not None and self.writes() != self.last_writes:
            self._schedule_probe()

    # ------------------------------------------------------------------ store
    def _wrong_entry(self):
        """Message for the first edited field that holds a number in the design and no number now ('' without one). An
        expression of the PDK (iPar, pPar) is left to it."""
        def number(text):
            try:
                return isinstance(evaluate_expression(str(text)), (int, float))
            except Exception:  # noqa: BLE001 - whatever the parser says, it is no number
                return False
        for name, field in self.fields.items():
            value = self.value(name)
            if (name in self.fixed or field['role']) and isinstance(value, str) and value and '(' not in value \
                    and number(field['base']) and not number(value):
                return '%s: %s is not a number (the design has %s)' % (name, value, field['base'])
        return ''

    def apply(self):
        """Write the edits into the design. False, with the reason in the window, when an entry is wrong."""
        wrong = self._wrong_entry()
        if wrong:
            self.edit_note.set(wrong + ' · nothing applied')
            self.app._log('WARN', 'Device settings %s.%s: %s' % (*self.key, wrong))
            return False
        module, slot = self.key
        choice = self.scaling_choice()
        if choice is not None:
            self.panel.store_scaling(self.key, *choice)
            self.stored_choice = choice
        fixed = {name: value for name, value in self.fixed.items() if not self._scaled(name)}
        self.panel.set_fixed(module, slot, fixed)
        self.app._log('INFO', 'Device settings %s.%s applied: %s' % (
            module, slot, ', '.join('%s=%s' % (k, _text(v)) for k, v in fixed.items()) or 'no fixed parameters'))
        self._applied()
        self._schedule_probe(0 if self.panel.pending is None else PROBE_DELAY_MS)
        return True

    def ok(self):
        if self.apply():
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
        if event.widget is self.top and self.probe_after is not None:
            self.top.after_cancel(self.probe_after)     # closed with the main window: nothing left to run
            self.probe_after = None
        if event.widget is self.top and self.panel.dialogs.get(self.key) is self:
            self.panel.dialogs.pop(self.key, None)
