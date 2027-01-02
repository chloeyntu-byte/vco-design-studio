"""What the files of a task say, for the pages of the window (no Tk, no commands): which task a directory holds, the state
of its run (``status.json``, vco.tool.status.v1), the numbers of the finished design (``autosize.json``), the step
records, the delivery package and the files other tools exchange with it.

Nothing here parses a log. A file that is missing or half written reads as absent.
"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

STALE_S = 30.0                     # tool contract v1.1: no heartbeat for longer than this = lost contact
LIVE = ('starting', 'queued', 'running', 'waiting_lock', 'paused')
REQUEST = 'autodesign-ui.json'     # the values of a new cell task (kind cell), kept until its first run
REQUEST_SCHEMA = 'vco.autodesign.request.v1'

STATE_ZH = {'none': '还没有运行', 'starting': '正在启动', 'queued': '排队中', 'running': '运行中', 'waiting_lock': '等待仿真槽位',
            'paused': '已暂停', 'silent': '进程还在，但状态文件超过 30 秒没有更新', 'lost': '运行中断：进程已经不在',
            'done': '已停下', 'failed': '失败', 'cancelled': '已取消'}
STEP_ZH = {'pending': '未开始', 'running': '运行中', 'done': '完成', 'skipped': '已跳过', 'failed': '失败', 'cancelled': '已取消',
           'cached': '沿用'}
VERDICT_ZH = {
    'ok': '正常', 'tight': '指标偏紧', 'unrealistic': '指标不现实', 'given': '按给定结构', 'ranked': '按查表排名', 'legal': '起点合法',
    'meets': '满足', 'short': '不足', 'error': '出错', 'skipped': '已跳过', 'margin_ok': '起振裕量够', 'margin_low': '起振裕量低',
    'no_scan': '没有扫描结果', 'infeasible': '指标不可行', 'oscillating': '起振', 'no_start': '不起振', 'pass': '通过',
    'constraint_fail': '有约束没满足', 'failed': '失败', 'table': '已生成逐码偏置', 'none': '不需要', 'unchecked': '没有检查',
    'band_short': '频带不够', 'gain_short': '增益不够', 'band_gain_short': '频带和增益都不够', 'redesign': '提高目标后重做',
    'budget_stopped': '用完预算', 'round_degenerate': '这一轮无效', 'tr_unreachable': '调谐范围达不到', 'missing': '缺失', 'agree': '多起点一致', 'main_kept': '保留原设计', 'alternative_adopted': '改用另一个起点',
    'adopted': '采用', 'not_adopted': '不采用', 'not_applicable': '不适用', 'chosen': '已选定', 'next_candidate': '换下一个候选',
    'design_invalid': '设计不合法', 'infrastructure_error': '运行环境出错', 'planned': '已列计划', 'applied': '已写入',
    'covers': '覆盖指标', 'gaps': '有缺口', 'incomplete': '不完整', 'blocked': '无法继续', 'lut_ok': '码表满足指标',
    'lut_infeasible': '没有满足指标的码表', 'missing_codes': '缺码', 'within_tolerance': '在容差内', 'outside_tolerance': '超出容差',
    'frozen': '已冻结', 'qualified_tt_nominal': 'TT 已合格', 'provisional': '暂定', 'not_frozen': '没有冻结', 'verified': '已核对', 'prepared': '已建好',
    'consistent': '一致', 'deviations': '有偏差', 'fail': '不通过', 'todo': '待做', 'complete': '齐全', 'partial': '有缺项'}
CHECK_ZH = {'center': '中心频率', 'tr': '调谐范围', 'power': '中心功耗', 'gain': '起振增益', 'pvt_band': 'PVT 频带'}
GOOD, BAD, WARN, NOTE = 'good', 'bad', 'warn', ''


def read(path):
    """A JSON object, or None when the file is missing, half written or something else."""
    try:
        doc = json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return doc if isinstance(doc, dict) else None


def get(doc, *keys):
    """doc[k1][k2]..., None when a level is missing."""
    for k in keys:
        doc = doc.get(k) if isinstance(doc, dict) else None
    return doc


# ---------------------------------------------------------------------------------------------- new task
def check_form(form):
    """The typed values of the form as numbers; ValueError names the field in the words of the window."""
    out = {k: str(form.get(k) or '').strip() for k in ('family', 'variant', 'pdk')}
    for k, what in (('family', '结构'), ('pdk', 'PDK')):
        if not out[k]:
            raise ValueError('请选择%s' % what)
    for k, what, top in (('f0_ghz', '中心频率', 1000.0), ('power_mw', '功耗上限', 10000.0), ('tr_pct', '调谐范围', 200.0),
                         ('tol_pct', '中心容差', 100.0)):
        try:
            v = float(str(form.get(k)).strip())
        except ValueError:
            raise ValueError('%s要填数字' % what) from None
        if not 0 < v < top:
            raise ValueError('%s要在 0 到 %g 之间' % (what, top))
        out[k] = v
    return out


def free_name(parent, name):
    """``name``, or name-2, name-3 ... when that directory exists."""
    n, out = 1, name
    while (Path(parent) / out).exists():
        n += 1
        out = '%s-%d' % (name, n)
    return out


# ---------------------------------------------------------------------------------------------- task
class Task:
    """A task directory. ``root``: what the user opens; ``design``: the directory of the design state; ``output``: the
    directory autosize wrote (kind cell), else the task directory."""

    def __init__(self, kind, root, output=None):
        self.kind, self.root = kind, Path(root)
        self.output = Path(output) if output else self.root
        self.design = self.output / 'design'
        self.state_file = self.design / 'state.json'
        self.work = self.design / 'work' if kind == 'task' else self.output
        self.record_file = self.work / 'autosize.json'
        self.logs, self.spec = self.root / 'logs', self.root / 'spec.json'

    @property
    def request(self):
        return get(read(self.root / REQUEST), 'form') or {}

    @classmethod
    def open(cls, path):
        """The task a path belongs to: a task directory, its ``design`` folder, the output of autosize, or a file in one of
        them (the freeze record, the delivery)."""
        p = Path(path).expanduser().resolve()
        if p.is_file():
            p = next((d for d in list(p.parents)[:4] if (d / 'task.json').is_file()), p.parent)
        for d in (p, p.parent) if p.name in ('design', 'cell') else (p,):
            if str(get(read(d / 'task.json'), 'schema') or '').startswith('vco.task.'):
                return cls('task', d)
            if get(read(d / REQUEST), 'schema') == REQUEST_SCHEMA:
                return cls('cell', d, d / 'cell')
            if (d / 'design' / 'state.json').is_file() or (d / 'autosize.json').is_file():
                return cls('cell', d)
        raise ValueError('%s 不是自动设计的任务目录 (里面应有 task.json，或 autosize 写出的 design/state.json)' % p)

    @classmethod
    def new(cls, kind, root, form):
        """The directory of a new task with the file its first command reads. The directory must be empty or absent."""
        root = Path(root).expanduser().resolve()
        if root.exists() and (not root.is_dir() or any(root.iterdir())):
            raise ValueError('%s 已经存在而且不是空目录，请换一个名字' % root)
        root.mkdir(parents=True, exist_ok=True)
        if kind == 'task':
            from . import commands
            task = cls('task', root)
            _write(task.spec, commands.spec(form))
            return task
        _write(root / REQUEST, {'schema': REQUEST_SCHEMA, 'form': form})
        return cls('cell', root, root / 'cell')

    @property
    def status_dirs(self):
        return [self.root] if self.kind == 'task' else [self.output, self.design]

    def status(self):
        """The status of the latest run of this task (a cell has two places: autosize, then ``run --design``)."""
        found = [Status(p / 'status.json', d) for p in self.status_dirs for d in [read(p / 'status.json')]
                 if get(d, 'schema') == 'vco.tool.status.v1']
        return max(found, key=lambda s: s.doc.get('started') or '') if found else None

    def structure(self):
        """(family, variant) of the design state, else of the request; None before the flow chose one."""
        s = get(read(self.state_file), 'summary') or {}
        for row in (s.get('cell'), get(s, 'task', 'chosen'), s.get('task'), self.request if self.kind == 'cell' else None):
            if get(row, 'family'):
                return row['family'], row.get('variant')
        return None

    def candidate(self):
        """The frozen candidate directory, else None."""
        name = get(read(self.root / 'freeze.json'), 'candidate') if self.kind == 'task' else None
        row = next((r for r in get(read(self.root / 'task.json'), 'candidates') or [] if r.get('id') == name), None) if name else None
        d = self.root / str(row['directory']) if row and row.get('directory') else None
        return d if d is not None and d.is_dir() else None

    def generated(self):
        """The generated design directory other tools take (ds.generated): the frozen candidate, else the lowest-code
        directory of the chosen design; None before there is one."""
        d = self.candidate()
        if d is None:
            p = get(read(self.record_file), 'design_summary', 'generated_dir')
            d = Path(p) if p else None
        return d if d is not None and d.is_dir() else None

    def project(self):
        """The project file Design Studio opens; None before there is a design."""
        d, chosen = self.candidate(), self.design / 'chosen_project.json'
        if d is None and chosen.is_file():
            return chosen
        d = d or self.generated()
        return d / 'project.json' if d is not None and (d / 'project.json').is_file() else None

    def spec_line(self):
        """One line: what was asked for."""
        f = self.request if self.kind == 'cell' else None
        s = get(read(self.root / 'task.json'), 'spec') or {}
        if f:
            row = (f['pdk'], f['f0_ghz'], f['power_mw'], f['tr_pct'], f['tol_pct'])
        elif s:
            band = s.get('frequency_band_hz') or [None, None]
            f0 = s.get('center_hz') or (sum(band) / 2 if all(band) else None)
            row = (s.get('pdk'), (f0 or 0) / 1e9, s.get('power_max_mw'), s.get('tr_min_pct') or get(s, 'derived', 'tr_pct'),
                   100 * (s.get('center_tolerance') or 0.02))
        else:
            c = get(read(self.record_file), 'cell') or get(read(self.state_file), 'summary', 'cell') or {}
            if not c.get('f0_hz'):
                return ''
            row = (c.get('pdk'), c['f0_hz'] / 1e9, c.get('p_cap_mw'), 100 * (c.get('tr_min_spec') or c.get('tr_min') or 0),
                   100 * c.get('f_tol', 0.15))
        name = self.structure()
        return '%s · %s · %g GHz ± %g %% · ≤ %g mW · 调谐 ≥ %g %%' % (
            '/'.join(x for x in name if x) if name else '结构待选', row[0], row[1], row[4], row[2] or 0, row[3] or 0)


def _write(path, doc):
    from ...kernel.common import write_json
    write_json(path, doc)


# ---------------------------------------------------------------------------------------------- status.json
def _pid_runs(pid):
    """Is ``pid`` a command of this program? (A number can be reused by another process.)"""
    try:
        os.kill(int(pid), 0)
    except PermissionError:
        return True
    except (OSError, TypeError, ValueError):
        return False
    try:
        line = Path('/proc/%d/cmdline' % int(pid)).read_bytes().replace(b'\0', b' ')
    except OSError:
        return True                    # no /proc: the signal said it is there
    return not line or any(x in line for x in (b'vco_studio', b'run_autodesign', b'run.py', b'python'))


class Status:
    def __init__(self, path, doc, now=None, alive=_pid_runs):
        self.path, self.doc = Path(path), doc
        self._now, self._alive = now, alive

    @property
    def run_id(self):
        return self.doc.get('run_id')

    def age(self):
        """Seconds since the last heartbeat."""
        try:
            at = dt.datetime.fromisoformat(self.doc['heartbeat'])
        except (KeyError, TypeError, ValueError):
            return float('inf')
        now = self._now or dt.datetime.now(dt.timezone.utc)
        return (now - (at if at.tzinfo else at.astimezone())).total_seconds()

    def state(self):
        """The state of the file, or for a live one: ``lost`` when its process is gone, ``silent`` when the process is
        there and the heartbeat is old."""
        s = self.doc.get('state')
        if s not in LIVE:
            return s or 'none'
        if not self._alive(self.doc.get('pid')):
            return 'lost'
        return s if self.age() <= STALE_S else 'silent'

    @property
    def live(self):
        return self.state() in LIVE + ('silent',)

    @property
    def flow(self):
        return self.doc.get('flow') or {}

    @property
    def finished(self):
        """The whole flow is done, not only this run of it."""
        return bool(self.flow.get('done'))

    def stages(self):
        return [s for s in self.doc.get('stages') or [] if isinstance(s, dict)]

    def steps(self):
        return {x['id']: x for s in self.stages() for x in s.get('steps') or []}

    def solver_processes(self):
        return sum(int(x.get('solver_processes') or 0) for x in self.steps().values())

    def label(self, step):
        return (self.steps().get(step) or {}).get('label') or step or ''

    def headline(self):
        """One line on the run, from the file."""
        s, cur, f = self.state(), self.doc.get('current') or {}, self.flow
        if s in LIVE + ('silent',):
            what = '「%s」' % self.label(cur.get('step')) if cur.get('step') else ''
            if cur.get('candidate'):
                what += '，候选 %s' % cur['candidate']
            if cur.get('round'):
                what += '，第 %d 轮' % cur['round']
            return STATE_ZH[s] + ('：' + what if what else '')
        if s == 'done' and self.finished:
            return '流程走完，最终状态：%s' % verdict(f.get('status'))
        if s == 'done' and f.get('next'):
            return '已停在「%s」之前%s' % (self.label(f['next']), '，设计%s' % verdict(f['status']) if f.get('status') else '')
        if s in ('cancelled', 'lost') and f.get('next'):
            return '%s，可以从「%s」继续' % (STATE_ZH[s], self.label(f['next']))
        if s == 'failed':
            return '失败：%s' % (self.doc.get('error') or self.doc.get('message') or '')
        return STATE_ZH.get(s, s)


def short_state(status):
    """One word on a run for a list."""
    if status is None:
        return '未运行'
    s = status.state()
    return {'silent': '没有回应', 'lost': '已中断', 'done': '完成' if status.finished else '已停下'}.get(s, STATE_ZH.get(s, s))


def verdict(word):
    """The verdict in Chinese with the word of the file."""
    if not word:
        return ''
    return '%s (%s)' % (VERDICT_ZH[word], word) if word in VERDICT_ZH else str(word)


def step_verdict(row):
    """The verdict of a step (status file or step record); none for one that was interrupted, whose word says nothing."""
    return '' if row.get('state') == 'cancelled' or row.get('status') == 'interrupted' else verdict(row.get('verdict'))


def stage_state(stage):
    """The state of a stage; the file calls a stage failed whose step was cancelled."""
    s = stage.get('state')
    return 'cancelled' if s == 'failed' and any(x.get('state') == 'cancelled' for x in stage.get('steps') or []) else s


def structures(packs, language='zh'):
    """The structures the flow can design, from ``pack list``: (family, variant, name, note, pack id and version) of every
    recipe of the installed ``<family>.autodesign`` packs whose variant the schematic pack has."""
    rows = [r for r in packs.get('packs') or [] if not r.get('errors')]
    base = {r['family']: r for r in rows if r.get('kind') == 'schematic'}
    out = []
    for r in rows:
        if r.get('kind') != 'autodesign' or r['family'] not in base:
            continue
        b = base[r['family']]
        names = {v['id']: v.get('name') or {} for v in get(b, 'provides', 'variants') or []}
        for x in get(r, 'provides', 'recipes') or []:
            if x['variant'] in names:
                n = names[x['variant']]
                out.append((r['family'], x['variant'], b.get('name') or r['family'], n.get(language) or n.get('en') or '',
                            '%s %s' % (r['id'], r['version'])))
    return out


def names(listing, language):
    """{Chinese name: name in ``language``} of the stages and steps of ``step list``."""
    stages = listing.get('stages') or []
    steps = [x['label'] for s in stages for x in s['steps']] + [x['label'] for x in listing.get('steps') or []]
    return {x['zh']: x.get(language) or x['zh'] for x in [*stages, *steps] if x.get('zh')}


def empty_stages(listing):
    """``step list`` as the stages of a status file that nothing has run in yet."""
    return [{'id': s['id'], 'label': s['zh'], 'state': 'pending',
             'steps': [{'id': x['step'], 'label': x['label']['zh'], 'state': 'pending', 'runs': 0} for x in s['steps']]}
            for s in listing.get('stages') or []]


def passed(until, nxt, listing):
    """Is ``until`` behind the position ``nxt``, so that a run that should stop there would never meet it? The design steps
    loop (a later step sends the design back), the steps from the delivery stage on do not."""
    order = list(listing.get('order') or [])
    linear = [x['step'] for s in listing.get('stages') or [] if s['id'] in ('deliver', 'learn') for x in s['steps']]
    return bool(until in order and nxt in linear and order.index(until) < order.index(nxt))


def slots(listing):
    """{slot: {name, registered, steps}} of ``step list`` for one structure: every slot the installed flow has, in the
    order the steps use them."""
    out = {}
    for row in listing.get('steps') or []:
        for slot, s in (row.get('strategies') or {}).items():
            if s:
                x = out.setdefault(slot, {'name': s.get('name'), 'source': s.get('source'), 'registered': list(s.get('registered') or ()),
                                          'steps': []})
                x['steps'].append(row['label']['zh'])
    return out


def skippable(listing):
    return [(x['step'], x['label']['zh']) for x in listing.get('steps') or [] if x.get('skippable')]


# ---------------------------------------------------------------------------------------------- results
def _num(v, fmt, unit=''):
    return (fmt % v) + unit if isinstance(v, (int, float)) and not isinstance(v, bool) else '-'


def gain_reading(point, method=None):
    """How the H1 loop gain was read, in words (docs/RULES.md Startup gain); the texts of the record when unknown."""
    text = method or get(point, 'gain_method')
    source = get(point, 'gain_f_source') or ''
    where = '在 H1 条件的振荡频率上' if source == 'H1 HB' else '该条件不起振，在谐振腔谐振点上' if source.startswith('tank resonance') else \
        '该条件不起振，在 Z21 峰值处' if source.startswith('Z21 peak') else source
    how = '' if not text else 'Tank Scan Lab 扫描' if text.startswith('Tank Scan Lab') else \
        '两步法 (直流工作点 + AC)' if text.startswith('loopgain two-step') else text
    if not (how or where):
        return '记录里没有写取法'
    return '，'.join((where or '位置没写', how or '记录里没写测量方式'))


def results(rec):
    """(rows, note) of the finished cell design: rows are (name, value, required, tag)."""
    ev, cell, checks = rec.get('evaluation') or {}, rec.get('cell') or {}, get(rec, 'evaluation', 'checks') or {}
    pvt = rec.get('pvt') or {}
    final = pvt.get('final') or {}

    def tag(ok):
        return NOTE if ok is None else GOOD if ok else BAD
    spec_tr, aim_tr = cell.get('tr_min_spec') or cell.get('tr_min'), cell.get('tr_min')
    tr_need = '≥ %.4g %%' % (100 * spec_tr) if spec_tr else ''
    aim = '；TT 设计目标 %.4g %%' % (100 * aim_tr) if aim_tr and spec_tr and aim_tr > spec_tr else ''
    per = [v for v in (get(ev, 'gain', 'per_code') or {}).values() if isinstance(v, (int, float))]
    gain = min(per) if per else get(ev, 'gain', 'gm_loop')
    center = ev.get('center_hz')
    on = pvt.get('enabled') and final
    rows = [('中心频率', _num(center and center / 1e9, '%.3f', ' GHz'),
             '%g GHz ± %g %%' % (cell['f0_hz'] / 1e9, 100 * cell.get('f_tol', 0.15)) if cell.get('f0_hz') else '', tag(checks.get('center'))),
            ('调谐范围 (TT)', _num(ev.get('tr_pct'), '%.2f', ' %'), tr_need + aim, tag(checks.get('tr'))),
            ('调谐范围 (PVT 保证)', _num(final.get('tr_pct'), '%.2f', ' %'), tr_need, tag(final.get('band_ok'))),
            ('FoM (1 MHz，最差码)', _num(ev.get('fom_1m_worst'), '%.2f', ' dB'), '', NOTE),
            ('中心功耗', _num(ev.get('p_center_mw'), '%.3f', ' mW'), '≤ %g mW' % cell['p_cap_mw'] if cell.get('p_cap_mw') else '',
             tag(checks.get('power'))),
            ('最小增益 (TT，所有评估码)', _num(gain, '%.3f'),
             ('≥ %.4g%s' % (cell['gain_min'], ' (折算值，验收看 H1)' if on else '')) if cell.get('gain_min') else '',
             tag(ev.get('gain_tt_ok') if on else checks.get('gain'))),
            ('H1 增益 (SS，80 °C，VDD −5 %)', _num(final.get('gain_h1'), '%.3f'),
             '≥ %g' % pvt['gain_min_h1'] if pvt.get('gain_min_h1') else '', tag(final.get('gain_ok')))]
    note = ''
    if final.get('gain_h1') is not None:
        note = 'H1 增益的取法：' + gain_reading(get(pvt, 'final_points', 'H1') or {}, final.get('gain_h1_method'))
    elif pvt.get('enabled') is False:
        note = '这个设计没有做 PVT 设计点，所以没有 PVT 调谐范围和 H1 增益'
    return rows, note


def reason(rec, status=None, diagnosis=None):
    """(state line, reasons) of the design."""
    st = (rec or {}).get('status') or (status and status.flow.get('status'))
    lines = []
    if rec and st != 'pass':
        bad = [CHECK_ZH.get(k, k) for k, ok in (get(rec, 'evaluation', 'checks') or {}).items() if ok is False]
        if bad:
            lines.append('没满足：' + '，'.join(bad))
        text = (diagnosis or {}).get('summary')
        lines += [str(x) for x in (text if isinstance(text, list) else [text])[:3] if x]
    if status and status.state() == 'failed' and status.doc.get('error'):
        lines.append(str(status.doc['error']))
    return (verdict(st) if st else '还没有结果'), lines


def step_records(design):
    """The step records in order: dicts with n, step, status, verdict, seconds, solver, tag, folder, superseded."""
    out = []
    for p in sorted((Path(design) / 'steps').glob('*/step.json')):
        r = read(p)
        if r:
            out.append({'n': r.get('n'), 'step': r.get('step'), 'status': r.get('status'), 'verdict': r.get('verdict'),
                        'seconds': r.get('elapsed_s'), 'solver': r.get('solver_processes'), 'tag': get(r, 'context', 'tag'),
                        'why': get(r, 'error', 'message') or ', '.join(map(str, r.get('diagnosis') or ())),
                        'superseded': bool(r.get('superseded')), 'folder': p.parent})
    return out


def duration(s):
    if not isinstance(s, (int, float)):
        return ''
    s = int(round(s))
    return '%d 秒' % s if s < 60 else '%d 分 %02d 秒' % divmod(s, 60) if s < 3600 else '%d 小时 %02d 分' % (s // 3600, s % 3600 // 60)


def delivery(task):
    """(folder, lines) of the delivery package, (None, []) without one."""
    d = task.root / 'delivery'
    doc = read(d / 'delivery.json')
    if not doc:
        return None, []
    lines = ['资格：%s' % verdict(doc.get('qualification') or ('provisional' if doc.get('provisional') else 'frozen'))]
    band = doc.get('measured_frequency_range_hz')
    if band and all(isinstance(x, (int, float)) for x in band):
        lines.append('实测频率范围：%.3f – %.3f GHz' % (band[0] / 1e9, band[1] / 1e9))
    for m in doc.get('missing') or []:
        lines.append('缺 %s：%s' % (m.get('item'), m.get('reason')))
    return d, lines


# ---------------------------------------------------------------------------------------------- files to exchange
def exchange(about, task):
    """The rows of the chaining table (describe: consumes / produces) of the command this task runs, with the paths of
    this task: (direction, what, other tools, path, exists)."""
    row = get(about, 'commands', 'run' if task.kind == 'task' else 'autosize') or {}
    where = {'T': task.root, 'O': task.output}
    out = []
    if task.kind == 'task':
        out.append(('读', '任务 (vco.task.v2)', 'ds', task.root / 'task.json'))
    for x in row.get('produces') or []:
        name = x['path'].split(' (')[0]
        head, _, rest = name.partition('/')
        if head in where:
            out.append(('写', x.get('schema') or x.get('format'), ' / '.join(x['to']), where[head] / rest.split('/NNN-')[0]))
    g, p = task.generated(), task.project()
    if g:
        out.append(('写', '设计目录 (ds.generated)', 'layout-gen / lrcopt / ds', g))
    if p:
        out.append(('写', '工程 (vco.project.v2)', 'ds', p))
    return [(a, b, c, str(d), Path(d).exists()) for a, b, c, d in out]


# ---------------------------------------------------------------------------------------------- recent tasks
def recent_file():
    base = os.environ.get('VCO_USER_STATE')
    return (Path(base) if base else Path.home() / '.vco-design-studio') / 'autodesign-ui.json'


def recent():
    return [p for p in get(read(recent_file()), 'recent') or [] if Path(p).is_dir()]


def remember(root):
    rows = [str(root)] + [p for p in recent() if p != str(root)]
    try:
        _write(recent_file(), {'schema': 'vco.autodesign.ui.v1', 'recent': rows[:12]})
    except OSError:
        pass                           # a read-only home: the list is a convenience
