"""Studio dialog "Structure packs" (docs/PACKS.md): list installed structure packs, install (folder or zip), remove, verify,
refresh. Every action calls the registry / CLI functions of ``vco_studio.kernel.packs``; after install / remove the Studio
rebuilds its family buttons (``StudioApp.reload_families``) without a restart."""
from __future__ import annotations

import json
from tkinter import filedialog, messagebox, simpledialog, ttk
import tkinter as tk

from ..kernel.vendored import fieldwork_tk as fw
from .ui_widgets import size

COLUMNS = (('id', 'Id', 130), ('kind', 'Kind', 80), ('family', 'Family', 80), ('version', 'Version', 60),
           ('root', 'Source / root', 300), ('notes', 'Shadows / warnings', 200), ('code', 'Code', 60))


def rows():
    """One row per installed pack plus registry problems (``packs.listing``)."""
    from ..kernel import packs
    listing = packs.listing()
    out = []
    for p in listing['packs']:
        pack = packs.get(p['id'])
        notes = ['shadows ' + s for s in p.get('shadows') or []]
        notes += [w['warning'] for w in listing['warnings'] if w['path'] == p['path']]
        out.append({'id': p['id'], 'kind': p['kind'], 'family': p['family'], 'version': p['version'],
                    'root': '%s: %s' % (p['source'], p['root']), 'notes': '; '.join(notes),
                    'code': 'yes' if pack is not None and pack.has_code() else 'no'})
    return out, listing


