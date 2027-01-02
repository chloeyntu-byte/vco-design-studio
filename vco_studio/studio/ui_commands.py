"""Window entry of the ``launch`` commands that exchange files with other tools (docs/MANUAL_FLOW.md).

Each button opens a form with the usual options of one command and runs that command in its own process, so the window
and the command line do the same. Options not on a form: ``launch <command> --help``.
"""
from __future__ import annotations

import csv
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk

from ..kernel import cli_ext
from ..kernel.common import ROOT
from ..kernel.vendored import fieldwork_tk as fw

STOP_S = 60                 # a cancelled command has this long to stop its solver and write its receipt


def _generated(app):
    ready = app.generated_dir is not None and app.generated_revision == app.revision
    return str(app.generated_dir) if ready else ''


def _in_design(name):
    def value(app):
        path = Path(_generated(app) or '/nonexistent') / name
        return str(path) if path.exists() else ''
    return value


def _new(name):
    """A path in the run root that does not exist yet."""
    def value(app):
        path = first = app.runtime / 'handoff' / name
        count = 1
        while path.exists():
            count += 1
            path = first.with_name('%s-%d%s' % (first.stem, count, first.suffix))
        return str(path)
    return value


def _parameter(name):
    def value(app):
        found = app.collect_project().get('parameters', {}).get(name)
        return '' if found is None else str(found)
    return value


# argument ('' = positional), label, kind (open, folder, save, new folder, text, words, check), required, first value
FORMS = {
    'schematic cdl': ('LVS source…', 'CDL netlist, black-box rules and device models of the design, for LVS and extraction',
                      ('schematic', 'cdl'),
                      (('', 'Generated design', 'folder', True, _generated),
                       ('--cell', 'Top cell', 'text', False, lambda app: app.target_cell.get()),
                       ('--decap-from', 'Layout interface (DECAP)', 'open', False, None),
                       ('--out', 'CDL file', 'save', True, _new('lvs-source.cdl')))),
    'native netlist-post': ('Post-layout netlist…', 'config_post netlist from the extracted Active and the EM model of the Passive',
                            ('native', 'netlist-post'),
                            (('', 'Native receipt', 'open', True, _in_design('native/native-receipt.json')),
                             ('--interface', 'Layout interface', 'open', True, None),
                             ('--leg-caps', 'Leg capacitance (layout)', 'open', False, None),
                             ('--output', 'Output folder', 'new folder', True, _new('post-netlist')),
                             ('--dry-run', 'Check the inputs only', 'check', False, None))),
    'postcal': ('Measure codes on a netlist…', 'frequency, power and noise of main codes on a post-layout netlist (Spectre)',
                ('postcal',),
                (('--netlist', 'Netlist', 'open', True, None),
                 ('--project', 'Project of the design', 'open', False, _in_design('project.json')),
                 ('--frequency-guesses', 'Frequency guesses (JSON: code to GHz)', 'open', True, None),
                 ('--lut', 'Auxiliary codes (JSON)', 'open', False, None),
                 ('--main', 'Main codes', 'words', True, None),
                 ('--vdd', 'VDD (V)', 'text', True, _parameter('vdd')),
                 ('--vdc', 'Bias voltage (V)', 'text', False, None),
                 ('--output', 'Output folder', 'new folder', True, _new('postcal')),
                 ('--dry-run', 'Check the inputs only', 'check', False, None))),
    'mco-variables': ('MCO variables…', 'tuned device parameters with ranges, for the Maestro circuit optimizer', ('mco-variables',),
                      (('', 'Native export folder', 'folder', True, _in_design('native')),
                       ('--design', 'Generated design', 'folder', False, _generated),
                       ('--lut', 'Code table (JSON)', 'open', False, None),
                       ('--output', 'Variables file', 'save', True, _new('mco-variables.json')))),
}


