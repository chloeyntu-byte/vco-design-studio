"""VCO Design Studio: isolated, asynchronous Tk front end to the shared APIs."""
from __future__ import annotations
from ..kernel import exttools
from ..kernel.catalog import electrical_section
from ..kernel.vendored import fieldwork_tk as fw
from .ui_fonts import normalize_family_case
import copy
import datetime as dt
import inspect
import json
import os
from pathlib import Path
import queue
import threading
import traceback
import uuid
import tkinter as tk
from tkinter import filedialog, messagebox, ttk, font as tkfont
from .ui_widgets import Tooltip, scale, size

BANK_STYLE_PER_REGISTER = 'per register'   # the project sets a bank style per register (shown, not editable here)

INSTALL_ROOT = Path(__file__).resolve().parents[2]


def default_runtime():
    """GUI runtime folder without --runtime / --workspace: <site runs_root>/ui (the host profile), else the user's
    cache (~/.cache/vco-design-studio); never next to the installation."""
    try:
        from ..kernel import site
        if os.environ.get('VCO_RUNS_ROOT') or site.load().get('runs_root'):
            return site.runs_root() / 'ui'
    except Exception:  # noqa: BLE001 - no site profile: the user cache
        pass
    return Path(os.environ.get('XDG_CACHE_HOME') or Path.home() / '.cache') / 'vco-design-studio'


def use_runtime_for_runs(runtime):
    """Run products of this session (Resolve terminals and CDF, native workers, TB / ISF hand-offs) go under the
    runtime folder instead of ``./vco-runs`` of the current directory, unless the user or the site chose a runs
    root (``VCO_RUNS_ROOT`` / site ``runs_root``)."""
    from ..kernel import site
    try:
        configured = site.load().get('runs_root')
    except Exception:  # noqa: BLE001 - no site profile
        configured = None
    if not os.environ.get('VCO_RUNS_ROOT') and not configured:
        os.environ['VCO_RUNS_ROOT'] = str(runtime)
    return site.runs_root()


def runtime_root(workspace=None, runtime=None):
    root = Path(runtime).expanduser().resolve() if runtime else ((Path(workspace).expanduser().resolve() / 'vco-design-studio_runtime') if workspace else default_runtime().expanduser().resolve())
    if root == INSTALL_ROOT or INSTALL_ROOT in root.parents or root in INSTALL_ROOT.parents:
        raise ValueError('Runtime and program directories must be separate.')
    return root


