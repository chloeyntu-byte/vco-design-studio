"""Studio controls for opening and writing layout hand-off profiles."""
import tkinter as tk
from tkinter import filedialog, ttk
from pathlib import Path

from . import handoff


class HandoffPanel:
    def __init__(self, app, parent):
        self.app = app
        self.generated = tk.StringVar()
        self.variant = tk.StringVar()
        self.status = tk.StringVar(value='Generate circuit files to prepare a profile for the external layout tool.')
        self.no_emx = tk.BooleanVar(value=False)
        self.profile = None
        parent.columnconfigure(1, weight=1)
        ttk.Label(parent, text='Native hierarchy').grid(row=0, column=0, sticky='w', pady=6)
        ttk.Combobox(parent, state='readonly', values=('flat', 'split'), textvariable=app.hierarchy,
                     width=20).grid(row=0, column=1, sticky='w', padx=8)
        ttk.Label(parent, text='Generated design').grid(row=1, column=0, sticky='w', pady=6)
        ttk.Entry(parent, textvariable=self.generated, state='readonly').grid(row=1, column=1, sticky='ew', padx=8)
        ttk.Label(parent, text='Layout variant').grid(row=2, column=0, sticky='w', pady=6)
        self.variants = ttk.Combobox(parent, state='normal', textvariable=self.variant, width=26)
        self.variants.grid(row=2, column=1, sticky='w', padx=8)
        ttk.Checkbutton(parent, text='Draw the Passive without EM extraction', variable=self.no_emx).grid(
            row=3, column=1, sticky='w', padx=8, pady=4)
        actions = ttk.Frame(parent)
        actions.grid(row=4, column=1, sticky='w', padx=8, pady=8)
        self.write_button = ttk.Button(actions, text='Save layout profile…', style='Primary.TButton',
                                       command=self.save)
        self.write_button.pack(side='left')
        ttk.Button(actions, text='Open profile…', command=self.open).pack(side='left', padx=6)
        self.launch_button = ttk.Button(actions, text='Open in Layout RCopt', command=self.launch, state='disabled')
        self.launch_button.pack(side='left')
        ttk.Label(parent, textvariable=self.status, wraplength=660, justify='left').grid(
            row=5, column=1, sticky='w', padx=8, pady=8)
        from . import ui_commands
        ui_commands.build(app, parent).grid(row=6, column=0, columnspan=2, sticky='ew', pady=(12, 0))
        self.refresh()

    def refresh(self):
        ready = (self.app.generated_dir is not None
                 and self.app.generated_revision == self.app.revision and not self.app.busy)
        previous = self.generated.get()
        self.generated.set(str(self.app.generated_dir) if ready else '')
        self.write_button.configure(state='normal' if ready else 'disabled')
        values = handoff.layout_variants(self.app.family_id, self.app.variant_id.get()) if ready else ()
        self.variants.configure(values=values)
        if values and previous != self.generated.get():
            self.variant.set(values[0])

    def follow(self, path, profile):
        self.profile = Path(path)
        self.variant.set(profile['structure']['variant'])
        self.no_emx.set(profile.get('passive', {}).get('emx') == 'none')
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
                    variant=self.variant.get() or None, cell=self.app.target_cell.get(), no_emx=self.no_emx.get())
                self.follow(result, profile)
            except (ValueError, OSError) as exc:
                self.app._error(exc)

    def open(self):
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