class PackDialog:
    def __init__(self, app):
        from ..kernel import packs
        self.app = app
        self.top = tk.Toplevel(app.root)
        self.top.title('VCO Design Studio — Structure packs')
        size(self.top, 1040, 520)
        from .ui_widgets import dialog_header
        dialog_header(self.top, 'Structure packs', 'Installed structure families: install, verify, export, remove').pack(fill='x')
        frame = ttk.Frame(self.top, padding=16)
        frame.pack(fill='both', expand=True)
        self.target = tk.StringVar(value='Install target root: ' + str(packs._default_target_root()))
        ttk.Label(frame, textvariable=self.target, style='Dim.TLabel').pack(anchor='w')
        self.tree = ttk.Treeview(frame, columns=[c[0] for c in COLUMNS], show='headings', height=10, selectmode='browse')
        for key, title, width in COLUMNS:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, anchor='w')
        self.tree.pack(fill='both', expand=True, pady=8)
        bar = ttk.Frame(frame)
        bar.pack(fill='x')
        for label, cmd, style in (('Install zip…', self.install_zip, 'TButton'),
                                  ('Install folder…', self.install_dir, 'TButton'),
                                  ('Verify', self.verify, 'TButton'), ('Export zip…', self.export, 'TButton'),
                                  ('Refresh', self.refresh, 'Ghost.TButton'),
                                  ('Remove', self.remove, 'Danger.TButton')):
            ttk.Button(bar, text=label, command=cmd, style=style).pack(side='left', padx=(0, 4))
        ttk.Button(bar, text='Close', command=self.top.destroy).pack(side='right')
        self.info = tk.Text(frame, height=8, wrap='word', padx=8, pady=8)
        self.info.pack(fill='both', expand=False, pady=(8, 0))
        self.refresh(reload_app=False)

    # ------------------------------------------------------------------ helpers
    def _show(self, text):
        self.info.delete('1.0', 'end')
        self.info.insert('1.0', text)

    def selected(self):
        sel = self.tree.selection()
        return sel[0] if sel else None

    def refresh(self, reload_app=True):
        from ..kernel import packs
        packs.reload()
        items, listing = rows()
        self.tree.delete(*self.tree.get_children())
        for r in items:
            self.tree.insert('', 'end', iid=r['id'], values=[r[c[0]] for c in COLUMNS])
        problems = ['Error: %s — %s' % (e['path'], e['error']) for e in listing['errors']]
        problems += ['Warning: ' + w['warning'] for w in listing['warnings']]
        self._show('%d structure pack(s) installed.\n%s' % (len(items), '\n'.join(problems)))
        if reload_app:
            self.app.reload_families()
        return items

    # ------------------------------------------------------------------ actions
    def install_zip(self, path=None):
        path = path or filedialog.askopenfilename(title='Install structure pack (zip)', filetypes=[('pack zip', '*.zip')], parent=self.top)
        return self.install(path) if path else None

    def install_dir(self, path=None):
        path = path or filedialog.askdirectory(title='Install structure pack (folder with pack.json)', parent=self.top)
        return self.install(path) if path else None

    def install(self, source):
        from ..kernel import packs
        try:
            info = packs.source_info(source)
            trust = False
            if info['code']:
                trust = messagebox.askyesno(
                    'Pack contains Python code',
                    'Structure pack %s carries Python code:\n%s\n\nUsing it after installation runs this code '
                    '(same as --trust-code). Install after reviewing it?'
                    % (info['id'], '\n'.join(info['code'])), parent=self.top)
                if not trust:
                    self._show('Installation of %s cancelled.' % info['id'])
                    return None
            out = packs.install(source, trust_code=trust)
        except Exception as error:  # noqa: BLE001 - shown in the dialog
            self._show('Install failed: %s' % error)
            messagebox.showerror('Install failed', str(error), parent=self.top)
            return None
        if out['status'] == 'external':
            self._show(out['message'])
            return out
        self.refresh()
        self._show('Installed %s %s → %s%s' % (out['id'], out.get('version') or '', out['path'],
                                          ('\n' + out['note']) if out.get('note') else ''))
        return out

    def remove(self, id=None):
        from ..kernel import packs
        id = id or self.selected()
        if not id:
            self._show('Select a structure pack in the list first.')
            return None
        locs = packs.locations(id)
        root = None
        if len(locs) > 1:
            choices = '\n'.join('%d. %s: %s' % (n, src, r) for n, (src, r, _) in enumerate(locs, 1))
            n = simpledialog.askinteger('Choose root', '%s is installed in several roots:\n%s\n\nRemove it from which one? (number)' % (id, choices),
                                        parent=self.top, minvalue=1, maxvalue=len(locs))
            if not n:
                return None
            root = locs[n - 1][1]
        where = root or (locs[0][1] if locs else '?')
        deps = packs.dependents(id)
        force = False
        if deps:
            if not messagebox.askyesno('Required by other packs', '%s is required by %s; they will no longer load. Remove anyway?'
                                       % (id, ', '.join(deps)), parent=self.top):
                return None
            force = True
        elif not messagebox.askyesno('Remove structure pack', 'Remove %s from %s? (deletes its folder)' % (id, where), parent=self.top):
            return None
        try:
            out = packs.remove(id, root, force=force)
        except Exception as error:  # noqa: BLE001 - shown in the dialog
            self._show('Remove failed: %s' % error)
            return None
        if out['status'] == 'external':
            self._show(out['message'])
            return out
        self.refresh()
        self._show('Removed %s (%s).' % (id, out['path']))
        return out

    def export(self, id=None, path=None):
        from ..kernel import packs
        id = id or self.selected()
        if not id:
            self._show('Select a structure pack in the list first.')
            return None
        path = path or filedialog.asksaveasfilename(title='Export structure pack (zip)', defaultextension='.zip',
                                                    initialfile=id + '.zip', parent=self.top)
        if not path:
            return None
        try:
            out = packs.export(id, path)
        except Exception as error:  # noqa: BLE001 - shown in the dialog
            self._show('Export failed: %s%s' % (error, ' already exists' if isinstance(error, FileExistsError) else ''))
            return None
        self._show(out.get('message') or 'Exported %s to %s' % (id, path))
        return out

    def verify(self, id=None):
        from ..kernel import packs
        id = id or self.selected()
        if not id:
            self._show('Select a structure pack in the list first.')
            return None
        self.top.config(cursor='watch')
        self.top.update_idletasks()
        try:
            out = packs.verify(id)
        except Exception as error:  # noqa: BLE001 - shown in the dialog
            self._show('Verify failed: %s' % error)
            return None
        finally:
            self.top.config(cursor='')
        if out['status'] == 'external':
            self._show(out['message'])
            return out
        lines = ['%s: %s' % (id, out['status']), 'checks: ' + json.dumps(out['checks'], ensure_ascii=False)]
        lines += ['  ' + e for e in out['errors']]
        st = out.get('selftest')
        if st:
            lines += ['selftest %s: %s' % (c['id'], {True: 'ok', False: 'differs', None: 'skipped'}[c['ok']])
                      for c in st.get('cases') or []]
        self._show('\n'.join(lines))
        return out
