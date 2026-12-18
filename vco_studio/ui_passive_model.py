""""Electrical model (pre-simulation)" group of each magnet tab in the "Passive structures" dialog (docs/PASSIVE.md
"Electrical model").

Model kind (ideal / quick model / EM (nport) / EM fit), leg mode with one length per main leg, and the actions of
the CLI (``launch passive model quick`` / ``handoff`` / ``import-snp`` / ``fit``): the quick model of the realized
geometry with L / Q / k / SRF at f0 and 2 f0 against the electrical-graph target, uncertainty and prior elements;
the hand-off package to Flux; the import check table; the fit errors; "Adopt Flux geometry" writes a candidate's geometry
back into the selection. A kind that cannot be used now (quick not calibrated, gate failed or reference only without a
confirmation) is shown in red and OK refuses it; a stale record or a confirmed difference is a yellow warning and
can be used. Deviations are shown only: re-tuning the geometry or C0 to the graph target is a later iteration.
"""
from __future__ import annotations

import copy
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk

from . import fieldwork_tk as fw

KIND_LABELS = {'ideal': 'Ideal (graph)', 'quick': 'Quick model (realized geometry)', 'em': 'EM (nport)', 'em_fit': 'EM fit'}
LEG_LABELS = {'lead': 'Lead only', 'estimate': 'Estimate', 'plan': 'Interface file'}
USER_LEGS = 'user values'      # passive_model.resolve_legs source of the user's own leg lengths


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
        from . import passive_model as pm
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
            ttk.Radiobutton(row, text=lab, value=k, variable=self.kind, command=self.refresh).pack(side='left', padx=(0, 8))
        self.state = tk.StringVar()
        self.state_label = tk.Label(row, textvariable=self.state, anchor='w', bg=fw.BG, fg=fw.TEXT)
        self.state_label.pack(side='left', padx=8)
        row = ttk.Frame(box)
        row.pack(fill='x', pady=4)
        ttk.Label(row, text='Leg length').pack(side='left')
        legs = rec.get('legs') or {}
        self.leg_mode = tk.StringVar(value=LEG_LABELS.get(legs.get('mode', 'lead'), LEG_LABELS['estimate']))
        cb = ttk.Combobox(row, textvariable=self.leg_mode, values=list(LEG_LABELS.values()), state='readonly', width=15)
        cb.pack(side='left', padx=4)
        self.leg_vars = {}
        for r in pm.MAIN_LEGS[self.cls]:
            ttk.Label(row, text=r).pack(side='left', padx=(6, 1))
            v = tk.StringVar(value=('%g' % legs['length_um'][r]) if r in (legs.get('length_um') or {}) else '')
            ttk.Entry(row, textvariable=v, width=7).pack(side='left')
            self.leg_vars[r] = v
        ttk.Label(row, text='µm (default "Lead only" = the magnet\'s own leg_length; "Estimate" uses these values)', style='Dim.TLabel').pack(side='left', padx=8)
        row = ttk.Frame(box)
        row.pack(fill='x', pady=4)
        ttk.Button(row, text='Run quick model', command=self.run_quick).pack(side='left')
        ttk.Button(row, text='Hand off to Flux for EM…', command=self.run_handoff).pack(side='left', padx=4)
        ttk.Button(row, text='Import EM result…', command=self.run_import).pack(side='left')
        ttk.Button(row, text='Fit EM result', command=self.run_fit).pack(side='left', padx=4)
        ttk.Button(row, text='Adopt Flux geometry…', command=self.run_adopt).pack(side='left')
        ttk.Button(row, text='Clear unused failed records', command=self.run_clear, style='Ghost.TButton').pack(side='left', padx=4)
        self.text = tk.Text(box, height=7, wrap='word', font='TkDefaultFont', padx=8, pady=4)
        self.text.pack(fill='x', pady=(4, 0))
        for tag, color in (('error', fw.ERR), ('warning', fw.WARN), ('ok', fw.OK), ('note', fw.DIM)):
            self.text.tag_configure(tag, foreground=color)
        self.refresh()

    # ------------------------------------------------------------------ data
    def field(self):
        return self.d.model_field

    def record(self):
        return copy.deepcopy(((self.d.model_field or {}).get('magnets') or {}).get(self.name) or {'kind': 'ideal'})

    def legs_request(self):
        mode = {v: k for k, v in LEG_LABELS.items()}.get(self.leg_mode.get(), 'lead')
        req = {'mode': mode}
        if mode == 'estimate':
            vals = {}
            for r, v in self.leg_vars.items():
                s = v.get().strip()
                if s:
                    vals[r] = float(s)
            if vals:
                req['length_um'] = vals
        return req

    def _model_inputs(self):
        legs = self.legs_request()
        if legs['mode'] != 'plan':
            return {'legs_request': legs}
        from .common import read_json
        from .handoff import find_interface
        generated = self.d.app.generated_dir
        path = find_interface(generated) if generated is not None else None
        if path is None:
            path = filedialog.askopenfilename(title='Open external layout interface', parent=self.d.top,
                                              filetypes=[('Interface JSON', '*.json')])
        if path:
            return {'legs_request': legs, 'interface': read_json(path)}
        return None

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
        legs = (self.d.model_field['magnets'].get(self.name) or {}).get('legs') or {}
        self.leg_mode.set(LEG_LABELS.get(legs.get('mode', 'lead'), LEG_LABELS['estimate']))
        if legs.get('source') == USER_LEGS:
            # only the user's own values go back into the fields (never a 0 fallback or a derived length)
            for r, v in self.leg_vars.items():
                if r in (legs.get('length_um') or {}):
                    v.set('%g' % legs['length_um'][r])

    def run_quick(self):
        def go():
            inputs = self._model_inputs()
            if inputs is None:
                return
            p = self.project()
            blk = self.pm.compute_quick(p, self.d.model_path(), self.name, self.d.lib, **inputs)
            self._commit(p)
            if blk.get('scs') and blk.get('status') == 'ok':
                self.kind.set('quick')
            return blk
        self._run(go)

    def run_handoff(self):
        from . import passive_em as pe
        from tkinter import messagebox

        def go():
            inputs = self._model_inputs()
            if inputs is None:
                return
            p = self.project()
            path, package, rd = pe.handoff(p, self.d.model_path(), self.name, self.d.lib, **inputs)
            self._commit(p)
            opened = pe.open_flux(self.d.lib, path, p)
            messagebox.showinfo('Hand off to Flux for EM', '\n'.join([opened['message']] + pe.instructions(path, package)),
                                parent=self.d.top)
            return path
        self._run(go)

    def _ask_ports(self):
        """Without Flux metadata: the port roles in file column order and the reference (stack_bottom), or None."""
        from tkinter import messagebox, simpledialog
        from . import passive_em as pe
        want = pe.expected_roles(self.project(), self.name, self.cls)
        ports = simpledialog.askstring(
            'No Flux metadata', 'Port roles in file column order (comma separated; the magnet needs %s):' % ', '.join(want),
            initialvalue=','.join(want), parent=self.d.top)
        if not ports:
            return None
        if not messagebox.askyesno('Reference', 'Reference at the bottom of the process stack (stack_bottom), GND_PGS / '
                                   'GND_RING grounded and not ports?\n(user declaration, recorded as '
                                   'provenance=user_declared)', parent=self.d.top):
            return None
        return ports.replace(' ', '')

    def run_import(self):
        from tkinter import messagebox
        from . import passive_em as pe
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
            ports = self._ask_ports()
            if ports is None:
                return

        def go():
            inputs = self._model_inputs()
            if inputs is None:
                return
            p = self.project()
            blk, rows = pe.import_snp(p, self.d.model_path(), self.name, snp, self.d.lib, meta, False,
                                      ports=ports, reference='stack_bottom' if meta is None else None,
                                      **inputs)
            if blk['geometry_match'] != 'exact' and not blk.get('accepted'):
                diff = blk.get('differences') or [r['message'] for r in rows if r['check'] == 'geometry' and not r['ok']]
                if messagebox.askyesno('Import EM result', 'EM geometry vs realized geometry: %s\n\n%s\n\nUse this EM '
                                       'result anyway? (recorded as confirmed; the receipt lists the differences. '
                                       '"Adopt Flux geometry" can write the Flux geometry back into the selection.)' % (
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
        from . import passive_em as pe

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
        """Adopt Flux geometry: a Flux candidate's geometry becomes the selection (size mode exact, Flux lead legs)."""
        from tkinter import messagebox
        from . import passive_em as pe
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
            messagebox.showinfo('Adopt Flux geometry', 'Selection %s (%s) updated: realized geometry %s…%s' % (
                self.name, (res['entry'] or {}).get('structure'), res['realized_design_sha256'][:12],
                ', matches the candidate; the imported EM is now exact' if res['em_updated'] else
                (', matches the candidate' if res['match'] else '; still differs from the candidate (%s…)' % (res['candidate_design_sha256'] or '-')[:12])),
                parent=self.d.top)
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
            self.text.insert('end', 'Hand-off package: %s (geometry %s…)\n' % (h['file'], (h.get('realized_design_sha256') or '')[:10]), 'note')
        em = rec.get('em')
        if em:
            self.text.insert('end', 'EM: geometry %s%s, ports %s, reference %s, source %s, process qualification %s\n' % (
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
