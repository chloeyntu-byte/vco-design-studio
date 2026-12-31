""""Electrical model (pre-simulation)" group of each magnet tab in the "Passive structures" dialog (docs/PASSIVE.md
"Electrical model").

Model kind (ideal / EM (nport) / EM fit; a quick model recorded by an older version or by the CLI is still shown) and
the actions of the CLI (``launch passive handoff`` / ``import-snp`` / ``fit`` / ``adopt``): the hand-off package to
Flux (no geometry: structure, switches, leg side, ports, work library, EM frequency hint), the import check table, the
fit errors; "Adopt Flux structure" writes a candidate's structure, PGS / ring switches and port layout back into the
selection. Sizes and leg lengths are Flux's. A kind that cannot be used now is shown in red and OK refuses it; a
stale record or a confirmed difference is a yellow warning and can be used. Deviations from the graph target are
shown only.
"""
from __future__ import annotations

import copy
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk

from ..kernel.vendored import fieldwork_tk as fw

KIND_LABELS = {'ideal': 'Ideal (graph)', 'quick': 'Quick model (recorded)', 'em': 'EM (nport)', 'em_fit': 'EM fit'}


def _fmt(v, scale=1.0, unit='', nd=3):
    if not isinstance(v, (int, float)):
        return '-'
    return ('%.' + str(nd) + 'g%s') % (v * scale, unit)


def metrics_lines(blk, label):
    """Text rows of a model record: metrics, target, deviation at f0 / 2 f0."""
    out = []
    mets, tgt, dev = blk.get('metrics') or [], blk.get('target') or [], blk.get('deviation') or []
    for i, m in enumerate(mets):
        t = tgt[i] if i < len(tgt) else {}
        d = dev[i] if i < len(dev) else {}
        f = m.get('f_hz') or t.get('f_hz')
        row = '%s @%s GHz: L %s nH (target %s, ΔL %s), Q %s (target %s, ΔQ %s)' % (
            label, _fmt(f, 1e-9, nd=4), _fmt(m.get('L_h'), 1e9), _fmt(t.get('L_h'), 1e9),
            _fmt(d.get('dL'), 100, ' %', 2), _fmt(m.get('Q')), _fmt(t.get('Q')), _fmt(d.get('dQ'), 100, ' %', 2))
        if m.get('k') is not None:
            row += ', k %s (Δk %s)' % (_fmt(m.get('k')), _fmt(d.get('dk'), nd=2))
        out.append(row)
    if blk.get('srf_hz'):
        out.append('%s SRF %s GHz' % (label, _fmt(blk['srf_hz'], 1e-9)))
    return out


