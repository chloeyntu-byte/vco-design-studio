"""Device rows of the Device binding page, grouped by circuit module (modules.py): gm core (nmos, pmos), main capacitor
array (switch, capacitor, bias resistor), aux capacitor array (same as the main array unless separated), inductor /
transformer (the ideal analogLib inductor, fixed). Each row is a cell of the device library (default: the
technology library, view symbol); MOS rows have a threshold-voltage tier list with the tiers that exist in the
library. docs/BINDINGS.md "Devices by module"."""
import tkinter as tk
from tkinter import ttk

from ..kernel import modules
from ..kernel import tailres
from ..kernel.vendored import fieldwork_tk as fw

FIXED_IND = 'ideal: analogLib/ind (fixed) · structure: Passive structures…'
FIXED_RC = 'Ideal C / R: analogLib/cap, analogLib/res (fixed)'


class DevicePanel:
    def __init__(self, app, parent):
        self.app = app
        self.frame = ttk.Frame(parent)
        self.frame.pack(fill='x', pady=8)
        self.cells = {}                     # {cell: [views]} of the device library
        self.rows = {}                      # (module, slot) -> {'cell': StringVar, 'box', 'vt': StringVar|None, 'vtbox'}
        self.library = tk.StringVar()
        self.view = tk.StringVar(value='symbol')
        self.aux_separate = tk.BooleanVar(value=False)
        self.tail_separate = tk.BooleanVar(value=False)
        self.separate = {'aux_array': self.aux_separate, tailres.MODULE: self.tail_separate}
        self.follow = {}                    # gm row texts the logic row follows while it shows the same device
        self.tail_sides = set()
        self.tail_resistor = 'auto'
        self._quiet = False
        head = ttk.Frame(self.frame)
        head.pack(fill='x')
        ttk.Label(head, text='Library').grid(row=0, column=0, sticky='w')
        self.library_box = ttk.Combobox(head, textvariable=self.library, width=16)
        self.library_box.grid(row=0, column=1, sticky='ew', padx=4)
        ttk.Label(head, text='view').grid(row=0, column=2, sticky='w')
        self.view_box = ttk.Combobox(head, textvariable=self.view, width=8, values=['symbol'])
        self.view_box.grid(row=0, column=3, sticky='w', padx=(4, 0))
        head.columnconfigure(1, weight=1)
        self.library_box.bind('<<ComboboxSelected>>', lambda e: self._library_chosen())
        self.library.trace_add('write', lambda *a: self._dirty())
        self.view.trace_add('write', lambda *a: self._dirty())
        self.groups = {}
        for m in modules.MODULES:
            if not m.get('ui'):
                continue
            self._group(m)
        ind = self.ind = ttk.Frame(self.frame)
        ind.pack(fill='x', pady=(6, 0))
        ttk.Label(ind, text='Inductor / transformer', style='Section.TLabel').pack(anchor='w')
        self.ind_label = ttk.Label(ind, text=FIXED_IND, wraplength=300, foreground=fw.DIM)
        self.ind_label.pack(anchor='w', padx=(10, 0))
        ttk.Label(self.frame, text=FIXED_RC, wraplength=300, foreground=fw.DIM).pack(anchor='w', pady=(4, 0))
        self._show_aux()
        self.set_tail({}, {})

    # ------------------------------------------------------------------ layout
    def _group(self, m):
        box = ttk.Frame(self.frame)
        box.pack(fill='x', pady=(6, 0))
        title = ttk.Frame(box)
        title.pack(fill='x')
        ttk.Label(title, text=m['label'], style='Section.TLabel').pack(side='left')
        body = ttk.Frame(box)
        body.pack(fill='x', padx=(10, 0))
        module = m['id']
        self.groups[module] = {'frame': box, 'body': body}
        if m.get('fallback'):
            # the check box first: packed after the note it was pushed out of the narrow side panel
            ttk.Checkbutton(title, text='separate', variable=self.separate[module],
                            command=lambda: self._toggle_devices(module)).pack(side='right')
            same = ttk.Label(title, text='· same as main array', foreground=fw.DIM)
            if module == tailres.MODULE:
                same.pack(anchor='w')
            else:
                same.pack(side='left', padx=4)
            self.groups[module]['same'] = same
        if module == 'logic':
            self.logic_note = ttk.Label(title, foreground=fw.DIM)
            self.logic_note.pack(side='left', padx=4)
            ttk.Button(title, text='Plain devices', command=self.plain_logic).pack(side='right')
        labels = {s: lab for s, _r, lab in m['slots']}
        for i, slot in enumerate(m.get('ui_slots') or [s for s, _r, _l in m['slots']]):
            label = ttk.Label(body, text=labels[slot])
            label.grid(row=i, column=0, sticky='w', pady=2)
            var = tk.StringVar()
            cbox = ttk.Combobox(body, textvariable=var, width=18)
            cbox.grid(row=i, column=1, sticky='ew', padx=4, pady=2)
            row = {'cell': var, 'box': cbox, 'vt': None, 'vtbox': None, 'role': modules.slot_role(m['id'], slot),
                   'label': label}
            if row['role'] in ('nmos', 'pmos'):
                vt = tk.StringVar()
                vbox = ttk.Combobox(body, textvariable=vt, width=5, state='readonly')
                vbox.grid(row=i, column=2, sticky='w', pady=2)
                vbox.bind('<<ComboboxSelected>>', lambda e, k=(m['id'], slot): self.set_vt(k, self.rows[k]['vt'].get()))
                row.update(vt=vt, vtbox=vbox)
            var.trace_add('write', lambda *a, k=(m['id'], slot): self._cell_changed(k))
            self.rows[(m['id'], slot)] = row
        body.columnconfigure(1, weight=1)

    def plain_logic(self):
        """The rule's choice for logic: the standard-threshold device of the library, not RF and not low threshold."""
        found = modules.guess(self.cells).get('logic') or {}
        for slot, cell in found.items():
            self.rows[('logic', slot)]['cell'].set(cell)
        if not found:
            self.app._log('WARN', 'No plain NMOS / PMOS recognized in library %s; choose the logic devices by hand.'
                          % (self.library.get() or '-'))

    def _show_logic(self):
        same = all(self.rows[('logic', slot)]['cell'].get() == self.rows[('gm', slot)]['cell'].get()
                   for slot in ('nmos', 'pmos'))
        self.logic_note.configure(text='· same as gm core' if same else '· inverters')

    def set_tail(self, attachment, config):
        self.tail_sides = {side for side in ('n', 'p') if config and not attachment.get('refused') and side in attachment}
        self.tail_resistor = config.get('resistor', 'auto') if isinstance(config, dict) else 'auto'
        group = self.groups[tailres.MODULE]
        if self.tail_sides:
            group['frame'].pack(fill='x', pady=(6, 0), before=self.ind)
            for side, slot in (('n', 'switch'), ('p', 'switch_p')):
                row = self.rows[(tailres.MODULE, slot)]
                for key in ('label', 'box', 'vtbox'):
                    if side in self.tail_sides:
                        row[key].grid()
                    else:
                        row[key].grid_remove()
        else:
            group['frame'].pack_forget()
        self._show_devices(tailres.MODULE)

    def _show_devices(self, module):
        g = self.groups[module]
        if self.separate[module].get():
            g['same'].configure(text='· own devices')
            g['body'].pack(fill='x', padx=(10, 0))
        else:
            text = '· same as main array'
            if module == tailres.MODULE:
                key, _ = tailres.resistor_binding(self.app.binding, self.tail_resistor)
                if key == 'res_tail':
                    text = '· main switches, dedicated resistor'
            g['same'].configure(text=text)
            g['body'].pack_forget()

    def _show_aux(self):
        self._show_devices('aux_array')

    def _aux_toggled(self):
        self._toggle_devices('aux_array')

    def _toggle_devices(self, module):
        if self.separate[module].get():
            self._quiet = True
            try:
                for (m, slot), row in self.rows.items():
                    if m != module:
                        continue
                    # An unseparated tail follows the current main rows.
                    parent = self.rows.get(('array', slot)) or self.rows.get(('gm', modules.slot_role(module, slot)))
                    if module == tailres.MODULE and slot == 'res':
                        key, device = tailres.resistor_binding(self.app.binding, self.tail_resistor)
                        if key == 'res_tail':
                            row['cell'].set(self._text(device))
                            continue
                    if module == tailres.MODULE and slot == 'switch_p':
                        source, device = modules.module_entry(self.app.binding, 'array', slot)
                        if source:
                            row['cell'].set(self._text(device))
                            continue
                    if parent and (module == tailres.MODULE or not row['cell'].get()):
                        row['cell'].set(parent['cell'].get())
            finally:
                self._quiet = False
        self._show_devices(module)
        self._dirty()

    # ------------------------------------------------------------------ values
    def _array_choice(self, key):
        """A main array row now names a device the binding declares for the array: a project setting, no new binding."""
        if self._quiet or key[0] != 'array' or key[1] not in ('switch', 'cap'):
            return False
        text = self.rows[key]['cell'].get().strip()
        lib, _, cell = text.rpartition('/')
        if not cell or not self.app.choose_array_device(key[1], {'library': lib or self.library.get().strip(), 'cell': cell}):
            return False
        self._quiet = True
        try:
            if not self.aux_separate.get() and ('aux_array', key[1]) in self.rows:
                self.rows[('aux_array', key[1])]['cell'].set(text)
        finally:
            self._quiet = False
        return True

    def _dirty(self):
        if not self._quiet:
            self.app._binding_dirty()

    def _cell_changed(self, key):
        # the logic circuits use the core's device until they have their own: their row follows the core's
        if key[0] == 'gm':
            logic, old = self.rows.get(('logic', key[1])), self.follow.get(key[1], '')
            self.follow[key[1]] = new = self.rows[key]['cell'].get()
            if logic and not self._quiet and logic['cell'].get() == old:
                logic['cell'].set(new)
        if key[0] in ('gm', 'logic') and ('logic', 'pmos') in self.rows:
            self._show_logic()
        self._refresh_vt(key)
        if not self._array_choice(key):
            self._dirty()

    def _refresh_vt(self, key):
        row = self.rows[key]
        if not row['vtbox']:
            return
        cell = row['cell'].get().strip().split('/')[-1]
        tiers = list(modules.vt_variants(cell, self.cells))
        row['vtbox'].configure(values=tiers)
        t = modules.vt_tier(cell)
        row['vt'].set(t[0] if t and t[0] in tiers else '')

    def set_vt(self, key, tier):
        """Switch a MOS row to another threshold-voltage tier: the same cell name with the tier replaced, when that
        cell exists in the library. Returns the new cell or None."""
        row = self.rows[key]
        cell = row['cell'].get().strip()
        lib, _, name = cell.rpartition('/')
        new = modules.with_vt(name, tier, self.cells)
        if new:
            row['cell'].set((lib + '/' if lib else '') + new)
        else:
            self._refresh_vt(key)
        return new

    def set_cells(self, cells, library=None):
        """Cell options of the device library ({cell: [views]} or a list of names)."""
        self.cells = dict(cells) if isinstance(cells, dict) else {c: ['symbol'] for c in cells}
        names = sorted(self.cells)
        for key, row in self.rows.items():
            row['box'].configure(values=names)
            self._refresh_vt(key)
        if library is not None:
            self._quiet = True
            try:
                self.library.set(library)
            finally:
                self._quiet = False

    def set_libraries(self, names):
        self.library_box.configure(values=list(names))

    def _library_chosen(self):
        lib = self.library.get().strip()
        discovery = getattr(self.app, 'discovery', None) or {}
        found = next((v for v in discovery.get('libraries', []) if v['name'] == lib), None)
        if found:
            self.set_cells({c['name']: c.get('views', ['symbol']) for c in found.get('cells', [])})

    def clear(self):
        self._quiet = True
        try:
            for row in self.rows.values():
                row['cell'].set('')
            for flag in self.separate.values():
                flag.set(False)
        finally:
            self._quiet = False
        self._show_aux()
        self._show_devices(tailres.MODULE)

    def fill(self, per_module, library=None, aux_separate=None, tail_separate=None):
        """Set the rows from {module: {slot: cell | {library, cell, view}}} (a missing aux array = the main array)."""
        self._quiet = True
        try:
            if library is not None:
                self.library.set(library)
            for (module, slot), row in self.rows.items():
                value = (per_module.get(module) or {}).get(slot)
                if value is None and module in self.separate:
                    value = (per_module.get('array') or {}).get(slot)
                row['cell'].set(self._text(value))
            if aux_separate is not None:
                self.aux_separate.set(bool(aux_separate))
            if tail_separate is not None:
                self.tail_separate.set(bool(tail_separate))
        finally:
            self._quiet = False
        self._show_aux()
        self._show_devices(tailres.MODULE)

    def _text(self, value):
        if not value:
            return ''
        if isinstance(value, str):
            return value
        lib = value.get('library') or ''
        cell = value.get('cell') or ''
        return cell if not lib or lib == self.library.get().strip() else '%s/%s' % (lib, cell)

    def load(self, binding):
        """Rows from a binding: the effective device of every shown module slot; the library is the global nmos
        library (or the first one bound)."""
        roles = binding.get('roles') or {}
        lib = next((roles[r].get('library') for r in ('nmos', 'pmos', 'cap', 'res')
                    if (roles.get(r) or {}).get('library') and roles[r]['library'] != 'analogLib'), '')
        view = next((roles[r].get('view') for r in ('nmos', 'pmos', 'cap', 'res') if (roles.get(r) or {}).get('view')), 'symbol')
        self._quiet = True
        try:
            self.library.set(lib)
            self.view.set(view or 'symbol')
        finally:
            self._quiet = False
        per = {m: {s: e for s, e in slots.items() if e.get('cell')} for m, slots in modules.choices(binding).items()}
        own = binding.get('module_roles') or {}
        for slot, device in self.app.array_devices().items():
            for module in ('array',) if own.get('aux_array') else ('array', 'aux_array'):
                if slot in per.get(module, {}):
                    per[module][slot] = device
        key, device = tailres.resistor_binding(binding, self.tail_resistor)
        if key == 'res_tail' and device:
            per[tailres.MODULE]['res'] = device
        self.fill(per, aux_separate=bool(own.get('aux_array')), tail_separate=bool(own.get(tailres.MODULE)))

    def separations(self):
        """{module: separate flag} of the modules that can have their own devices."""
        return {module: flag.get() for module, flag in self.separate.items()}

    def restore_separations(self, flags):
        """Set the separate flags back (after a binding reload) without touching the device rows."""
        if not flags:
            return
        self._quiet = True
        try:
            for module, value in flags.items():
                if module in self.separate and value:
                    self.separate[module].set(True)
        finally:
            self._quiet = False
        self._show_aux()
        self._show_devices(tailres.MODULE)

    def selection(self, key):
        """{library, cell, view} of a row, or None when empty."""
        text = self.rows[key]['cell'].get().strip()
        if not text:
            return None
        lib, _, cell = text.rpartition('/')
        if key[0] in ('array', 'aux_array') and key[1] in ('switch', 'cap'):
            # a device the binding declares for the array: the global role under it is what a Resolve reads
            role = 'bank_switch_role' if key[1] == 'switch' else 'cap_mom'
            declared = self.app.binding.get(role) if key[1] == 'switch' else (self.app.binding.get('roles') or {}).get(role)
            under = (self.app.binding.get('roles') or {}).get('nmos' if key[1] == 'switch' else 'cap') or {}
            if declared and under.get('cell') and (declared.get('library'), declared.get('cell')) == (lib or self.library.get().strip(), cell):
                if key[1] == 'cap':
                    return {k: under.get(k) or 'symbol' for k in ('library', 'cell', 'view')}
                return self.selection(('gm', 'nmos')) or {k: under.get(k) or 'symbol' for k in ('library', 'cell', 'view')}
        return {'library': lib or self.library.get().strip(), 'cell': cell, 'view': self.view.get().strip() or 'symbol'}

    def per_module(self):
        return {m: {s: self.selection((m, s)) for (mm, s) in self.rows if mm == m and self.selection((m, s))}
                for m in {k[0] for k in self.rows}}

    def selections(self):
        """Masters to resolve: the global roles (gm nmos / pmos, main-array cap / res) and every module slot whose
        device differs from what it falls back to, as 'slot@module'. The inductor is not read: it is the fixed
        ideal analogLib inductor."""
        per = self.per_module()
        out = dict(modules.global_roles(per))
        inherited = {}
        # The legacy dedicated resistor and an explicit main PMOS switch may be absent from the main rows.
        key, device = tailres.resistor_binding({'roles': self.app.binding.get('roles', {})}, self.tail_resistor)
        if key == 'res_tail':
            inherited['res'] = {k: device.get(k, 'symbol' if k == 'view' else '') for k in ('library', 'cell', 'view')}
        source, device = modules.module_entry(self.app.binding, 'array', 'switch_p')
        if source:
            inherited['switch_p'] = {k: device.get(k, 'symbol' if k == 'view' else '') for k in ('library', 'cell', 'view')}
        for module, slots in modules.module_overrides(
                per, self.aux_separate.get(), bool(self.tail_sides) and self.tail_separate.get(),
                {tailres.MODULE: inherited}).items():
            for slot, sel in slots.items():
                if module == tailres.MODULE and ((slot == 'switch' and 'n' not in self.tail_sides)
                                                or (slot == 'switch_p' and 'p' not in self.tail_sides)):
                    continue
                out['%s@%s' % (slot, module)] = sel
        return out
