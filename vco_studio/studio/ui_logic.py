"""Size dialog of a circuit module's logic circuits (the inverters that drive its switches), one window per module.

Finger width (or fins where the PDK computes the width from them), length, fingers and multiplier of the NMOS and the
PMOS at bit 0, and per polarity how the device goes over the bits: larger with the bit, or one size for all bits. An
empty field keeps the size of the topology. As in the device settings, nothing changes before Apply (or OK); Cancel or
closing the window drops the edits. docs/UI.md "Side panel"."""

import tkinter as tk
from tkinter import ttk

from ..kernel import logic
from ..kernel.common import si_text
from ..kernel.vendored import fieldwork_tk as fw
from .ui_widgets import dialog_header

ROLES = (('nmos', 'NMOS'), ('pmos', 'PMOS'))
BITS_TEXT = {'scale': 'larger with the bit (×2)', 'same': 'same size for all bits'}
FIELDS = (('w', 'Finger width'), ('nfin', 'Fins per finger'), ('l', 'Length'), ('nf', 'Fingers'), ('m', 'Multiplier'))


def summary(info, config):
    """Text of a module's inverter line: bit-0 size and what the bits do, per polarity."""
    lines = []
    for role, label in ROLES:
        data = info[role]
        p = data['parameters']
        size = 'W %s · nf %s' % (si_text(p['w']), si_text(p.get('nf', 1)))
        if data['fin']:
            from ..kernel import pdkparams
            size = 'fins %d (W %s) · nf %s' % (pdkparams.fin_count(data['fin'], p.get('nfin'), p['w']), si_text(p['w']),
                                               si_text(p.get('nf', 1)))
        widths = {float(q['w']) * float(q.get('nf', 1)) * float(q.get('m', 1)) for _, q in data['bits']}
        bits = ('one per unit' if not info['per_bit'] else 'all bits the same' if len(widths) == 1 else
                'total W %s → %s over the bits' % (si_text(min(widths)), si_text(max(widths))))
        lines.append('%s %s: %s · L %s · %s' % (label, data['cell'], size, si_text(p['l']), bits) +
                     ('' if (config or {}).get(role) else ' (topology)'))
    return '\n'.join(lines)


