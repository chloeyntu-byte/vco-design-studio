"""The window: pages 任务, 运行, 结果, 交付 (only with the delivery chain installed) and 文件与串联.

Every action is a command of commands.py; what the pages show comes from the files of the task (model.py), read once a
second. The run is a process of its own, so closing the window leaves it running."""
from __future__ import annotations

import os
import queue
import shutil
import signal
import subprocess
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, font as tkfont, ttk

from ...kernel import site, uilang
from ...kernel.vendored import fieldwork_tk as fw
from . import commands, jobs, model as M

TICK_MS = 1000
REMIND_S = 20.0                       # a cancelled run that is still going after this gets SIGTERM, and again
LOG_LINES = 1500
UNTIL_DESIGN = 'explore'               # the last step of the design; the delivery steps follow it
SLOT_ZH = {'bias': '偏置', 'harmonic_2f': '2f 设计', 'gain_knobs': '增益恢复旋钮', 'candidates': '基础候选',
           'component:bank': '主阵列', 'component:aux_bank': '辅阵列', 'component:tail_r': '尾电阻阵列'}
DEFAULT = '按结构默认'
DELIVERY_ZH = {'freeze': ('冻结码表', '全码回归，校准码表，收敛复测，然后冻结'),
               'verify': ('做 PVT 验证', '导出原理图和测试台，跑 Maestro 对照和 PVT 网格'),
               'deliver': ('生成交付包', '把设计，码表，证据收进 delivery 目录')}
RECORD_ZH = {'ok': '完成', 'skipped': '已跳过', 'failed': '失败', 'blocked': '无法继续', 'interrupted': '已中断'}
STEP_COLUMNS = (('state', '状态', 74), ('verdict', '判定', 190), ('candidate', '候选', 120), ('round', '轮次', 46),
                ('runs', '次数', 46), ('solver', '求解进程', 74))
OPEN_HINT = '打开任务不会启动任何计算；正在运行的任务会接上进度'


def apply_theme(root):
    """The shared theme. A Tk without Xft draws Chinese with the 16-pixel bitmap font of the X server, which is taller
    than a line of the 10-point theme font and would be cut: there the text is one point larger and every label has a
    pixel above and below. The same Tk takes some full-width marks from a font that draws them wrong, so the texts of the
    window use none of them (a test checks it)."""
    known = {n.lower() for n in tkfont.families(root)}
    if any(n.lower() in known for n in fw._CJK):
        fw.apply(root, product='autodesign')
        return
    style = fw.apply(root, product='autodesign', scale=max(float(root.tk.call('tk', 'scaling')), 1.1 * 96 / 72))
    for name, pad in (('TLabel', 1), ('Section.TLabel', 2), ('TCheckbutton', 1)):
        style.configure(name, padding=(0, pad))


class Chip(fw.StatusChip):
    LABELS = {'idle': '空闲', 'running': '运行中', 'done': '完成', 'warn': '注意', 'error': '失败'}

    def show(self, look, word=None):
        self.set(look)
        if word:
            self._state.configure(text=word)