def save_json(path, value):
    """Atomic project/config write with timestamp backup; no lost-write temp names."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        stamp = dt.datetime.now().strftime('%Y%m%d-%H%M%S')
        backup = path.with_name(path.name + '.bak-' + stamp)
        if backup.exists():
            raise FileExistsError('Backup already exists; retry in a moment: ' + str(backup))
        backup.write_bytes(path.read_bytes())
    temporary = path.with_name('.' + path.name + '.' + uuid.uuid4().hex + '.tmp')
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        os.replace(temporary, path)
    finally:
        if temporary.exists():
            temporary.unlink()


def read_json(path, schema):
    value = json.loads(Path(path).read_text(encoding='utf-8'))
    schemas = (schema,) if isinstance(schema, str) else schema
    if not isinstance(value, dict) or value.get('schema') not in schemas:
        raise ValueError('Unexpected file type; expected ' + ' or '.join(schemas))
    return value


def merge_lines(rows):
    """Text rows of pdkreg.merge: diff rows {path, before, after} and kept rows {path, action, kept, probe}."""
    return ['%-48s %s  ->  %s%s' % (r['path'], json.dumps(r.get('before', r.get('kept')), ensure_ascii=False, default=str)[:60],
                                    json.dumps(r.get('after', r.get('probe')), ensure_ascii=False, default=str)[:60],
                                    ('  [%s]' % r['action']) if r.get('action') else '') for r in rows]


def register_definitions(variant):
    definitions = variant.get('graph', {}).get('registers', [])
    result = {}
    for definition in definitions:
        if not definition.get('controllable', True):
            continue
        role = definition.get('role', '')
        name = definition.get('name', '')
        bank = 'aux' if role in ('aux', 'harmonic', 'auxiliary', '2f') or 'aux' in name.lower() else 'main'
        result.setdefault(bank, definition)
    # Fixed Guo and intrinsic Du tracking never gain an independent aux control: the structure pack says so
    # (pack.json ui.independent_aux = false).
    family = variant.get('family', variant.get('graph', {}).get('family'))
    if not ui_flag(family, 'independent_aux', True):
        result.pop('aux', None)
    return result


def ui_flag(family, key, default):
    """A UI behaviour flag of a structure pack (pack.json ``ui``); ``default`` when the pack or flag is absent."""
    from ..kernel import packs
    pack = packs.get(family) if family else None
    return (pack.manifest.get('ui') or {}).get(key, default) if pack is not None else default


def _key_order(value):
    """The keys of a dictionary in their order, with those of the dictionaries in it: {key: the same of its value or None}."""
    return {k: _key_order(v) for k, v in value.items()} if isinstance(value, dict) else None


def _in_order_of(order, value):
    """``value`` with its keys in the order of ``_key_order``; keys that are not in it follow."""
    if not isinstance(value, dict) or not order:
        return value
    return {k: _in_order_of(order.get(k), value[k]) for k in [*(k for k in order if k in value), *(k for k in value if k not in order)]}


class StudioApp:
    def __init__(self, root, workspace=None, project=None, runtime=None, page=None, profile=None):
        from ..kernel import catalog
        self.root = root
        self.runtime = runtime_root(workspace, runtime)
        self.runtime.mkdir(parents=True, exist_ok=True)
        use_runtime_for_runs(self.runtime)
        self.window_id = uuid.uuid4().hex[:12]
        self.log_path = self.runtime / 'logs' / ('ui-' + self.window_id + '.log')
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self.events = queue.Queue()
        self.cancel_event = threading.Event()
        self.busy = False
        self.job_token = 0
        self.revision = 0
        self.generated_revision = None
        self._waiting = None                # after id of a task that waits for the PDK (its library or device values)
        self._waiting_what = None
        self.recognizing = False            # the running job reads the PDK of the work library
        self.generated_dir = None
        self.project_file = None
        self.file_identity = None
        self.binding = {'schema': 'vco.binding.v1', 'roles': {}, 'status': 'unresolved', 'unresolved': [{'reason': 'No device binding selected'}]}
        self.discovery = None
        self.current_variant = {}
        self.extra_project = {}
        self.binding_edited = False     # a device row or model file changed since the binding was applied
        self.opened = None              # the keys of the opened project and the window's own values it did not have
        self.project_lacks = ()         # defaults of new projects that the opened project does not have
        self.switch_device = None       # bank_device choice of the opened project; None = the default of the binding
        self.families = catalog.list_studio_families()
        self.family_id = next((family['id'] for family in self.families if family['id'] == 'class_b'),
                              self.families[0]['id'] if self.families else None)
        self.workspace = tk.StringVar(value=str(Path(workspace).resolve()) if workspace else '')
        self.target_library = tk.StringVar()
        self.default_target_cell = 'vco_design'
        self.target_cell = tk.StringVar(value=self.default_target_cell)
        self.output_root = tk.StringVar(value=str(self.runtime / 'runs'))
        self.variant_id = tk.StringVar()
        self.status = tk.StringVar(value='Ready; devices unbound')
        self.binding_status = tk.StringVar(value='Unresolved: load a binding or discover workspace devices')
        self.parameter_vars = {}
        self.register_vars = {}
        self.bank_style = tk.StringVar()
        self.hierarchy = tk.StringVar(value='flat')
        self.array_vars = {key: tk.StringVar() for key in ('nh', 'aspect', 'nf_max')}
        self._loading = False
        self._build()
        if self.family_id is not None:
            self._choose_family(self.family_id)
        else:
            self.status.set('No structure pack installed: launch pack list / launch pack install')
        self._show_empty_state()
        if project is not None:
            if isinstance(project, dict):
                try:
                    self.apply_project(project)
                except Exception as error:  # noqa: BLE001 - shown, never fatal (e.g. PackNotInstalled)
                    self._error(error)
            else:
                self.load_project(project)
        if profile:
            from .handoff import apply_profile
            apply_profile(self, profile)
        if page:
            pages = {'topology': self.topology, 'viewer': self.viewer, 'devices': self.devices,
                     'guide': self.topology, 'tools': self.tools_page, 'handoff': self.handoff_page}
            if page in pages:
                self.pages.select(pages[page])
                if page == 'tools':
                    self.set_advanced_open(True)
                elif page == 'guide':
                    from .ui_guide import open_guide
                    open_guide(self)
            else:
                self._error(ValueError('Unknown page %r; available: %s' % (page, ', '.join(pages))))
        self.root.protocol('WM_DELETE_WINDOW', self.close)
        self.poll_id = self.root.after(80, self._poll)
        self.root.bind('<Destroy>', self._destroyed, add='+')
        self._log('INFO', 'Session ' + self.window_id + '; new independent session.')

    def _build(self):
        r = self.root
        r.title('VCO Design Studio — New project')
        size(r, 1600, 1000, minimum=(1280, 800), at='+0+0')
        fw.apply(r, product='vco')
        normalize_family_case(r)
        from .ui_widgets import guard_combobox_wheel
        guard_combobox_wheel(r)
        self.font_family = r.fw_fonts['body'][0]
        fw.header(r, 'VCO Design Studio', 'LC topology and circuit workbench',
                  right=lambda bar: [
                      ttk.Button(bar, text='Structure packs', command=self.open_packs, style='Ghost.TButton').pack(side='left', padx=4),
                      ttk.Button(bar, text='Passive structures…', command=self.open_passive, style='Ghost.TButton').pack(side='left', padx=4),
                      ttk.Button(bar, text='Open project', command=self.load_project).pack(side='left', padx=4),
                      ttk.Button(bar, text='Save project', command=self.save_project).pack(side='left', padx=4)
                  ]).pack(fill='x')
        frame = ttk.Frame(r, padding=16)
        frame.pack(fill='both', expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(3, weight=1)
        # one read-only line: the magnetic structure selection (docs/PASSIVE.md; the dialog edits it)
        self.passive_summary = tk.StringVar(value='Passive structures: pack defaults')
        self.passive_summary_full = ''
        self.familybar = ttk.Frame(frame)
        self.familybar.grid(row=1, column=0, sticky='ew', pady=(12, 8))
        self.family_buttons = {}
        self._build_family_buttons()
        # row 2: the family summary (left) and the one-line magnet summary (right; full text as tooltip)
        summary_row = ttk.Frame(frame)
        summary_row.grid(row=2, column=0, sticky='ew', pady=(0, 8))
        summary_row.columnconfigure(0, weight=1)
        self.summary = ttk.Label(summary_row, wraplength=640, style='Dim.TLabel')
        self.summary.grid(row=0, column=0, sticky='w')
        self.passive_summary_label = ttk.Label(summary_row, textvariable=self.passive_summary, style='Dim.TLabel',
                                               wraplength=560, justify='right')
        self.passive_summary_label.grid(row=0, column=1, sticky='e', padx=(12, 0))
        Tooltip(self.passive_summary_label, lambda: self.passive_summary_full or self.passive_summary.get())
        panes = ttk.Panedwindow(frame, orient='horizontal')
        panes.grid(row=3, column=0, sticky='nsew')
        self.panes = panes
        left = ttk.Frame(panes, width=int(360 * scale(panes)), style='Panel.TFrame')
        right = ttk.Frame(panes)
        panes.add(left, weight=0)
        panes.add(right, weight=1)
        self.settings = ttk.Notebook(left)
        self.settings.pack(fill='both', expand=True)
        design_wrap, design = self._scrollable(self.settings)
        pdk_wrap, pdkpage = self._scrollable(self.settings)
        self.settings.add(design_wrap, text='Design')
        self.settings.add(pdk_wrap, text='Device binding')
        ttk.Label(design, text='Topology variant').pack(anchor='w')
        self.variant_box = ttk.Combobox(design, state='readonly', width=32)
        self.variant_box.pack(fill='x', pady=(4, 12))
        self.variant_box.bind('<<ComboboxSelected>>', self._choose_variant)
        self.parameters_frame = ttk.LabelFrame(design, text='Design frequency', padding=8)
        self.parameters_frame.pack(fill='x', pady=4)
        self.register_frame = ttk.LabelFrame(design, text='Tuning controls', padding=8)
        self.register_frame.pack(fill='x', pady=4)
        from .ui_array import ArrayPanel
        self.array_panel = ArrayPanel(self, design)
        target = ttk.LabelFrame(design, text='New output target', padding=8)
        target.pack(fill='x', pady=4)
        for row, (label, var) in enumerate([('Library', self.target_library), ('Cell', self.target_cell), ('Output folder', self.output_root)]):
            ttk.Label(target, text=label).grid(row=row, column=0, sticky='w', pady=4)
            ttk.Entry(target, textvariable=var, width=24).grid(row=row, column=1, sticky='ew', pady=4)
        target.columnconfigure(1, weight=1)
        ttk.Label(design, text='Dimensions are example seeds. Validate user devices, startup, noise and tuning coverage before adoption.', wraplength=300, foreground=fw.WARN).pack(fill='x', pady=8)
        self.netlist_button = ttk.Button(left, text='Generate', command=self.generate, style='Primary.TButton')
        self.netlist_button.pack(fill='x', pady=4)
        # the work library first (docs/WORK_LIBRARY.md): workspace + library picked from lists, PDK locked from it
        from .ui_worklib import WorkLibPanel, ParamMapPanel
        # library and PDK detection (cds.lib, work library, technology -> PDK, registered PDKs, device discovery) is
        # folded behind one button with a one-line summary; the device bindings below stay visible
        self.detect_shown = tk.BooleanVar(value=False)
        detecttoggle = ttk.Button(pdkpage, text='Library and PDK detection [+]')
        detecttoggle.pack(fill='x', pady=(0, 2))
        detectframe = ttk.Frame(pdkpage)
        self.worklib = WorkLibPanel(self, detectframe)
        self.worklib_summary = ttk.Label(pdkpage, textvariable=self.worklib.info, wraplength=310, foreground=fw.DIM,
                                         justify='left')
        self.worklib_summary.pack(fill='x', pady=(0, 6))

        def _toggle_detect(button=detecttoggle, frame=detectframe):
            shown = not self.detect_shown.get()
            self.detect_shown.set(shown)
            button.configure(text='Library and PDK detection [-]' if shown else 'Library and PDK detection [+]')
            if shown:
                frame.pack(fill='x', after=button)
            else:
                frame.pack_forget()
        detecttoggle.configure(command=_toggle_detect)
        self._toggle_detect = _toggle_detect
        # registered PDKs (data/pdk_bindings, site binding_dirs, $VCO_BINDINGS_PATH, the user binding folder)
        regbar = ttk.Frame(detectframe)
        regbar.pack(fill='x', pady=(0, 8))
        ttk.Label(regbar, text='Registered PDK').pack(side='left')
        self.registered_pdk = tk.StringVar()
        self.registered_box = ttk.Combobox(regbar, textvariable=self.registered_pdk, width=12, state='readonly',
                                           values=self._registered_pdks(), postcommand=self._refresh_registered)
        self.registered_box.pack(side='left', padx=4)
        ttk.Button(regbar, text='Load', command=self.load_registered_binding).pack(side='left')
        # the workspace is the work library's (one cds.lib field only, in the work-library panel)
        # runs by itself after the PDK lock (cached per PDK and cds.lib); the button discovers again
        self.discover_button = ttk.Button(detectframe, text='Re-discover devices of the workspace (Virtuoso)',
                                          command=self.discover_pdk)
        self.discover_button.pack(fill='x', pady=(0, 4))
        # device rows by circuit module (gm core, main / aux capacitor array, inductor fixed): ui_devices.py
        from .ui_devices import DevicePanel
        self.device_rows = DevicePanel(self, pdkpage)
        self.roles_frame = self.device_rows.frame
        ttk.Label(pdkpage, text='Model files (path | section, one per line)').pack(anchor='w', pady=(4, 0))
        self.model_text = tk.Text(pdkpage, height=3, width=30, wrap='none')
        self.model_text.pack(fill='x', pady=4)
        self.model_text.bind('<<Modified>>', self._models_changed)
        self.resolve_button = ttk.Button(pdkpage, text='Resolve terminals and CDF', command=self.resolve_binding)
        self.resolve_button.pack(fill='x', pady=4)
        bindbar = ttk.Frame(pdkpage)
        bindbar.pack(fill='x')
        ttk.Button(bindbar, text='Load binding', command=self.load_binding).pack(side='left')
        ttk.Button(bindbar, text='Save binding', command=self.save_binding).pack(side='right')
        # onboarding: merge the resolved roles into the selected registered binding (engineered fields kept), diff,
        # capability check (docs/NEW_PDK.md)
        onbar = ttk.Frame(pdkpage)
        onbar.pack(fill='x', pady=(4, 0))
        # one button per row: side by side the second one was cut off by the fixed-width side panel
        ttk.Button(onbar, text='Merge into registered binding', command=self.merge_into_registered).pack(fill='x')
        ttk.Button(onbar, text='Check capabilities', command=self.check_binding).pack(fill='x', pady=(4, 0))
        self.param_panel = ParamMapPanel(self, pdkpage)
        ttk.Label(pdkpage, textvariable=self.binding_status, wraplength=315, foreground=fw.WARN).pack(fill='x', pady=8)
        self.pages = ttk.Notebook(right)
        self.pages.pack(fill='both', expand=True, padx=(12, 0))
        # page order: the topology first, then the wired circuit graph, the device table and the optional analysis
        # tools (folded). The structure notes (mechanism, calibration, reference data) are a dialog of the topology page.
        from ..kernel.topology_view import TopologyViewer
        from .graphview import DeviceTable, GraphViewer
        from .ui_guide import open_guide
        from . import ui_advanced
        self.topology = TopologyViewer(self.pages, on_guide=lambda: open_guide(self))
        self.pages.add(self.topology, text='Topology')
        self.viewer = GraphViewer(self.pages, on_refresh=self._show_circuit)
        self.pages.add(self.viewer, text='Circuit graph')
        self.devices = DeviceTable(self.pages, open_graph=self._open_in_graph)
        self.pages.add(self.devices, text='Devices and nets')
        self.pages.add(ui_advanced.build(self, self.pages), text='Advanced tools (optional)')
        from .ui_handoff import HandoffPanel
        self.handoff_page = ttk.Frame(self.pages, padding=16)
        self.pages.add(self.handoff_page, text='Design hand-off')
        self.handoff_panel = HandoffPanel(self, self.handoff_page)
        self.pages.bind('<<NotebookTabChanged>>', lambda _event: self.handoff_panel.refresh(), add=True)
        self._circuit_pending = None
        self._circuit_delay = 0
        self.hierarchy.trace_add('write', lambda *a: self._schedule_circuit())
        self.hierarchy.trace_add('write', lambda *a: self._changed())
        self.binding_status.trace_add('write', lambda *a: self._schedule_circuit())
        foot = ttk.Frame(frame)
        foot.grid(row=4, column=0, sticky='ew', pady=(8, 4))
        self.status_chip = fw.StatusChip(foot)
        self.status_chip.pack(side='left', padx=8, pady=4)
        self.status.trace_add('write', self._status_changed)
        self._status_changed()
        self.cancel_button = ttk.Button(foot, text='Cancel task', command=self.cancel, state='disabled')
        self.cancel_button.pack(side='right')
        ttk.Button(foot, text='Clear failure', command=self.clear_failure).pack(side='right', padx=4)
        ttk.Button(foot, text='Diagnose', command=self.diagnose).pack(side='right', padx=4)
        ttk.Button(foot, text='Open log', command=self.show_log).pack(side='right', padx=4)
        self.progress = ttk.Progressbar(frame, mode='determinate', style='Horizontal.TProgressbar')
        self.progress.grid(row=5, column=0, sticky='ew')
        self.log_text = tk.Text(frame, height=4, wrap='word', bg=fw.RAISED, fg=fw.TEXT, relief='flat', padx=8, pady=4)
        self.log_text.grid(row=6, column=0, sticky='ew', pady=(4, 0))
        self.log_text.configure(state='disabled')
        # the output root only says where the next design directory goes; it is not design content (no stale hand-off)
        for var in (self.workspace, self.target_library, self.target_cell):
            var.trace_add('write', lambda *a: self._changed())

    def _status_changed(self, *_args):
        message = self.status.get()
        lower = message.lower()
        state = ('error' if any(word in lower for word in ('failed', 'failure:', 'error:')) else
                 'running' if self.busy or self._waiting is not None else
                 'warn' if any(word in lower for word in ('unresolved', 'cancel', 'unbound', 'skipped')) else
                 'done' if any(word in lower for word in ('generated', 'saved', 'loaded', 'completed', 'returned')) else 'idle')
        self.status_chip.set(state, message)
        self.status_chip._msg.configure(wraplength=max(320, self.root.winfo_width()-600))

    def _show_empty_state(self):
        self.topology.clear()
        self.pages.select(self.topology)
        self.empty_state = ttk.Frame(self.topology, padding=24, style='Panel.TFrame')
        self.empty_state.place(relx=.5, rely=.42, anchor='center')
        ttk.Label(self.empty_state, text='Explore an LC VCO topology', style='Title.TLabel').pack(pady=8)
        ttk.Label(self.empty_state, text='Load the example or choose a family above.',
                  style='PanelDim.TLabel').pack(pady=8)
        ttk.Button(self.empty_state, text='Load example', style='Primary.TButton',
                   command=self.load_example).pack(pady=16)

    def load_example(self):
        if self._blocked():
            return
        from ..kernel.common import read_json
        self.apply_project(read_json(INSTALL_ROOT / 'examples/project.json'))
        self.empty_state.place_forget()
        self.root.title('VCO Design Studio — Example')
        self.status.set('Loaded example; no simulation evidence')

    def _scrollable(self, parent):
        wrapper = ttk.Frame(parent)
        canvas = tk.Canvas(wrapper, width=int(345 * scale(wrapper)), height=1, highlightthickness=0)
        scroll = ttk.Scrollbar(wrapper, command=canvas.yview)
        scroll.pack(side='right', fill='y')
        canvas.pack(side='left', fill='both', expand=True)
        canvas.configure(yscrollcommand=scroll.set)
        content = ttk.Frame(canvas, padding=16, style='Panel.TFrame')
        fw.section(content, 'Configuration').pack(anchor='w', pady=(0, 8))
        window = canvas.create_window(0, 0, anchor='nw', window=content)
        previous = [None]
        def content_configure(event):
            dimensions = (event.width, event.height)
            if previous[0] != dimensions:
                previous[0] = dimensions
                canvas.configure(scrollregion=canvas.bbox('all'))
        content.bind('<Configure>', content_configure)
        canvas.bind('<Configure>', lambda e: canvas.itemconfigure(window, width=e.width))
        canvas.bind('<Button-4>', lambda e: canvas.yview_scroll(-3, 'units'))
        canvas.bind('<Button-5>', lambda e: canvas.yview_scroll(3, 'units'))
        return wrapper, content

    def _set_text(self, widget, text):
        widget.configure(state='normal')
        widget.delete('1.0', 'end')
        widget.insert('1.0', text)
        widget.configure(state='disabled')

    def _changed(self):
        if not self._loading:
            self.revision += 1
            if hasattr(self, 'handoff_panel'):
                self.handoff_panel.refresh()
            self._schedule_circuit(300)     # the draft graph follows the inputs (debounced; Redraw redraws now)
            if hasattr(self, 'device_rows'):
                self._update_tail_devices()
            if hasattr(self, 'array_panel'):
                self.array_panel.schedule()

    def _update_tail_devices(self):
        attachment = electrical_section(self.current_variant).get('tail_r') or {}
        self.device_rows.set_tail(attachment, self.extra_project.get('tail_r'))
        if hasattr(self, 'topology') and hasattr(self.topology, 'set_tail'):
            self.topology.set_tail(self.extra_project.get('tail_r'))     # the drawing shows the array live
            from ..kernel import module_switch
            self.topology.set_modules(r['name'] for r in module_switch.options(self._module_project())
                                      if r['state'] == module_switch.OFF and r['default'] == module_switch.ON)

    def _models_changed(self, _event=None):
        if self.model_text.edit_modified():
            self._binding_dirty()
            self.model_text.edit_modified(False)

    def _binding_dirty(self):
        if self._loading:
            return
        self._changed()
        self.binding_edited = True
        self.binding['status'] = 'unresolved'
        self.binding['unresolved'] = [{'reason': 'Binding inputs changed; resolve master terminals and CDF again'}]
        self.binding_status.set('Unresolved: inputs changed; resolve terminals and CDF again')

    def _build_family_buttons(self):
        for widget in self.familybar.winfo_children():
            widget.destroy()
        for n in range(len(self.family_buttons) + len(self.families) + 1):
            self.familybar.columnconfigure(n, weight=0)
        self.family_buttons = {}
        for n, family in enumerate(self.families):
            self.familybar.columnconfigure(n, weight=1)
            button = ttk.Button(self.familybar, text=family['name'], style='TButton', command=lambda fid=family['id']: self._choose_family(fid))
            button.grid(row=0, column=n, sticky='ew', padx=(0, 4))
            self.family_buttons[family['id']] = button

    def open_packs(self):
        """Dialog "Structure packs": list / install / remove / verify structure packs (vco_studio/studio/ui_packs.py)."""
        from .ui_packs import PackDialog
        self.pack_dialog = PackDialog(self)
        return self.pack_dialog

    def open_passive(self):
        """Dialog "Passive structures": the Flux structure of every magnetic cell (vco_studio/studio/ui_passive.py, docs/PASSIVE.md)."""
        from .ui_passive import PassiveDialog
        if self._blocked():
            return None
        self.passive_dialog = PassiveDialog(self)
        return self.passive_dialog

    def _drop_magnet_geometry(self):
        """An older project's magnet sizes (magnetics.<M>.params / mode / layers, leg and shield sizes) are ignored:
        geometry is set in Flux (docs/PASSIVE.md). One log line names them."""
        from ..kernel import passive_select
        sel = self.extra_project.get('magnetics')
        dropped = passive_select.geometry_dropped(sel)
        if not dropped:
            return
        self.extra_project['magnetics'] = {n: passive_select.strip_geometry(e)[0] for n, e in sel.items()}
        self._log('INFO', 'Ignored magnet geometry from the project (sizes are set in Flux): ' + ', '.join(dropped))

    def set_magnetics(self, selection):
        """Write the dialog's ``magnetics`` into the project (empty = the pack's default magnets) and mark the design
        changed."""
        if selection:
            self.extra_project['magnetics'] = copy.deepcopy(selection)
        else:
            self.extra_project.pop('magnetics', None)
        self._update_passive_summary()
        self._changed()
        self._schedule_circuit()

    def _model_states(self):
        """{magnet: short model state} of the non-ideal pre-simulation models (``quick ΔL -3 %``, ``EM✓``,
        ``EM✗(stale)``; docs/PASSIVE.md "Electrical model")."""
        field = (self.extra_project.get('simulation') or {}).get('passive_model')
        if not field:
            return {}
        from ..kernel import passive_model as pm
        project = self.collect_project()
        out = {}
        for name, rec in (field.get('magnets') or {}).items():
            if rec.get('kind', 'ideal') != 'ideal':
                out[name] = pm.summary_text(rec, pm.problems(project, name, rec), pm.warnings(project, name, rec))
        return out

    def _update_passive_summary(self):
        """Short header line (structure and tap state of every magnet) + the full text as its tooltip."""
        from ..kernel.passive_select import summary, summary_short
        if hasattr(self, 'passive_summary'):
            sel = self.extra_project.get('magnetics')
            try:
                models = self._model_states()
                self.passive_summary.set(summary_short(sel, self.family_id, self.variant_id.get(), models))
                self.passive_summary_full = summary(sel, self.family_id, self.variant_id.get(), models)
            except Exception:  # noqa: BLE001 - a summary never blocks the Studio (e.g. a variant without packaging)
                self.passive_summary.set(summary(sel))
                self.passive_summary_full = self.passive_summary.get()

    def reload_families(self):
        """Re-read the installed packs and rebuild the family buttons and variant list (after pack install/remove).
        A removed current family switches to the first remaining one; with no pack left the picker is empty."""
        from ..kernel import catalog, packs
        packs.reload()          # drops everything derived from the packs as well (cards, coefficient tables)
        old_variants = [v['id'] for v in getattr(self, 'variants', [])]
        self.families = catalog.list_studio_families()
        self._build_family_buttons()
        ids = [f['id'] for f in self.families]
        if not ids:
            self.family_id = None
            self.variants = []
            self.variant_box.configure(values=[])
            self.variant_box.set('')
            self.summary.configure(text='')
            self.current_variant = {}
            self.topology.clear()
            self.viewer.clear()
            self.devices.clear()
            self.status.set('No structure pack installed: launch pack list / launch pack install')
            return
        if self.family_id is None:
            # the first pack(s) installed into an empty root: leave the "no pack" state
            self._log('INFO', 'Structure packs installed: %s; selected %s' % (', '.join(ids), ids[0]))
            self._choose_family(ids[0])
            self.status.set('Ready · structure packs %s' % ', '.join(ids))
            return
        if self.family_id not in ids:
            self._log('INFO', 'Structure pack %s removed; switched to %s' % (self.family_id, ids[0]))
            self._choose_family(ids[0])
            return
        family = self.families[ids.index(self.family_id)]
        if [v['id'] for v in family['variants']] != old_variants:
            self._choose_family(self.family_id)
        else:
            self.variants = family['variants']
            for fid, button in self.family_buttons.items():
                button.configure(text=('● ' if fid == self.family_id else '') + next(f['name'] for f in self.families if f['id'] == fid))

    def _choose_family(self, family_id):
        if self.busy:
            return
        if hasattr(self, 'empty_state'):
            self.empty_state.place_forget()
        self.family_id = family_id
        family = next(f for f in self.families if f['id'] == family_id)
        for fid, button in self.family_buttons.items():
            button.configure(style='SelectedFamily.TButton' if fid == family_id else 'TButton', text=('● ' if fid == family_id else '') + next(f['name'] for f in self.families if f['id'] == fid))
        self.summary.configure(text=family.get('summary', ''))
        self.variants = family['variants']
        self.variant_box.configure(values=[v.get('name', v['id']) for v in self.variants])
        self.variant_box.current(0)
        self._choose_variant()

    def _choose_variant(self, _event=None):
        if self.busy:
            return
        from ..kernel import catalog
        index = self.variant_box.current()
        if index < 0:
            return
        variant = self.variants[index]
        self.variant_id.set(variant['id'])
        self.current_variant = catalog.get_variant(self.family_id, variant['id'])
        self.current_variant.setdefault('family', self.family_id)
        if not self._loading:
            self.project_lacks = ()
            self.opened = None
            self.extra_project.pop('overrides', None)
            self.extra_project.pop('bank_style', None)
            # the magnets belong to the variant; the Passive structures dialog shows what a new design starts with
            from ..kernel.passive_select import new_project_selection
            self.extra_project.pop('magnetics', None)
            chosen = new_project_selection(self.family_id, variant['id'])
            if chosen:
                self.extra_project['magnetics'] = chosen
            self.extra_project.pop('modules', None)
            from ..kernel import tailres
            if not tailres.supported(self.family_id, variant['id'])[0]:
                self.extra_project.pop('tail_r', None)     # the new structure has no tail attach point
            self.bank_style.set(catalog.DEFAULT_BANK_STYLE)
            self.array_panel.load({})
        self._update_hierarchy(default=not self._loading)
        self._update_passive_summary()
        self._show_variant_graph()
        self._build_fields()
        self._update_guide()
        self._changed()

    def _show_variant_graph(self):
        from ..kernel import naming
        display = self.current_variant
        if self.extra_project.get('naming', 'v2') == 'v2':
            display = copy.deepcopy(display)
            display['graph']['naming'] = 'v2'
            naming.rename_graph(display['graph'], self.family_id, self.variant_id.get())
        self.topology.set_variant(self.family_id, self.variant_id.get(), display['graph'],
                                  name=self.current_variant.get('name'))
        if not self._loading:
            self.pages.select(self.topology)     # a new structure opens on its topology
        self._schedule_circuit()

    def _build_fields(self):
        from ..kernel import catalog
        for frame in (self.parameters_frame, self.register_frame):
            for widget in frame.winfo_children():
                widget.destroy()
        self.parameter_vars = {}
        project = catalog.default_project(self.family_id, self.variant_id.get())
        parameters = project['parameters']
        if 'temp_c' in parameters:
            # design-flow default (TT, 27 C; same as `launch project --binding`); template conditions only when a
            # project file says so (apply_project overwrites these fields)
            parameters['temp_c'] = 27
        vdd = self._binding_vdd()
        if vdd is not None and 'vdd' in parameters:
            # the active binding's start VDD (pdk.vdd_default, else vdd_nominal), as `launch project --binding`
            # (docs/NEW_PDK.md "Supply"), not the template's value
            parameters['vdd'] = vdd
        labels = [('frequency_guess_ghz', 'Frequency guess (GHz)')]
        if self.target_cell.get() == self.default_target_cell:
            self.default_target_cell = project['target_cell'] if ui_flag(self.family_id, 'keep_target_cell', False) else 'vco_design'
            self.target_cell.set(self.default_target_cell)
        self.parameter_defaults = parameters
        for row, (key, label) in enumerate(labels):
            if key not in parameters:
                continue
            var = tk.StringVar(value=str(parameters[key]))
            self.parameter_vars[key] = var
            ttk.Label(self.parameters_frame, text=label).grid(row=row, column=0, sticky='w', pady=4)
            ttk.Entry(self.parameters_frame, textvariable=var, width=13).grid(row=row, column=1, sticky='e', pady=4)
            var.trace_add('write', lambda *a: self._changed())
        self.extra_parameters = {k: v for k, v in parameters.items() if k not in self.parameter_vars}
        self.register_vars, self.register_extra, self.register_notes = {}, {}, {}
        definitions = register_definitions(self.current_variant)
        defaults_regs = project.get('registers', {})
        for row, (bank, definition) in enumerate(definitions.items()):
            default = defaults_regs.get(bank, {})
            bits = tk.StringVar(value=str(default.get('bits', definition.get('bits', 4))))
            value = tk.StringVar(value=str(default.get('value', definition.get('default', 0))))
            self.register_vars[bank] = (bits, value)
            self.register_extra[bank] = {k: copy.deepcopy(v) for k, v in default.items() if k not in ('bits', 'value')}
            head = ttk.Frame(self.register_frame)
            head.grid(row=row*2, column=0, columnspan=2, sticky='w', pady=4)
            ttk.Label(head, text='Main tuning' if bank == 'main' else 'Auxiliary tuning').pack(side='left')
            self.register_notes[bank] = ttk.Label(head, foreground=fw.DIM)
            self.register_notes[bank].pack(side='left', padx=(6, 0))
            fields = ttk.Frame(self.register_frame)
            fields.grid(row=row*2+1, column=0, columnspan=2, sticky='w')
            ttk.Label(fields, text='bits').pack(side='left')
            ttk.Spinbox(fields, textvariable=bits, from_=1, to=12, width=5).pack(side='left', padx=(4, 12))
            bits.trace_add('write', lambda *_, width=bits, code=value: self._clamp_register_code(width, code))
            for var in (bits, value):
                var.trace_add('write', lambda *a: self._changed())
        if hasattr(self, 'ac_bank_box'):
            self.ac_bank_box.configure(values=list(definitions))
            self.ac_bank.set('main')
            main_bits = int(self.register_vars.get('main', (tk.StringVar(value='4'),))[0].get())
            self.ac_codes.set('0,' + str(2**main_bits-1))
        if 'aux' not in definitions:
            ttk.Label(self.register_frame, text='Main tuning only', wraplength=290, foreground=fw.DIM).grid(row=8, column=0, sticky='w', pady=(8, 0))
        self._show_register_rules()
        self._build_tail_fields()
        self._build_module_fields()

    def _show_register_rules(self):
        """Beside a register that takes its code from another one: which, and how many codes apart."""
        from ..kernel.generator import code_rule
        for bank, note in self.register_notes.items():
            rule = code_rule(self.register_extra[bank])
            note.configure(text='follows %s%s' % (rule['track'], ' %+d' % rule['offset'] if rule['offset'] else '') if rule else '')

    def _build_tail_fields(self):
        """Tail resistor array checkbox + style (Tuning controls) for a structure whose pack declares a tail attach
        point (electrical.tail_r); docs/SCHEMATIC.md "Tail resistor array". The array uses PDK devices (Circuit
        modules › Tail R array); its ideal LSB fallback (tail_r.r_lsb_ohm) is set in the project file or the CLI."""
        from ..kernel import tailres
        self.tail_vars = None
        ok, why = tailres.supported(self.family_id, self.variant_id.get())
        if not ok:
            return
        on = tk.BooleanVar(value=False)
        style = tk.StringVar(value='binary')
        connection = tk.StringVar(value='parallel')
        bits = tk.StringVar(value=str(tailres.BITS))
        self.tail_vars = (on, style, connection)
        self.tail_bits = bits
        box = ttk.Frame(self.register_frame)
        box.grid(row=10, column=0, columnspan=2, sticky='ew', pady=(8, 0))
        check = ttk.Checkbutton(box, text='Tail resistor array', variable=on)
        check.grid(row=0, column=0, columnspan=4, sticky='w')
        Tooltip(check, lambda: 'Switched resistor array in series with the core sources. ' + why)
        ttk.Label(box, text='style').grid(row=1, column=0, sticky='w', padx=(18, 4))
        style_box = ttk.Combobox(box, textvariable=style, values=list(tailres.STYLES), state='readonly', width=11)
        style_box.grid(row=1, column=1, sticky='w')
        ttk.Label(box, text='connection').grid(row=2, column=0, sticky='w', padx=(18, 4), pady=(2, 0))
        connection_box = ttk.Combobox(box, textvariable=connection, values=list(tailres.CONNECTIONS), state='readonly',
                                      width=11)
        connection_box.grid(row=2, column=1, sticky='w', pady=(2, 0))
        Tooltip(connection_box, 'parallel: every bit is one resistor in series with its own switch, all bits in parallel '
                                '(the switch is at the rail). Code 0 turns every branch on (smallest R); the last code '
                                'would open the source path and is refused.\n'
                                'series: the segments are in series and a switch bypasses each of them; code 0 = 0 Ω.\n'
                                'Changing it restarts from the default LSB of the connection.')
        ttk.Label(box, text='bits').grid(row=1, column=2, sticky='w', padx=(12, 4))
        bits_box = ttk.Combobox(box, textvariable=bits, state='readonly', width=3,
                                values=[str(n) for n in range(tailres.BITS_RANGE[0], tailres.BITS_RANGE[1] + 1)])
        bits_box.grid(row=1, column=3, sticky='w')
        Tooltip(bits_box, 'Bits of the tail code. Changing it sets the code back to 0 and drops the code table.\n'
                          'The automatic design works with 3 bits.')
        self.tail_widgets = (style_box, connection_box, bits_box)
        bits.trace_add('write', lambda *_: self._tail_edited())
        connection.trace_add('write', lambda *_: self._tail_edited())
        on.trace_add('write', lambda *_: self._tail_edited())
        style.trace_add('write', lambda *_: self._tail_edited())
        self._sync_tail_fields()

    def _sync_tail_fields(self):
        """Show the project's tail_r option in the Tuning controls fields (without writing it back)."""
        if not getattr(self, 'tail_vars', None):
            return
        from ..kernel import tailres
        on, style, connection = self.tail_vars
        cfg = self.extra_project.get('tail_r') or {}
        self._tail_quiet = True
        try:
            on.set(bool(cfg))
            style.set(cfg.get('style', 'binary'))
            self.tail_bits.set(str(cfg.get('bits', tailres.BITS)))
            connection.set(cfg.get('connection', tailres.LEGACY_CONNECTION if cfg else tailres.CONNECTIONS[0]))
        finally:
            self._tail_quiet = False
        for widget in self.tail_widgets:
            widget.configure(state='readonly' if cfg else 'disabled')

    def _tail_edited(self):
        """Checkbox / style edit: write extra_project['tail_r'] (other keys such as r_lsb_ohm, table or resistor are
        kept; a new array starts from the default ideal LSB); unchecking removes tail_r, the tail-array sizing
        (array_scaling.tail_array) and its fixed device parameters."""
        from ..kernel import tailres
        if getattr(self, '_tail_quiet', False) or not getattr(self, 'tail_vars', None):
            return
        on, style, connection = self.tail_vars
        if not on.get():
            self.extra_project.pop('tail_r', None)
            self.array_panel.drop_module(tailres.MODULE)
        else:
            cfg = dict(self.extra_project.get('tail_r') or {})
            chosen = connection.get()
            if chosen != cfg.get('connection', tailres.LEGACY_CONNECTION if cfg else None):
                # the LSB, the codes and the per-bit sizing of one connection mean something else in the other
                cfg = {k: v for k, v in cfg.items() if k in ('style', 'bits', 'resistor', 'link_c_f')}
                cfg.update(tailres.new_array(chosen))
                self.array_panel.drop_module(tailres.MODULE)
            cfg['style'] = style.get() or 'binary'
            count = int(self.tail_bits.get() or tailres.BITS)
            if count != cfg.get('bits', tailres.BITS):
                cfg.pop('table', None)
                cfg.pop('code', None)
                cfg.pop('bits', None)
                if count != tailres.BITS:
                    cfg['bits'] = count
            self.extra_project['tail_r'] = cfg
        for widget in self.tail_widgets:
            widget.configure(state='readonly' if on.get() else 'disabled')
        self._changed()

    def _build_module_fields(self):
        """One checkbox per module the design can do without (kernel/module_switch.py); the tail resistor array has its
        own fields above."""
        from ..kernel import module_switch
        self.module_vars = {}
        rows = [r for r in module_switch.options(self._module_project()) if r['role'] != 'tail_r']
        box = ttk.Frame(self.register_frame)
        box.grid(row=11, column=0, columnspan=2, sticky='ew', pady=(8, 0))
        ttk.Label(box, text='Optional modules').grid(row=0, column=0, columnspan=3, sticky='w')
        partners = set()
        for row in rows:
            if row['name'] in partners:
                continue
            partners.update(row['with'])
            var = tk.BooleanVar(value=row['state'] == module_switch.ON)
            check = ttk.Checkbutton(box, text=', '.join([row['name']] + row['with']), variable=var)
            index = len(self.module_vars)
            check.grid(row=1 + index // 3, column=index % 3, sticky='w', padx=(18 if index % 3 == 0 else 8, 4))
            Tooltip(check, '%s between %s.\nUnchecked: the design has no such module, neither in the circuit nor in the '
                           'schematic and the LVS netlist.' % ('Fixed capacitor' if row['role'] == 'fixed_cap' else
                                                               'Supply decoupling', ' and '.join(row['nets'].values())))
            self.module_vars[row['name']] = var
            var.trace_add('write', lambda *_, name=row['name']: self._module_edited(name))

    def _module_project(self):
        return dict({k: copy.deepcopy(self.extra_project[k]) for k in ('modules', 'layout', 'tail_r', 'naming')
                     if k in self.extra_project}, family=self.family_id, variant=self.variant_id.get())

    def _sync_module_fields(self):
        """Show the project's modules in the checkboxes (without writing them back)."""
        from ..kernel import module_switch
        state = {r['name']: r['state'] for r in module_switch.options(self._module_project())}
        self._module_quiet = True
        try:
            for name, var in self.module_vars.items():
                var.set(state[name] == module_switch.ON)
        finally:
            self._module_quiet = False

    def _module_edited(self, name):
        from ..kernel import module_switch
        if getattr(self, '_module_quiet', False):
            return
        edited = module_switch.set_module(self._module_project(), name, self.module_vars[name].get())
        for key in ('modules', 'layout'):
            if key in edited:
                self.extra_project[key] = edited[key]
            else:
                self.extra_project.pop(key, None)
        self._changed()

    def _update_guide(self):
        """Refresh the Structure notes dialog when it is open (ui_guide.py)."""
        from .ui_guide import refresh_guide
        refresh_guide(self)

    def _schedule_circuit(self, delay=0):
        """Redraw the circuit graph / device table: at once when the event is handled (variant, hierarchy, magnets,
        binding) or ``delay`` ms after the last input edit (debounce)."""
        if not hasattr(self, 'devices'):
            return
        pending = getattr(self, '_circuit_pending', None)
        if pending is not None:
            if delay and not self._circuit_delay:
                return                  # an immediate redraw is queued: it covers this edit
            self.root.after_cancel(pending)
        self._circuit_delay = delay
        self._circuit_pending = (self.root.after(delay, self._show_circuit) if delay
                                 else self.root.after_idle(self._show_circuit))

    def _show_circuit(self, generated=None):
        if getattr(self, '_circuit_pending', None) is not None:
            try:
                self.root.after_cancel(self._circuit_pending)
            except tk.TclError:
                pass
        self._circuit_pending = None
        if self.family_id is None:
            return
        if generated is None and self.generated_dir is not None and self.generated_revision == self.revision \
                and (self.generated_dir / 'graph.json').exists():
            generated = self.generated_dir           # nothing edited since the generation: draw what was generated
        from .graphview import app_design
        try:
            design, ctx, note = app_design(self, generated)
        except Exception as error:  # noqa: BLE001 - the drawing never blocks the Studio
            self.viewer.source_note.set('The circuit graph cannot be drawn: %s' % error)
            self._log('WARN', 'Circuit graph: %s' % error)
            return
        self.viewer.set_design(design, ctx)
        self.viewer.source_note.set(note)
        self.devices.set_design(design, ctx)

    def _open_in_graph(self, path, name):
        """Device table double-click: show the row's cell in the circuit graph with the instance selected."""
        self.pages.select(self.viewer)
        self.viewer.show_path(path, select=name)

    def _collect_array_options(self, project):
        from math import isfinite
        from ..kernel.fabrication import capacitor_unit
        from ..kernel.generator import switch_unit

        values = {}
        for key, var in self.array_vars.items():
            raw = var.get().strip()
            if raw:
                try:
                    value = float(raw)
                except ValueError:
                    raise ValueError(key + ' must be a number') from None
                if not isfinite(value):
                    raise ValueError(key + ' must be finite')
                values[key] = value

        previous = project.pop('capacitor_unit', None) or {}
        cap = {key: values[key] for key in ('nh', 'aspect') if key in values}
        if cap:
            # tol and the layout-support keys (scale_axis, main_only, aux_nh) have no field here: kept as they were
            for key in ('tol', 'scale_axis', 'main_only', 'aux_nh'):
                if key in previous:
                    cap[key] = previous[key]
            parsed = capacitor_unit({'capacitor_unit': cap})
            if 'nh' in parsed and (parsed['nh'] <= 0 or parsed['nh'] % 2):
                raise ValueError('capacitor_unit.nh must be a positive even number')
            if 'tol' not in cap:
                parsed.pop('tol')
            project['capacitor_unit'] = parsed

        project.pop('switch_unit', None)
        if 'nf_max' in values:
            project['switch_unit'] = switch_unit({'switch_unit': {'nf_max': values['nf_max']}})

    def collect_project(self, *, include_ideal=True, include_scaling=True):
        from ..kernel import catalog
        project = catalog.default_project(self.family_id, self.variant_id.get(), binding=self.binding)
        # what an opened project does not say stays unsaid: a default of new projects would change its circuit
        for key in self.project_lacks + ('magnetics',):
            project.pop(key, None)
        project.update(copy.deepcopy(self.extra_project))
        project['switch_device'] = self.switch_choice()
        project.update({'family': self.family_id, 'variant': self.variant_id.get(), 'binding': copy.deepcopy(self.binding), 'workspace': self.workspace.get(), 'target_library': self.target_library.get(), 'target_cell': self.target_cell.get(), 'output_root': self.output_root.get()})
        project['parameters'] = copy.deepcopy(self.extra_parameters)
        for name, variable in self.parameter_vars.items():
            value = float(variable.get())
            if not __import__('math').isfinite(value):
                raise ValueError(name + ' must be finite')
            default = self.parameter_defaults[name]
            project['parameters'][name] = default if value == default else value
        project['registers'] = {}
        for bank, (bits_var, value_var) in self.register_vars.items():
            bits, value = int(bits_var.get()), int(value_var.get())
            if not 1 <= bits <= 12 or not 0 <= value < 2**bits:
                raise ValueError(bank + ' requires 1–12 bits and a code within range')
            # the fields without an entry here (how the register follows another one) stay as the project has them
            project['registers'][bank] = dict(copy.deepcopy(self.register_extra[bank]), bits=bits, value=value)
        project['hierarchy'] = self.hierarchy.get()
        self._collect_array_options(project)
        if self.bank_style.get() != BANK_STYLE_PER_REGISTER:
            project['bank_style'] = self.bank_style.get()
        project = self.worklib.to_project(project)
        self.array_panel.collect(project, include_ideal=include_ideal, include_scaling=include_scaling)
        if self.opened is not None:
            # written as it was opened: what it does not say and was not changed here stays unsaid, in its own order
            for key, value in self.opened['window'].items():
                if key not in self.opened['keys'] and project.get(key) == value:
                    project.pop(key, None)
            chosen, word = self.opened['switch']
            if word is not None and project.get('switch_device') == chosen:
                project['switch_device'] = word        # the name the project stores for the same array switch
            project = _in_order_of(self.opened['keys'], project)
        return project

    def switch_choice(self):
        """``switch_device`` of the current inputs. An array switch chosen on the Device binding page
        (module_roles.array.switch) wins over it in the generator."""
        from ..kernel import bank_device
        choice = self.switch_device or bank_device.project_default(self.binding)
        return choice if choice != bank_device.MODEL or bank_device.supports_logic_lvt(self.binding) else bank_device.RF

    def array_devices(self):
        """{slot: entry} of the capacitor array devices the binding declares apart from its global roles and the current
        inputs use: the array switch (bank_switch_role) and the MOM capacitor (roles.cap_mom). The device rows show them."""
        from ..kernel import bank_device, modules
        from ..kernel.fabrication import effective_kinds
        out, b = {}, self.binding
        if self.switch_choice() == bank_device.MODEL and not modules.module_entry(b, 'array', 'switch')[1]:
            out['switch'] = b['bank_switch_role']
        mom = (b.get('roles') or {}).get('cap_mom')
        if mom and effective_kinds({'capacitor': self.capacitor_choice()}, b)['array'] == 'mom':
            out['cap'] = mom
        return out

    def capacitor_choice(self):
        from ..kernel.catalog import DEFAULT_CAPACITOR
        return self.extra_project.get('capacitor', DEFAULT_CAPACITOR)

    def choose_array_device(self, slot, cell):
        """The user typed ``cell`` ({library, cell}) in a main array row. True when it is one of the devices the binding
        already declares for the array: the project setting follows and nothing has to be resolved again."""
        from ..kernel import bank_device, modules
        from ..kernel.fabrication import capacitor_kinds
        b, roles = self.binding, self.binding.get('roles') or {}
        same = lambda e: bool(e) and (e.get('library'), e.get('cell')) == (cell['library'], cell['cell'])
        if slot == 'switch' and bank_device.supports_logic_lvt(b) and (same(b['bank_switch_role']) or same(roles.get('nmos'))):
            self.switch_device = bank_device.MODEL if same(b['bank_switch_role']) else bank_device.RF
            if not modules.module_entry(b, 'array', 'switch')[1]:
                self._changed()
                return True
            # an array device of its own is in the binding: it goes with the next Resolve, then this setting counts
        if slot == 'cap' and roles.get('cap_mom') and (same(roles['cap_mom']) or same(roles.get('cap'))):
            self.extra_project['capacitor'] = dict(capacitor_kinds({'capacitor': self.capacitor_choice()}),
                                                   array='mom' if same(roles['cap_mom']) else 'mim')
            self._changed()
            return True
        return False

    def apply_project(self, project):
        from ..kernel import bank_device
        if project.get('schema') not in (bank_device.LEGACY_SCHEMA, bank_device.PROJECT_SCHEMA):
            raise ValueError('Expected a vco.project.v1 or vco.project.v2 project')
        # the array switch of the project (a project without the key was made with the regular NMOS)
        choice = bank_device.selection(project) or bank_device.RF
        if choice not in (bank_device.RF, bank_device.MODEL):
            self._log('WARN', 'The array switch %s of this project cannot be edited in the window: the array switch of the '
                      'Device binding page is used.' % choice)
            choice = bank_device.RF
        from ..kernel.catalog import LEGACY_BANK_STYLE
        from ..kernel.fabrication import LEGACY_CAPACITOR, capacitor_unit
        from ..kernel.generator import switch_unit
        from ..kernel.naming import version

        if not any(f['id'] == project.get('family') for f in self.families):
            from ..kernel.packs import PackNotInstalled
            raise PackNotInstalled(project.get('family'), 'schematic')
        cap = capacitor_unit(project) or {}
        switch = switch_unit(project) or {}
        if self._waiting is not None:
            self.cancel()                                       # a task that waited was meant for the former project
        self._loading = True
        self.generated_dir = self.generated_revision = None     # they belong to the design that was open before
        self.handoff_panel.reset()
        try:
            self.extra_project['naming'] = version(project)
            self._choose_family(project['family'])
            self.switch_device = choice
            match = next(i for i, v in enumerate(self.variants) if v['id'] == project['variant'])
            self.variant_box.current(match)
            self._choose_variant()
            for key, value in project.get('parameters', {}).items():
                if key in self.parameter_vars:
                    self.parameter_vars[key].set(str(value))
                    self.parameter_defaults[key] = value        # 10.0 stays 10.0: the graph hash sees the difference
                else:
                    self.extra_parameters[key] = value
            for bank, values in project.get('registers', {}).items():
                if bank not in self.register_vars:
                    raise ValueError('Topology has no independent register ' + bank)
                self.register_vars[bank][0].set(str(values['bits']))
                self.register_vars[bank][1].set(str(values.get('value', 0)))
                self.register_extra[bank] = {k: copy.deepcopy(v) for k, v in values.items() if k not in ('bits', 'value')}
            self._show_register_rules()
            for key in ('workspace', 'target_library', 'target_cell', 'output_root'):
                if key in project:
                    getattr(self, key).set(project[key])
            self.extra_project = {key: copy.deepcopy(value) for key, value in project.items() if key not in ('switch_device', 'family', 'variant', 'binding', 'parameters', 'registers', 'workspace', 'target_library', 'target_cell', 'output_root', 'work_library')}
            from ..kernel import metal_resistor, prelayout
            from ..kernel.generator import RULES
            self.project_lacks = tuple(k for k in (prelayout.KEY, metal_resistor.KEY, RULES) if k not in project)
            self.array_panel.load(project)
            self._drop_magnet_geometry()
            self.extra_project.setdefault('naming', 'v1')
            self.hierarchy.set(project.get('hierarchy', 'flat'))
            self.extra_project.setdefault('capacitor', LEGACY_CAPACITOR)
            style = project.get('bank_style', LEGACY_BANK_STYLE)
            self.bank_style.set(BANK_STYLE_PER_REGISTER if isinstance(style, dict) else style or LEGACY_BANK_STYLE)
            for key, var in self.array_vars.items():
                var.set(str(switch.get(key, cap.get(key, ''))))
            self._update_tail_devices()
            self._sync_tail_fields()
            self._sync_module_fields()
            self._apply_binding(project.get('binding', self.binding))
            if choice == bank_device.MODEL and self.switch_choice() != choice:
                self._log('WARN', 'switch_device %s of this project needs a PDK binding with a low-Vt array switch, its '
                          'binding has none: the array switch is the regular NMOS. Load the PDK again to use it.' % choice)
            if 'vdd' not in project.get('parameters', {}) and 'vdd' in self.extra_parameters:
                vdd = self._binding_vdd()
                if vdd is not None:
                    self.extra_parameters['vdd'] = vdd
            self.worklib.from_project(project)
            self._update_passive_summary()
            self.opened = {'keys': _key_order(project), 'window': {'hierarchy': self.hierarchy.get(), 'output_root': self.output_root.get(),
                                                             'switch_device': self.switch_choice()},
                           'switch': (self.switch_choice(), project.get('switch_device') if self.switch_choice() == bank_device.selection(project)
                                      else None)}
        finally:
            self._loading = False
        self._changed()

    def load_project(self, path=None):
        if self._blocked():
            return
        path = path or filedialog.askopenfilename(title='Open project', filetypes=[('VCO project', '*.json')], parent=self.root)
        if not path or self._blocked():             # a task may have started while the dialog was open
            return
        design = Path(path) if Path(path).is_dir() else None       # a generated design directory: its project, generated already
        path = design / 'project.json' if design else path
        try:
            from ..kernel.bank_device import LEGACY_SCHEMA, PROJECT_SCHEMA
            self.apply_project(read_json(path, (LEGACY_SCHEMA, PROJECT_SCHEMA)))
            if design and (design / 'manifest.json').is_file():
                self.generated_dir, self.generated_revision = design.resolve(), self.revision
                self.handoff_panel.refresh()
            self.project_file = Path(path)
            self.root.title('VCO Design Studio — ' + Path(path).name)
            self.file_identity = self.project_file.stat().st_mtime_ns
            self._log('INFO', 'Loaded project: ' + str(path))
        except Exception as error:
            self._error(error)

    def save_project(self):
        try:
            project = self.collect_project()
            if not self.array_panel.settled() and not self.array_panel.manual_l:
                # an estimate from before the PDK answered: the saved value would count as the user's own
                project.get('ideal_passive', {}).pop('inductance_h', None)
                project.get('ideal_passive', {}).pop('inductance_from', None)
            path = filedialog.asksaveasfilename(title='Save project', defaultextension='.json', initialfile=self.project_file.name if self.project_file else 'project.json', parent=self.root)
            if not path:
                return
            path = Path(path)
            if self.project_file == path and path.exists() and self.file_identity != path.stat().st_mtime_ns:
                raise RuntimeError('Project changed in another window. Save under a new name or reload.')
            save_json(path, project)
            self.project_file = path
            self.root.title('VCO Design Studio — ' + Path(path).name)
            self.file_identity = path.stat().st_mtime_ns
            self._log('INFO', 'Saved project: ' + str(path))
        except Exception as error:
            self._error(error)

    def choose_workspace(self):
        if self.busy:
            return
        path = filedialog.askdirectory(title='Choose workspace', parent=self.root)
        if path:
            self.workspace.set(path)

    def discover_pdk(self):
        if self.worklib.discovery_key():
            # a work library with a locked PDK: discover again, refresh its cache (background, like the automatic run)
            self.worklib.auto_discover(refresh=True)
            return
        workspace = self.workspace.get().strip()
        if not workspace:
            self._error(ValueError('Select a workspace before discovery'))
            return
        from ..kernel import pdk
        self._start('Discover devices', lambda cancel, log: pdk.discover(workspace, lock=pdk.site_lock()), self._discovered)

    def _discovered(self, result):
        self.discovery = result
        libs = [lib['name'] for lib in result.get('libraries', [])]
        self.device_rows.set_libraries(libs)
        self.device_rows._library_chosen()
        self.binding_status.set('Found {} libraries; select devices and resolve the binding.'.format(len(libs)))
        self._set_text(self.artifacts, json.dumps(result, ensure_ascii=False, indent=2))

    def _choose_model(self, binding):
        from ..kernel import worklib
        path = filedialog.askopenfilename(title=worklib.MISSING_MODEL, parent=self.root,
                                          filetypes=[('Spectre models', '*.scs *.lib'), ('All files', '*')])
        if not path:
            return binding
        try:
            chosen = worklib.model_includes_for(path)
        except (OSError, ValueError) as error:
            self._log('WARN', str(error))
            self.status.set(worklib.MISSING_MODEL)
            return binding
        kept = [x for x in binding.get('model_includes', [])
                if not worklib.studio_model(x.get('path')) and not worklib.missing_models({'model_includes': [x]})]
        includes = kept + [x for x in chosen if x not in kept]
        # asked once per PDK: the choice is reused while its files stay readable
        if worklib.remember_models(binding, includes):
            self._log('INFO', 'Model choice saved for this PDK: ' + ', '.join(
                x['path'] + (' section=' + x['section'] if x.get('section') else '') for x in includes))
        return worklib.with_models(binding, includes)

    def _persist_model_selection(self, path, binding, previous=None):
        from ..kernel import pdkreg, worklib
        if not path or Path(path).parent.resolve() != pdkreg.USER_DIR.resolve():
            return binding
        previous = previous if previous is not None else read_json(path, pdkreg.BINDING_SCHEMA)
        repaired = worklib.with_models(worklib.repair_models(previous), binding['model_includes'])
        if worklib.save_model_repair(path, previous, repaired):
            return read_json(path, pdkreg.BINDING_SCHEMA)
        return binding

    def _load_model_selection(self, binding, path):
        from ..kernel import pdkreg, worklib
        if Path(path).parent.resolve() != pdkreg.USER_DIR.resolve() or not worklib.missing_models(binding):
            return binding
        previous = read_json(path, pdkreg.BINDING_SCHEMA)
        chosen = self._choose_model(binding)
        return self._persist_model_selection(path, chosen, previous) if chosen is not binding else binding

    def resolve_binding(self, then=None):
        from ..kernel import pdk, worklib
        workspace = self.workspace.get().strip()
        if not workspace:
            self._error(ValueError('Provide a workspace'))
            return
        try:
            includes = []
            for row in self.model_text.get('1.0', 'end').splitlines():
                if row.strip():
                    path, _, section = row.strip().partition('|')
                    if not worklib.studio_model(path.strip()):
                        includes.append(worklib.model_include(path.strip(), section.strip() or None))
        except (OSError, ValueError) as error:
            self._error(error)
            return
        rec = self.worklib.record or {'workspace': workspace, 'cds_lib': str(Path(workspace) / 'cds.lib')}
        roles = self.device_rows.selections()
        if not roles:
            self._error(ValueError('Choose at least one device before resolving CDF'))
            return
        tail_sides = self.device_rows.tail_sides
        tail_slots = {'res'} | {'switch' if side == 'n' else 'switch_p' for side in tail_sides} if tail_sides else ()
        from ..kernel.pdkreg import binding_pdk_id, canonical
        pid = binding_pdk_id(self.binding)[0] if self.binding.get('roles') else None
        overrides = (self.override_dir(), canonical(pid) or pid) if pid else None
        self._resolve_choices = self.device_rows.separations()
        self._start('Resolve terminals and CDF',
                    lambda cancel, log: worklib.resolve_devices(rec, dict(self.binding, model_includes=includes),
                                                               roles, pdk.load_profile(), cancel, tail_slots,
                                                               overrides),
                    lambda binding: self._resolved_binding(binding, then))

    def _resolved_binding(self, binding, then=None):
        binding = self._confirm_extra_terminals(binding)
        for message in binding.pop('mapping_conflicts', None) or ():
            self._log('WARN', 'Resolve: ' + message)
        if binding.get('parameter_overrides'):
            self._log('INFO', 'Resolve: applied the user parameter-mapping override %s' % binding['parameter_overrides'])
        if not self.worklib.adopt_resolved(binding) and self.worklib.confirm_binding_change(binding):
            self._apply_binding(binding)
        # the per-module device choices (a separate aux / tail array) stay as the user set them
        self.device_rows.restore_separations(getattr(self, '_resolve_choices', None))
        if then and not self.binding_edited:
            if self.binding.get('unresolved') or self.binding.get('status') != 'resolved':
                self._error(ValueError('The changed devices could not be resolved: ' + self.binding_status.get()))
            else:
                self.root.after_idle(then)

    def _confirm_extra_terminals(self, b):
        """A MOS master with more terminals than D G S B (a 6-terminal RF device): its extra terminals are not mapped
        by the Studio. Ask once per device whether to wire them to the ground net of its cell; on No the device stays
        unresolved (choose a 4-terminal device)."""
        from ..kernel import modules
        answers = {}
        for key, nets in modules.pending_extra(b):
            e = modules.entry(b, key) or {}
            master = (e.get('library'), e.get('cell'), e.get('view'), tuple(sorted(nets.items())))
            text = ('%s (%s) has terminals the Studio does not map: %s.\n\nWire them as proposed?\n%s\n\nYes: use '
                    'this device with these connections. No: keep it unresolved and choose a 4-terminal device.'
                    % (modules.label(key), e.get('cell'), ', '.join(nets),
                       '\n'.join('  %s -> %s net of its cell' % kv for kv in nets.items())))
            if master not in answers:
                answers[master] = self.ask_extra(key, text)
            if answers[master]:
                b = modules.confirm_extra(b, key)
                self._log('INFO', '%s: extra terminals confirmed (%s)' % (key, ', '.join('%s->%s' % kv for kv in nets.items())))
            else:
                self._log('WARN', '%s: extra terminals %s not confirmed; the device stays unresolved' % (key, ', '.join(nets)))
        return b

    def ask_extra(self, key, text):
        return messagebox.askyesno('Unmapped device terminals', text, parent=self.root)

    def _clamp_register_code(self, bits_var, code):
        # Keep a loaded default when it fits the edited register width.
        try:
            width = int(bits_var.get())
        except ValueError:
            return
        if 1 <= width <= 12 and int(code.get()) >= 2**width:
            code.set('0')

    def _binding_vdd(self):
        """Start VDD of the active binding (pdkreg.supply default), None without a bound PDK."""
        if not self.binding.get('roles'):
            return None
        try:
            from ..kernel.pdkreg import supply
            return supply(self.binding)['default']
        except Exception:  # noqa: BLE001
            return None

    def _update_hierarchy(self, default=False):
        """Reset hierarchy on a structure change. Keep imported project settings."""
        if default or self.hierarchy.get() not in ('flat', 'split'):
            self.hierarchy.set('flat')

    def _apply_binding(self, binding):
        if not isinstance(binding, dict):
            from ..kernel.generator import resolve_project
            binding = resolve_project({'family': self.family_id, 'variant': self.variant_id.get(), 'binding': binding})['binding']
        from ..kernel.fabrication import refresh_binding
        binding = refresh_binding(binding)
        self.binding = copy.deepcopy(binding)
        self.binding_edited = False
        old_loading = self._loading
        self._loading = True
        try:
            self.device_rows.load(binding)
            self.model_text.delete('1.0', 'end')
            self.model_text.insert('1.0', '\n'.join(row['path'] + (' | ' + row['section'] if row.get('section') else '') for row in binding.get('model_includes', [])))
            self.model_text.edit_modified(False)
            self.root.update_idletasks()
        finally:
            self._loading = old_loading
        self._update_hierarchy()
        vdd = self._binding_vdd()
        if not old_loading and hasattr(self, 'extra_parameters'):
            if vdd is not None and 'vdd' in self.extra_parameters:
                self.extra_parameters['vdd'] = vdd
            if 'temp_c' in self.extra_parameters:
                self.extra_parameters['temp_c'] = 27
        self._status_pdk()
        if getattr(self, 'param_panel', None) is not None:
            self.param_panel.refresh()
        unresolved = binding.get('unresolved', [])
        if unresolved or binding.get('status') != 'resolved':
            self.binding_status.set('Unresolved: ' + '; '.join(str(row.get('role', '')) + ' ' + str(row.get('reason', row)) if isinstance(row, dict) else str(row) for row in unresolved)[:1000])
        else:
            self.binding_status.set('Terminals and CDF resolved; generate and validate before adoption.')
        self._changed()

    def _status_pdk(self):
        """Status bar: the bound PDK after loading a binding or a project."""
        if not self.binding.get('roles'):
            return
        try:
            from ..kernel.pdkreg import binding_pdk_id
            pid = binding_pdk_id(self.binding)[0]
        except Exception:  # noqa: BLE001
            pid = None
        state = 'resolved' if self.binding.get('status') == 'resolved' and not self.binding.get('unresolved') else 'unresolved'
        self.status.set('Ready · PDK %s (%s)' % (pid or 'custom binding', state))

    def load_binding(self):
        if self._blocked():
            return
        path = filedialog.askopenfilename(title='Load device binding', filetypes=[('JSON', '*.json')], parent=self.root)
        if path:
            try:
                from ..kernel import pdkreg
                binding, _ = pdkreg.load_binding(path)
                if binding.get('schema') != pdkreg.BINDING_SCHEMA:
                    raise ValueError('Expected a vco.binding.v1 binding')
                if not self.worklib.confirm_binding_change(binding):
                    return
                binding = self._load_model_selection(binding, path)
                self._binding_workspace(binding)
                self._apply_binding(binding)
                self._log('INFO', 'Loaded binding: ' + path)
            except Exception as error:
                self._error(error)

    def _binding_workspace(self, binding):
        """Fill the workspace from a loaded binding (site pdk_workspaces, else its own) only when the user has not
        given one; a different workspace of the user is kept and noted."""
        from ..kernel.pdkreg import workspace_of
        ws = workspace_of(binding)
        cur = self.workspace.get().strip()
        if not cur and ws:
            self.workspace.set(ws)
        elif cur and ws and Path(cur).expanduser().resolve() != Path(ws).expanduser().resolve():
            self._log('INFO', 'Keeping workspace %s (the binding records %s; the PDK libraries only need to be in its cds.lib)' % (cur, ws))

    def _refresh_registered(self):
        self.registered_box.configure(values=self._registered_pdks())

    def _registered_pdks(self):
        try:
            from ..kernel import pdkreg
            return list(pdkreg.ids())
        except Exception:  # noqa: BLE001 - the page still works with files
            return []

    def load_registered_binding(self):
        if not self.registered_pdk.get() or self._blocked():
            return
        try:
            from ..kernel import pdkreg
            binding, path = pdkreg.load_binding(self.registered_pdk.get())
            if not self.worklib.confirm_binding_change(binding):
                return
            binding = self._load_model_selection(binding, path)
            binding = self.param_overrides(binding, self.registered_pdk.get())
            self._binding_workspace(binding)
            self._apply_binding(binding)
            self._log('INFO', 'Loaded registered binding: %s (%s)' % (self.registered_pdk.get(), path))
        except Exception as error:
            self._error(error)

    def override_dir(self):
        """User parameter-mapping overrides (pdkparams.save_override): <runtime>/pdk-param-overrides."""
        return self.runtime / 'pdk-param-overrides'

    def param_overrides(self, binding, pid):
        from ..kernel import pdkparams, pdkreg
        out, path = pdkparams.apply_overrides(binding, self.override_dir(), pdkreg.canonical(pid) or pid)
        if path:
            self._log('INFO', 'Applied the user parameter-mapping override %s' % path)
        return out

    def _show_report(self, title, text):
        window = tk.Toplevel(self.root)
        window.title('VCO Design Studio — ' + title)
        size(window, 980, 560)
        from .ui_widgets import dialog_header
        dialog_header(window, title, 'Device binding').pack(fill='x')
        box = tk.Text(window, wrap='none', font=('TkFixedFont', 9), padx=8, pady=8)
        box.pack(fill='both', expand=True, padx=16, pady=16)
        self._set_text(box, text)
        return window

    def merge_into_registered(self):
        """Merge the resolved live roles into the selected registered binding (pdkreg.merge): live master facts replace
        the base's, engineered fields (bank_logic_vdd, native_capacitor, fabrication, supply, limits, cdl) are kept."""
        if self.busy:
            return
        try:
            from ..kernel import pdkreg
            if not self.registered_pdk.get():
                raise ValueError('Select a registered PDK as the merge base first')
            if not self.binding.get('roles'):
                raise ValueError('Resolve the actual terminals / CDF (or load a binding) first')
            base, path = pdkreg.load_binding(self.registered_pdk.get())
            merged, rows = pdkreg.merge(base, self.binding)
            lines = ['Merge base: %s' % path, 'Differences (%d; live master/CDF facts replace, engineered fields are kept):' % len(rows), '']
            lines += merge_lines(rows)
            rep = pdkreg.check(merged)
            lines += ['', pdkreg.format_report(rep)]
            self._show_report('Merge differences and capability check', '\n'.join(lines))
            self._apply_binding(merged)
            self._log('INFO', 'Merged into %s: %d differences, capability check %s' % (self.registered_pdk.get(), len(rows), rep['verdict']))
        except Exception as error:
            self._error(error)

    def check_binding(self):
        try:
            from ..kernel import pdkreg
            rep = pdkreg.check(self.binding)
            self._show_report('Binding capability check (launch pdk check)', pdkreg.format_report(rep))
        except Exception as error:
            self._error(error)

    def save_binding(self):
        path = filedialog.asksaveasfilename(title='Save device binding', defaultextension='.json', initialfile='binding.json', parent=self.root)
        if path:
            try:
                from ..kernel import worklib
                binding = dict(worklib.repair_models(self.binding))
                binding.pop('registration', None)
                save_json(path, binding)
                self._log('INFO', 'Saved binding: ' + path)
            except Exception as error:
                self._error(error)

    def _waiting_for(self, action, again=False):
        """True when ``action`` has to wait; it is then called by itself. A new project still reads the real C and R of
        its devices from the PDK, and until then the automatic L rests on an estimate that can be far off."""
        if self._waiting is not None and not again:
            return True                                 # a second click while the first one waits
        waited, self._waiting = self._waiting is not None, None
        if not waited:
            self._waiting_what = None
        if self.recognizing:
            self._waiting = self.root.after(200, lambda: self._waiting_for(action, again=True))
            self._say_waiting('the PDK of the work library')
            return True
        panel = self.array_panel
        if panel.pending is not None and panel.probe_job is None:
            panel.refresh()                             # the debounced preview, now; it may start a probe
        if panel.settled():
            if waited:
                self.cancel_button.configure(state='disabled')
                self.root.after_idle(action)
            return waited
        self._waiting = self.root.after(200, lambda: self._waiting_for(action, again=True))
        self._say_waiting('device values from the PDK')
        return True

    def _say_waiting(self, what):
        self.cancel_button.configure(state='normal')
        if self._waiting_what != what:
            self._waiting_what = what
            self.status.set('Reading %s first; the task starts by itself' % what)
            self._log('INFO', 'The task waits: reading ' + what)

    def _blocked(self, action=None):
        """True when a running task keeps ``action`` from starting; the status bar then says which one. An ``action``
        given here starts by itself once the PDK of the work library is read."""
        if not self.busy:
            return False
        if self.recognizing and action is not None:
            return self._waiting_for(action)
        text = '%s is running; wait for it or cancel it' % (
            'Reading the PDK of the work library' if self.recognizing else self.job_label)
        self.status.set(text)
        self._log('WARN', text)
        return True

    def _recognition_ended(self, ok):
        """A task that waited for the PDK goes on only with resolved devices; otherwise the status bar keeps the reason."""
        self.recognizing = False
        if self._waiting is None:
            return
        if not ok or self.binding.get('unresolved') or self.binding.get('status') != 'resolved':
            self.root.after_cancel(self._waiting)
            self._waiting = None
            self._log('WARN', 'The waiting task was not started: the devices of the work library are not resolved')
            self._status_changed()

    def generate(self):
        from ..kernel import pdk, pdkreg, worklib
        if self._blocked(self.generate) or self._waiting_for(self.generate):
            return
        if self.binding_edited and self.binding.get('roles') and self.workspace.get().strip():
            self._log('INFO', 'The devices were changed: reading their terminals and CDF first, then generating.')
            self.resolve_binding(then=self.generate)
            return
        try:
            if not self.binding.get('roles'):
                raise ValueError('Choose a work library or load a device binding first.')
            binding = self.binding
            pid = pdkreg.binding_pdk_id(binding)[0]
            if (pdkreg.entry(pid) or {}).get('source') != 'core':
                binding = worklib.repair_models(binding, (self.worklib.record or {}).get('cds_lib'))
                binding = worklib.restore_models(binding)
            if worklib.missing_models(binding):
                self.status.set(worklib.MISSING_MODEL)
                chosen = self._choose_model(binding)
                if chosen is not binding:
                    registration = self.worklib.registration
                    if registration:
                        path, previous = registration
                        chosen = self._persist_model_selection(path, chosen, previous)
                        self.worklib.registration = (path, chosen)
                    self._apply_binding(chosen)
                self.status.set(worklib.MISSING_MODEL if chosen is binding else 'Model selected · ready to generate')
                return
            if binding is not self.binding:
                self._apply_binding(binding)
            project = self.collect_project()
            target, conflicts = self.worklib.export_target(project['target_cell'])
            if not (target and project['target_cell'] and project['target_library'] == target['library']
                    and Path(project['workspace'] or '/').resolve() == Path(target['workspace']).resolve()):
                target = None
            profile = pdk.virtuoso_profile(fallback=self.binding.get('profile')) if target else None
            reason = 'choose a work library' if not target else 'Virtuoso is unavailable' if not profile else None
            if not reason and (self.binding.get('unresolved') or self.binding.get('status') != 'resolved'):
                reason = 'device binding needs review'
            # Replacement is asked during the build, after every check, for the cells it really writes.
            confirm = self._worker_confirm(target['library']) if target else None
            if not reason:
                target['profile'] = profile
            # the whole-Passive EM model of the project: the native views follow its layout interface
            from ..kernel.passive_model import native_export_options
            em = native_export_options(project)
            if em and target and project.get('hierarchy') != 'split':
                raise ValueError('The EM models of the magnets need the Active / Passive hierarchy (split).')
            output = Path(self.output_root.get()).expanduser().resolve() / (dt.datetime.now().strftime('%Y%m%d-%H%M%S') + '-' + self.window_id + '-' + uuid.uuid4().hex[:6])
            if output == INSTALL_ROOT or INSTALL_ROOT in output.parents:
                raise ValueError('Choose an output folder outside the program directory')
            revision = self.revision
        except Exception as error:
            self._error(error)
            return

        def work(cancel, log):
            from ..kernel import generator, native
            from ..kernel.runner import SolverInterrupted, site_locked
            log('Generating circuit: ' + str(output))
            if cancel.is_set():
                raise InterruptedError('Cancelled')
            manifest = generator.generate(copy.deepcopy(project), output)
            result = {'output': str(output), 'manifest': manifest, 'revision': revision}
            if cancel.is_set():
                return dict(result, cancelled=True)
            if reason:
                return dict(result, native_skipped=reason)
            from ..kernel.cellguard import CellsKept
            try:
                with site_locked(cancel_event=cancel, log=log):
                    log('Building native cells in ' + target['library'])
                    receipt = native.export_generated(output, target, output / 'native', execute=True,
                                                      cancel_event=cancel, confirm=confirm,
                                                      **em)
            except (SolverInterrupted, InterruptedError):
                return dict(result, cancelled=True)
            except CellsKept:
                return dict(result, native_skipped='existing cells were kept')
            except Exception as error:  # noqa: BLE001 - the generated files are already usable
                log(str(error))
                records = output / 'native' / 'native-receipt.json'
                from ..kernel import receiptio
                failed = receiptio.load(records) if records.is_file() else {}
                return dict(result, native=failed, cancelled=cancel.is_set(),
                            native_error=str(error).splitlines()[0])
            if receipt.get('resolved_design'):
                resolved = Path(receipt['resolved_design'])
                result.update(output=str(resolved), manifest=json.loads((resolved / 'manifest.json').read_text()))
            learned = output / 'native' / 'resolved-binding.json'
            if learned.is_file():
                result['cdf_limits'] = json.loads(learned.read_text()).get('cdf_limits')
            return dict(result, native=receipt)

        self._start('Circuit generation' + (' / native build' if not reason else ''), work, self._generated)

    def _worker_confirm(self, library):
        """confirm(cells) for the native build thread: asks in the window and waits for the answer."""
        def confirm(cells):
            self.events.put(('log', self.job_token, 'Cells to replace in %s: %s' % (library, ', '.join(cells))))
            shown = ', '.join(cells[:40]) + (' and %d more (see the log)' % (len(cells) - 40) if len(cells) > 40 else '')
            text = ('All checks passed. The build writes these %d existing cells of %s:\n\n%s\n\nReplace them? The '
                    'current cells are moved to the run folder and restored if the build fails.'
                    % (len(cells), library, shown))
            answer, done = {}, threading.Event()
            self.events.put(('ask', self.job_token, ('Cells exist in the work library', text, answer, done)))
            while not done.wait(.2):
                if self.cancel_event.is_set():
                    return False
            return answer.get('yes', False)
        return confirm

    def _report_unused(self, receipt):
        """Cells of the earlier generation the new design no longer uses: the export moved them out of the library."""
        unused = receipt.get('unused_cells') or {}
        if unused.get('moved'):
            self._log('INFO', 'No longer used by %s, moved out of %s: %s (kept in %s)' % (
                receipt['target'].get('cell'), receipt['target'].get('library'), ', '.join(unused['moved']), unused['backup']))

    def _generated(self, result):
        self.generated_dir = Path(result['output'])
        self.generated_revision = result['revision']
        if result.get('cdf_limits') and self.revision == result['revision']:
            self.binding['cdf_limits'] = result['cdf_limits']
            self.array_panel.schedule()
        self.handoff_panel.refresh()
        if (self.generated_dir / 'graph.json').exists():
            self._show_circuit(self.generated_dir)
        self._set_text(self.artifacts, json.dumps(result, ensure_ascii=False, indent=2))
        self._log('INFO', 'Outputs: ' + str(self.generated_dir))
        receipt = result.get('native', {})
        for warning in receipt.get('warnings', ()):
            self._log('WARN', warning)
        for note in receipt.get('notes', ()):
            # a non-scaling parameter the PDK sets (e.g. a MOS length allowed only at the PDK's value): adopted
            # silently, an INFO line only
            self._log('INFO', note)
        adopted = receipt.get('cdf_parameter_overrides')
        if adopted and self.revision == result['revision'] and not result.get('cancelled'):
            # the PDK values the native preflight adopted (a MOS length the PDK allows only at its own value, a
            # scaling value it clamped) stay in the project, so the next Studio netlist is the OA's
            if self.extra_project.get('cdf_parameter_overrides') != adopted:
                self.extra_project['cdf_parameter_overrides'] = copy.deepcopy(adopted)
                self._changed()
                self.generated_revision = self.revision
            from ..kernel.generator import pdk_fixed
            entries = [entry for item in adopted.values() for entry in (item.get('parameters') or {}).values()]
            fixed = sum(1 for entry in entries if pdk_fixed(entry))
            if len(entries) - fixed:
                self._log('WARN', 'PDK values used for %d scaling parameter(s); recorded in the project '
                                  '(cdf_parameter_overrides)' % (len(entries) - fixed))
            if fixed:
                self._log('INFO', 'PDK-set values used for %d non-scaling parameter(s); recorded in the project '
                                  '(cdf_parameter_overrides)' % fixed)
        if result.get('cancelled'):
            self.status.set('Cancelled remaining stages; generated files retained')
        elif result.get('native_skipped'):
            self.status.set('Circuit files generated · native build skipped: ' + result['native_skipped'])
        elif result.get('native_error'):
            self.status.set('Circuit files generated · native build failed: ' + result['native_error'])
        elif result.get('native', {}).get('status') == 'verified':
            self.status.set('Native connectivity and netlist verified; performance unqualified' +
                            (' · PDK adjusted values, see the log' if receipt.get('warnings') else '') +
                            (' · reload open Virtuoso views, see the log'
                             if (receipt.get('virtuoso_refresh') or {}).get('replaced') else ''))
        else:
            self.status.set('Circuit files generated · inspect the native build receipt')

        if receipt.get('replaced_cells'):
            self._log('INFO', 'Replaced cells kept in ' + receipt['replaced_cells']['backup'])
        consistency = receipt.get('symbol_consistency')
        if consistency and consistency.get('ok'):
            self._log('INFO', 'Symbols match their schematics: %d cells, %d instance terminals on existing nets '
                              '(Virtuoso readback)' % (consistency['cells'], consistency['terminals']))
            for line in consistency.get('pending', ()):
                self._log('INFO', 'Config view pending an external step: ' + line)
        refresh = receipt.get('virtuoso_refresh')
        if refresh and refresh.get('replaced') and receipt.get('status') == 'verified':
            # a session that had the replaced cells open still shows the old symbols (stale instance masters)
            changed = refresh.get('changed_pins') or {}
            pins = '; '.join('%s %s' % (cell, ' '.join(['+' + p for p in row['added']] + ['-' + p for p in row['removed']]))
                             for cell, row in changed.items())
            library = receipt.get('target', {}).get('library')
            self._log('WARN', 'Virtuoso sessions that had cells of %s open still hold the previous symbols and '
                              'schematics. In their CIW run: %s (or reopen Virtuoso) before any Check and Save.%s'
                      % (library, refresh['ciw'], ' Pins changed: ' + pins if pins else ''))
            if pins:
                messagebox.showwarning(
                    'Pins changed in ' + str(library),
                    'These cells have other pins than before:\n\n%s\n\nA Virtuoso session that already opened them still '
                    'holds the old symbols. Before you check, save or netlist there, run this in its CIW (also in the '
                    'log):\n\n%s\n\nor restart Virtuoso. Check and Save with the old symbols drops the new connections from '
                    'the schematic on disk. If that happened, "Check library pins" on the Advanced tools page restores them.'
                    % (pins.replace('; ', '\n'), refresh['ciw']), parent=self.root)
        if (receipt.get('rollback') or {}).get('restored') or (receipt.get('rollback') or {}).get('removed_partial'):
            self._log('INFO', 'Build failed; the work library was restored: %s' % json.dumps(receipt['rollback']))
        if receipt.get('status') == 'verified':
            self._report_unused(receipt)
        if not result.get('cancelled'):
            from ..kernel.cdfprobe import adoptable, equal
            edits = adoptable(receipt.get('cdf_readback', []))
            silent = {path: dict(record, parameters={k: v for k, v in record['parameters'].items() if v.get('scaling') is False})
                      for path, record in edits.items()}
            silent = {path: record for path, record in silent.items() if record['parameters']}
            edits = {path: dict(record, parameters={k: v for k, v in record['parameters'].items()
                                                    if v.get('scaling') is not False})
                     for path, record in edits.items()}
            edits = {path: record for path, record in edits.items() if record['parameters']}
            if silent:
                # non-scaling values the PDK sets are taken without asking (INFO only)
                overrides = self.extra_project.setdefault('cdf_parameter_overrides', {})
                for path, record in silent.items():
                    old = overrides.get(path, {})
                    if old.get('master') == record['master']:
                        record = dict(record, parameters=dict(old['parameters'], **record['parameters']))
                    overrides[path] = record
                self._changed()
                self._log('INFO', 'PDK-set values taken for %d non-scaling parameter(s); generate again to export '
                                  'them' % sum(len(r['parameters']) for r in silent.values()))
            if edits:
                count = sum(len(item['parameters']) for item in edits.values())
                if messagebox.askyesno(
                        'Adopt PDK values',
                        'Use %d PDK-adjusted numeric values in the current project? See the log for details. '
                        'Generate again to export the updated design.' % count, parent=self.root):
                    overrides = self.extra_project.setdefault('cdf_parameter_overrides', {})
                    for path, record in edits.items():
                        old = overrides.get(path, {})
                        if old.get('master') == record['master']:
                            for key, pair in record['parameters'].items():
                                previous = old['parameters'].get(key, {})
                                if previous and equal(previous['actual'], pair['requested']):
                                    pair['requested'] = previous['requested']
                            record['parameters'] = dict(old['parameters'], **record['parameters'])
                        overrides[path] = record
                    self._changed()
                    self.status.set('PDK values adopted · generate the updated design')

    def run_tool(self, tool):
        if tool == 'tbgen':
            self._open_tbgen()
            return
        if tool == 'pins':
            self._check_pins()
            return
        try:
            exttools.require(tool)
        except exttools.ToolMissing as error:
            self._error(error)
            return
        if self.generated_dir is None or self.generated_revision != self.revision:
            self._error(ValueError('Generate the current design first; existing outputs use earlier inputs'))
            return
        generated = self.generated_dir
        output = self.runtime / 'tools' / (tool + '-' + uuid.uuid4().hex[:12])
        try:
            parameters = self.collect_project().get('parameters', {})
            options = {}
            if tool == 'isf':
                options = dict(completeness='L-d', open_ui=True)
            elif tool == 'z11':
                f0 = float(parameters.get('frequency_guess_ghz', 10)) * 1e9
                options = {'port': ['OUTP', 'OUTN'], 'frequencies_hz': [f0 * factor for factor in (.5, .75, 1, 1.25, 1.5, 2)]}
            elif tool == 'caplab':
                options = {'port': ['OUTP', 'OUTN']}
            elif tool == 'optimizer':
                low, high, budget = float(self.opt_low.get()), float(self.opt_high.get()), int(self.opt_budget.get())
                if not 0 < low < high or not 1 <= budget <= 100000:
                    raise ValueError('Provide ordered positive bounds and an integer sample budget')
                parameter = self.opt_parameter.get()
                if parameter == 'aux_cap_scale' and 'aux' not in self.register_vars:
                    raise ValueError('Select a parameter present in this topology; no independent auxiliary bank exists')
                options = {'variables': [{'parameter_id': parameter, 'minimum': low, 'maximum': high}], 'budget': budget, 'batch_size': min(4, budget), 'algorithm': 'bayesian_optimization'}
            elif tool == 'bank_ac':
                options = {'bank': self.ac_bank.get(), 'codes': [int(v.strip()) for v in self.ac_codes.get().split(',')], 'frequencies_hz': [float(v.strip())*1e9 for v in self.ac_frequencies.get().split(',')]}
        except Exception as error:
            self._error(error)
            return
        def work(cancel, log):
            from ..kernel.runner import site_locked
            if tool == 'isf':
                return act(cancel, log)             # writes a testbench only
            with site_locked(cancel_event=cancel, log=log):     # held for the whole tool run
                return act(cancel, log)

        def act(cancel, log):
            from . import integrations
            if tool == 'isf':
                return integrations.prepare_isf(generated, output, cancel_event=cancel, **options)
            if tool == 'simulate':
                from ..kernel.simulator import run
                return run(generated, output_dir=output, cancel_event=cancel, log=log)
            if tool == 'bank_ac':
                from ..measure.characterize import bank_ac
                return bank_ac(generated, output, cancel_event=cancel, log=log, **options)
            evaluate = None
            if tool == 'optimizer':
                from ..kernel.simulator import evaluate_candidate
                def evaluate(project, candidate_dir):
                    kwargs = {}
                    signature = inspect.signature(evaluate_candidate).parameters
                    if 'cancel_event' in signature:
                        kwargs['cancel_event'] = cancel
                    if 'log' in signature:
                        kwargs['log'] = log
                    return evaluate_candidate(project, candidate_dir, **kwargs)
            spec = integrations.action_spec(tool, generated, output, **options)
            return integrations.execute_action(spec, evaluate=evaluate, cancel_event=cancel, log=log)
        self._start(tool, work, self._tool_completed)

    def _open_tbgen(self):
        if self._blocked() or self._waiting_for(self._open_tbgen):
            return
        from ..kernel import generator
        from . import tb_launch
        folder = getattr(self, 'tbgen_folder', None) or tb_launch.discover()
        if folder is None:
            from ..kernel import site
            selected = filedialog.askdirectory(parent=self.root, mustexist=True, initialdir=str(site.ROOT.parent),
                                               title='VCO TB Generator not found. Choose its folder or the folder '
                                                     'that contains it')
            if not selected:
                return
            folder = tb_launch.choose(selected)
            if folder is None:
                self._error(ValueError('The selected folder does not contain VCO TB Generator'))
                return
            self.tbgen_folder = folder
            try:
                tb_launch.remember(folder)
            except OSError as error:
                self._log('WARN', 'Could not remember the VCO TB Generator folder: %s' % error)
            self._log('INFO', 'VCO TB Generator: ' + str(folder))
        try:
            project = self.collect_project()
        except Exception as error:
            self._error(error)
            return
        output = self.runtime / 'tools' / ('tbgen-' + uuid.uuid4().hex[:12])
        generated = self.generated_dir if self.generated_revision == self.revision else None

        def work(cancel, log):
            source = generated
            if source is None:
                source = output / 'generated'
                generator.generate(project, source)
            return tb_launch.prepare(source, output / 'handoff', folder, open_ui=True, cancel=cancel, log=log)

        self._start('VCO TB Generator', work, self._tool_completed)

    def _check_pins(self):
        """Tools page: the generated cells of the work library as they are on disk (libcheck), with repair."""
        if self.busy:
            return
        from ..kernel import libcheck, native, pdk
        try:
            project = self.collect_project()
            target, _ = self.worklib.export_target(project['target_cell'])
            if not target:
                raise ValueError('Choose a work library first')
            libpath = native.existing_library(target.get('cds_lib') or target['workspace'], target['library'])
            if not libpath:
                raise ValueError('Work library %s is not readable' % target['library'])
            target = {'workspace': target.get('cds_lib') or target['workspace'], 'library': target['library'],
                      'cell': project['target_cell'], 'library_path': libpath}
            profile = pdk.virtuoso_profile(fallback=self.binding.get('profile'))
            if not profile:
                raise ValueError('Virtuoso is unavailable')
        except Exception as error:
            self._error(error)
            return
        output = self.runtime / 'tools' / ('pins-' + uuid.uuid4().hex[:12])

        def work(cancel, log):
            from ..kernel.runner import site_locked
            with site_locked(cancel_event=cancel, log=log):
                return dict(libcheck.check(target, output, repair=True, profile=profile, cancel_event=cancel),
                            tool='pins')
        self._start('Check library pins', work, self._tool_completed)

    def _tool_completed(self, result):
        self._set_text(self.artifacts, json.dumps(result, ensure_ascii=False, indent=2))
        status = result.get('status')
        if status in ('failed', 'cancelled'):
            self.status.set('Task failed or cancelled: ' + str(result.get('outcome', result.get('error', status))))
        elif result.get('tool') == 'tbgen':
            self.status.set('VCO TB Generator opened. Review the settings and generate the testbench.')
            if result.get('stale_dut'):
                self._log('WARN', result['stale_dut'])
                messagebox.showwarning('VCO TB Generator', result['stale_dut'], parent=self.root)
        elif result.get('tool') == 'pins':
            from ..kernel import libcheck
            for level, line in libcheck.lines(result):
                self._log(level, line)
            self.status.set({'ok': 'Pins of the generated cells match', 'repaired': 'Dropped connections restored, see the log',
                             'mismatch': 'Pins do not match, see the log',
                             'not_generated': 'The work library has no generated design of this name'}[status])
        elif result.get('tool') == 'isf':
            self.status.set('ISF testbench ready. Start the run in Explorer.' if status == 'ready'
                            else 'Select the gm device, outputs or stimulus in ISF Explorer.')
        elif status == 'measured':
            from ..kernel.simulator import summary_line
            line = summary_line(result)
            if line:
                self._log('INFO', line)
            self.status.set((line + ' · ' if line else '') + 'selected controls only; full tuning coverage unqualified')
        elif result.get('tool') == 'optimizer' and result.get('best') is None:
            self.status.set('Optimization completed without a feasible candidate')
        else:
            self.status.set('Analysis completed; inspect qualification in the receipt')

    def _start(self, label, work, done, recognizing=False):
        """Run ``work`` in the background. ``recognizing``: it reads the work library, not the design, so its result
        also holds for inputs changed meanwhile, and Generate stays enabled and waits for it."""
        if self.busy:
            self._log('WARN', 'A task is active. Wait for completion or cancel it.')
            return
        self.busy = True
        self.recognizing = recognizing
        self.job_token += 1
        token = self.job_token
        revision = self.revision
        self.cancel_event = threading.Event()
        self.cancel_button.configure(state='normal')
        for button in [self.netlist_button, self.discover_button, self.resolve_button] + list(self.family_buttons.values()) + self.tool_buttons:
            button.configure(state='disabled')
        if recognizing:
            self.netlist_button.configure(state='normal')
        self.variant_box.configure(state='disabled')
        self.job_label = label
        self.status.set(label + ' running')
        self.progress.configure(mode='indeterminate')
        self.progress.start(15)
        self._log('INFO', label + (' started.' if recognizing else ' started; inputs frozen.'))
        def worker():
            try:
                result = work(self.cancel_event, lambda text: self.events.put(('log', token, str(text))))
                self.events.put(('done', token, (result, done, revision)))
            except BaseException as error:
                self.events.put(('error', token, (str(error), traceback.format_exc())))
        self.worker = threading.Thread(target=worker, name='vco-ui-' + str(token), daemon=True)
        self.worker.start()

    def _poll(self):
        try:
            while True:
                kind, token, payload = self.events.get_nowait()
                if kind == 'discovery':
                    self.worklib._discovered(*payload)
                    continue
                if kind == 'registry':
                    self._refresh_registered()
                    if payload:
                        self._log('INFO', 'Background discovery registered %d PDK(s).' % payload)
                    continue
                if token != self.job_token:
                    continue
                if kind == 'log':
                    self._log('INFO', payload)
                elif kind == 'ask':
                    title, text, answer, done = payload
                    try:
                        answer['yes'] = bool(self.worklib.ask(title, text))
                    finally:
                        done.set()
                else:
                    self.busy = False
                    self.progress.stop()
                    self.progress.configure(mode='determinate', value=0)
                    self.cancel_button.configure(state='disabled')
                    for button in [self.netlist_button, self.discover_button, self.resolve_button] + list(self.family_buttons.values()) + self.tool_buttons:
                        button.configure(state='normal')
                    self.variant_box.configure(state='readonly')
                    label = getattr(self, 'job_label', 'Task')
                    if kind == 'error':
                        self.status.set('Cancelled' if self.cancel_event.is_set() else 'Failure: ' + payload[0])
                        self._log('ERROR', payload[1])
                        self._log('ERROR', '%s %s: %s' % (label, 'cancelled' if self.cancel_event.is_set() else 'failed',
                                                          payload[0].splitlines()[0] if payload[0] else ''))
                        if self.recognizing:
                            self._recognition_ended(False)
                    else:
                        result, done, revision = payload
                        failed = isinstance(result, dict) and result.get('status') in ('failed', 'cancelled')
                        unbuilt = result.get('native_error') if isinstance(result, dict) else None
                        self._log('WARN' if failed or unbuilt else 'INFO', '%s %s' % (
                            label, 'finished: ' + str(result.get('status')) if failed else
                            'ended without the cells in the library: ' + unbuilt if unbuilt else 'completed'))
                        self.status.set('Cancelled; task returned' if self.cancel_event.is_set() else 'Task returned; inspect its receipt')
                        if revision != self.revision and not self.recognizing:
                            self._log('WARN', 'Inputs changed while running; receipt retained without applying stale results.')
                            if isinstance(result, dict):
                                for warning in result.get('native', {}).get('warnings', ()):
                                    self._log('WARN', warning)
                                for note in result.get('native', {}).get('notes', ()):
                                    self._log('INFO', note)
                            self._set_text(self.artifacts, json.dumps(result, ensure_ascii=False, indent=2))
                        else:
                            ok = not self.cancel_event.is_set()
                            try:
                                done(result)
                            except Exception as error:
                                ok = False
                                self._error(error)
                            if self.recognizing:
                                self._recognition_ended(ok)
                    self.handoff_panel.refresh()
        except queue.Empty:
            pass
        if self.root.winfo_exists():
            self.poll_id = self.root.after(80, self._poll)

    def cancel(self):
        if self._waiting is not None:
            self.root.after_cancel(self._waiting)
            self._waiting = None
            if self.busy:                   # the library is still being read; a second click cancels that as well
                self.status.set('The waiting task was cancelled; still reading the PDK of the work library')
                return
            self.cancel_button.configure(state='disabled')
            self.status.set('Cancelled')
            return
        if self.busy:
            self.cancel_event.set()
            self.status.set('Cancel requested; waiting for task processes')
            self._log('WARN', 'Cancel requested for this session.')

    def clear_failure(self):
        if not self.busy:
            self.status.set('Ready; previous errors retained in the log')

    def diagnose(self):
        details = {'schema': 'vco.ui.diagnostic.v1', 'window_id': self.window_id, 'workspace': self.workspace.get(), 'runtime': str(self.runtime), 'install_root': str(INSTALL_ROOT), 'python': __import__('sys').executable, 'tk': self.root.tk.call('info', 'patchlevel'), 'busy': self.busy, 'binding_status': self.binding.get('status', 'unresolved'), 'unresolved': self.binding.get('unresolved', []), 'generated_dir': str(self.generated_dir) if self.generated_dir else None, 'log': str(self.log_path)}
        self._set_text(self.artifacts, json.dumps(details, ensure_ascii=False, indent=2))
        self.pages.select(self.tools_page)
        self._log('INFO', 'Diagnostics displayed; inspect missing configuration.')

    def _error(self, error):
        self.status.set('Failure: ' + str(error))
        self._log('ERROR', str(error))
        from ..kernel.packs import PackNotInstalled
        if isinstance(error, PackNotInstalled):
            messagebox.showerror('Structure pack %s not installed' % error.family, str(error), parent=self.root)
        elif isinstance(error, exttools.ToolMissing):
            messagebox.showinfo('Optional tool not available', str(error), parent=self.root)

    def _log(self, level, text):
        line = '{} [{}] {}\n'.format(dt.datetime.now().strftime('%H:%M:%S'), level, text)
        with self.log_path.open('a', encoding='utf-8') as stream:
            stream.write(line)
        bottom = self.log_text.yview()[1] >= .98
        self.log_text.configure(state='normal')
        self.log_text.insert('end', line)
        self.log_text.configure(state='disabled')
        if bottom:
            self.log_text.see('end')

    def show_log(self):
        window = tk.Toplevel(self.root)
        window.title('VCO Design Studio — Log')
        fw.apply(window, product='vco')
        normalize_family_case(window)
        fw.header(window, 'VCO Design Studio', 'Session log').pack(fill='x')
        size(window, 900, 500)
        text = tk.Text(window, wrap='word')
        text.pack(fill='both', expand=True)
        bar = ttk.Frame(window)
        bar.pack(fill='x')
        level = tk.StringVar(value='All')
        picker = ttk.Combobox(bar, textvariable=level, values=['All', 'ERROR', 'WARN', 'INFO'], state='readonly', width=10)
        picker.pack(side='left')
        def refresh(*args):
            lines = self.log_path.read_text(encoding='utf-8').splitlines()
            if level.get() != 'All':
                lines = [line for line in lines if '[' + level.get() + ']' in line]
            self._set_text(text, '\n'.join(lines))
        def copy_log():
            window.clipboard_clear()
            window.clipboard_append(text.get('1.0', 'end-1c'))
        def save_log():
            path = filedialog.asksaveasfilename(parent=window, defaultextension='.log')
            if path:
                Path(path).write_text(text.get('1.0', 'end-1c'), encoding='utf-8')
        picker.bind('<<ComboboxSelected>>', refresh)
        ttk.Button(bar, text='Refresh', command=refresh).pack(side='left')
        ttk.Button(bar, text='Copy', command=copy_log).pack(side='left')
        ttk.Button(bar, text='Save visible log', command=save_log).pack(side='left')
        ttk.Label(bar, text=str(self.log_path)).pack(side='right')
        refresh()

    def _destroyed(self, event):
        if event.widget is self.root:
            self.array_panel.cancel_refresh()
            if getattr(self, 'poll_id', None):
                try:
                    self.root.after_cancel(self.poll_id)
                except tk.TclError:
                    pass
                self.poll_id = None
            if getattr(self, '_circuit_pending', None):
                try:
                    self.root.after_cancel(self._circuit_pending)
                except tk.TclError:
                    pass
                self._circuit_pending = None
            self.job_token += 1
            self.cancel_event.set()

    def terminate(self, deadline=None):
        """SIGTERM: cancel the running task, then close (forced after 20 s)."""
        import time
        deadline = deadline or time.monotonic() + 20
        if self.busy and time.monotonic() < deadline:
            self.cancel()
            self.root.after(200, self.terminate, deadline)
            return
        self._log('INFO', 'Closing on SIGTERM')
        self.worklib.stop_discovery()
        self.root.destroy()

    def close(self):
        if self._waiting is not None:
            self.cancel()
        if self.busy:
            self.cancel()
            self._log('WARN', 'Wait for cancellation before closing.')
            return
        if not self.array_panel.stop_probes():
            self.root.after(100, self.close)
            return
        self.worklib.stop_discovery()          # no background Virtuoso outlives the window
        self.root.destroy()


def main(workspace=None, project=None, runtime=None, page=None, profile=None):
    import signal
    from ..kernel import site, uilang
    site.fill_environment()
    root = tk.Tk()
    uilang.apply(root, 'studio')
    app = StudioApp(root, workspace=workspace, project=project, runtime=runtime, page=page, profile=profile)
    # The CLI turns SIGTERM into KeyboardInterrupt, which a Tk callback only prints: close the window instead.
    try:
        signal.signal(signal.SIGTERM, lambda signum, frame: root.after(0, app.terminate))
    except ValueError:          # not the main thread
        pass
    root.mainloop()