def arguments(command, values):
    """The arguments after ``launch`` for the form ``values`` ({argument: text or bool}); ValueError names what is missing."""
    _, _, words, fields = FORMS[command]
    out, options = list(words), []
    for argument, label, kind, required, _ in fields:
        value = values.get(argument)
        if kind == 'check':
            options += [argument] if value else []
            continue
        value = (value or '').strip()
        if not value:
            if required:
                raise ValueError('%s is required' % label)
            continue
        if kind == 'open' and not Path(value).is_file() or kind == 'folder' and not Path(value).is_dir():
            raise ValueError('%s not found: %s' % (label, value))
        given = value.replace(',', ' ').split() if kind == 'words' else [value]
        if argument:
            options += [argument] + given
        else:
            out += given
    return out + options


def run(argv, cancel, log):
    """Run ``launch argv``; its progress lines go to ``log``. Returns the JSON the command prints. A cancel ends it like
    Ctrl-C does, so the command stops its own solver and writes its receipt."""
    process = subprocess.Popen([sys.executable, '-B', str(ROOT / 'run.py'), *argv], cwd=str(ROOT), stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8', errors='replace',
                               start_new_session=True, env=dict(os.environ, PYTHONUNBUFFERED='1'))
    errors, shown = [], []

    def follow():
        for line in process.stderr:
            errors.append(line.rstrip())
            if line.strip() and not line.startswith('{'):
                log(line.rstrip())
    readers = [threading.Thread(target=follow, daemon=True), threading.Thread(target=lambda: shown.extend(process.stdout), daemon=True)]
    for reader in readers:
        reader.start()
    asked = None
    while process.poll() is None:
        if asked is None and cancel.wait(.2):
            asked = time.monotonic()
            process.send_signal(signal.SIGTERM)
        elif asked is not None:
            time.sleep(.2)
            if time.monotonic() - asked > STOP_S:
                os.killpg(process.pid, signal.SIGKILL)
                break
    process.wait()
    for reader in readers:
        reader.join(10)
    process.stdout.close()
    process.stderr.close()
    if asked is not None:
        raise InterruptedError('Cancelled')
    text = ''.join(shown).strip()
    try:
        result = json.loads(text)
    except ValueError:
        result = None
    if not isinstance(result, dict):
        result = {'output': text}
    if process.returncode and not text:
        raise RuntimeError(_message(errors) or 'launch %s ended with exit code %d' % (argv[0], process.returncode))
    return dict(result, exit_code=process.returncode)


def _outputs(folder):
    """What a command that keeps a status.json (docs of the tool contract) wrote: its files, and the rows of its tables."""
    try:
        found = json.loads((Path(folder) / 'status.json').read_text(encoding='utf-8')).get('outputs') or {}
    except (OSError, ValueError):
        return {}
    out = {'outputs': found}
    for name, path in found.items():
        path = Path(folder) / str(path)
        if path.suffix == '.csv' and path.is_file():
            with path.open(newline='', encoding='utf-8') as stream:
                out[name] = [{k: v for k, v in row.items() if v} for row in csv.DictReader(stream)]
    return out


def _message(lines):
    for line in reversed([x for x in lines if x.strip()]):
        try:
            return json.loads(line)['message']
        except (ValueError, KeyError, TypeError):
            return line
    return ''


