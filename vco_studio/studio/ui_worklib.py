"""Device binding page panels: the work library (workspace + library, PDK locked from its technology attachment) and
the device parameter mapping (recognized / bound CDF names per role, editable). docs/UI.md, docs/WORK_LIBRARY.md."""
from __future__ import annotations

import copy
import json
import threading
import time
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from ..kernel import runner
from ..kernel.vendored import fieldwork_tk as fw

KIND_TEXT = {'design': 'design library', 'pdk': 'PDK / technology', 'cadence': 'Cadence reference'}
NO_WORKLIB = 'Choose a work library to recognize its PDK and enable the native build.'


class WorkLibPanel:
    """Work library: pick a workspace (file dialog), pick one of its libraries (list), see its technology library and
    the PDK it locks. No path is typed."""

    def __init__(self, app, parent):
        self.app = app
        self.record = None              # stored work-library record (worklib.stored) or None
        self.libs = []
        self.registration = self.detection_status = None
        self.discovering = None         # (pdk, cds.lib) of a background device discovery in flight
        self.discovery_workers = []     # [{'key', 'thread', 'cancel'}]: background discoveries still running
        self.cds_lib = tk.StringVar()
        self.library = tk.StringVar()
        # {library} of the site sim_lock_command follows the selected work library in every native call
        self.library.trace_add('write', lambda *_: runner.set_lock_library(self.library.get()))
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
        row = ttk.Frame(box)
        row.pack(fill='x', pady=(2, 0))
        self.probe_button = ttk.Button(row, text='Re-check with Virtuoso', command=self.probe)
        self.probe_button.pack(side='left')
        self.clear_button = ttk.Button(row, text='Clear', command=self.clear, style='Ghost.TButton')
        self.clear_button.pack(side='right')
        app.root.after_idle(self._site_default)

    def _site_default(self):
        """Site profile ``work_library`` (a default for every new window without a project work library)."""
        from ..kernel import worklib
        try:
            d = worklib.site_default()
        except Exception as error:  # noqa: BLE001 - a broken site entry is shown, the window still opens
            self.app._log('WARN', 'Site default work library unavailable: %s' % error)
            return
        if d and not self.record and self.load_workspace(d['cds_lib']):
            self.choose_library(d['library'])
        elif not self.record and self.autodetect():
            design = [r for r in self.libs if r['kind'] == 'design' and r.get('exists')]
            if len(design) == 1:            # one design library in the workspace: take it
                self.choose_library(design[0]['name'])

    # ------------------------------------------------------------------ display
    def _refresh(self):
        rec = self.record
        if not rec:
            self.info.set(NO_WORKLIB)
            return
        source = 'Virtuoso' if rec.get('tech_source') == 'virtuoso' else 'library files'
        state = self.detection_status
        if not state and rec.get('pdk'):
            lock = 'locked by the work library' if rec.get('locked') else 'lock released by the user'
            state = 'PDK %s · %s' % (rec['pdk'], lock)
        self.info.set('%s · %s (%s) · %s' % (rec['library'], rec.get('tech_library') or 'unknown technology',
                                             source, state or 'PDK unresolved'))

    def _scan_workspace(self):
        from ..kernel import worklib
        cds, rows, events = self.cds_lib.get(), self.libs, self.app.events

        def scan():
            added = worklib.scan_registry(cds, rows)
            events.put(('registry', None, len(added)))

        threading.Thread(target=scan, name='vco-pdk-registry', daemon=True).start()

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
        from ..kernel import worklib
        try:
            sel = worklib.select(path)
            self.libs = worklib.libraries(sel['cds_lib'])
        except Exception as error:  # noqa: BLE001
            self.app._error(error)
            return False
        self.cds_lib.set(sel['cds_lib'])
        self._scan_workspace()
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
        from ..kernel import worklib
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
        app = self.app
        if app.busy:
            self.library.set(self.record['library'] if self.record else '')
            return
        name = text.split('  · ', 1)[0] if text else ''
        if not name:
            return
        from ..kernel import pdk, pdkreg, worklib
        from ..kernel.common import read_json
        cds = self.cds_lib.get()
        try:
            rec = worklib.describe(cds, name, probe=False)
            profile = pdk.virtuoso_profile() if probe else None
            if profile is not None:
                profile.setdefault('runtime_root', str(app.runtime / 'native'))
            self.library.set(name)
            self.record = worklib.stored(rec)
            app.workspace.set(rec['workspace'])
            app.target_library.set(name)
            self.registration = None
            app.registered_pdk.set(rec['pdk'] or '')
            app.device_rows.set_libraries([])
            app.device_rows.set_cells({})
            app.discovery = None
            path = pdkreg.binding_file(rec['pdk']) if rec['pdk'] else None
            initial = read_json(path) if path else {'schema': 'vco.binding.v1', 'roles': {}, 'status': 'unresolved'}
            if path and path.parent.resolve() == pdkreg.USER_DIR.resolve():
                initial = dict(initial, model_includes=[x for x in initial.get('model_includes', [])
                                                        if not worklib.studio_model(x.get('path'))])
            app._apply_binding(initial)
            self.detection_status = 'Recognizing PDK and reading CDF' if profile else 'Recognizing PDK'
            self._refresh()
            if probe:
                def identify(cancel, log):
                    result = worklib.bind(cds, name, probe=bool(profile), profile=profile, cancel_event=cancel)
                    if 'error' in result:
                        log(result['error'])
                    return result
                app._start(self.info.get(), identify, self._recognized, recognizing=True)
            else:
                self._recognized(worklib.bind(cds, name, probe=False))
        except Exception as error:  # noqa: BLE001
            app._error(error)

    def probe(self):
        if self.record:
            self.choose_library(self.record['library'])

    def _recognized(self, result):
        from ..kernel import pdkreg, worklib
        app = self.app
        if app.cancel_event.is_set():
            self.detection_status = 'PDK recognition cancelled'
            self._refresh()
            return
        rec, binding, path = (result[k] for k in ('record', 'binding', 'path'))
        now = self.record or {}
        if (now.get('cds_lib'), now.get('library')) != (rec.get('cds_lib'), rec.get('library')):
            app._log('WARN', 'The recognition of work library %s is not used: the open project has another one'
                     % rec.get('library'))
            return
        self.record = worklib.stored(rec)
        self.detection_status = result.get('issue')
        error = (rec.get('tech_probe') or {}).get('error')
        if error:
            app._log('WARN', 'Virtuoso technology check: ' + error)
        if binding is None:
            if rec.get('pdk_match', {}).get('how') == 'ambiguous':
                self.detection_status = 'Several PDKs match; choose a registered PDK'
                if not app.detect_shown.get():
                    app._toggle_detect()
                messagebox.showinfo('Choose a registered PDK', self.detection_status, parent=app.root)
            else:
                self.detection_status = self.detection_status or 'Technology attachment unresolved'
            self._refresh()
            app.status.set(self.info.get())
            return
        previous = binding
        app.registered_pdk.set(rec['pdk'])
        tech = rec.get('tech_library')
        location = worklib.technology_path(rec['cds_lib'], tech) if tech else None
        if location:
            app.device_rows.set_libraries([tech])
            app.device_rows.set_cells(worklib.static_cells(location))
        binding = result.get('live', binding)
        if 'live' in result:
            binding = app._confirm_extra_terminals(binding)
        if pdkreg.entry(rec['pdk'])['source'] != 'core' and worklib.missing_models(binding):
            restored = worklib.restore_models(binding)
            if restored is not binding:
                app._log('INFO', 'Using the model files chosen earlier for PDK ' + rec['pdk'])
                binding = restored
            else:
                app.status.set(worklib.MISSING_MODEL)
                binding = app._choose_model(binding)
            if worklib.missing_models(binding):
                self.detection_status = worklib.MISSING_MODEL
            elif 'live' not in result:
                binding = app._persist_model_selection(path, binding)
        if 'live' in result:
            # Re-read the cached metadata, or use the updated binding if another window saved first.
            worklib.cache_resolution(path, previous, binding)
            binding, _ = pdkreg.load_binding(rec['pdk'], cds_lib=rec['cds_lib'])
        self.registration = (path, binding)
        app._apply_binding(app.param_overrides(binding, rec['pdk']))
        app._refresh_registered()
        review = result.get('review')
        # the status bar reads the binding the Device binding page shows (with the user's overrides applied)
        binding = app.binding
        remaining = [row for row in binding.get('unresolved', [])
                     if row.get('role') != 'models' and row.get('kind') != 'extra_terminals']
        if 'live' in result and remaining:
            review = 'Review the unresolved mappings on the Device binding page.'
        if review:
            messagebox.showinfo('Review device mappings', review, parent=app.root)
        if not self.detection_status and (binding.get('unresolved') or binding.get('status') != 'resolved'):
            self.detection_status = 'Review device mappings'
        if not self.detection_status and binding.get('status') == 'resolved':
            self.detection_status = 'PDK %s · CDF resolved · locked by the work library' % rec['pdk']
        elif self.detection_status and self.record.get('locked'):
            self.detection_status = 'PDK %s locked · %s' % (rec['pdk'], self.detection_status)
        self._refresh()
        app.status.set(self.info.get())
        app._log('INFO', '%s (%s)' % (self.info.get(), path))
        self.auto_discover()

    # ------------------------------------------------------------------ device discovery
    def discovery_key(self):
        rec = self.record
        return (rec.get('pdk'), str(Path(rec['cds_lib']).resolve())) if rec and rec.get('pdk') and rec.get('cds_lib') else None

    MAX_DISCOVERY_WORKERS = 2           # running + still-cancelling background discoveries of this window
    DISCOVERY_LOCK_TIMEOUT = 900        # seconds a background discovery may wait for the site sim_lock_command

    def _live_discoveries(self):
        self.discovery_workers = [w for w in self.discovery_workers if w['thread'].is_alive()]
        return self.discovery_workers

    def auto_discover(self, refresh=False):
        """Devices of the workspace for the device rows, right after the PDK is locked: the cached discovery of this
        PDK and library mapping at once, else a read-only Virtuoso batch in the background (no busy state, no
        dialog). The Re-discover button (Library and PDK detection) runs it again with ``refresh``. One worker per
        PDK and cds.lib: a request while it runs attaches to it; workers of another key are cancelled; at most
        MAX_DISCOVERY_WORKERS live at once; the wait for the site lock is bounded by DISCOVERY_LOCK_TIMEOUT."""
        from ..kernel import pdk, worklib
        key = self.discovery_key()
        if key is None:
            return False
        app = self.app
        live = self._live_discoveries()
        if any(w['key'] == key and not w['cancel'].is_set() for w in live):
            self.discovering = key
            if refresh:
                app._log('INFO', 'Device discovery of PDK %s is already running; its result will be used' % key[0])
            return True
        for worker in live:
            worker['cancel'].set()                     # another work library / PDK now: its result is not used
        self.discovering = None
        if not refresh:
            hit = worklib.cached_discovery(self.record)
            if hit is not None:
                self._discovered(key, dict(hit, cached=True), None)
                return True
        if len(live) >= self.MAX_DISCOVERY_WORKERS:
            app._log('WARN', 'Device discovery not started: %d earlier discoveries are still stopping; try again '
                             'in a moment' % len(live))
            return False
        profile = pdk.virtuoso_profile()
        if profile is None:
            if refresh:
                app._log('WARN', 'Device discovery needs Virtuoso (native runtime profile unavailable)')
            return False
        profile.setdefault('runtime_root', str(app.runtime / 'native'))
        rec, events, lock = dict(self.record), app.events, pdk.site_lock()
        cancel, timeout = threading.Event(), self.DISCOVERY_LOCK_TIMEOUT
        self.discovering = key
        app._log('INFO', 'Discovering the devices of the workspace in the background (PDK %s)' % key[0])

        def run():
            try:
                found, error = worklib.discover_devices(rec, profile, lock=lock, refresh=refresh, cancel_event=cancel,
                                                        lock_timeout=timeout), None
            except Exception as exc:  # noqa: BLE001 - reported in the log, the device rows keep the static list
                found, error = None, str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            if not cancel.is_set():
                events.put(('discovery', None, (key, found, error)))

        thread = threading.Thread(target=run, name='vco-device-discovery', daemon=True)
        self.discovery_workers.append({'key': key, 'thread': thread, 'cancel': cancel})
        thread.start()
        return True

    def stop_discovery(self, timeout=8.0):
        """Cancel every background discovery and wait (up to ``timeout`` s) for its Virtuoso child to be killed; then
        reap any child process group still running. Called when the window closes. True when all workers ended."""
        from ..kernel import pdk
        workers = list(self.discovery_workers)
        for worker in workers:
            worker['cancel'].set()
        deadline = time.monotonic() + timeout
        for worker in workers:
            worker['thread'].join(max(0.0, deadline - time.monotonic()))
        pdk.reap_children()
        self.discovering = None
        return not self._live_discoveries()

    def _discovered(self, key, found, error):
        """Apply a discovery to the device rows when it still belongs to the selected work library's PDK."""
        if self.discovering == key:
            self.discovering = None
        app = self.app
        if key != self.discovery_key():
            return
        if error:
            app._log('WARN', 'Automatic device discovery failed: %s (Re-discover devices in Library and PDK '
                             'detection)' % error)
            return
        app.discovery = found
        libs = [lib['name'] for lib in found.get('libraries', [])]
        tech = self.record.get('tech_library')
        app.device_rows.set_libraries(([tech] if tech in libs else []) + [x for x in libs if x != tech])
        if app.device_rows.library.get().strip() in libs:
            app.device_rows._library_chosen()
        app._log('INFO', 'Devices of the workspace: %d libraries (%s; Re-discover in Library and PDK detection)'
                 % (len(libs), 'cached for PDK %s' % key[0] if found.get('cached') else 'discovered'))

    def clear(self):
        if self.app.busy:
            return
        if self.record and self.app.target_library.get() == self.record['library']:
            self.app.target_library.set('')     # a project saved now must not come back with this library
        self.record = self.registration = self.detection_status = None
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
        from ..kernel.pdkreg import binding_pdk_id
        pid = binding_pdk_id(binding)[0] if isinstance(binding, dict) else binding
        if pid == self.record['pdk']:
            return True
        ok = self.ask('PDK locked by the work library', 'Work library %s is attached to %s (PDK %s).\n'
                      'Using %s would not match the technology of the work library. Change it anyway?'
                      % (self.record['library'], self.record.get('tech_library'), self.record['pdk'], pid or 'a custom binding'))
        if ok:
            self.record['locked'] = False
            self.registration = self.detection_status = None
            self._refresh()
            self.app._log('WARN', 'Work library PDK lock released by the user (%s -> %s)' % (self.record['pdk'], pid))
        return ok

    def adopt_resolved(self, binding):
        """Cache CDF after a user corrects the rows of an automatic registration."""
        from ..kernel import worklib
        if not self.registration or not self.record.get('locked'):
            return False
        path, previous = self.registration
        if (previous.get('registration') or {}).get('source') != 'auto':
            return False
        binding = dict(binding, **{k: previous[k] for k in ('pdk', 'technology', 'name')})
        if not worklib.cache_resolution(path, previous, binding, edited_rows=True):
            return False
        from ..kernel.pdkreg import load_binding
        binding, _ = load_binding(path)
        self.registration = (path, binding)
        self.detection_status = None
        self._refresh()
        self.app._apply_binding(binding)
        return True

    # ------------------------------------------------------------------ project
    def to_project(self, project):
        if self.record:
            project['work_library'] = copy.deepcopy(self.record)
        else:
            project.pop('work_library', None)
        return project

    def from_project(self, project):
        self.registration = self.detection_status = None
        wl = project.get('work_library')
        if not isinstance(wl, dict) or not wl.get('cds_lib'):
            wl = self._named_library(project)
            if wl is None:
                self.record = None
                self._refresh()
                return
            self.app.workspace.set(wl['workspace'])
            self.app.target_library.set(wl['library'])
        self.record = copy.deepcopy(wl)
        self.cds_lib.set(wl['cds_lib'])
        self.library.set(wl.get('library', ''))
        try:
            from ..kernel import worklib
            self.libs = worklib.libraries(wl['cds_lib'])
            self._scan_workspace()
            self.library_box.configure(values=['%s  · %s' % (r['name'], KIND_TEXT[r['kind']]) for r in self.libs])
        except Exception:  # noqa: BLE001 - a moved workspace: the record is still shown
            pass
        self._refresh()
        if not self.app.binding.get('roles') and wl.get('library'):
            self.app.root.after_idle(self.choose_library, wl['library'])    # no devices yet: read them from the library
            return
        if self.record.get('locked') and Path(wl['cds_lib']).is_file():
            # a reopened project whose PDK is already locked: the device rows get the workspace's devices as after
            # a fresh lock (the cached discovery when the library mapping is unchanged, else a background run)
            self.auto_discover()

    def _named_library(self, project):
        """Work library of a project without a record of its own (written by the command line or an earlier version): the
        library it names, or the one already selected in the window when it names none. None when that library cannot be
        read, belongs to another PDK than the devices of the project, or is named in part only and is not the selected
        one; the names of the project stay as they are then."""
        from ..kernel import pdkreg, worklib
        app, rec = self.app, self.record
        folder, name = project.get('workspace'), project.get('target_library')
        same = bool(rec) and (not name or rec['library'] == name) \
            and (not folder or Path(rec['workspace']).resolve() == Path(folder).resolve())
        if not same and bool(folder) != bool(name):
            app._log('WARN', 'The project names only the %s %s: choose its work library on the Device binding page'
                     % (('workspace', folder) if folder else ('library', name)))
            return None
        if not same and folder:
            try:
                rec = worklib.stored(worklib.describe(folder, name, probe=False))
            except (OSError, ValueError) as error:
                app._log('WARN', 'Work library of the project not available: %s' % error)
                return None
        if not rec or not app.binding.get('roles'):
            return rec
        pid = pdkreg.binding_pdk_id(app.binding)[0]
        if (pdkreg.canonical(pid) or pid) != rec.get('pdk'):
            app._log('WARN', 'Work library %s (PDK %s) does not fit the devices of the project (PDK %s): choose a work '
                             'library' % (rec['library'], rec.get('pdk') or 'unknown', pid or 'unknown'))
            return None
        return rec

    def export_target(self, cell):
        """(target dict, conflicts) for an export of ``cell`` into the work library, or (None, [])."""
        from ..kernel import worklib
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
        from ..kernel import pdkparams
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
        from ..kernel.modules import entry
        b = entry(self.app.binding, role) or {}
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
        from ..kernel import pdkparams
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
        from ..kernel import pdkparams
        from ..kernel.pdkreg import binding_pdk_id
        pid = binding_pdk_id(self.app.binding)[0] if self.app.binding.get('roles') else None
        if not pid:
            self.app._error(ValueError('the current binding has no PDK id: load a registered PDK or set a work library first'))
            return
        path = pdkparams.save_override(self.app.override_dir(), pid, self.app.binding)
        self.app._log('INFO', 'Parameter mapping saved as user override %s (applied whenever %s is loaded)' % (path, pid))
        return path
