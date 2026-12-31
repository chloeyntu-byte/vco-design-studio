"""Advanced tools page: the optional analysis tools of a generated design, folded by default.

Nothing here is needed to generate the circuit: the testbench (tb.scs) is written by Generate. The page groups the
tools (static analysis without a simulator, testbench export, simulator measurements), gives each a one-line purpose,
and keeps the result / receipt box visible (diagnostics and PDK discovery also write there). The Studio attributes
the rest of ui.py uses: ``tools_page``, ``tool_buttons``, ``opt_*``, ``ac_*``, ``artifacts``,
``advanced_body``, ``set_advanced_open``.
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from ..kernel import exttools
from ..kernel.vendored import fieldwork_tk as fw

HEADLINE = 'Generating the circuit needs nothing on this page: Generate also writes the testbench (tb.scs).'
SUBLINE = 'The tools below are optional and act on the current generated design; regenerate after changing inputs.'
GROUPS = (
    ('Static analysis (no simulator)', (
        ('z11', 'Analyze passive port', 'static passive projection of the port impedance: a quick check of the '
                                        'resonance; not an AC result'),
        ('caplab', 'Export bank workbook', 'per-code estimate of the tuning array (capacitance, step); not a '
                                           'measured AC result'),
    )),
    ('Testbench export', (
        ('tbgen', 'Open VCO TB Generator', 'Create the oscillator schematic, config and Maestro views in the work library'),
        ('isf', 'Open ISF Explorer', 'Prepare the DUT and ISF testbench for device selection'),
        ('pins', 'Check library pins', 'compare every instance with the pins of its cell in the work library, and restore '
                                       'connections that a Virtuoso session dropped'),
    )),
    ('Simulator measurements (your Spectre installation)', (
        ('simulate', 'Measure HB and noise', 'one HB and phase-noise run at the current main / aux codes'),
        ('bank_ac', 'Measure bank admittance', 'two excitations per code; the full Y11 / Y12 / Y21 / Y22 is kept'),
        ('optimizer', 'Optimize current controls', 'bounded search with real HB / noise at the current codes '
                                                   '(external optimizer); not a full-band optimization'),
    )),
)
OPT_PARAMETERS = ['core_width_scale', 'L_scale', 'bank_cap_scale', 'aux_cap_scale', 'loss_scale', 'k_scale']


def _missing(tool):
    """Name of the optional tool an entry needs and this host does not have; its button then says how to set it."""
    for name in exttools.NEEDS.get(tool, ()):
        try:
            exttools.root(name)
        except exttools.ToolMissing:
            return exttools.TITLES[name]
    return None


def build(app, notebook):
    """Create the page on ``notebook`` and the Studio attributes; returns the page frame."""
    page = app.tools_page = ttk.Frame(notebook, padding=12)
    family = getattr(app, 'font_family', 'TkDefaultFont')
    ttk.Label(page, text='Advanced tools (optional)', font=(family, 13, 'bold')).pack(anchor='w')
    ttk.Label(page, text=HEADLINE, foreground=fw.OK).pack(anchor='w', pady=(4, 0))
    ttk.Label(page, text=SUBLINE, foreground=fw.DIM).pack(anchor='w', pady=(4, 8))
    app.advanced_open = tk.BooleanVar(value=False)
    toggle = ttk.Button(page, text='Show advanced tools', style='Ghost.TButton')
    toggle.pack(anchor='w', pady=(0, 8))
    body = ttk.Frame(page)
    app.advanced_body = body
    app.tool_buttons = []
    app.opt_parameter = tk.StringVar(value='core_width_scale')
    app.opt_low, app.opt_high, app.opt_budget = tk.StringVar(value='0.9'), tk.StringVar(value='1.1'), tk.StringVar(value='4')
    app.ac_bank, app.ac_codes = tk.StringVar(value='main'), tk.StringVar(value='0,15')
    app.ac_frequencies = tk.StringVar(value='5,10,15,20,25')
    for title, tools in GROUPS:
        group = ttk.LabelFrame(body, text=title, padding=(8, 4))
        group.pack(fill='x', pady=4)
        group.columnconfigure(1, weight=1)
        row = 0
        for tool, label, purpose in tools:
            button = ttk.Button(group, text=label, width=24, command=lambda tool=tool: app.run_tool(tool))
            button.grid(row=row, column=0, sticky='w', pady=4)
            app.tool_buttons.append(button)
            missing = _missing(tool)
            ttk.Label(group, text=purpose + (' · needs %s (not configured)' % missing if missing else ''),
                      foreground=fw.DIM).grid(row=row, column=1, sticky='w', padx=(12, 0))
            row += 1
            extra = ttk.Frame(group)
            if tool == 'bank_ac':
                ttk.Label(extra, text='Bank').pack(side='left')
                app.ac_bank_box = ttk.Combobox(extra, textvariable=app.ac_bank, values=['main'], state='readonly', width=7)
                app.ac_bank_box.pack(side='left', padx=4)
                ttk.Label(extra, text='Codes').pack(side='left', padx=(8, 0))
                ttk.Entry(extra, textvariable=app.ac_codes, width=12).pack(side='left', padx=4)
                ttk.Label(extra, text='Frequency (GHz)').pack(side='left', padx=(8, 0))
                ttk.Entry(extra, textvariable=app.ac_frequencies, width=18).pack(side='left', padx=4)
            elif tool == 'optimizer':
                ttk.Label(extra, text='Parameter').pack(side='left')
                ttk.Combobox(extra, textvariable=app.opt_parameter, values=OPT_PARAMETERS, state='readonly',
                             width=17).pack(side='left', padx=4)
                for text, var in (('Minimum', app.opt_low), ('Maximum', app.opt_high), ('Sample budget', app.opt_budget)):
                    ttk.Label(extra, text=text).pack(side='left', padx=(8, 0))
                    ttk.Entry(extra, textvariable=var, width=6).pack(side='left', padx=4)
            else:
                extra = None
            if extra is not None:
                extra.grid(row=row, column=0, columnspan=2, sticky='w', padx=(16, 0), pady=(0, 4))
                row += 1
    ttk.Label(body, text='Passive projections are separate from measured AC; the workbook is no AC result; the '
              'optimizer only searches the current codes.', foreground=fw.WARN).pack(anchor='w', pady=(4, 4))

    def set_open(state):
        app.advanced_open.set(state)
        if state:
            body.pack(fill='x', after=toggle)
            toggle.configure(text='Hide advanced tools')
        else:
            body.pack_forget()
            toggle.configure(text='Show advanced tools')
    toggle.configure(command=lambda: set_open(not app.advanced_open.get()))
    app.set_advanced_open = set_open
    result = ttk.LabelFrame(page, text='Results and receipts (tools, diagnostics, PDK discovery)', padding=4)
    result.pack(fill='both', expand=True, pady=(8, 0))
    app.artifacts = tk.Text(result, wrap='word', spacing1=2, spacing3=2, height=8, padx=8, pady=8,
                            bg=fw.RAISED, fg=fw.TEXT, relief='flat')
    scroll = ttk.Scrollbar(result, command=app.artifacts.yview)
    app.artifacts.configure(yscrollcommand=scroll.set)
    scroll.pack(side='right', fill='y')
    app.artifacts.pack(fill='both', expand=True)
    app.artifacts.configure(state='disabled')
    return page