class CommandForm:
    """The form of one command; Run closes it and starts the command as the task of the window."""

    def __init__(self, app, command, remembered):
        from .ui_widgets import dialog_header
        self.app, self.command, self.remembered = app, command, remembered
        title, purpose, words, fields = FORMS[command]
        self.title = title.rstrip('…')
        self.top = tk.Toplevel(app.root)
        self.top.title('VCO Design Studio — ' + self.title)
        dialog_header(self.top, self.title, purpose).pack(fill='x')
        frame = ttk.Frame(self.top, padding=16)
        frame.pack(fill='both', expand=True)
        frame.columnconfigure(1, weight=1)
        self.vars = {}
        for row, (argument, label, kind, required, first) in enumerate(fields):
            if kind == 'check':
                self.vars[argument] = tk.BooleanVar(value=False)
                ttk.Checkbutton(frame, text=label, variable=self.vars[argument]).grid(row=row, column=1, sticky='w', padx=8, pady=4)
                continue
            value = (first(app) if first else '') or remembered.get(label, '')
            var = self.vars[argument] = tk.StringVar(value=value)
            ttk.Label(frame, text=label + ('' if required else ' (optional)')).grid(row=row, column=0, sticky='w', pady=4)
            ttk.Entry(frame, textvariable=var, width=64).grid(row=row, column=1, sticky='ew', padx=8, pady=4)
            if kind not in ('text', 'words'):
                ttk.Button(frame, text='Browse…', command=lambda v=var, k=kind, t=label: self.browse(v, k, t)).grid(row=row, column=2)
        self.message = tk.StringVar()
        ttk.Label(frame, textvariable=self.message, foreground=fw.WARN, wraplength=640).grid(
            row=len(fields), column=0, columnspan=3, sticky='w', pady=(8, 0))
        actions = ttk.Frame(frame)
        actions.grid(row=len(fields) + 1, column=0, columnspan=3, sticky='e', pady=(8, 0))
        ttk.Button(actions, text='Cancel', command=self.top.destroy).pack(side='right', padx=(4, 0))
        ttk.Button(actions, text='Run', style='Primary.TButton', command=self.run).pack(side='right')
        ttk.Label(frame, text='Same as launch %s; more options with --help' % ' '.join(words), style='Dim.TLabel').grid(
            row=len(fields) + 2, column=0, columnspan=3, sticky='w', pady=(8, 0))

    def browse(self, var, kind, title):
        options = dict(title=title, parent=self.top)
        if kind == 'open':
            path = filedialog.askopenfilename(**options)
        elif kind == 'save':
            path = filedialog.asksaveasfilename(initialfile=Path(var.get() or 'output').name, **options)
        else:
            path = filedialog.askdirectory(mustexist=kind == 'folder', **options)
        if path:
            var.set(path)

    def run(self):
        values = {argument: var.get() for argument, var in self.vars.items()}
        try:
            argv = arguments(self.command, values)
        except ValueError as error:
            self.message.set(str(error))
            return
        if self.app.busy:
            self.message.set('A task is active. Wait for completion or cancel it.')
            return
        for argument, label, kind, _, first in FORMS[self.command][3]:
            if kind == 'open' and first is None and values[argument]:
                self.remembered[label] = values[argument]
        for argument, _, kind, _, _ in FORMS[self.command][3]:
            if kind in ('save', 'new folder'):
                Path(values[argument]).expanduser().parent.mkdir(parents=True, exist_ok=True)
        self.top.destroy()
        self.app._log('INFO', 'launch ' + ' '.join(map(shlex.quote, argv)))
        folder = next((values[a] for a, _, kind, _, _ in FORMS[self.command][3] if kind == 'new folder'), None)
        self.app._start(self.title, lambda cancel, log: dict(run(argv, cancel, log), **(_outputs(folder) if folder else {})),
                        self.done)

    def done(self, result):
        self.app._set_text(self.app.artifacts, json.dumps(result, ensure_ascii=False, indent=2))
        if result['exit_code']:
            self.app.status.set('Failure: %s did not complete; see the result on the Advanced tools page' % self.title)
        else:
            self.app.status.set('%s: done; the result is on the Advanced tools page' % self.title)


def build(app, parent):
    """The rows of the hand-off page; returns the frame. A command of a part that is not installed is greyed out."""
    group = ttk.LabelFrame(parent, text='Files for other tools', padding=(8, 4))
    group.columnconfigure(1, weight=1)
    remembered = {}
    app.command_buttons = {}
    for row, (command, (title, purpose, words, _)) in enumerate(FORMS.items()):
        absent = cli_ext.missing(words[0])
        button = ttk.Button(group, text=title, width=28, state='disabled' if absent else 'normal',
                            command=lambda command=command: CommandForm(app, command, remembered))
        button.grid(row=row, column=0, sticky='w', pady=4)
        app.command_buttons[command] = button
        ttk.Label(group, text=purpose + (' · not installed' if absent else ''), foreground=fw.DIM).grid(
            row=row, column=1, sticky='w', padx=(12, 0))
    return group
