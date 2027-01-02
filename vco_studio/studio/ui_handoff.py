"""Studio controls for opening and writing layout hand-off profiles."""
import tkinter as tk
from tkinter import filedialog, ttk
from pathlib import Path

from . import handoff


EMPTY = 'Generate circuit files to prepare a profile for the external layout tool.'
READY = 'The design is generated: save a layout profile for the external layout tool.'
TEMPLATE_HINT = ('This list holds the structure itself. Other layout templates (single-column rows, for example) are chosen '
                 'in Layout RCopt: Flow > Layout inputs…')


class HandoffPanel:
    def __init__(self, app, parent):
        self.app = app
        self.generated = tk.StringVar()
        self.variant = tk.StringVar()
        self.status = tk.StringVar(value=EMPTY)
        self.no_emx = tk.BooleanVar(value=False)
        self.drc = tk.BooleanVar(value=True)
        self.leg_caps = tk.BooleanVar(value=True)
        self.profile = None
        self.offered_for = None         # generated design the layout variants were last offered for
        parent.columnconfigure(1, weight=1)
        ttk.Label(parent, text='Native hierarchy').grid(row=0, column=0, sticky='w', pady=6)
        ttk.Combobox(parent, state='readonly', values=('flat', 'split'), textvariable=app.hierarchy,
                     width=20).grid(row=0, column=1, sticky='w', padx=8)
        ttk.Label(parent, text='Generated design').grid(row=1, column=0, sticky='w', pady=6)
        ttk.Entry(parent, textvariable=self.generated, state='readonly').grid(row=1, column=1, sticky='ew', padx=8)
        ttk.Label(parent, text='Layout variant').grid(row=2, column=0, sticky='w', pady=6)
        self.variants = ttk.Combobox(parent, state='normal', textvariable=self.variant, width=26)
        self.variants.grid(row=2, column=1, sticky='w', padx=8)
        ttk.Label(parent, text=TEMPLATE_HINT, wraplength=660, justify='left').grid(row=3, column=1, sticky='w', padx=8)
        checks = ttk.Frame(parent)
        checks.grid(row=4, column=1, sticky='w', padx=8, pady=4)
        for text, value in (('Run DRC in the layout flow', self.drc),
                            ('Extract the capacitance under the coil legs', self.leg_caps),
                            ('Draw the Passive without EM extraction', self.no_emx)):
            ttk.Checkbutton(checks, text=text, variable=value).pack(anchor='w', pady=2)
        actions = ttk.Frame(parent)
        actions.grid(row=5, column=1, sticky='w', padx=8, pady=8)
        self.write_button = ttk.Button(actions, text='Save layout profile…', style='Primary.TButton',
                                       command=self.save)
        self.write_button.pack(side='left')
        ttk.Button(actions, text='Open profile…', command=self.open).pack(side='left', padx=6)
        self.launch_button = ttk.Button(actions, text='Open in Layout RCopt', command=self.launch, state='disabled')
        self.launch_button.pack(side='left')
        ttk.Label(parent, textvariable=self.status, wraplength=660, justify='left').grid(
            row=6, column=1, sticky='w', padx=8, pady=8)
        from . import ui_commands
        ui_commands.build(app, parent).grid(row=7, column=0, columnspan=2, sticky='ew', pady=(12, 0))
        self.refresh()

    def refresh(self):
        ready = (self.app.generated_dir is not None
                 and self.app.generated_revision == self.app.revision and not self.app.busy)
        self.generated.set(str(self.app.generated_dir) if ready else '')
        self.write_button.configure(state='normal' if ready else 'disabled')
        if self.profile is None:
            self.status.set(READY if ready else EMPTY)
        values = handoff.layout_variants(self.app.family_id, self.app.variant_id.get()) if ready else ()
        self.variants.configure(values=values)
        if values and self.offered_for != self.generated.get():
            self.offered_for = self.generated.get()
            self.variant.set(values[0])
            self._set_defaults()

    def reset(self):
        """Another project was opened: nothing of the former design stays on the page."""
        self.profile = self.offered_for = None
        self.variant.set('')
        self.no_emx.set(False)
        self.drc.set(True)
        self.leg_caps.set(True)
        self.launch_button.configure(state='disabled')
        self.refresh()

    def _set_defaults(self):
        """The checks of a new hand-off, the same as those of ``launch to-layout``."""
        try:
            chosen = handoff.defaults(handoff.partition(handoff.design_facts(self.generated.get())))
        except (OSError, ValueError, KeyError):
            return                                          # saving the profile says what is wrong with the design
        self.drc.set(chosen['drc'])
        self.leg_caps.set(chosen['leg_caps'])

    def follow(self, path, profile):
        self.profile = Path(path)
        self.variant.set(profile['structure']['variant'])
        self.no_emx.set(profile.get('passive', {}).get('emx') == 'none')
        self.drc.set(bool(profile['layout'].get('drc')))
        self.leg_caps.set(bool(profile['layout'].get('leg_caps')))
        self.status.set('External layout profile at %s' % path)
        self.launch_button.configure(state='normal')

    def save(self):
        self.refresh()
        if not self.generated.get():
            return
        path = filedialog.asksaveasfilename(title='Save layout profile', parent=self.app.root,
                                           defaultextension='.json', initialfile='profile.json')
        if path:
            try:
                result, profile = handoff.write_profile(self.generated.get(), profile_out=path,
                    variant=self.variant.get() or None, cell=self.app.target_cell.get(), no_emx=self.no_emx.get(),
                    drc=self.drc.get(), leg_caps=self.leg_caps.get())
                self.follow(result, profile)
            except (ValueError, OSError) as exc:
                self.app._error(exc)

    def open(self):
        if self.app._blocked():
            return
        path = filedialog.askopenfilename(title='Open layout profile', parent=self.app.root,
                                         filetypes=[('JSON profile', '*.json')])
        if path:
            try:
                handoff.apply_profile(self.app, path)
            except (ValueError, OSError) as exc:
                self.app._error(exc)

    def launch(self):
        if self.profile is not None:
            try:
                handoff.launch_rcopt(self.profile)
            except (ValueError, OSError, RuntimeError) as exc:
                self.app._error(exc)