class ModelGroup:
    """One magnet's electrical-model frame; owned by the PassiveDialog (``dialog``)."""

    def __init__(self, dialog, name, parent):
        from ..kernel import passive_model as pm
        self.d, self.name, self.pm = dialog, name, pm
        self.cls = dialog.tabs[name]['magnet']['class']
        rec = self.record()
        box = ttk.LabelFrame(parent, text='Electrical model (pre-simulation)', padding=8)
        box.pack(fill='x', pady=(8, 0))
        self.box = box
        row = ttk.Frame(box)
        row.pack(fill='x')
        self.kind = tk.StringVar(value=rec.get('kind', 'ideal'))
        for k, lab in KIND_LABELS.items():
            if k == 'quick' and not rec.get('quick'):
                continue                # the quick model needs a geometry, which DS no longer keeps
            ttk.Radiobutton(row, text=lab, value=k, variable=self.kind, command=self.refresh).pack(side='left', padx=(0, 8))
        self.state = tk.StringVar()
        self.state_label = tk.Label(row, textvariable=self.state, anchor='w', bg=fw.BG, fg=fw.TEXT, wraplength=560,
                                    justify='left')
        self.state_label.pack(side='left', padx=8)
        row = ttk.Frame(box)
        row.pack(fill='x', pady=4)
        ttk.Button(row, text='Hand off to Flux for EM…', command=self.run_handoff).pack(side='left')
        ttk.Button(row, text='Import EM result…', command=self.run_import).pack(side='left', padx=4)
        ttk.Button(row, text='Fit EM result', command=self.run_fit).pack(side='left')
        ttk.Button(row, text='Adopt Flux structure…', command=self.run_adopt).pack(side='left', padx=4)
        ttk.Button(row, text='Clear unused failed records', command=self.run_clear, style='Ghost.TButton').pack(side='left')
        self.text = tk.Text(box, height=4, wrap='word', font='TkDefaultFont', padx=8, pady=4)
        self.text.pack(fill='x', pady=(4, 0))
        for tag, color in (('error', fw.ERR), ('warning', fw.WARN), ('ok', fw.OK), ('note', fw.DIM)):
            self.text.tag_configure(tag, foreground=color)
        self.refresh()

    # ------------------------------------------------------------------ data
    def field(self):
        return self.d.model_field

    def record(self):
        return copy.deepcopy(((self.d.model_field or {}).get('magnets') or {}).get(self.name) or {'kind': 'ideal'})

    def project(self):
        """The Studio project with the dialog's current selection and model records (a working copy)."""
        p = self.d.working_project()
        return p

    # ------------------------------------------------------------------ actions
    def _run(self, fn):
        from tkinter import messagebox
        self.d.top.configure(cursor='watch')
        self.d.top.update_idletasks()
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - shown in the dialog
            messagebox.showerror('Electrical model', str(exc), parent=self.d.top)
            return None
        finally:
            self.d.top.configure(cursor='')
            self.refresh()

    def _commit(self, project):
        self.d.model_field = copy.deepcopy(self.pm.field(project))

    def run_handoff(self):
        from ..kernel import passive_em as pe
        from tkinter import messagebox

        def go():
            errors = (self.d.validate().get(self.name) or {}).get('errors') or []
            if errors and not messagebox.askyesno(
                    'Hand off to Flux for EM', 'Flux does not accept this selection:\n\n%s\n\nFlux would open with another '
                    'structure or with this error. Open it anyway?' % '\n'.join(str(e.get('message')) for e in errors[:4]),
                    default='no', icon='warning', parent=self.d.top):
                return None
            p = self.project()
            path, package, _sel = pe.handoff(p, self.d.model_path(), self.name, self.d.lib)
            self._commit(p)
            earlier = pe.running_flux()
            opened = pe.open_flux(self.d.lib, path, p)
            self._log('INFO' if opened['started'] else 'ERROR',
                      'Flux launch: %s (output %s)' % (' '.join(opened['command']), opened.get('log')))
            if not opened['started']:
                self._log('ERROR', opened['message'])
                messagebox.showerror('Hand off to Flux for EM', opened['message'] + '\n\nThe hand-off package is '
                                     'saved: %s' % path, parent=self.d.top)
                return path
            self._watch_flux(opened, path)
            notes = []
            if earlier:
                notes.append('%d Flux window%s opened before %s still open and keep%s the earlier design.' % (
                    (len(earlier),) + (('', 'is', 's') if len(earlier) == 1 else ('s', 'are', ''))))
            if self.pm.selection_digest(p, self.name) != self.pm.selection_digest(self.d.app.collect_project(), self.name):
                notes.append('The selection handed to Flux is not in the project yet: press OK or Apply in the passive '
                             'dialog to keep it.')
            messagebox.showinfo('Hand off to Flux for EM', '\n'.join([opened['message']] + notes + pe.instructions(path, package)),
                                parent=self.d.top)
            return path
        self._run(go)

    def _log(self, level, text):
        log = getattr(getattr(self.d, 'app', None), '_log', None)
        if log is not None:
            log(level, text)

    def _watch_flux(self, opened, path, period_ms=500, seconds=30):
        """Poll the started Flux for ``seconds``: when it exits with an error (it never showed its window), say so with
        the command and the tail of Flux's output (dialog + Studio log)."""
        from ..kernel import passive_em as pe
        from tkinter import messagebox
        root = getattr(getattr(self.d, 'app', None), 'root', None) or self.d.top
        left = [max(1, int(seconds * 1000 / period_ms))]

        def poll():
            state = pe.launch_state(opened)
            if state['failed']:
                self._log('ERROR', state['message'])
                parent = self.d.top if self.d.top.winfo_exists() else root
                messagebox.showerror('Flux did not open', state['message'] + '\n\nThe hand-off package is saved: %s'
                                     % path, parent=parent)
                return
            if not state['running']:
                self._log('INFO', 'Flux exited (code %s)' % state['returncode'])
                return
            left[0] -= 1
            if left[0] > 0:
                try:
                    root.after(period_ms, poll)
                except Exception:  # noqa: BLE001 - the Studio is closing
                    pass
            else:
                self._log('INFO', 'Flux is running (pid %s)' % opened.get('pid'))
        root.after(period_ms, poll)

    def _ask_ports(self, snp):
        """Without Flux metadata: the port roles in file column order and the reference (stack_bottom), or None. The
        file's own port order is shown (comment lines / EMX command line / EMX log); roles read from it are the
        proposal, and nothing is proposed when the file does not say (no silent P, N, CT default)."""
        from tkinter import messagebox, simpledialog
        from ..kernel import passive_em as pe
        want = pe.expected_roles(self.project(), self.name, self.cls)
        found = pe.touchstone_ports(snp)
        auto = pe.file_roles(found, want)
        if found:
            order = ', '.join('%s (%s)' % (n, found['labels'][n]) if found.get('labels', {}).get(n) not in (None, n)
                              else n for n in found['names'])
            head = 'File port order: %s\n(from the %s)\n' % (order, found['source'])
            head += ('Roles read from it: %s' % ', '.join(auto)) if auto else 'The roles cannot be read from these names.'
        else:
            head = ('The file does not name its ports. EMX writes the solved ports sorted by port name '
                    '(--port=P=L1 --port=N=L2 --port=CT=CTAP gives CT, N, P); add --include-command-line to the EMX '
                    'run so the file says it.')
        self.last_file_ports = found
        ports = simpledialog.askstring(
            'No Flux metadata', '%s\n\nPort roles in file column order (comma separated; the magnet needs %s):'
            % (head, ', '.join(want)), initialvalue=','.join(auto) if auto else '', parent=self.d.top)
        if not ports:
            return None
        if not messagebox.askyesno('Reference', 'Reference at the bottom of the process stack (stack_bottom), with '
                                   'GND_PGS / GND_RING held at 0 V (defined as EMX ports and left out of the solve), '
                                   'not S-parameter ports?\n(user declaration, recorded as provenance=user_declared)',
                                   parent=self.d.top):
            return None
        return ports.replace(' ', '')

    def run_import(self):
        from tkinter import messagebox
        from ..kernel import passive_em as pe
        snp = filedialog.askopenfilename(title='Choose EM result (.sNp)', parent=self.d.top,
                                         filetypes=[('Touchstone', '*.s*p'), ('All files', '*')])
        if not snp:
            return
        cands = sorted(Path(snp).parent.parent.glob('*-candidate.json')) + sorted(Path(snp).parent.glob('*-candidate.json'))
        meta = filedialog.askopenfilename(title='Choose Flux metadata c<id>-candidate.json (Cancel = none, declare the ports)',
                                          parent=self.d.top,
                                          initialdir=str(cands[0].parent) if cands else str(Path(snp).parent),
                                          filetypes=[('Flux candidate', '*-candidate.json')]) or None
        ports = None
        if meta is None:
            ports = self._ask_ports(snp)
            if ports is None:
                return

        def go():
            p = self.project()
            blk, rows = pe.import_snp(p, self.d.model_path(), self.name, snp, self.d.lib, meta, False,
                                      ports=ports, reference='stack_bottom' if meta is None else None)
            if blk['geometry_match'] != 'exact' and not blk.get('accepted'):
                diff = blk.get('differences') or [r['message'] for r in rows if r['check'] == 'geometry' and not r['ok']]
                if messagebox.askyesno('Import EM result', 'EM structure vs DS selection: %s\n\n%s\n\nUse this EM '
                                       'result anyway? (recorded as confirmed; the receipt lists the differences. '
                                       '"Adopt Flux structure" can write the Flux structure back into the selection.)' % (
                                           'different' if blk['geometry_match'] == 'differs' else 'cannot be verified',
                                           '\n'.join(diff[:12]) or '-'), parent=self.d.top):
                    pe.accept_em(p, self.name)
            self._commit(p)
            if not self.pm.problems(p, self.name, None, 'em'):
                self.kind.set('em')
            self.last_checks = rows
            return blk
        self._run(go)

    def run_fit(self):
        from tkinter import messagebox
        from ..kernel import passive_em as pe

        def go():
            p = self.project()
            blk = pe.fit(p, self.d.model_path(), self.name)
            if not blk['gate']['passed'] and messagebox.askyesno(
                    'Fit EM result', 'The fit missed its gate (f0 ± 50 %%: L <= 2 %%, Q <= 10 %%): %s. Allow it anyway?'
                    % (blk['gate'].get('reason') or '-'), parent=self.d.top):
                blk = pe.accept_fit(p, self.name)          # the same fit, marked accepted (no second fmp run)
            self._commit(p)
            return blk
        self._run(go)

    def run_adopt(self):
        """Adopt Flux structure: a Flux candidate's structure, PGS / ring switches and port layout become the selection
        (its sizes stay in Flux)."""
        from tkinter import messagebox
        from ..kernel import passive_em as pe
        em = self.record().get('em') or {}
        start = None
        if em.get('flux_meta') and self.d.model_field and self.d.model_field.get('base'):
            start = str((Path(self.d.model_field['base']) / em['flux_meta']['file']).parent)
        src = filedialog.askopenfilename(title='Choose Flux candidate c<id>-candidate.json (or a design JSON)', parent=self.d.top,
                                         initialdir=start, filetypes=[('Flux candidate', '*.json')])
        if not src:
            return

        def go():
            p = self.project()
            res = pe.adopt(p, self.d.model_path(), self.name, src, self.d.lib)
            self._commit(p)
            self.d.adopt_entry(self.name, res['entry'])
            if res['em_updated']:
                self.kind.set('em' if self.kind.get() == 'ideal' else self.kind.get())
            text = 'Selection %s: %s%s' % (self.name, res['selection']['structure'],
                                           '; the imported EM of this candidate now matches' if res['em_updated'] else '')
            if res['differences']:
                text += ('\n\nThe Flux design still differs from what the circuit needs:\n%s\n\nChange it in Flux and save '
                         'it again before you use its layout or EM result.' % '\n'.join(res['differences'][:8]))
            (messagebox.showwarning if res['differences'] else messagebox.showinfo)(
                'Adopt Flux structure', text, parent=self.d.top)
            return res
        self._run(go)

    def run_clear(self):
        """Drop records that are not in use and failed (an unsupported / uncalibrated quick model, a fit above its
        gate without confirmation), so old errors stop showing."""
        field = self.d.model_field or {}
        rec = (field.get('magnets') or {}).get(self.name)
        if not rec:
            return
        kind = self.kind.get()
        q = rec.get('quick') or {}
        if q and kind != 'quick' and (q.get('status') != 'ok' and not q.get('accepted')):
            rec.pop('quick', None)
        f = rec.get('fit') or {}
        if f and kind != 'em_fit' and not (f.get('gate') or {}).get('passed') and not f.get('accepted'):
            rec.pop('fit', None)
        em = rec.get('em') or {}
        if em and kind not in ('em', 'em_fit') and em.get('geometry_match') == 'reference_only':
            rec.pop('em', None)
        self.refresh()

    # ------------------------------------------------------------------ view
    def problems(self):
        p = self.project()
        rec = (self.pm.field(p) or {}).get('magnets', {}).get(self.name) or {'kind': 'ideal'}
        return self.pm.problems(p, self.name, rec, self.kind.get())

    def refresh(self):
        rec = self.record()
        self.text.configure(state='normal')
        self.text.delete('1.0', 'end')
        try:
            pr = self.problems()
        except Exception as exc:  # noqa: BLE001
            pr = [str(exc)]
        kind = self.kind.get()
        try:
            p = self.project()
            wr = self.pm.warnings(p, self.name, dict(rec, kind=kind), kind)
        except Exception:  # noqa: BLE001
            wr = []
        if kind == 'ideal':
            self.state.set('Pre-simulation uses the ideal graph values')
            self.state_label.configure(fg=fw.OK)
        elif pr:
            self.state.set('Cannot enable: ' + '; '.join(pr))
            self.state_label.configure(fg=fw.ERR)
        elif wr:
            self.state.set('Can enable (check): ' + '; '.join(wr))
            self.state_label.configure(fg=fw.WARN)
        else:
            self.state.set('Can enable: ' + self.pm.summary_text(dict(rec, kind=kind)))
            self.state_label.configure(fg=fw.OK)
        q = rec.get('quick')
        if q:
            st = q.get('status')
            tech = ''
            if q.get('calibrated_technology') or q.get('requested_technology'):
                tech = ', calibrated technology %s / requested technology %s' % (q.get('calibrated_technology') or '-', q.get('requested_technology') or '-')
            self.text.insert('end', 'Quick model: %s (%s, geometry %s…, legs %s%s)\n' % (
                st, q.get('ds_call') or '-', (q.get('realized_design_sha256') or '')[:10],
                (q.get('legs') or {}).get('length_um'), tech), 'ok' if st == 'ok' else 'error')
            for w in q.get('warnings') or []:
                self.text.insert('end', '  ' + w + '\n', 'warning')
            for line in metrics_lines(q, 'quick'):
                self.text.insert('end', line + '\n')
            unc = q.get('uncertainty') or {}
            if unc:
                self.text.insert('end', 'Uncertainty p90: L %s, Q %s%s\n' % (
                    _fmt(unc.get('L_p90'), 100, ' %', 2), _fmt(unc.get('Q_p90'), 100, ' %', 2),
                    (', k %s' % _fmt(unc.get('k_p90'), nd=2)) if unc.get('k_p90') is not None else ''), 'note')
            if q.get('prior_elements'):
                self.text.insert('end', 'CT / common mode from priors: %s (the quick model has differential data only)\n' % ', '.join(q['prior_elements']), 'warning')
            for r in q.get('reasons') or []:
                self.text.insert('end', r + '\n', 'error')
        h = rec.get('handoff')
        if h:
            self.text.insert('end', 'Hand-off package: %s (structure %s; sizes set in Flux)\n' % (h['file'], h.get('structure') or '-'), 'note')
        em = rec.get('em')
        if em:
            self.text.insert('end', 'EM: structure %s%s, ports %s, reference %s, source %s, process qualification %s\n' % (
                em.get('geometry_match'), ' (confirmed)' if em.get('accepted') else '', em.get('port_roles'),
                em.get('reference'), em.get('provenance') or 'flux_candidate', em.get('proc_qualification')),
                'ok' if em.get('geometry_match') == 'exact' else 'warning')
            for line in metrics_lines(em, 'EM'):
                self.text.insert('end', line + '\n')
            for r in em.get('checks') or []:
                if not r['ok']:
                    self.text.insert('end', '  [%s] %s\n' % (r['check'], r['message']),
                                     'error' if r['level'] == 'error' else 'warning')
        fit = rec.get('fit')
        if fit:
            g = fit.get('gate') or {}
            self.text.insert('end', 'Fit: f0 ± 50 %% L %s, Q %s (gate 2 %% / 10 %%) %s\n' % (
                _fmt(g.get('L_max'), 100, ' %', 2), _fmt(g.get('Q_max'), 100, ' %', 2),
                'passed' if g.get('passed') else ('accepted by the user' if fit.get('accepted') else 'above the gate')),
                'ok' if g.get('passed') else 'warning')
            if g.get('reason'):
                self.text.insert('end', '  %s\n' % g['reason'], 'warning')
        if not (q or em or fit or h):
            self.text.insert('end', 'No model record: pre-simulation uses the ideal graph values.', 'note')
        self.text.configure(state='disabled')

    def kind_value(self):
        return self.kind.get()