class LogicDialog:
    def __init__(self, panel, module):
        from .ui_array import MODULE_NAMES
        self.panel, self.module, self.app = panel, module, panel.app
        info = panel.logic_info(module)
        if info is None:
            raise ValueError('No inverter in %s: load a binding first' % module)
        config = panel.logic.get(module) or {}
        top = self.top = tk.Toplevel(self.app.root)
        top.title('Logic circuits — ' + MODULE_NAMES.get(module, module))
        top.transient(self.app.root)
        top.geometry('+90+90')
        dialog_header(top, 'Inverters', '%s · drivers of its switches' % MODULE_NAMES.get(module, module)).pack(fill='x')
        body = ttk.Frame(top, padding=12)
        body.pack(fill='both', expand=True)
        body.columnconfigure(1, weight=1)
        body.columnconfigure(2, weight=1)
        self.vars = {}
        for column, (role, label) in enumerate(ROLES, start=1):
            ttk.Label(body, text=label, style='Section.TLabel').grid(row=0, column=column, sticky='w', padx=4)
            ttk.Label(body, text=info[role]['cell'], style='Dim.TLabel').grid(row=1, column=column, sticky='w', padx=4)
        ttk.Label(body, text='Device').grid(row=1, column=0, sticky='w')
        self.generated = {}
        fins = {role: info[role]['fin'] for role, _ in ROLES}
        for row, (field, label) in enumerate(FIELDS, start=2):
            if field == 'nfin' and not any(fins.values()) or field == 'w' and all(fins.values()):
                continue
            ttk.Label(body, text=label).grid(row=row, column=0, sticky='w', pady=2)
            for column, (role, _) in enumerate(ROLES, start=1):
                if field == 'nfin' and not fins[role] or field == 'w' and fins[role]:
                    continue
                self.generated[role, field] = self._shown(info[role], field)
                var = tk.StringVar(value=self.generated[role, field])
                ttk.Entry(body, textvariable=var, width=24).grid(row=row, column=column, sticky='ew', padx=4, pady=2)
                self.vars[role, field] = var
        ttk.Label(body, text='Over the bits').grid(row=8, column=0, sticky='w', pady=2)
        self.per_bit = info['per_bit']
        for column, (role, _) in enumerate(ROLES, start=1):
            mode = (config.get(role) or {}).get('bits', logic.default_bits(module))
            var = tk.StringVar(value=BITS_TEXT[mode] if self.per_bit else 'one per identical unit')
            ttk.Combobox(body, textvariable=var, values=list(BITS_TEXT.values()), width=24,
                         state='readonly' if self.per_bit else 'disabled').grid(row=8, column=column, sticky='ew', padx=4)
            self.vars[role, 'bits'] = var
        ttk.Label(body, style='Dim.TLabel', wraplength=520, justify='left', text=(
            'Values are per device at bit 0; an empty field takes the size of the topology. '
            + ('' if self.per_bit else 'A replicate bank repeats one unit with its inverter, so every bit has 2^k '
               'inverters of this size. ') + 'The devices themselves: Device binding › Logic circuits.')).grid(
            row=9, column=0, columnspan=3, sticky='w', pady=(8, 0))
        self.note = tk.StringVar()
        ttk.Label(body, textvariable=self.note, foreground=fw.WARN, wraplength=520, justify='left').grid(
            row=10, column=0, columnspan=3, sticky='w')
        buttons = ttk.Frame(body)
        buttons.grid(row=11, column=0, columnspan=3, sticky='ew', pady=(8, 0))
        ttk.Button(buttons, text='Topology sizes', command=self.reset).pack(side='left')
        ttk.Button(buttons, text='Cancel', command=self.close).pack(side='right')
        ttk.Button(buttons, text='OK', command=self.ok, style='Primary.TButton').pack(side='right', padx=4)
        ttk.Button(buttons, text='Apply', command=self.apply).pack(side='right')
        for var in self.vars.values():
            var.trace_add('write', lambda *_: self.note.set('Edited, not applied'))
        top.protocol('WM_DELETE_WINDOW', self.close)

    @staticmethod
    def _shown(data, field):
        p = data['parameters']
        if field == 'nfin':
            from ..kernel import pdkparams
            return str(pdkparams.fin_count(data['fin'], p.get('nfin'), p['w']))
        return si_text(p.get(field, 1))

    def alive(self):
        return bool(self.top.winfo_exists())

    def close(self):
        self.top.destroy()

    def reset(self):
        for (_, field), var in self.vars.items():
            if field != 'bits':
                var.set('')
            elif self.per_bit:
                var.set(BITS_TEXT[logic.default_bits(self.module)])

    def values(self):
        """The module's sizes: what differs from the shown value or was already the user's own."""
        old, out = self.panel.logic.get(self.module) or {}, {}
        for (role, field), var in self.vars.items():
            text = var.get().strip()
            if field == 'bits':
                mode = next((k for k, v in BITS_TEXT.items() if v == text), None)
                if mode is None:
                    mode = (old.get(role) or {}).get('bits')
                if mode and mode != logic.default_bits(self.module):
                    out.setdefault(role, {})['bits'] = mode
            elif text and (text != self.generated[role, field] or field in (old.get(role) or {})):
                out.setdefault(role, {})[field] = text
        return logic.settings({logic.KEY: {self.module: out}}).get(self.module, {}) if out else {}

    def apply(self):
        try:
            values = self.values()
        except ValueError as error:
            self.note.set(str(error))
            return False
        self.panel.set_logic(self.module, values)
        info = self.panel.logic_info(self.module)
        if info:
            for role, field in self.generated:
                self.generated[role, field] = self._shown(info[role], field)
                self.vars[role, field].set(self.generated[role, field])
        self.note.set('\n'.join(self.panel.logic_notes(self.module)))
        return True

    def ok(self):
        if self.apply():
            self.close()