def confirm(root, title, text, yes, no):
    """A question with buttons that say what they do (the buttons of tkinter.messagebox are OK and Cancel)."""
    top, answer = tk.Toplevel(root, bg=fw.BG), []
    top.title(title)
    top.transient(root)
    top.resizable(False, False)
    ttk.Label(top, text=text, justify='left').pack(padx=20, pady=(16, 12))
    bar = ttk.Frame(top)
    bar.pack(anchor='e', padx=20, pady=(0, 16))

    def end(value):
        answer.append(value)
        top.destroy()
    ttk.Button(bar, text=no, command=lambda: end(False)).pack(side='left', padx=(0, 8))
    b = ttk.Button(bar, text=yes, style='Primary.TButton', command=lambda: end(True))
    b.pack(side='left')
    top.protocol('WM_DELETE_WINDOW', lambda: end(False))
    top.bind('<Escape>', lambda _e: end(False))
    top.bind('<Return>', lambda _e: end(True))
    root.update_idletasks()
    top.geometry('+%d+%d' % (root.winfo_rootx() + root.winfo_width() // 3, root.winfo_rooty() + root.winfo_height() // 3))
    top.wait_visibility()
    top.grab_set()
    b.focus_set()
    root.wait_window(top)
    return bool(answer and answer[0])


class Follow:
    """New text of a growing file, from its last ``tail`` bytes on."""

    def __init__(self, path, tail=20000):
        self.path, self.pos, self.tail = Path(path), None, tail

    def text(self):
        try:
            size = self.path.stat().st_size
            if self.pos is None or size < self.pos:
                self.pos = max(0, size - self.tail)
            with open(self.path, 'rb') as fh:
                fh.seek(self.pos)
                data = fh.read(256 * 1024)
        except OSError:
            return ''
        data = data[:data.rfind(b'\n') + 1]            # whole lines only
        self.pos += len(data)
        return data.decode('utf-8', 'replace')


class App:
    def __init__(self, root, task=None, page=None):
        self.root = root
        self.words = uilang.apply(root, 'autodesign')
        root.title('VCO 自动设计')
        apply_theme(root)
        w, h = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry('%dx%d+0+0' % (min(1440, w), min(900, h - 40)))
        root.minsize(min(1230, w), min(700, h - 40))
        self.q = queue.Queue()
        self.about, self.packs, self.listings, self.records = {}, {}, {}, {}
        self.task = self.status = self.listing = self.job = None
        self.old_run, self.start_error, self.cancelling, self.reminded = None, '', False, 0.0
        self.follows, self.seen, self.creating = [], None, False
        self.f = {k: tk.StringVar() for k in ('f0_ghz', 'power_mw', 'tr_pct', 'tol_pct', 'pdk', 'parent', 'name')}
        for k, v in (('f0_ghz', '10'), ('power_mw', '5'), ('tr_pct', '30'), ('tol_pct', '15')):
            self.f[k].set(v)
        self.structure = None              # (family, variant) chosen in the form
        self.suggested = ''
        self.skip_vars, self.use_vars, self.base = {}, {}, ((), {})
        self.until, self.until_ids = tk.StringVar(), []
        fw.header(root, 'VCO 自动设计', '从指标到可交付的设计', right=self._header_right).pack(fill='x')
        self.line = ttk.Label(root, text='没有打开任务', style='Dim.TLabel')
        self.line.pack(fill='x', padx=16, pady=(8, 0))
        self.nb = ttk.Notebook(root)
        self.nb.pack(fill='both', expand=True, padx=8, pady=8)
        self.pages = {}
        for key, title, make in (('task', '任务', self._task_page), ('run', '运行', self._run_page),
                                 ('results', '结果', self._results_page), ('deliver', '交付', self._deliver_page),
                                 ('files', '文件与串联', self._files_page)):
            self.pages[key] = p = ttk.Frame(self.nb, padding=12)
            self.nb.add(p, text=title)
            make(p)
        self.nb.hide(self.pages['deliver'])            # until describe says that the delivery chain is installed
        root.protocol('WM_DELETE_WINDOW', self.close)
        self.f['parent'].set(str(site.runs_root().expanduser() / 'autodesign'))
        for k in ('pdk', 'f0_ghz', 'power_mw'):
            self.f[k].trace_add('write', lambda *_: self.suggest_name())
        self.show_recent()
        self.wanted = (task, page)
        self.form_say('正在读取已装的结构和工艺…')
        self.background(lambda: (jobs.query(commands.describe()), jobs.query(commands.packs())), self.installed,
                        lambda e: self.form_say('读取已装的结构失败：%s' % e, bad=True))
        self.refresh()
        self.after = root.after(200, self.tick)

    # ------------------------------------------------------------------------------------------ frame
    def _header_right(self, box):
        self.chip = Chip(box)
        self.chip.pack(side='left', padx=(0, 12))
        ttk.Button(box, text='打开任务…', command=self.pick_task).pack(side='left')

    def background(self, work, done, fail):
        """``work`` in a thread; ``done(result)`` or ``fail(exception)`` in the window."""
        def body():
            try:
                self.q.put((done, work()))
            except Exception as exc:  # noqa: BLE001 - shown in the window
                self.q.put((fail, exc))
        threading.Thread(target=body, daemon=True).start()

    def tick(self):
        self.pump()
        self.refresh()
        self.after = self.root.after(TICK_MS, self.tick)

    def pump(self):
        while True:
            try:
                call, value = self.q.get_nowait()
            except queue.Empty:
                return
            call(value)

    def goto(self, key):
        self.nb.select(self.pages[key])

    @staticmethod
    def group(parent, text):
        box = ttk.LabelFrame(parent, padding=10)
        box.configure(labelwidget=ttk.Label(parent, text=text, style='Section.TLabel'))
        return box

    @staticmethod
    def scrolled(parent):
        """A frame as wide as its content, with a scroll bar while the content is higher than the place it has."""
        canvas = tk.Canvas(parent, bg=fw.PANEL, highlightthickness=0, height=100)
        inner, bar = ttk.Frame(canvas, style='Panel.TFrame'), ttk.Scrollbar(parent, orient='vertical', command=canvas.yview)
        canvas.create_window(0, 0, window=inner, anchor='nw')
        canvas.configure(yscrollcommand=bar.set)
        canvas.pack(side='left', fill='both', expand=True)

        def fit(_e=None):
            need = inner.winfo_reqheight()
            canvas.configure(width=inner.winfo_reqwidth(), scrollregion=(0, 0, inner.winfo_reqwidth(), need))
            if need > canvas.winfo_height():
                bar.pack(side='right', fill='y')
            else:
                bar.pack_forget()
                canvas.yview_moveto(0)
        inner.bind('<Configure>', fit)
        canvas.bind('<Configure>', fit)
        return inner

    @staticmethod
    def table(parent, cols, height=6, tree=None):
        """A Treeview with its scroll bar in ``.box``; cols: (key, title, width), the last one takes the spare width."""
        box = ttk.Frame(parent)
        t = ttk.Treeview(box, columns=[c[0] for c in cols], show='tree headings' if tree else 'headings', height=height,
                         selectmode='browse')
        if tree:
            t.heading('#0', text=tree[0], anchor='w')
            t.column('#0', width=tree[1], minwidth=60, stretch=False)
        font = tkfont.Font(t, ttk.Style(t).lookup('Treeview.Heading', 'font') or 'TkHeadingFont')
        for i, (key, title, width) in enumerate(cols):
            t.heading(key, text=title, anchor='w')
            t.column(key, width=max(width, font.measure(t.heading(key, 'text')) + 18), minwidth=40, stretch=i == len(cols) - 1, anchor='w')
        bar = ttk.Scrollbar(box, orient='vertical', command=t.yview)
        t.configure(yscrollcommand=bar.set)
        bar.pack(side='right', fill='y')
        t.pack(side='left', fill='both', expand=True)
        for tag, color in ((M.BAD, fw.ERR), (M.WARN, fw.WARN), (M.GOOD, fw.OK), ('dim', fw.MUTED), ('now', fw.accent('autodesign'))):
            t.tag_configure(tag, foreground=color)
        t.box = box
        return t

    @staticmethod
    def buttons(parent, rows):
        """A row of buttons (key, text, style, command); ``.b`` is {key: button}."""
        bar = ttk.Frame(parent)
        bar.b = {}
        for key, text, style, command in rows:
            bar.b[key] = b = ttk.Button(bar, text=text, command=command, style=style or 'TButton')
            b.pack(side='left', padx=(0, 8))
        return bar

    @staticmethod
    def enable(widget, on):
        widget.state(['!disabled' if on else 'disabled'])

    # ------------------------------------------------------------------------------------------ 任务
    def _task_page(self, p):
        p.columnconfigure(0, weight=3)
        p.columnconfigure(1, weight=2)
        p.rowconfigure(0, weight=1)
        new = self.group(p, '新建任务')
        new.grid(row=0, column=0, sticky='nsew', padx=(0, 12))
        new.columnconfigure(1, weight=1)
        new.rowconfigure(0, weight=1)
        self.t_struct = self.table(new, (('variant', '变体', 130), ('name', '说明', 190), ('pack', '设计流程包', 190)), 6, ('结构', 110))
        self.t_struct.box.grid(row=0, column=0, columnspan=3, sticky='nsew', pady=(0, 8))
        self.t_struct.bind('<<TreeviewSelect>>', self._structure_chosen)
        form = ttk.Frame(new, style='Panel.TFrame')
        form.grid(row=1, column=0, columnspan=3, sticky='ew')
        self.entries = {}
        for i, (key, label, unit) in enumerate((('pdk', 'PDK', ''), ('f0_ghz', '中心频率', 'GHz'), ('tol_pct', '中心容差', '± %'),
                                                ('power_mw', '功耗上限 (中心码)', 'mW'), ('tr_pct', '调谐范围，至少', '%'))):
            cell = ttk.Frame(form, style='Panel.TFrame')
            cell.grid(row=i // 3, column=i % 3, sticky='w', padx=(0, 28), pady=4)
            ttk.Label(cell, text=label, style='Panel.TLabel').pack(anchor='w')
            line = ttk.Frame(cell, style='Panel.TFrame')
            line.pack(anchor='w')
            e = ttk.Combobox(line, textvariable=self.f[key], width=14, state='readonly') if key == 'pdk' else \
                ttk.Entry(line, textvariable=self.f[key], width=10)
            e.pack(side='left')
            ttk.Label(line, text=unit, style='PanelDim.TLabel').pack(side='left', padx=(6, 0))
            self.entries[key] = e
        for r, key, label in ((2, 'parent', '放在'), (3, 'name', '任务名')):
            ttk.Label(new, text=label, style='Panel.TLabel').grid(row=r, column=0, sticky='w', pady=3, padx=(0, 10))
            e = ttk.Entry(new, textvariable=self.f[key])
            e.grid(row=r, column=1, sticky='ew', pady=3)
            e.bind('<FocusOut>', lambda _e: self.suggest_name(), add='+')
        ttk.Button(new, text='选择目录…', command=self.pick_parent).grid(row=2, column=2, padx=(8, 0))
        foot = ttk.Frame(new, style='Panel.TFrame')
        foot.grid(row=4, column=0, columnspan=3, sticky='ew', pady=(8, 0))
        self.b_create = ttk.Button(foot, text='新建任务', style='Primary.TButton', command=self.create)
        self.b_create.pack(side='left')
        self.form_msg = ttk.Label(foot, style='PanelDim.TLabel', wraplength=520, justify='left')
        self.form_msg.pack(side='left', padx=12, fill='x', expand=True)

        old = self.group(p, '打开已有任务')
        old.grid(row=0, column=1, sticky='nsew')
        old.columnconfigure(0, weight=1)
        old.rowconfigure(0, weight=1)
        self.t_recent = self.table(old, (('state', '状态', 110),), 6, ('最近的任务', 280))
        self.t_recent.box.grid(row=0, column=0, sticky='nsew')
        self.t_recent.bind('<Double-1>', lambda _e: self.open_recent())
        bar = self.buttons(old, (('open', '打开选中的任务', None, self.open_recent), ('pick', '选择目录…', None, self.pick_task)))
        bar.grid(row=1, column=0, sticky='w', pady=(8, 0))
        self.open_msg = ttk.Label(old, style='PanelDim.TLabel', wraplength=380, justify='left', text=OPEN_HINT)
        self.open_msg.grid(row=2, column=0, sticky='w', pady=(8, 0))

    def form_say(self, text, bad=False):
        self.form_msg.configure(text=text, foreground=fw.ERR if bad else fw.DIM)

    @property
    def has_delivery(self):
        return bool(M.get(self.about, 'capabilities', 'delivery_chain', 'installed'))

    @property
    def has_studio(self):
        return bool(M.get(self.about, 'capabilities', 'design_studio', 'installed'))

    def installed(self, docs):
        """describe and pack list arrived: the structures, the PDKs, and which parts are not installed."""
        self.about, self.packs = docs
        self.t_struct.delete(*self.t_struct.get_children())
        for family, variant, name, note, pack in M.structures(self.packs, uilang.language('autodesign')):
            self.t_struct.insert('', 'end', iid='%s/%s' % (family, variant), text=name, values=(variant, note, pack))
        pdks = sorted({p for b in self.about.get('blocks') or [] for p in b.get('pdks') or []})
        self.entries['pdk'].configure(values=pdks)
        if len(pdks) == 1:
            self.f['pdk'].set(pdks[0])
        if self.has_delivery:
            self.nb.add(self.pages['deliver'])
        else:
            self.f['tol_pct'].set('15')                # autosize has no option for it: its own tolerance
            self.entries['tol_pct'].state(['disabled'])
        if self.has_studio:
            self.x_bar.b['studio'].pack(side='left', padx=(0, 8))
        rows = self.t_struct.get_children()
        self.form_say('选一个结构，填好指标后新建' if rows else '没有装设计流程包 (<结构>.autodesign)，不能新建任务', bad=not rows)
        task, page = self.wanted
        self.wanted = (None, None)
        if task:
            self.open_task(task)
        if page and (page != 'deliver' or self.has_delivery):
            self.goto(page)

    def _structure_chosen(self, _e=None):
        s = self.t_struct.selection()
        self.structure = tuple(s[0].split('/', 1)) if s else None
        self.suggest_name()

    def form(self):
        family, variant = self.structure or ('', '')
        return M.check_form(dict({k: v.get() for k, v in self.f.items()}, family=family, variant=variant))

    def suggest_name(self):
        """A free name from the values of the form; a name the user typed stays."""
        if self.f['name'].get().strip() not in ('', self.suggested):
            return
        try:
            self.suggested = M.free_name(Path(self.f['parent'].get()).expanduser(), commands.name_of(self.form()))
        except (ValueError, OSError):
            return                                     # the form is not complete yet
        self.f['name'].set(self.suggested)

    def pick_parent(self):
        d = filedialog.askdirectory(parent=self.root, initialdir=self.f['parent'].get(), title='新任务放在哪个目录')
        if d:
            self.f['parent'].set(d)
            self.suggest_name()

    def create(self):
        if self.creating:
            return
        try:
            form = self.form()
            name = self.f['name'].get().strip()
            if not name or '/' in name:
                raise ValueError('请填任务名 (不含 /)')
            task = M.Task.new('task' if self.has_delivery else 'cell', Path(self.f['parent'].get()).expanduser() / name, form)
        except (ValueError, OSError) as exc:
            self.form_say(str(exc), bad=True)
            return
        self.creating = True
        self.enable(self.b_create, False)
        self.form_say('正在新建 %s…' % task.root)

        def work():
            for argv in commands.create(task, form):
                jobs.query(argv)

        def finish(message, bad=False):
            self.creating = False
            self.enable(self.b_create, True)
            self.suggest_name()
            self.form_say(message, bad)

        def done(_):
            finish('已新建 %s' % task.root)
            self.open_task(task.root)
        self.background(work, done, lambda e: finish('没有建成：%s' % e, bad=True))

    def show_recent(self):
        self.t_recent.delete(*self.t_recent.get_children())
        for path in M.recent():
            try:
                st = M.Task.open(path).status()
            except ValueError:
                continue
            self.t_recent.insert('', 'end', iid=path, text='/'.join(Path(path).parts[-2:]), values=(M.short_state(st),))

    def open_recent(self):
        s = self.t_recent.selection()
        if s:
            self.open_task(s[0])
        else:
            self.open_msg.configure(text='先在上面选一个任务', foreground=fw.WARN)

    def pick_task(self):
        start = self.task.root.parent if self.task else self.f['parent'].get()
        d = filedialog.askdirectory(parent=self.root, initialdir=str(start), title='选择任务目录')
        if d:
            self.open_task(d)

    def open_task(self, path):
        try:
            task = M.Task.open(path)
        except ValueError as exc:
            self.open_msg.configure(text=str(exc), foreground=fw.ERR)
            self.goto('task')
            return
        self.open_msg.configure(text=OPEN_HINT, foreground=fw.DIM)
        if self.task is None or self.task.root != task.root:     # opening the same task again keeps its started process
            self.job, self.old_run = None, None
        self.task, self.status, self.listing, self.seen = task, task.status(), None, None
        self.start_error, self.cancelling = '', False
        self.log.configure(state='normal')
        self.log.delete('1.0', 'end')
        self.follow = True
        self.log.configure(state='disabled')
        runs = sorted(task.logs.glob('*-run.log')) if task.logs.is_dir() else []
        self.follows = [Follow(task.work / 'progress.log')] + [Follow(p) for p in runs[-1:]]
        M.remember(task.root)
        self.show_recent()
        self.root.title('%s - VCO 自动设计' % task.root.name)
        self.load_listing()
        self.refresh()
        self.goto('run')

    def load_listing(self):
        """The flow table for the structure of the task: stages, skippable steps, strategy slots."""
        task, key = self.task, self.task.structure() or (None, None)
        key += ('full' if task.kind == 'task' else 'design',)
        if key in self.listings:
            self.use_listing(self.listings[key])
            return

        def done(doc):
            self.listings[key] = doc
            if self.task is task:
                self.use_listing(doc)
                self.refresh()
        self.background(lambda: jobs.query(commands.steps(*key)), done, lambda e: self.say('读不到步骤表：%s' % e))

    # ------------------------------------------------------------------------------------------ 运行
    def _run_page(self, p):
        p.columnconfigure(0, weight=1)
        p.rowconfigure(2, weight=3)
        p.rowconfigure(3, weight=1)
        bar = ttk.Frame(p)
        bar.grid(row=0, column=0, columnspan=2, sticky='ew')
        self.b_start = ttk.Button(bar, text='开始运行', style='Primary.TButton', command=self.start)
        self.b_start.pack(side='left')
        self.b_cancel = ttk.Button(bar, text='取消运行', style='Danger.TButton', command=self.cancel)
        self.b_cancel.pack(side='left', padx=(8, 20))
        ttk.Label(bar, text='停在').pack(side='left', padx=(0, 6))
        self.c_until = ttk.Combobox(bar, textvariable=self.until, width=34, state='readonly', height=16)
        self.c_until.pack(side='left')
        self.count = ttk.Label(bar, style='Dim.TLabel')
        self.count.pack(side='right')
        now = ttk.Frame(p)
        now.grid(row=1, column=0, columnspan=2, sticky='ew', pady=8)
        self.progress = ttk.Progressbar(now, maximum=1.0, length=220)
        self.progress.pack(side='left', padx=(0, 12))
        self.now = ttk.Label(now, text='先新建或打开一个任务', wraplength=900, justify='left')
        self.now.pack(side='left', fill='x', expand=True)
        self.t_steps = self.table(p, STEP_COLUMNS, 10, ('阶段 / 步骤', 210))
        self.t_steps.box.grid(row=2, column=0, sticky='nsew')
        side = self.group(p, '下次开始时的设置')
        side.grid(row=2, column=1, rowspan=2, sticky='nsew', padx=(12, 0))
        self.options = self.scrolled(side)
        self.log = tk.Text(p, height=6, wrap='word', font=self.root.fw_fonts['mono'], state='disabled', padx=8, pady=6)
        self.log.grid(row=3, column=0, sticky='nsew', pady=(10, 0))
        self.follow = True                                # the log shows its end until a reader scrolls up
        for event in ('<MouseWheel>', '<Button-4>', '<Button-5>', '<KeyRelease>', '<ButtonRelease-1>'):
            self.log.bind(event, lambda _e: self.log.after_idle(self.look_at_log), add='+')
        self.log.bind('<Configure>', lambda _e: self.follow and self.log.see('end'), add='+')

    def say(self, text):
        if not text:
            return
        self.log.configure(state='normal')
        self.log.insert('end', text if text.endswith('\n') else text + '\n')
        extra = int(self.log.index('end-1c').split('.')[0]) - LOG_LINES
        if extra > 0:
            self.log.delete('1.0', '%d.0' % (extra + 1))
        self.log.configure(state='disabled')
        if self.follow:
            self.log.see('end')

    def look_at_log(self):
        self.follow = self.log.yview()[1] >= 0.999

    def use_listing(self, doc):
        """The choices of the run page from the flow table; the current values are those of the design state."""
        self.listing, self.seen = doc, None
        self.words.add(M.names(doc, uilang.language('autodesign')))
        self.base = self.kept_settings()
        for w in self.options.winfo_children():
            w.destroy()
        ttk.Label(self.options, text='跳过的步骤', style='Section.TLabel').grid(row=0, column=0, columnspan=2, sticky='w', pady=(0, 2))
        self.skip_vars, steps = {}, M.skippable(doc)
        half = (len(steps) + 1) // 2
        for i, (sid, label) in enumerate(steps):
            self.skip_vars[sid] = v = tk.BooleanVar(value=sid in self.base[0])
            ttk.Checkbutton(self.options, text=label, variable=v, style='Panel.TCheckbutton').grid(
                row=1 + i % half, column=i // half, sticky='w', padx=(0, 14))
        slots, self.use_vars = M.slots(doc), {}
        if slots:
            ttk.Label(self.options, text='策略', style='Section.TLabel').grid(row=half + 1, column=0, columnspan=2, sticky='w', pady=(10, 2))
        for i, (slot, s) in enumerate(slots.items()):
            default = self.words(DEFAULT) if slot in self.base[1] else '%s (%s)' % (self.words(DEFAULT), s['name'])
            self.use_vars[slot] = v = tk.StringVar(value=self.base[1].get(slot) or default)
            ttk.Label(self.options, text=SLOT_ZH.get(slot, slot), style='Panel.TLabel').grid(row=half + 2 + i, column=0, sticky='w', pady=2)
            ttk.Combobox(self.options, textvariable=v, values=[default] + s['registered'], width=24, state='readonly').grid(
                row=half + 2 + i, column=1, sticky='w', pady=2)
        labels = {x['step']: self.words(x['label']['zh']) for x in doc.get('steps') or []}
        rows = [(None, self.words('不停，做到最后'))] + [(s, '%s (%s)' % (labels[s], s)) for s in doc.get('order') or [] if s in labels]
        if self.task.kind == 'task' and UNTIL_DESIGN in labels:
            rows.insert(0, (UNTIL_DESIGN, self.words('设计做完，不进入交付')))
        self.until_ids = [r[0] for r in rows]
        self.c_until.configure(values=[r[1] for r in rows])
        self.c_until.current(0)

    def kept_settings(self):
        """(skip, use) the design state has, as the last status says."""
        flow = self.status.flow if self.status else {}
        return tuple(flow.get('skip') or ()), dict(flow.get('use') or {})

    def chosen_settings(self):
        """(skip, use) as chosen; a slot at the structure's default is left out."""
        use = {k: v.get() for k, v in self.use_vars.items() if not v.get().startswith(self.words(DEFAULT))}
        return [k for k, v in self.skip_vars.items() if v.get()], use

    def waiting_for_run(self):
        """A run was started and its status file is not there yet."""
        return self.job is not None and (self.status.run_id if self.status else None) == self.old_run

    @property
    def running(self):
        return bool(self.job is not None and self.job.poll() is None or self.status and self.status.live)

    def position(self):
        """(next step, the flow is done) of the design state."""
        doc = M.read(self.task.state_file) or {}
        return doc.get('next'), bool(doc.get('done'))

    def first_cell_run(self):
        return self.task.kind == 'cell' and not self.task.state_file.is_file()

    def start(self, until=''):
        """Start or continue the task. ``until``: a step id, None for no stop, '' for the choice of the page."""
        if not self.task or self.listing is None or self.running or self.position()[1]:
            return
        if until == '':
            i = self.c_until.current()
            until = self.until_ids[i] if 0 <= i < len(self.until_ids) and not self.first_cell_run() else None
        nxt = self.position()[0]
        if until and M.passed(until, nxt, self.listing):
            self.start_error = '「%s」已经做过，下一步是「%s」；请把“停在”改到后面的步骤，或者到「交付」页继续' % (
                self.step_label(until), self.step_label(nxt))
            self.refresh()
            return
        self.old_run, self.start_error, self.cancelling = self.status.run_id if self.status else None, '', False
        try:
            jobs.clear_cancel(self.task.status_dirs)
            self.job = jobs.Job(commands.start(self.task, until, *self.chosen_settings(), *self.base), self.task.logs, 'run')
        except OSError as exc:
            self.start_error = '启动失败：%s' % exc
        else:
            self.follows = self.follows[:1] + [Follow(self.job.log)]
        self.refresh()

    def cancel(self):
        if not self.running:
            return
        self.cancelling, self.reminded = True, time.monotonic()
        try:
            if self.waiting_for_run():
                os.killpg(self.job.p.pid, signal.SIGTERM)          # no status file to answer yet
            else:
                jobs.request_cancel(self.status)
        except OSError as exc:
            self.cancelling, self.start_error = False, '取消没有送达：%s' % exc
        self.refresh()

    # ------------------------------------------------------------------------------------------ refresh
    def refresh(self):
        """Read the files of the task and show them; called every second and after every action."""
        if self.task is None:
            for b in [self.b_start, self.b_cancel, self.c_until] + list(self.r_bar.b.values()) + list(self.x_bar.b.values()):
                self.enable(b, False)
            for b in list(self.d_buttons.values()) + list(self.d_bar.b.values()):
                self.enable(b, False)
            return
        code = self.job.poll() if self.job is not None else None           # before the status: its last write comes first
        self.status = self.task.status() or self.status
        if code is not None:
            if self.waiting_for_run() and code:
                self.start_error = '启动已取消' if self.cancelling else '没有开始：%s' % (self.job.error() or '退出码 %d' % code)
            self.job = None
        running = self.running
        if not running and (self.cancelling or code is not None):
            self.cancelling = False
            self.settled()
        if self.cancelling and self.status and self.status.live and time.monotonic() - self.reminded > REMIND_S:
            self.reminded = time.monotonic()
            try:
                jobs.remind(self.status)
            except (OSError, KeyError, TypeError, ValueError):
                pass                                   # it ended in between
        for f in self.follows:
            self.say(f.text())
        state = 'starting' if self.waiting_for_run() else self.status.state() if self.status else 'none'
        self.show_chip(state, running)
        self.line.configure(text='%s    %s' % (self.task.root, self.task.spec_line()))
        self.show_run(state, running)
        self.show_deliver(running)
        mark = (state, self.status and (self.status.run_id, self.status.flow.get('steps_run')))
        if mark != self.seen:                          # results and files change when a step or a run ends
            self.seen = mark
            self.show_results()
            self.show_files()

    def show_chip(self, state, running):
        if self.start_error and not running:
            self.chip.show('error', '没有开始')
        elif state == 'done':
            good = self.status.flow.get('status') in (None, 'pass')
            self.chip.show('done' if good else 'warn', '完成' if self.status.finished else '已停下')
        else:
            look, word = {'none': ('idle', None), 'failed': ('error', None), 'cancelled': ('warn', '已取消'), 'lost': ('warn', '已中断'),
                          'silent': ('warn', '没有回应'), 'waiting_lock': ('running', '等槽位'), 'starting': ('running', '正在启动')}.get(
                              state, ('running', None))
            self.chip.show(look, word)

    def settled(self):
        """A run ended: the design state now has the chosen skip list and strategies."""
        self.base = self.kept_settings()
        if self.task.structure() and not M.slots(self.listing or {}):
            self.load_listing()                        # the flow chose the structure in this run
        self.show_recent()

    def show_run(self, state, running):
        st, (nxt, done) = self.status, self.position()
        if self.start_error and not running:
            text, color = self.start_error, fw.ERR
        elif self.cancelling and running:
            text, color = '正在取消：等正在跑的求解器停下…', fw.WARN
        elif state == 'starting':
            text, color = '正在启动…', fw.TEXT
        elif st:
            text, color = st.headline(), {'failed': fw.ERR, 'silent': fw.WARN, 'lost': fw.WARN, 'cancelled': fw.WARN}.get(state, fw.TEXT)
        else:
            text, color = '还没有运行；检查右边的设置，然后开始', fw.TEXT
        self.now.configure(text=text, foreground=color)
        self.b_start.configure(text='继续运行' if st or (nxt or 'spec') != 'spec' else '开始运行')
        self.enable(self.b_start, self.listing is not None and not running and not done)
        self.enable(self.b_cancel, running and not self.cancelling)
        for w in self.options.winfo_children():
            if not isinstance(w, ttk.Label):
                self.enable(w, not running and not done)
        self.enable(self.c_until, not running and not done and not self.first_cell_run())
        self.progress.configure(value=st.doc.get('progress') or 0 if st else 0)
        self.count.configure(text='%d 步 · %d 个求解进程' % (st.flow.get('steps_run') or 0, st.solver_processes()) if st else '')
        self.fill_steps(self.t_steps, self.stages())

    def stages(self):
        """The stages of the last run, or of the flow table before the first one."""
        return self.status.stages() if self.status and self.status.stages() else M.empty_stages(self.listing or {})

    def fill_steps(self, tree, stages, flat=False):
        """The stages with their steps (``flat``: the steps only). Rows are updated in place, so the open stages and the
        scroll position stay."""
        want = [s['id'] for s in stages] if not flat else ['%s.%s' % (s['id'], x['id']) for s in stages for x in s.get('steps') or []]
        new = list(tree.get_children()) != want
        if new:
            tree.delete(*tree.get_children())
        for s in stages:
            if not flat:
                state = M.stage_state(s)
                self.put(tree, '', s['id'], s.get('label') or s['id'], (M.STEP_ZH.get(state, state),) + ('',) * 5, state)
            for x in s.get('steps') or []:
                values = (M.STEP_ZH.get(x.get('state'), x.get('state')), M.step_verdict(x), x.get('candidate') or '',
                          x.get('round') or '', x.get('runs') or '', '' if x.get('solver_processes') is None else x['solver_processes'])
                iid = '%s.%s' % (s['id'], x['id'])
                self.put(tree, '' if flat else s['id'], iid, x.get('label') or x['id'], values, x.get('state'))
                if new and x.get('state') == 'running':
                    tree.after_idle(tree.see, iid)

    def put(self, tree, parent, iid, text, values, state):
        tags = {'running': ('now',), 'failed': (M.BAD,), 'cancelled': (M.WARN,), 'pending': ('dim',), 'skipped': ('dim',)}.get(state, ())
        values = tuple(map(str, values))
        if not tree.exists(iid):
            tree.insert(parent, 'end', iid=iid, text=text, values=values, tags=tags, open=state != 'pending')
            return
        old = tuple(tree.item(iid, 'tags') or ())
        if tuple(map(str, tree.item(iid, 'values') or ())) != tuple(map(self.words, values)) or old != tags \
                or tree.item(iid, 'text') != self.words(text):
            tree.item(iid, text=text, values=values, tags=tags)
            if tags == ('now',) and old != tags:
                tree.item(iid, open=True)              # a stage that starts opens once
                tree.see(iid)

    # ------------------------------------------------------------------------------------------ 结果
    def _results_page(self, p):
        p.columnconfigure(0, weight=1)
        p.rowconfigure(4, weight=1)
        self.r_state = ttk.Label(p, text='还没有结果', style='Title.TLabel')
        self.r_state.grid(row=0, column=0, sticky='w')
        self.r_why = ttk.Label(p, style='Dim.TLabel', wraplength=1240, justify='left')
        self.r_why.grid(row=1, column=0, sticky='w', pady=(2, 8))
        self.t_metrics = self.table(p, (('value', '数值', 160), ('need', '要求', 420)), 7, ('指标', 300))
        self.t_metrics.box.grid(row=2, column=0, sticky='ew')
        self.r_note = ttk.Label(p, style='Dim.TLabel', wraplength=1240, justify='left')
        self.r_note.grid(row=3, column=0, sticky='w', pady=(6, 10))
        self.t_records = self.table(p, (('state', '状态', 80), ('verdict', '判定', 210), ('tag', '候选', 130), ('solver', '求解进程', 80),
                                        ('time', '用时', 100), ('why', '说明', 360)), 5, ('每步记录', 200))
        self.t_records.box.grid(row=4, column=0, sticky='nsew')
        self.t_records.bind('<Double-1>', lambda _e: self.open_record())
        self.r_bar = self.buttons(p, (('evidence', '打开证据目录', None, lambda: self.open_path(self.task.work / 'evidence')),
                                      ('record', '打开选中步骤的记录', None, self.open_record),
                                      ('design', '打开设计目录', None, lambda: self.open_path(self.task.generated()))))
        self.r_bar.grid(row=5, column=0, sticky='w', pady=(10, 0))
        self.r_msg = ttk.Label(p, style='Dim.TLabel')
        self.r_msg.grid(row=6, column=0, sticky='w', pady=(4, 0))

    def show_results(self):
        t = self.task
        rec = M.read(t.record_file)
        head, why = M.reason(rec, self.status, M.read(t.work / 'diagnosis.json'))
        self.r_state.configure(text='最终状态：' + head if rec else head)
        self.r_why.configure(text='\n'.join(why) if why or rec else '设计做完后，这里显示指标；每步记录会随运行更新')
        rows, note = M.results(rec) if rec else ([], '')
        self.t_metrics.delete(*self.t_metrics.get_children())
        for name, value, need, tag in rows:
            self.t_metrics.insert('', 'end', text=name, values=(value, need), tags=(tag,) if tag else ())
        self.r_note.configure(text=note)
        self.records, iid = {}, None
        self.t_records.delete(*self.t_records.get_children())
        for r in M.step_records(t.design):
            old = r['superseded']
            iid = self.t_records.insert(
                '', 'end', text='%03d  %s' % (r['n'] or 0, self.step_label(r['step'])),
                tags=('dim',) if old else (M.BAD,) if r['status'] in ('failed', 'blocked') else (),
                values=('已被重做' if old else RECORD_ZH.get(r['status'], r['status'] or ''), M.step_verdict(r), r['tag'] or '',
                        '' if r['solver'] is None else r['solver'], M.duration(r['seconds']), r['why']))
            self.records[iid] = r['folder']
        if iid:
            self.t_records.see(iid)
        self.enable(self.r_bar.b['evidence'], (t.work / 'evidence').is_dir())
        self.enable(self.r_bar.b['record'], bool(self.records))
        self.enable(self.r_bar.b['design'], t.generated() is not None)

    def step_label(self, step):
        return next((x['label']['zh'] for x in (self.listing or {}).get('steps') or [] if x['step'] == step), step)

    def open_record(self):
        s = self.t_records.selection()
        if s:
            self.open_path(self.records[s[0]])
        else:
            self.tell('先在表里选一个步骤')

    # ------------------------------------------------------------------------------------------ 交付
    def _deliver_page(self, p):
        p.columnconfigure(0, weight=1)
        p.rowconfigure(2, weight=1)
        box = ttk.Frame(p)
        box.grid(row=0, column=0, sticky='ew')
        self.d_buttons, self.d_state = {}, {}
        for i, (key, until) in enumerate(commands.DELIVERY):
            self.d_buttons[key] = b = ttk.Button(box, text=DELIVERY_ZH[key][0], width=max(14, len(self.words(DELIVERY_ZH[key][0]))), command=lambda u=until: self.start(u))
            b.grid(row=i, column=0, sticky='w', pady=3)
            ttk.Label(box, text=DELIVERY_ZH[key][1], style='Dim.TLabel').grid(row=i, column=1, sticky='w', padx=12)
            self.d_state[key] = ttk.Label(box)
            self.d_state[key].grid(row=i, column=2, sticky='w', padx=12)
        self.d_now = ttk.Label(p, wraplength=1240, justify='left')
        self.d_now.grid(row=1, column=0, sticky='w', pady=8)
        self.t_deliver = self.table(p, STEP_COLUMNS, 9, ('步骤', 210))
        self.t_deliver.box.grid(row=2, column=0, sticky='nsew')
        self.d_pack = ttk.Label(p, style='Dim.TLabel', wraplength=1240, justify='left')
        self.d_pack.grid(row=3, column=0, sticky='w', pady=(8, 0))
        self.d_bar = self.buttons(p, (('cancel', '取消运行', 'Danger.TButton', self.cancel),
                                      ('open', '打开交付目录', None, lambda: self.open_path(self.task.root / 'delivery')),
                                      ('ui', '在验收界面里打开', None, self.open_delivery_ui)))
        self.d_bar.grid(row=4, column=0, sticky='w', pady=(8, 0))
        self.d_msg = ttk.Label(p, style='Dim.TLabel')
        self.d_msg.grid(row=5, column=0, sticky='w', pady=(4, 0))

    def show_deliver(self, running):
        stages = [s for s in self.stages() if s['id'] == 'deliver']
        steps = {x['id']: x for s in stages for x in s.get('steps') or []}
        (nxt, done), able = self.position(), self.task.kind == 'task' and self.listing is not None
        ready = able and (nxt in steps or nxt == 'learn')
        for key, until in commands.DELIVERY:
            x = steps.get(until) or {}
            word = M.STEP_ZH.get(x.get('state'), '')
            self.d_state[key].configure(text='，'.join(t for t in (word, M.step_verdict(x)) if t))
            self.enable(self.d_buttons[key], ready and not running and not done and not M.passed(until, nxt, self.listing))
        if self.start_error and not running:
            text, color = self.start_error, fw.ERR
        elif self.task.kind != 'task':
            text, color = '这个目录是 autosize 的输出，没有任务文件，不能走交付链；要交付请新建任务', fw.DIM
        elif running or ready:
            text, color = self.now.cget('text'), fw.TEXT
        elif done:
            text, color = '流程已经走完', fw.TEXT
        else:
            text, color = '设计还没有做完，先到「运行」页做完设计', fw.DIM
        self.d_now.configure(text=text, foreground=color)
        self.fill_steps(self.t_deliver, stages, flat=True)
        folder, lines = M.delivery(self.task)
        self.d_pack.configure(text='\n'.join(['交付包：%s' % folder] + lines[:6]) if folder else '还没有交付包')
        self.enable(self.d_bar.b['cancel'], running and not self.cancelling)
        self.enable(self.d_bar.b['open'], folder is not None)
        self.enable(self.d_bar.b['ui'], folder is not None and site.tool_path('delivery_ui') is not None)

    def open_delivery_ui(self):
        self.launch(commands.open_delivery(self.task), 'delivery-ui', '正在验收界面里打开交付包')

    # ------------------------------------------------------------------------------------------ 文件与串联
    def _files_page(self, p):
        p.columnconfigure(0, weight=1)
        p.rowconfigure(1, weight=1)
        ttk.Label(p, text='本工具读写的主要文件；交给下一个工具时，把对应的路径给它；这里不会自动启动别的工具',
                  style='Dim.TLabel').grid(row=0, column=0, sticky='w', pady=(0, 8))
        self.t_files = self.table(p, (('what', '内容', 230), ('who', '来自 / 交给', 170), ('there', '现在', 70), ('path', '路径', 560)),
                                  9, ('读写', 60))
        self.t_files.box.grid(row=1, column=0, sticky='nsew')
        self.x_bar = self.buttons(p, (('design', '复制设计目录路径', 'Primary.TButton', self.copy_design),
                                      ('copy', '复制选中的路径', None, self.copy_file), ('open', '打开选中的位置', None, self.open_file),
                                      ('studio', '用 Design Studio 打开该设计', None, self.open_studio)))
        self.x_bar.grid(row=2, column=0, sticky='w', pady=(10, 0))
        self.x_msg = ttk.Label(p, style='Dim.TLabel', wraplength=1240, justify='left')
        self.x_msg.grid(row=3, column=0, sticky='w', pady=(6, 0))
        self.x_bar.b['studio'].pack_forget()           # until describe says that Design Studio is installed

    def show_files(self):
        self.t_files.delete(*self.t_files.get_children())
        for way, what, who, path, there in M.exchange(self.about, self.task):
            self.t_files.insert('', 'end', text=way, values=(what, who, '已有' if there else '还没有', path), tags=() if there else ('dim',))
        ready = self.task.generated() is not None
        self.enable(self.x_bar.b['design'], ready)
        self.enable(self.x_bar.b['studio'], self.task.project() is not None)
        for key in ('copy', 'open'):
            self.enable(self.x_bar.b[key], True)
        self.x_msg.configure(text='' if ready else '设计做完后才有设计目录')

    def tell(self, text):
        for label in (self.r_msg, self.d_msg, self.x_msg):
            label.configure(text=text)

    def copy(self, text, what='路径'):
        self.root.clipboard_clear()
        self.root.clipboard_append(str(text))
        self.tell('已复制%s：%s' % (what, text))

    def copy_design(self):
        self.copy(self.task.generated(), '设计目录路径')

    def file_path(self):
        s = self.t_files.selection()
        if not s:
            self.tell('先在表里选一行')
            return None
        return Path(str(self.t_files.item(s[0], 'values')[3]))

    def copy_file(self):
        p = self.file_path()
        if p:
            self.copy(p)

    def open_file(self):
        p = self.file_path()
        if p:
            self.open_path(p if p.is_dir() else p.parent)

    def open_studio(self):
        self.launch(commands.open_studio(self.task.project()), 'design-studio', '正在打开 Design Studio，之后的操作在它的窗口里进行')

    def launch(self, argv, name, text):
        """Start the window of another tool; a failure of the first seconds is shown."""
        try:
            job = jobs.Job(argv, self.task.logs, name)
        except OSError as exc:
            self.tell('启动失败：%s' % exc)
            return
        self.tell(text)

        def check(left):
            rc = job.poll()
            if rc:
                self.tell('没有打开：%s' % (job.error() or '退出码 %d' % rc))
            elif rc is None and left:
                self.root.after(500, check, left - 1)
        self.root.after(500, check, 20)

    def open_path(self, path):
        """The folder in the file manager; without one its path goes to the clipboard."""
        if path is None or not Path(path).exists():
            self.tell('还没有这个目录：%s' % (path or ''))
            return
        opener = shutil.which('xdg-open')
        if opener is None:
            self.copy(path, '路径 (没有可用的文件管理器)')
            return
        p = subprocess.Popen([opener, str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
        self.tell('正在打开 %s' % path)
        self.root.after(1500, lambda: p.poll() and self.copy(path, '路径 (没有可用的文件管理器)'))

    # ------------------------------------------------------------------------------------------ close
    def close(self):
        if self.running and not confirm(self.root, '任务还在运行', '关闭窗口不会停止任务，重新打开这个任务就能接上进度；\n'
                                        '要停止任务，请先点「取消运行」', '关闭窗口，任务继续', '不关闭'):
            return
        self.root.after_cancel(self.after)
        self.root.destroy()
