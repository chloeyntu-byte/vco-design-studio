"""Device binding page panels: the work library (workspace + library, PDK locked from its technology attachment) and
the device parameter mapping (recognized / bound CDF names per role, editable). docs/UI.md, docs/WORK_LIBRARY.md."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from . import fieldwork_tk as fw

KIND_TEXT = {'design': 'design library', 'pdk': 'PDK / technology', 'cadence': 'Cadence reference'}
NO_WORKLIB = ('No work library: native builds use the Library of the Design page (a new library under the output '
              'folder unless the workspace already defines it).')


class WorkLibPanel:
    """Work library: pick a workspace (file dialog), pick one of its libraries (list), see its technology library and
    the PDK it locks. No path is typed."""

    def __init__(self, app, parent):
        self.app = app
        self.record = None              # stored work-library record (worklib.stored) or None
        self.libs = []
        self.cds_lib = tk.StringVar()
        self.library = tk.StringVar()
        self.info = tk.StringVar(value=NO_WORKLIB)
        self.ask = lambda title, text: messagebox.askyesno(title, text, parent=app.root)
        box = self.frame = ttk.LabelFrame(parent, text='Work library (generated cells go here)', padding=8)
        box.pack(fill='x', pady=(0, 8))
        row = ttk.Frame(box)
        row.pack(fill='x')
        ttk.Button(row, text='Choose cds.lib…', command=self.choose).pack(side='left')
        ttk.Button(row, text='Folder…', command=self.choose_dir, style='Ghost.TButton').pack(side='left', padx=(4, 0))
        ttk.Entry(box, textvariable=self.cds_lib, state='readonly').pack(fill='x', pady=(4, 2))
        row = ttk.Frame(box)
        row.pack(fill='x', pady=2)
        ttk.Label(row, text='Library').pack(side='left')
        self.library_box = ttk.Combobox(row, textvariable=self.library, state='readonly', width=20)
        self.library_box.pack(side='left', fill='x', expand=True, padx=(8, 0))
        self.library_box.bind('<<ComboboxSelected>>', lambda e: self.choose_library(self.library.get()))
        self.info_label = tk.Text(box, height=4, width=36, wrap='word', relief='flat', borderwidth=0, spacing2=3,
                                  background=fw.PANEL, foreground=fw.TEXT, font='TkDefaultFont')
        self.info_label.pack(fill='x', pady=(4, 0))
        self.info.trace_add('write', lambda *a: self._show_info())
        self._show_info()
        row = ttk.Frame(box)
        row.pack(fill='x', pady=(2, 0))
        self.probe_button = ttk.Button(row, text='Check with Virtuoso', command=self.probe)
        self.probe_button.pack(side='left')
        self.clear_button = ttk.Button(row, text='Clear', command=self.clear, style='Ghost.TButton')
        self.clear_button.pack(side='right')
        # shown only when no registered binding declares the technology library
        self.onboard_button = ttk.Button(box, text='Fill device rows from the technology library', command=self.onboard)
        app.root.after_idle(self._site_default)

    def _site_default(self):
        """Site profile ``work_library`` (a default for every new window without a project work library)."""
        from . import worklib
        try:
            d = worklib.site_default()
        except Exception as error:  # noqa: BLE001 - a broken site entry is shown, the window still opens
            self.app._log('WARN', 'Site default work library unavailable: %s' % error)
            return
        if d and not self.record and self.load_workspace(d['cds_lib']):
            self.choose_library(d['library'], probe=False)
        elif not self.record and self.autodetect():
            design = [r for r in self.libs if r['kind'] == 'design' and r.get('exists')]
            if len(design) == 1:            # one design library in the workspace: take it
                self.choose_library(design[0]['name'], probe=False)

    # ------------------------------------------------------------------ display
    def _show_info(self):
        t = self.info_label
        t.configure(state='normal')
        t.delete('1.0', 'end')
        t.insert('1.0', self.info.get())
        t.configure(state='disabled')

    def _describe(self):
        r = self.record
        if not r:
            return NO_WORKLIB
        src = {'virtuoso': 'read by Virtuoso', 'static': 'read from the library files'}.get(r.get('tech_source'), r.get('tech_source') or '')
        tech = r.get('tech_library') or '(no technology library attached)'
        if r.get('pdk') and r.get('locked'):
            pdk = 'PDK: %s - locked by the work library' % r['pdk']
        elif r.get('pdk'):
            pdk = 'PDK: %s - lock released by the user' % r['pdk']
        else:
            how = (r.get('pdk_match') or {}).get('how')
            pdk = ('PDK: several registered PDKs match; choose one' if how == 'ambiguous' else
                   'PDK: new, from technology library %s - device rows filled from its cells; check them and '
                   'click "Resolve terminals and CDF" to save and lock it' % (r.get('tech_library') or '?'))
        return 'Technology library: %s (%s)\n%s' % (tech, src, pdk)

    def _refresh(self):
        self.info.set(self._describe())
        if self.record and not self.record.get('pdk'):
            self.onboard_button.pack(fill='x', pady=(4, 0))
        else:
            self.onboard_button.pack_forget()

    # ------------------------------------------------------------------ actions
    def choose(self):
        if self.app.busy:
            return
        path = filedialog.askopenfilename(title='Choose the cds.lib of a Virtuoso workspace', parent=self.app.root,
                                          filetypes=[('Library mapping files', 'cds.lib cds.lib.* cds_*.lib'), ('All files', '*')])
        if path:
            self.load_workspace(path)

    def choose_dir(self):
        if self.app.busy:
            return
        path = filedialog.askdirectory(title='Choose a Virtuoso workspace folder (with cds.lib)', parent=self.app.root)
        if path:
            self.load_workspace(path)

    def load_workspace(self, path):
        from . import worklib
        try:
            sel = worklib.select(path)
            self.libs = worklib.libraries(sel['cds_lib'])
        except Exception as error:  # noqa: BLE001
            self.app._error(error)
            return False
        self.cds_lib.set(sel['cds_lib'])
        values = ['%s  · %s' % (r['name'], KIND_TEXT[r['kind']]) for r in self.libs]
        self.library_box.configure(values=values)
        self.library.set('')
        self.app._log('INFO', 'Workspace %s: %d libraries (design libraries first)' % (sel['cds_lib'], len(self.libs)))
        gone = worklib.skipped(sel['cds_lib'])
        if gone:
            # someone else's included mapping without read permission: informational, only the chosen library matters
            self.app._log('INFO', '%d INCLUDE file(s) missing or not readable, skipped (no effect on use): %s'
                          % (len(gone), ', '.join(gone[:3])))
        return True

    def autodetect(self):
        """Load the workspace mapping found next to the Studio (cds.lib, cds.lib.<x>, cds_<x>.lib) when no work library
        is set; without one the user picks it."""
        from . import worklib
        if self.cds_lib.get():
            return False
        found = worklib.discover()
        if not found:
            self.app._log('INFO', 'No cds.lib (or cds.lib.<x> / cds_<x>.lib) next to the Studio; choose the workspace '
                          'on the PDK page')
            return False
        self.app._log('INFO', 'Found the workspace mapping %s by itself; choose the work library in the list' % found)
        return self.load_workspace(str(found))

    def choose_library(self, text, probe=True):
        name = text.split()[0] if text else ''
        if not name:
            return
        self.library.set(name)
        from . import worklib
        try:
            rec = worklib.describe(self.cds_lib.get(), name, probe=False)
        except Exception as error:  # noqa: BLE001
            self.app._error(error)
            return
        self._adopt(rec, 'static')
        if probe and not self.app.busy:
            from . import pdk
            if rec.get('tech_library') and pdk.site_lock():
                # the static reading already named the technology; under a site sim_lock_command the Virtuoso check
                # may have to queue, so it waits for the button
                self.app._log('INFO', 'Technology library read from the library files; press Check with Virtuoso to '
                              'confirm it (the site sim_lock_command may make the check wait for a free slot)')
            else:
                self.probe()

    def _adopt(self, rec, how):
        from . import worklib
        old = self.record
        self.record = worklib.stored(rec)
        kept_unlocked = bool(old and old.get('library') == rec['library'] and old.get('pdk') == rec.get('pdk')
                             and not old.get('locked'))
        self.record['locked'] = bool(rec.get('pdk')) and not kept_unlocked
        self.app.workspace.set(rec['workspace'])
        self.app.target_library.set(rec['library'])
        self._refresh()
        if self.record['locked'] and not self._bound_to(rec['pdk']):
            self._lock(rec['pdk'])
        elif self.record['locked']:
            self.app.registered_pdk.set(rec['pdk'])
        self.app._log('INFO', 'Work library %s (%s): technology library %s -> PDK %s' % (
            rec['library'], how, rec.get('tech_library'), rec.get('pdk') or 'no match'))
        if not rec.get('pdk') and rec.get('tech_library') and (rec.get('pdk_match') or {}).get('how') != 'ambiguous':
            self.onboard()           # the technology library is the device library of a new PDK
        self.app._changed()

    def _bound_to(self, pid):
        from .pdkreg import binding_pdk_id
        b = self.app.binding
        return bool(b.get('roles')) and binding_pdk_id(b)[0] == pid

    def _lock(self, pid):
        from . import pdkreg
        if self._bound_to(pid):
            return
        try:
            binding, path = pdkreg.load_binding(pid)
            binding = self.app.param_overrides(binding, pid)
            self.app.registered_pdk.set(pid)
            self.app._apply_binding(binding)
            self.app._log('INFO', 'PDK %s locked by the work library (%s)' % (pid, path))
        except Exception as error:  # noqa: BLE001
            self.app._error(error)

    def probe(self):
        if not self.record or self.app.busy:
            return
        from . import worklib
        cds, lib = self.record['cds_lib'], self.record['library']
        self.app._start('Read the work library technology with Virtuoso (read-only)',
                        lambda cancel, log: worklib.describe(cds, lib, probe=True, cancel_event=cancel), self._probed)

    def _probed(self, rec):
        if not self.record or rec['library'] != self.record.get('library'):
            return
        if rec.get('tech_source') != 'virtuoso':
            self.app._log('WARN', 'Virtuoso check failed, the static reading stays: %s' % (rec.get('tech_probe') or {}).get('error', '')[-300:])
        methods = (rec.get('tech_probe') or {}).get('methods') or {}
        if methods:
            self.app._log('INFO', 'Technology library readings: ' + ', '.join('%s=%s' % kv for kv in methods.items()))
        self._adopt(rec, 'Virtuoso' if rec.get('tech_source') == 'virtuoso' else 'static')
        self.app._status_pdk()

    def clear(self):
        self.record = None
        self.cds_lib.set('')
        self.library.set('')
        self.library_box.configure(values=[])
        self._refresh()
        self.app._changed()

    def confirm_binding_change(self, binding):
        """True when ``binding`` may replace the current one: no lock, the same PDK, or the user confirms (the lock
        is then released and recorded)."""
        if not self.record or not self.record.get('locked') or not self.record.get('pdk'):
            return True
        from .pdkreg import binding_pdk_id
        pid = binding_pdk_id(binding)[0] if isinstance(binding, dict) else binding
        if pid == self.record['pdk']:
            return True
        ok = self.ask('PDK locked by the work library', 'Work library %s is attached to %s (PDK %s).\n'
                      'Using %s would not match the technology of the work library. Change it anyway?'
                      % (self.record['library'], self.record.get('tech_library'), self.record['pdk'], pid or 'a custom binding'))
        if ok:
            self.record['locked'] = False
            self._refresh()
            self.app._log('WARN', 'Work library PDK lock released by the user (%s -> %s)' % (self.record['pdk'], pid))
        return ok

    def onboard(self, quiet=False):
        """New PDK: no registered binding declares the work library's technology library, so that library is taken
        as the device library. The device rows are filled from its cells (read from the library folders, no
        Virtuoso) and the model list from model files found near it; after the user checks them, "Resolve terminals
        and CDF" reads the real masters and the result is saved as a registered PDK named after the technology
        library (user binding folder), which the work library then locks."""
        if not self.record or not self.record.get('tech_library'):
            return
        from . import worklib
        app = self.app
        tech = self.record['tech_library']
        app.workspace.set(self.record['workspace'])
        try:
            seed = worklib.seed_binding(self.record['cds_lib'], tech)
        except Exception as error:  # noqa: BLE001 - the library is not defined / readable here: preset its name only
            for role in ('nmos', 'pmos', 'cap', 'res'):
                if not app.role_vars[role][0][0].get():
                    app.role_vars[role][0][0].set(tech)
            self.pending_tech = tech
            app._log('WARN', 'New PDK %s: %s; the device library is preset to it, choose the cells after "Discover '
                     'devices of the workspace"' % (tech, error))
            return
        cells = sorted(seed['cells'])
        for role in ('nmos', 'pmos', 'cap', 'res'):
            variables, widgets = app.role_vars[role]
            variables[0].set(tech)
            widgets[0].configure(values=[tech])
            widgets[1].configure(values=cells)
            if seed['roles'].get(role):
                variables[1].set(seed['roles'][role])
                widgets[2].configure(values=seed['cells'][seed['roles'][role]])
            variables[2].set('symbol')
        if seed['models'] and not app.model_text.get('1.0', 'end').strip():
            app.model_text.delete('1.0', 'end')
            app.model_text.insert('1.0', seed['models'][0])
        self.pending_tech = tech
        app._log('INFO', 'New PDK from technology library %s (%s): %d cells; devices guessed %s; model file %s. Check '
                 'the device rows and the model file, then click "Resolve terminals and CDF": the binding is saved as '
                 'PDK %s and locked.' % (tech, seed['path'], len(cells),
                                         ', '.join('%s=%s' % kv for kv in sorted(seed['roles'].items())) or 'none',
                                         seed['models'][0] if seed['models'] else 'not found (add it)', tech))

    def adopt_resolved(self, binding):
        """After "Resolve terminals and CDF" for a new PDK: register the binding under the technology library and
        lock it."""
        tech = getattr(self, 'pending_tech', None)
        if not tech or not self.record or self.record.get('pdk'):
            return
        from . import worklib
        try:
            path = worklib.register_binding(binding, tech)
            rec = worklib.describe(self.record['cds_lib'], self.record['library'], probe=False)
        except Exception as error:  # noqa: BLE001
            self.app._error(error)
            return
        self.pending_tech = None
        self.app._log('INFO', 'New PDK %s saved to %s and locked by the work library' % (tech, path))
        self._adopt(rec, 'static')
        self.app._refresh_registered()

    # ------------------------------------------------------------------ project
    def to_project(self, project):
        if self.record:
            project['work_library'] = copy.deepcopy(self.record)
        else:
            project.pop('work_library', None)
        return project

    def from_project(self, project):
        wl = project.get('work_library')
        if not isinstance(wl, dict) or not wl.get('cds_lib'):
            self.record = None
            self._refresh()
            return
        self.record = copy.deepcopy(wl)
        self.cds_lib.set(wl['cds_lib'])
        self.library.set(wl.get('library', ''))
        try:
            from . import worklib
            self.libs = worklib.libraries(wl['cds_lib'])
            self.library_box.configure(values=['%s  · %s' % (r['name'], KIND_TEXT[r['kind']]) for r in self.libs])
        except Exception:  # noqa: BLE001 - a moved workspace: the record is still shown
            pass
        self._refresh()

    def export_target(self, cell):
        """(target dict, conflicts) for an export of ``cell`` into the work library, or (None, [])."""
        from . import worklib
        if not self.record:
            return None, []
        return worklib.native_target(self.record, cell), worklib.cell_conflicts(self.record, cell)


class ParamMapPanel:
    """Device parameter mapping: per role the canonical parameter -> CDF name -> Spectre name, with recognition
    confidence; double-click edits a row. Edits go into the binding (Save binding) or a user override file."""

    COLUMNS = (('role', 'Role', 52), ('canonical', 'Param', 56), ('cdf', 'CDF', 64), ('netlist', 'Netlist', 56),
               ('state', 'Source', 72))

    def __init__(self, app, parent):
        self.app = app
        box = self.frame = ttk.LabelFrame(parent, text='Device parameter mapping (double-click to edit)', padding=8)
        box.pack(fill='x', pady=(8, 0))
        self.tree = ttk.Treeview(box, columns=[c[0] for c in self.COLUMNS], show='headings', height=12)
        for key, text, width in self.COLUMNS:
            self.tree.heading(key, text=text)
            self.tree.column(key, width=width, stretch=key in ('cdf', 'state'))
        self.tree.tag_configure('confirm', foreground=fw.WARN)
        self.tree.tag_configure('recognized', foreground=fw.OK)
        self.tree.pack(fill='x')
        self.tree.bind('<Double-1>', self._edit_event)
        row = ttk.Frame(box)
        row.pack(fill='x', pady=(4, 0))
        ttk.Button(row, text='Save as user override', command=self.save_override).pack(side='left')
        ttk.Button(row, text='Save binding', command=app.save_binding, style='Ghost.TButton').pack(side='right')
        ttk.Label(box, text='Yellow rows need confirmation; green rows are recognized but not yet in the binding.',
                  foreground=fw.DIM, wraplength=300).pack(fill='x', pady=(4, 0))
        self.rows = []

    def refresh(self):
        from . import pdkparams
        self.tree.delete(*self.tree.get_children())
        try:
            self.rows = pdkparams.role_rows(self.app.binding)
        except Exception as error:  # noqa: BLE001 - shown, the page stays usable
            self.rows = []
            self.app._log('WARN', 'Parameter recognition failed: %s' % error)
        for i, r in enumerate(self.rows):
            if r['source'] == 'binding':
                state = 'binding' + (' %.2f' % r['confidence'] if r.get('confidence') is not None else '')
            else:
                state = 'found %.2f' % (r.get('confidence') or 0)
            if r['confirm']:
                state = 'confirm %.2f' % (r.get('confidence') or 0)
            tags = ('confirm',) if r['confirm'] else (('recognized',) if r['source'] == 'recognized' else ())
            self.tree.insert('', 'end', iid=str(i), values=(r['role'], r['canonical'], r.get('cdf') or '—',
                                                           r.get('netlist') or '—', state), tags=tags)

    def _edit_event(self, event):
        item = self.tree.identify_row(event.y)
        if item:
            self.edit(int(item))

    def cdf_names(self, role):
        b = (self.app.binding.get('roles') or {}).get(role) or {}
        return sorted(((b.get('provenance') or {}).get('metadata') or {}).get('cdf') or {})

    def edit(self, index, values=None):
        """Edit row ``index``; ``values`` = (cdf, netlist) skips the dialog (tests, scripted use)."""
        row = self.rows[index]
        if row['canonical'] == 'fin rule':
            return
        if values is None:
            values = self._dialog(row)
            if values is None:
                return
        from . import pdkparams
        cdf, netlist = values
        binding = pdkparams.set_mapping(self.app.binding, row['role'], row['canonical'], cdf, netlist)
        self.app._apply_binding(binding)
        self.app._log('INFO', 'Parameter mapping %s.%s -> CDF %s / netlist %s (confirmed)' % (
            row['role'], row['canonical'], cdf or '-', netlist or '-'))

    def _dialog(self, row):
        top = tk.Toplevel(self.app.root)
        top.title('Parameter mapping: %s.%s' % (row['role'], row['canonical']))
        top.transient(self.app.root)
        ttk.Label(top, text=row.get('meaning') or row['canonical']).grid(row=0, column=0, columnspan=2, sticky='w', padx=8, pady=6)
        cdf = tk.StringVar(value=row.get('cdf') or '')
        net = tk.StringVar(value=row.get('netlist') or '')
        ttk.Label(top, text='CDF parameter').grid(row=1, column=0, sticky='w', padx=8)
        ttk.Combobox(top, textvariable=cdf, values=[''] + self.cdf_names(row['role']), width=22).grid(row=1, column=1, padx=8, pady=3)
        ttk.Label(top, text='Netlist parameter').grid(row=2, column=0, sticky='w', padx=8)
        ttk.Entry(top, textvariable=net, width=24).grid(row=2, column=1, padx=8, pady=3)
        if row.get('evidence'):
            ttk.Label(top, text='Evidence: ' + ', '.join(row['evidence']), foreground=fw.DIM).grid(row=3, column=0, columnspan=2, sticky='w', padx=8)
        out = {}

        def ok():
            out['v'] = (cdf.get().strip(), net.get().strip())
            top.destroy()
        bar = ttk.Frame(top)
        bar.grid(row=4, column=0, columnspan=2, pady=8)
        ttk.Button(bar, text='Apply', command=ok, style='Primary.TButton').pack(side='left', padx=4)
        ttk.Button(bar, text='Cancel', command=top.destroy).pack(side='left', padx=4)
        top.wait_window()
        return out.get('v')

    def save_override(self):
        from . import pdkparams
        from .pdkreg import binding_pdk_id
        pid = binding_pdk_id(self.app.binding)[0] if self.app.binding.get('roles') else None
        if not pid:
            self.app._error(ValueError('the current binding has no PDK id: load a registered PDK or set a work library first'))
            return
        path = pdkparams.save_override(self.app.override_dir(), pid, self.app.binding)
        self.app._log('INFO', 'Parameter mapping saved as user override %s (applied whenever %s is loaded)' % (path, pid))
        return path
