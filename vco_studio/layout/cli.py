"""`launch layout ...`: modular layout generator for generated designs (class_b first).

    launch layout plan    <generated> --out DIR                         # build in Python, write SKILL + plan.json
    launch layout export  <generated> --lib L --cell C --out DIR        # + virtuoso replay into L, GDS
    launch layout lvs     <generated> --lib L --cell C --out DIR        # + Calibre LVS (hierarchical, CDL from lvs_cdl)
    launch layout modules <generated> --lib L --cell C --out DIR        # module-level LVS of every module cell
    launch layout drc     <generated> --lib L --cell C --out DIR        # + Calibre DRC in module mode
    launch layout rcheck  <generated> --lib L --cell C --out DIR        # + xRC RC + rcannot: series-R self-check
    launch layout probe   --out F                                       # re-probe the pcells (read-only)
    launch layout options --emit <family> [variant] [--out F]           # full default advanced settings
    launch layout options --check F [--generated DIR] [--set k=v]       # validate + effective values

Every build command takes ``--options F.json`` (vco.layout.options.v1, layout/options.py); --set and explicit
arguments win over the file.
"""
import copy
import json
import sys
from pathlib import Path

from . import checks, design, floorplan, flow, packreg, params, rcheck, skill
from .ctx import design_pdk, load_rules, rules_pdk
from .tools import Tools, load_profile

ROOT = Path(__file__).resolve().parents[2]
# module cells and their params() blocks: core vocabulary + the installed layout packs' net_vocab (layout.packreg)
MODULE_CELLS = packreg.VocabList('MODULE_CELLS')


def _stderr(msg):
    import sys
    print(msg, file=sys.stderr)



def _set(tpl, items):
    for it in items or []:
        k, v = it.split('=', 1)
        try:
            v = json.loads(v)
        except ValueError:
            pass
        d = tpl
        keys = k.split('.')
        for kk in keys[:-1]:
            d = d.setdefault(kk, {})
        d[keys[-1]] = v
    return tpl


def param_set(tpl, sets, rules=None):
    """ParamSet of a run + the template with the legacy (non-registry) overrides applied; range check."""
    pairs = params.parse_sets(sets)
    try:
        grid = (rules or load_rules(tpl.get('pdk', 'demo_a'))).get('grid')
    except (OSError, ValueError):
        grid = None
    ps = params.ParamSet(tpl, pairs, grid=grid)         # geometric values snapped to 2 x grid (params.SNAP_RULE)
    legacy = [k for k, _ in pairs if k in ps.unknown or any(p.alias == k for p in params.REGISTRY.values())]
    tpl = _set(copy.deepcopy(tpl), ['%s=%s' % (k, json.dumps(v)) for k, v in pairs if k in legacy])
    # registry values of template-backed parameters (alias) set by name (--set legs.gap=44, params section) go to the
    # template key the floorplans and plan checks read, so both views agree
    for path, p in params.REGISTRY.items():
        if p.alias and ps.source[path] in ('template', '--set'):
            cur, ok = params._getpath(tpl, p.alias.split('.'))
            if not ok or cur != ps.values[path]:
                tpl = _set(tpl, ['%s=%s' % (p.alias, json.dumps(ps.values[path]))])
    bad = ps.violations()
    if bad:
        raise checks.LayoutCheckError([checks._v('P', w, None, None, t) for w, t in bad])
    return ps, tpl


def flux_cache(profile, override=None):
    """Shared Flux source cache (one git-archive copy per Flux revision for every plan): --cache, else the
    layout profile ``flux.cache_dir``, else site key ``layout_flux_cache``, else runtime/layout_cache."""
    if override:
        return Path(override).resolve()
    c = (profile.get('flux') or {}).get('cache_dir')
    if not c:
        try:
            site = json.loads((ROOT / 'config' / 'site.json').read_text())
            c = site.get('layout_flux_cache')
        except (OSError, ValueError):
            c = None
    return Path(c) if c else ROOT / 'runtime' / 'layout_cache'


def _graph_of(generated):
    try:
        return json.loads((Path(generated) / 'graph.json').read_text())
    except (OSError, ValueError):
        return None


def apply_options(args):
    """--options F: map the settings file onto the arguments of a build command (generated -> derived design,
    template, --set (file items first, the command line's after them), cell, lib, --out, Flux profile).
    Sets args.profile and args.options_record. Explicit arguments win."""
    args.profile = getattr(args, 'profile', None)
    args.options_record = None
    if not getattr(args, 'options', None):
        if hasattr(args, 'cell') and not args.cell:
            args.cell = 'VCO_DUT'
        if hasattr(args, 'out') and args.out is None and args.layout_command not in ('params', 'suggest'):
            raise ValueError('launch layout %s needs --out (or output.workdir in --options)' % args.layout_command)
        if getattr(args, 'generated', '') is None:
            raise ValueError('launch layout %s needs the generated design directory' % args.layout_command)
        if getattr(args, 'generated', None):
            graph = _graph_of(args.generated)
            if graph is not None:
                packreg.require(graph.get('family'))     # api 1.28: PackNotInstalled before any template is read
        return args
    from . import options
    opts = options.load(args.options)
    workdir = opts.workdir
    pr = options.prepare(opts, args.generated, args.template, workdir)
    args.generated, args.template = str(pr.generated), pr.template
    if hasattr(args, 'cell'):
        args.cell = args.cell or opts.cell or 'VCO_DUT'
    if hasattr(args, 'lib'):
        args.lib = args.lib or opts.lib
    if hasattr(args, 'out') and not args.out:
        if not workdir:
            raise ValueError('launch layout %s needs --out (or output.workdir in --options)' % args.layout_command)
        args.out = str(Path(workdir) / args.layout_command)
    flux_default = options.default_flux_revision()
    if opts.flux_rev and opts.flux_rev != flux_default:
        where = Path(args.out) if getattr(args, 'out', None) else options.design_base(workdir)
        args.profile, _ = options.flux_profile(opts.flux_rev, where)
    tpl = floorplan.load_template(pr.family, pr.variant, pr.template, pdk=design_pdk(pr.generated) if pr.generated else None)
    args.set = opts.effective_sets(tpl) + list(args.set or [])      # the file first: the command line wins
    args.options_record = opts.record(tpl, flux_default, pr.source_generated, pr.generated)
    return args


def options_cmd(args):
    """`launch layout options --emit <family> [variant] | --check F`."""
    from . import options
    if args.emit:
        if len(args.emit) > 2:
            raise ValueError('--emit <family> [variant]')
        doc = options.emit(args.emit[0], args.emit[1] if len(args.emit) > 1 else None, args.generated, args.template)
        if args.out:
            Path(args.out).write_text(json.dumps(doc, indent=1) + '\n')
            n = sum(len([k for k in g if not k.startswith('_')]) for g in doc['params'].values())
            return {'status': 'ok', 'schema': options.SCHEMA, 'out': str(Path(args.out).resolve()), 'params': n,
                    'blocks': sorted(doc['params'])}
        return dict(doc, status='ok')
    if args.check:
        return options.check(args.check, args.generated, args.set)
    raise ValueError('launch layout options needs --emit <family> [variant] or --check F')


def build(generated, cell, template=None, sets=None, cache_dir=None, profile=None, log=None, hierarchy=None, ring_box=None,
          passive_m9=None, template_override=None, point_boxes=None, pin_mode=None):
    """(ctx, top) of a generated design. ``hierarchy``: 'flat' | 'split' overrides the design's own (graph.json
    ``hierarchy``, flat when absent); split returns the new <TOP> (Active_TOP + Passive_TOP, layout.hier) and keeps the
    split in ``ctx.split``. ``template_override``: a dict merged over the loaded template (``launch layout ring`` self mode:
    the magnet designs Flux wrote back, ringfit.designs_from_interface)."""
    log = log or _stderr
    gen = Path(generated)
    graph = json.loads((gen / 'graph.json').read_text())
    fam, var = graph.get('family'), graph.get('variant')
    if pin_mode:
        if hierarchy == 'flat':
            raise ValueError('--pin-mode requires split hierarchy')
        hierarchy = 'split'
    tpl = floorplan.load_template(fam, var, template, pdk=design_pdk(gen))
    from . import hier
    # api 1.20: a template's ``split`` section is merged over it for a hierarchy-split build only (flat unchanged)
    sec = tpl.pop('split', None)
    if hier.mode_of(graph, hierarchy) == hier.SPLIT:
        tpl = floorplan._merge({'params': {'sca': {'bottom_route': 'direct', 'bottom_bus': 'm8'}}}, tpl)
        tpl = floorplan._merge(tpl, sec or {})
    if template_override:
        tpl = floorplan._merge(tpl, template_override)
    ps, tpl = param_set(tpl, sets, load_rules(rules_pdk(gen, tpl), generated=gen))
    if template_override:
        # a delivered (Flux) design is drawn as given: the 2 x grid snap of template values (13.015 -> 13.02) would move
        # the coil leads 5 nm off the geometry Flux solved
        tpl = floorplan._merge(tpl, template_override)
    from . import hier
    mode = hier.mode_of(graph, hierarchy)
    from .engine import frame as _frame
    if ring_box is not None and mode != hier.SPLIT:
        raise ValueError('ring_box (launch layout ring) needs hierarchy split')
    _frame.RING_OVERRIDE = ring_box
    try:
        with params.active(ps):
            ctx, top = _build(gen, cell, tpl, ps, cache_dir, profile, log)
    finally:
        _frame.RING_OVERRIDE = None
    ctx.split = None
    if mode == hier.SPLIT:
        ctx.split = hier.split(ctx, top, passive_m9=passive_m9, point_boxes=point_boxes, pin_mode=pin_mode)
        if tpl.get('murphy_inner_rails'):
            # a template property (the template opts in; hier.add_murphy_rails checks the four straight paired tracks
            # it needs and refuses any other Passive): no structure-name check here (layout validation b2a)
            if passive_m9 is not None:
                raise ValueError('Murphy paired rails require native Murphy CMOS Passive_TOP: the template '
                                 '(murphy_inner_rails) draws the inner rails into Passive_TOP, a delivered Passive GDS '
                                 '(--passive-gds) has none; run launch layout ring in self mode (no --passive-gds) '
                                 'and use the generated Passive_TOP for EMX')
            hier.add_murphy_rails(ctx.split, ctx.rules)
        ctx.report['hierarchy'] = ctx.split.report
        top = ctx.split.top
    return ctx, top


def _layer_receipt(ctx, top):
    """Receipt fields of the PDK layer data (layout validation b2a), present only when they say something: ``drc_overrides``
    (advanced DRC overrides applied, data/layout_rules/<pdk>.overrides.json) and ``leg_ring_overlap`` (a ground ring
    below the legs: analytic overlap estimate, layers.leg_ring_overlap). demo_a (no overrides, ring above the legs):
    neither field."""
    from . import layers as _layers
    out = {'pdk': ctx.rules.get('pdk') or 'demo_a'}       # the rules the layout was drawn with (api.decap_config reads it)
    ov = ctx.rules.get('_applied_overrides', [])
    if ov:
        out['drc_overrides'] = ov
    rg = (ctx.report.get('engine') or {}).get('ring') or {}
    if rg.get('box') and rg.get('width'):
        leg = ctx.layer('leg')
        root = top if getattr(ctx, "split", None) is None else ctx.split.top
        est = _layers.leg_ring_overlap(ctx.rules, [b for l, b in root.flat_rects((leg,))], rg['box'], rg['width'])
        if est:
            out['leg_ring_overlap'] = est
    return out


def _build(gen, cell, tpl, ps, cache_dir, profile, log):
    rules = load_rules(rules_pdk(gen, tpl), generated=gen)
    phys = design.physical(gen, cell, rules)
    prof = load_profile(profile)
    cache = flux_cache(prof, cache_dir)
    from . import assembly           # plugin per structure class: stack (class_b) / aux (Hegazi, Murphy NMOS) / xfmr
    if phys['meta']['naming'] == 'v2':
        # builders and templates speak v1: draw the v1 view, rename the drawn tree to v2 (layout.names)
        from . import names
        ctx, top = assembly.build(design.physical(gen, cell, rules, view='v1'), rules, tpl, prof, cache, log=log)
        names.apply(ctx, top, phys)
    else:
        ctx, top = assembly.build(phys, rules, tpl, prof, cache, log=log)
    bad = ps.violations()           # 'auto' values resolved during the build
    if bad:
        raise checks.LayoutCheckError([checks._v('P', w, None, None, t) for w, t in bad])
    ctx.params = ps
    ctx.flux_cache = cache
    ctx.flux_profile = prof
    ctx.report['template'] = tpl
    ctx.report['design'] = phys['meta']
    ctx.report['params'] = ps.snapshot()
    return ctx, top


def _evaluate_named(ctx, top, s, dspf, out, rc_root=None):
    """rcannot summary -> generator device names (suggest.name_map) -> DC path R (rcheck.attach_dc_paths, the
    annotation's r-path grouping) -> rcheck.evaluate."""
    from . import suggest
    nmap = suggest.name_map(dspf, top)
    suggest.rename_summary(s, nmap)
    raw = Path(out) / 'rc' / 'rc_summary.json'
    if raw.exists():
        if rc_root is None:
            rc_root = (load_profile(None).get('rcannot') or {}).get('root')
        if rc_root:
            rcheck.attach_dc_paths(s, raw, dspf, ctx.rules, ctx.phys, rc_root, Path(out) / 'rc')
    (Path(out) / 'rc').mkdir(parents=True, exist_ok=True)
    (Path(out) / 'rc' / 'rc_summary.named.json').write_text(json.dumps(s, default=str))
    ctx.report['rcheck_name_map'] = nmap
    rows, viol = rcheck.evaluate(s, ctx.phys, ctx.rules)
    return rows, viol, nmap


def _suggest(ctx, top, rows, viol, dspf, out, tools=None, prof=None):
    from . import suggest
    try:
        rc_root = rcheck._rc_profile(tools)[0] if tools is not None else Path((prof or load_profile(None)).get('rcannot', {}).get(
            'root'))
    except Exception:            # noqa: BLE001 - attribution is optional, the parameter map still works
        rc_root = None
    items = suggest.suggest(ctx, top, rows, viol, dspf, rc_root, Path(out) / 'suggest')
    caps = suggest.cap_by_module(ctx, top, dspf, rc_root, Path(out) / 'suggest')
    res = {'items': items, 'caps': caps, 'params_hash': ctx.params.snapshot()['hash']}
    f = Path(out) / 'suggest.json'
    f.write_text(json.dumps(res, indent=1, default=str))
    txt = suggest.text(items, caps)
    (Path(out) / 'suggest.txt').write_text(txt + '\n')
    _stderr(txt)
    return {'file': str(f), 'text': str(Path(out) / 'suggest.txt'), 'n': len(items),
            'top': [{'net': i['net'], 'terminal': i['terminal'], 'R_ohm': i['R_ohm'],
                     'params': ['%s %s' % (p['param'], p['direction']) for p in i['params'][:4]]} for i in items[:6]]}


def suggest_cmd(args):
    """`launch layout suggest <generated> --rcheck-dir DIR`: rcheck evaluation + parameter proposals of an existing run."""
    d = Path(args.rcheck_dir).resolve()
    ctx, top = build(args.generated, args.cell, args.template, args.set, getattr(args, 'cache', None),
                     getattr(args, 'profile', None))
    dspf = d / 'rcx' / ('%s.dspf' % top.name)
    sj = d / 'rc' / 'rc_summary.json'
    if not dspf.exists() or not sj.exists():
        return {'status': 'error', 'message': 'no %s or %s (run layout rcheck first)' % (dspf, sj)}
    rec = json.loads((d / 'layout-receipt.json').read_text()) if (d / 'layout-receipt.json').exists() else {}
    h_run = (rec.get('params') or {}).get('hash')
    s = json.loads(sj.read_text())
    rows, viol, nmap = _evaluate_named(ctx, top, s, dspf, d)
    out = {'status': 'ok' if not viol else 'fail', 'violations': viol, 'named_devices': len(nmap),
           'params_hash': ctx.params.snapshot()['hash'], 'run_params_hash': h_run}
    if h_run and h_run != out['params_hash']:
        out['warning'] = 'the run was made with other parameter values (receipt hash %s): pass the same --set' % h_run[:12]
    out['suggest'] = _suggest(ctx, top, rows, viol, str(dspf), d, prof=load_profile(None))
    return out


def footprint_plan(args):
    """`launch layout plan --footprint`: template v2 placement on block estimates only (no Cadence, no geometry;
    Flux only for a magnetic block with flux_in_plan / flux_check). Writes footprint-plan.json."""
    from .engine import core
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    gen = Path(args.generated)
    graph = json.loads((gen / 'graph.json').read_text())
    tpl = floorplan.load_template(graph.get('family'), graph.get('variant'), args.template, pdk=design_pdk(gen))
    ps, tpl = param_set(tpl, args.set)
    rules = load_rules(rules_pdk(gen, tpl), generated=gen)
    prof = load_profile(getattr(args, 'profile', None))
    with params.active(ps):
        phys = design.physical(gen, args.cell, rules, view='v1')   # templates speak v1 (layout.names)
        res = core.plan(phys, rules, tpl, profile=prof, cache_dir=flux_cache(prof, getattr(args, 'cache', None)))
    res['params_hash'] = ps.snapshot()['hash']
    if getattr(args, 'options_record', None):
        res['options'] = args.options_record
    (out / 'footprint-plan.json').write_text(json.dumps(res, indent=1, default=str))
    res['file'] = str(out / 'footprint-plan.json')
    return res


def _leg_sets_invalid(out, e):
    res = {'status': 'invalid', 'code': e.code, 'message': str(e), 'missing': e.missing, 'magnets': e.magnets}
    (out / 'leg-check.json').write_text(json.dumps(res, indent=1, default=str))
    return res


def run(args):
    if args.layout_command == 'plan' and getattr(args, 'footprint', False):
        return footprint_plan(args)
    out = Path(args.out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    cache = getattr(args, 'cache', None)
    profile = getattr(args, 'profile', None)
    hierarchy, override, points, dfi = getattr(args, 'hierarchy', None), None, None, None
    previous = None
    pin_mode = getattr(args, 'pin_mode', None)
    if getattr(args, 'interface', None):
        # api 1.11: build on a delivered interface (as launch layout ring self mode): Flux's coil designs, the
        # interface's coil-end / feed boxes; an interface file is a split artifact, so split unless --hierarchy says
        from . import hier, ringfit
        previous = json.loads(Path(args.interface).read_text())
        override, points, dfi = ringfit.interface_inputs(args.generated, previous, args.template)
        hierarchy = hierarchy or 'split'
        pin_mode = pin_mode or hier.interface_pin_mode(previous)
    # contract §27 (api 1.26): switch magnets to other structures of their class, then build on the switched interface
    sw_rec = sw_doc = None
    specs = None
    if getattr(args, 'passive_structure', None) or getattr(args, 'passive_switch', None):
        from . import hier, passive_switch, ringfit
        specs = passive_switch.parse_specs(args.passive_structure, args.passive_switch)
        if hierarchy == 'flat':
            raise ValueError('--passive-structure needs hierarchy split')
        try:
            sw_doc, sw_rec = passive_switch.prepare(args.generated, args.cell, specs, interface=getattr(args, 'interface', None) or None,
                                                    template=args.template, sets=args.set, cache_dir=cache, profile=profile,
                                                    pin_mode=pin_mode)
        except passive_switch.PassiveSwitchError as e:
            res = {'status': 'invalid', 'message': str(e), 'errors': e.errors, 'passive_switch': e.receipt}
            (out / 'passive-switch.json').write_text(json.dumps(e.receipt or res, indent=1, default=str))
            return res
        (out / 'interface.switched.json').write_text(json.dumps(sw_doc, indent=1, default=str))
        (out / 'interface.json').write_text(json.dumps(sw_doc, indent=1, default=str))     # revisions continue from it
        override, points, dfi = ringfit.interface_inputs(args.generated, sw_doc, args.template)
        hierarchy = 'split'
        pin_mode = pin_mode or hier.interface_pin_mode(sw_doc)
    seed = sw_doc if sw_rec is not None else previous if getattr(args, 'interface', None) else None
    if seed is not None:
        # layout validation P1-2: a leg target that took length out of the Active stack must say which gaps (before any build)
        from . import leg_geometry
        try:
            leg_geometry.check_layout_sets(seed, where='layout %s --interface' % args.layout_command)
        except leg_geometry.LegGeometryError as e:
            return _leg_sets_invalid(out, e)
    initial_interface = getattr(args, 'interface', None) == '' or bool(specs)
    if initial_interface:
        if hierarchy == 'flat':
            raise ValueError('--interface needs hierarchy split')
        from . import ringfit
        hierarchy = 'split'
    ring_fit = None
    try:
        native_replay = (previous or {}).get('passive', {}).get('source') == 'native_murphy_r3'
        if (initial_interface or getattr(args, 'interface', None)) and hierarchy == 'split' and not native_replay:
            # api 1.11.1: the ring by the launch layout ring self-mode rule (every coil body + CT lead, ringfit)
            ctx, top, ring_fit = ringfit.build_on_interface(args.generated, args.cell, args.template, args.set, cache, profile,
                                                            override=override, points=points, record=dfi, pin_mode=pin_mode)
        else:
            ctx, top = build(args.generated, args.cell, args.template, args.set, cache, profile,
                             hierarchy=hierarchy, template_override=override, point_boxes=points, pin_mode=pin_mode)
    except checks.LayoutCheckError as e:
        res = {'status': 'invalid', 'message': str(e), 'violations': e.violations}
        (out / 'layout-check.json').write_text(json.dumps(res, indent=1, default=str))
        return res
    rep = dict(ctx.report)
    rep.update(_layer_receipt(ctx, top))
    if sw_rec is not None:
        from . import hier, passive_switch
        passive_switch.check_requests(sw_rec, hier.interface(ctx.split, ctx))
        sw_rec['designs_from_interface'] = dfi
        rep['passive_switch'] = sw_rec
        (out / 'passive-switch.json').write_text(json.dumps(sw_rec, indent=1, default=str))
    rep.setdefault('decap', None)          # api 1.12: always present (null = the design has no DECAP)
    from .names import m_split_receipt
    rep['instance_map'] = m_split_receipt(top if ctx.split is None else ctx.split.active, ctx.phys)      # audit I-11
    if getattr(args, 'interface', None):
        rep['interface_in'] = str(Path(args.interface).resolve())
        rep['designs_from_interface'] = dfi        # None: the interface has no Flux section (template used)
    if ring_fit is not None:
        rep['ring_fit'] = ring_fit
    if getattr(args, 'options_record', None):
        rep['options'] = args.options_record
    lib = args.lib or ('VCOL_' + args.cell)
    (out / 'plan.il').write_text(skill.script(lib, str(out / 'oa' / lib), top, replace=True))
    if getattr(args, 'gds', False):
        from . import gds
        rep['plan_gds'] = str(gds.write(top, out / 'plan.gds', ctx.rules, lib))
    if ctx.split is not None:
        from . import hier
        rep['interface'] = str(out / 'interface.json')
        if args.layout_command == 'plan':          # export / lvs / drc: flow.export_split writes it (with the GDS)
            # layout validation P1-2: in a new --out the revisions and the §27 memory continue from --interface
            iface = hier.continue_revision(hier.interface(ctx.split, ctx, extra={'library': args.lib or ('VCOL_' + args.cell)}),
                                           out / 'interface.json', previous)
            if native_replay:
                iface = ringfit.replay_native_passive(iface, previous)
            (out / 'interface.json').write_text(json.dumps(iface, indent=1, default=str))
            if seed is not None:
                from . import leg_geometry
                try:
                    rep['leg_layout_sets'] = leg_geometry.check_layout_sets(iface, [seed], where='layout plan') or None
                except leg_geometry.LegGeometryError as e:
                    return _leg_sets_invalid(out, e)
            rep['flux_assembly'] = hier.flux_assembly(iface, profile=profile, cache_dir=cache)
            (out / 'flux_assembly.json').write_text(json.dumps(rep['flux_assembly'], indent=1, default=str))
            # api 1.14 (contract §18): whole-section hashes and the EM dependency hash (on Flux's passive section)
            fpas = rep['flux_assembly'].get('passive') if rep['flux_assembly'].get('status') == 'ok' else None
            rep['em_dep'] = hier.em_report(iface, profile=profile, cache_dir=cache, flux_passive=fpas)
            if getattr(args, 'interface', None):     # api 1.24: pre-assembly check against the delivered interface
                from . import ringfit
                rep['precheck'] = ringfit.precheck(json.loads(Path(args.interface).read_text()), iface, profile=profile,
                                                   cache_dir=cache)
        rep['contact_strips'] = ctx.split.report.get('contact_strips')        # api 1.18: §19 gap rule, one row per candidate
        if args.layout_command in ('modules', 'rcheck'):
            raise ValueError('layout %s: not available for hierarchy split (Active_TOP extraction is rc-annot\'s; module '
                             'LVS: run lvs, which compares Active_TOP and <TOP>)' % args.layout_command)
    if args.layout_command == 'plan':
        rep['skill'] = str(out / 'plan.il')
        (out / 'layout-receipt.json').write_text(json.dumps(rep, indent=1, default=str))
        res = {'status': 'ok', 'receipt': str(out / 'layout-receipt.json'), 'top': rep['top'], 'limits': rep['limits']}
        if sw_rec is not None and not sw_rec['check']['ok']:
            # contract §27: the switch is not honoured by the build (drawn structure / orientation, or a TAP landing
            # Flux asked to move that no Active route reaches): the plan is written for inspection, status invalid
            res.update(status='invalid', message='passive switch check failed (passive-switch.json check)',
                       passive_switch_check=sw_rec['check'])
        if rep.get('options'):
            res['options_hash'] = rep['options']['hash']
        return res
    tools = Tools(out / 'work', pdk=ctx.rules['pdk'], profile=profile)
    if args.layout_command == 'rcheck':
        r = rcheck.extract(ctx, top, lib, out, tools)
        rep['export'] = {k: v for k, v in r.items() if k != 'rcheck'}
        rc_ = r.get('rcheck', {})
        summary = {'status': 'fail', 'library': lib, 'cell': args.cell, 'receipt': str(out / 'layout-receipt.json'),
                   'lvs': {k: (r.get('lvs') or {}).get(k) for k in ('verdict', 'report')}, 'rcheck': rc_}
        if rc_.get('status') == 'extracted':
            s = rcheck.summarize(rc_['dspf'], out / 'rc', tools)
            rows, viol, nmap = _evaluate_named(ctx, top, s, rc_['dspf'], out, rcheck._rc_profile(tools)[0])
            rc_.update(rows=rows, violations=viol, summary=str(out / 'rc' / 'rc_summary.json'), named_devices=len(nmap))
            rc_['bank_branches'] = rcheck.bank_branch_rows(rc_['dspf'], out / 'rc')       # api 1.20: per copy, listed
            summary['bank_branches'] = [{k: b[k] for k in ('net', 'bank', 'bit', 'side', 'R_max_ohm', 'C_fF')}
                                        for b in rc_['bank_branches']]
            summary['status'] = 'ok' if not viol else 'fail'
            summary['rcheck'] = {'status': rc_['status'], 'lvs_rcx': rc_.get('lvs_rcx'), 'violations': viol,
                                 'worst': sorted(rows, key=lambda x: -(x.get('R_access_ohm') or x.get('R_dc_max_ohm') or 0)
                                                 / max(x['allowed_ohm'], 1e-9))[:8]}
            if getattr(args, 'suggest', False):
                summary['suggest'] = _suggest(ctx, top, rows, viol, rc_['dspf'], out, tools)
                rc_['suggest'] = summary['suggest']['file']
        rep['rcheck'] = rc_
        summary['params_hash'] = rep['params']['hash']
        (out / 'layout-receipt.json').write_text(json.dumps(rep, indent=1, default=str))
        return summary
    if args.layout_command == 'modules':
        res = {}
        # per-bit banks: CTB<k>_MAIN / INV_X<n> are compared hierarchically inside the CT_MAIN module run
        for suffix in MODULE_CELLS:
            name = ctx.cellname(suffix)
            if name not in ctx.cells:
                continue
            c = ctx.cells[name]
            flow.add_pins(c)
            r = flow.export_and_lvs(ctx, c, lib + '_M', out / 'modules' / suffix, tools=tools)
            res[suffix] = {'verdict': (r.get('lvs') or {}).get('verdict', r.get('verdict')), 'report': (r.get('lvs') or {}).get('report')}
        rep['module_lvs'] = res
        (out / 'layout-receipt.json').write_text(json.dumps(rep, indent=1, default=str))
        ok = all(v['verdict'] == 'PASS' for v in res.values())
        return {'status': 'ok' if ok else 'fail', 'modules': res, 'receipt': str(out / 'layout-receipt.json')}
    if ctx.split is not None:
        r = flow.export_split(ctx, ctx.split, lib, out, tools=tools, lvs=args.layout_command == 'lvs',
                              drc=args.layout_command == 'drc' or getattr(args, 'drc', False), replace=args.replace,
                              lvs_scope=getattr(args, 'lvs_scope', None) or 'all', previous=seed)
    else:
        r = flow.export_and_lvs(ctx, top, lib, out, tools=tools, lvs=args.layout_command == 'lvs',
                                drc=args.layout_command == 'drc' or getattr(args, 'drc', False), replace=args.replace)
    rep['export'] = r
    (out / 'layout-receipt.json').write_text(json.dumps(rep, indent=1, default=str))
    summary = {'status': 'ok' if r.get('skill_ok') else 'fail', 'library': lib, 'cell': args.cell, 'gds': r.get('gds'),
               'receipt': str(out / 'layout-receipt.json'), 'top': rep['top'], 'limits': rep['limits']}
    if rep.get('options'):
        summary['options_hash'] = rep['options']['hash']
    if 'lvs' in r:
        summary['lvs'] = {k: r['lvs'].get(k) for k in ('verdict', 'report', 'errors')}
        if r['lvs'].get('verdict') != 'PASS':
            summary['status'] = 'fail'
    if 'lvs_active' in r:
        summary['lvs_active'] = {k: r['lvs_active'].get(k) for k in ('verdict', 'report', 'errors')}
        if r['lvs_active'].get('verdict') != 'PASS':
            summary['status'] = 'fail'
    if 'pin_check' in r:
        summary['pin_check'] = {k: r['pin_check'].get(k) for k in ('status', 'checked', 'errors')}
        if r['pin_check'].get('status') != 'ok':
            summary['status'] = 'fail'
    if ctx.split is not None:
        summary['hierarchy'] = 'split'
        summary['interface'] = rep.get('interface')
    if 'drc' in r:
        summary['drc'] = {'total': r['drc'].get('total'), 'rules': r['drc'].get('rules'), 'report': r['drc'].get('report')}
    return summary


MODULE_OF_CELL = packreg.VocabDict('MODULE_OF_CELL')


def params_tree(ctx, ps, show_all=False):
    """{'top': ..., 'modules': {module: {'instances': [...], 'params': {name: row}}}} of a built layout."""
    rows = ps.table(used_only=False)
    tpl = ctx.report.get('template') or {}
    inst_of = {}
    for cell in (ctx.report.get('modules') or {}):
        inst_of.setdefault(MODULE_OF_CELL.get(cell, cell.lower()), []).append(cell)
    src_devs = [d['name'] for d in ctx.phys['cells'][ctx.phys['top']]['devices'] if d['kind'] in ('nmos', 'pmos')]
    if src_devs:
        inst_of.setdefault('source_row', []).extend(src_devs)
    fixed = [d['name'] for d in ctx.phys['cells'][ctx.phys['top']]['devices'] if d.get('fixed')]
    if fixed:
        inst_of.setdefault('fixed_cap', []).extend(fixed)
    plugin = (ctx.report.get('assembly') or {}).get('plugin')
    inst_of.setdefault('magnetic', []).append('xfmr (IND_XFMR)' if plugin == 'xfmr' else 'tank (IND_TANK)')
    if ctx.report.get('tail'):
        inst_of.setdefault('magnetic', []).append('tail (IND_TAIL)')
    if ctx.cellname('DECAP') in ctx.cells:
        inst_of.setdefault('decap', []).append('DECAP')
    inst_of.setdefault('assembly', []).append(ctx.phys['top'])
    inst_of.setdefault('route', []).append('VDD/VSS/S/SP')
    inst_of['magnetic'].append('* (legs)')
    used_mods = set(inst_of)
    out = {}
    for key, r in rows.items():
        mod = key.split('.', 1)[0]
        if not show_all and mod not in used_mods:
            continue
        if not show_all and not r.get('tunable', True):
            continue
        name = key.split('.', 1)[1]
        out.setdefault(mod, {'instances': sorted(set(inst_of.get(mod, []))), 'doc': params.MODULES.get(mod, ''), 'params': {}})
        out[mod]['params'][name] = r
    snap_ = ps.snapshot()
    return {'top': ctx.phys['top'], 'family': ctx.phys['meta'].get('family') if isinstance(ctx.phys.get('meta'), dict) else None,
            'plugin': plugin, 'hash': snap_['hash'], 'count': sum(len(m['params']) for m in out.values()),
            'non_default': snap_['non_default'], 'modules': out}


def _fmt_val(v):
    if isinstance(v, float):
        return ('%.4f' % v).rstrip('0').rstrip('.')
    return json.dumps(v) if not isinstance(v, str) else v


def params_text(tree):
    L = ['%s  plugin %s  params hash %s  (%d listed, %d not default)' % (tree['top'], tree['plugin'], tree['hash'][:12],
                                                                        tree['count'], len(tree['non_default']))]
    order = ('assembly', 'route', 'magnetic', 'sca', 'gm', 'fixed_cap', 'source_row', 'bias', 'decap')
    mods = sorted(tree['modules'], key=lambda m: order.index(m) if m in order else 99)
    for k, m in enumerate(mods):
        last = k == len(mods) - 1
        node = tree['modules'][m]
        L.append('%s %s  [%s]' % ('`--' if last else '|--', m, ', '.join(node['instances'])))
        names = sorted(node['params'])
        for j, n in enumerate(names):
            r = node['params'][n]
            rng = ''
            if r.get('range') and any(x is not None for x in r['range']):
                rng = '%s..%s' % tuple('' if x is None else _fmt_val(x) for x in r['range'])
            if r.get('constraint'):
                rng += ' %s' % r['constraint']
            src = r['source'] + (': %s' % r['auto'] if r.get('auto') else '')
            L.append('%s   %s %-24s = %-10s %-4s [%s] %s %s' % ('   ' if last else '|  ', '`--' if j == len(names) - 1 else '|--', n,
                                                             _fmt_val(r['value']), r.get('unit', ''), src, rng,
                                                             '/'.join(r.get('cat') or [])))
    return '\n'.join(L)


def params_cmd(args):
    """`launch layout params`: every key layout variable of top and sub-modules (value, source, range)."""
    try:
        ctx, top = build(args.generated, args.cell, args.template, args.set, getattr(args, 'cache', None),
                         getattr(args, 'profile', None))
    except checks.LayoutCheckError as e:
        return {'status': 'invalid', 'message': str(e), 'violations': e.violations}
    tree = params_tree(ctx, ctx.params, getattr(args, 'all', False))
    if getattr(args, 'json', False):
        return dict(tree, status='ok')
    print(params_text(tree))
    return {'status': 'ok', 'hash': tree['hash'], 'count': tree['count']}


def cli_register(sub):
    p = sub.add_parser('layout', help='modular layout generator: plan/export/lvs/modules/drc/probe (demo_a class_b)')
    lsub = p.add_subparsers(dest='layout_command', metavar='<action>')
    for name, hlp in (('plan', 'build the layout in Python and write the SKILL script (no Cadence)'),
                      ('export', 'SKILL -> virtuoso -replay into a private library, stream out GDS'),
                      ('lvs', 'export + hierarchical Calibre LVS against the lvs_cdl source'),
                      ('modules', 'module-level LVS of every module cell'),
                      ('drc', 'export + Calibre DRC (module mode: FULL_CHIP off)'),
                      ('rcheck', 'export + LVS + xRC RC extraction + rcannot series-R self-check (R_access, R_dc_max)')):
        q = lsub.add_parser(name, help=hlp)
        q.add_argument('generated', nargs='?', help='generated design directory (graph.json, binding.json); '
                                                    'default: options design.generated')
        q.add_argument('--options', help='advanced settings vco.layout.options.v1 (launch layout options --emit); '
                                         '--set and explicit arguments win')
        q.add_argument('--cell', default=None, help='top cell name (sub-cells are <cell>_<suffix>; default VCO_DUT)')
        q.add_argument('--lib', help='target OA library (created under --out/oa unless it exists there)')
        q.add_argument('--out', help='output directory (default: options output.workdir/<command>)')
        q.add_argument('--template', help='layout template JSON or pack:<id>/<rel> | core:<rel> (default: the family\'s '
                       'layout pack templates/<variant>.json; old data/layout/<family>/<variant>.json paths resolve into it)')
        q.add_argument('--set', action='append', help='template override, e.g. --set inductor.inner_diameter=150')
        q.add_argument('--cache', help='cache directory for the Flux source copy')
        q.add_argument('--replace', action='store_true', help='replace existing cells of the same names in the library')
        q.add_argument('--gds', action='store_true', help='also write plan.gds (kernel GDS emitter: preview / quick diff, no Cadence)')
        q.add_argument('--hierarchy', choices=('flat', 'split'), help='flat (default for designs without the key) | '
                       'split: <TOP> = Active_TOP + Passive_TOP (hierarchy contract v0.3); default: the design\'s own')
        q.add_argument('--pin-mode', choices=('legacy', 'contact_center_1um'),
                       help='split connection-point pin geometry (default: contact_center_1um for new builds, '
                       'recorded mode when reusing an interface)')
        if name == 'plan':
            q.add_argument('--interface', nargs='?', const='', help='generate a fitted interface, optionally from a delivered interface.json (vco.interface.v1): coil designs Flux wrote back '
                           '(passive.magnets[].design, no grid snap; main coil legs at Flux\'s leg width), coil-end / feed '
                           'boxes kept; template only without a Flux section; receipt designs_from_interface; implies '
                           '--hierarchy split unless given (api 1.11)')
            q.add_argument('--footprint', action='store_true', help='template v2: placement on block estimates only (no geometry, '
                                                                   'no Cadence): footprint-plan.json')
        q.add_argument('--passive-structure', action='append', metavar='KEY=STRUCTURE',
                       help='contract §27: draw magnet KEY (instance name such as L_TANK, or its role) as STRUCTURE, another '
                            'registered Flux structure of the same class (flux_api.switch_structure: ports, port map and '
                            'main-port sides kept; TAP landings re-planned); repeatable; implies --hierarchy split; '
                            'receipt passive-switch.json')
        q.add_argument('--passive-switch', metavar='FILE', help='JSON {KEY: STRUCTURE | {structure, mode, overrides}} '
                       '(as --passive-structure, with the size mode footprint | mean_diameter | exact, Flux parameter overrides '
                            'and max_extent)')
        if name in ('export', 'lvs', 'drc'):
            q.add_argument('--lvs-scope', choices=('all', 'top'), default='all',
                           help='hierarchy split: all = Active_TOP, <TOP> and every Active sub-cell alone; top = the '
                                'two-level LVS only (receipt lvs_cells: skipped; api 1.24)')
        if name == 'rcheck':
            q.add_argument('--suggest', action='store_true', help='map R hotspots / PEX C to the responsible layout parameters')
    q = lsub.add_parser('params', help='list the key layout variables of top and every sub-module (value, source, range)')
    q.add_argument('generated', nargs='?', help='generated design directory (graph.json, binding.json)')
    q.add_argument('--options', help='advanced settings vco.layout.options.v1')
    q.add_argument('--cell', default=None, help='top cell name')
    q.add_argument('--template', help='layout template JSON or pack:<id>/<rel> (default: layout pack / legacy data/layout)')
    q.add_argument('--set', action='append', help='override: module.param=value, module.INSTANCE.param=value or a template key')
    q.add_argument('--cache', help='Flux source cache (default: layout profile flux.cache_dir)')
    q.add_argument('--json', action='store_true', help='machine-readable tree')
    q.add_argument('--all', action='store_true', help='also modules this structure does not use and the fixed rule values')
    q = lsub.add_parser('suggest', help='rcheck evaluation + parameter proposals for an existing rcheck output directory')
    q.add_argument('generated', nargs='?', help='generated design directory')
    q.add_argument('--options', help='the advanced settings of the rcheck run')
    q.add_argument('--rcheck-dir', required=True, help='output directory of a previous layout rcheck (rcx/<cell>.dspf, rc/)')
    q.add_argument('--cell', default=None, help='top cell name')
    q.add_argument('--template', help='layout template JSON')
    q.add_argument('--set', action='append', help='the same overrides as the rcheck run')
    q.add_argument('--cache', help='Flux source cache')
    q = lsub.add_parser('schema', help='JSON schema vco.layout.params.v2 of the parameter registry (UI / optimizers)')
    q.add_argument('--out', help='write the schema here (default: print)')
    q.add_argument('--template-schema', action='store_true', help='the layout template schema vco.layout_template.v2 instead')
    q = lsub.add_parser('options', help='advanced settings vco.layout.options.v1: --emit the defaults of a structure, '
                                        '--check a file')
    q.add_argument('--emit', nargs='+', metavar='FAMILY [VARIANT]', help='write the full default settings of a structure')
    q.add_argument('--check', metavar='F', help='validate a settings file and print the effective values')
    q.add_argument('--generated', help='design directory (emit: list what this design uses; check: resolve against it)')
    q.add_argument('--template', help='emit: layout template JSON (or pack:<id>/<rel>) instead of the family default')
    q.add_argument('--set', action='append', help='check: command-line overrides on top of the file')
    q.add_argument('--out', help='emit: write the file here (default: print)')
    q = lsub.add_parser('ring', help='hierarchy split: refit the TOP AP / VDD rings to a delivered Passive_TOP (Flux GDS + '
                                     'passive section), open the VDD ring at leg crossings, swap Passive_TOP, rewrite the '
                                     'interface (revision + 1), TOP / Active_TOP LVS and pin check (contract 15)')
    q.add_argument('generated', help='generated design directory (split)')
    q.add_argument('--interface', required=True, help='the current interface.json (revisions continue from it)')
    q.add_argument('--passive-gds', help='Passive_TOP GDS delivered by Flux (no ring); absent: fit the ring to the build\'s '
                                         'own magnets (temporary Passive_TOP) and run the full split verification')
    q.add_argument('--passive-interface', help='interface.flux.json (its passive section is used; with --passive-gds)')
    q.add_argument('--template', help='layout template (e.g. pack:hegazi.layout/templates/tail_flux_tlA.json)')
    q.add_argument('--passive-report', help='Flux report.json (magnets[].coil_bounds: the coil bodies for the ring gap)')
    q.add_argument('--passive-cell', help='Passive cell in --passive-gds (default: its only top cell)')
    q.add_argument('--leg-seed', help='interface whose leg targets this ring must honour (e.g. the tuned plan): its '
                                      'compaction gaps (leg_targets.layout_sets / active.leg_layout_sets) must be in '
                                      '--interface, else the step stops before any build (layout validation)')
    q.add_argument('--out', required=True, help='output directory (interface.json, <cell>.gds, lvs/, ring-receipt.json)')
    q.add_argument('--cell', default='VCO_DUT', help='top cell name')
    q.add_argument('--lib', help='OA library (default RING_<cell>)')
    q.add_argument('--cache', help='Flux source cache')
    q.add_argument('--drc', action='store_true', help='also run DRC on the merged <TOP>')
    q.add_argument('--options', help='advanced settings vco.layout.options.v1 (api 1.24): its params apply to every build of '
                                     'the step (before --set); recorded in the receipt')
    q.add_argument('--set', action='append', help='typed override (parameter registry), e.g. --set '
                                                   'assembly.ring_tail_gap=2 (api 1.24)')
    q.add_argument('--lvs-scope', choices=('all', 'top'), default='all',
                   help='all = Active_TOP, <TOP> and every sub-cell alone; top = the two-level LVS only (receipt '
                        'lvs_cells: skipped; api 1.24)')
    q.add_argument('--precheck', action='store_true',
                   help='stop after the pre-assembly check (receipt precheck: points_moved, ring_changed, '
                        'em_dep_changed, em_status), before any EDA tool (api 1.24)')
    q = lsub.add_parser('leg-limits', help='hierarchy split: leg length / pitch intervals of every magnet winding '
                                           '(vco.layout.leg_limits.v1: Flux lead range, Active stack at its minimum '
                                           'gaps with --probe, Active leg gaps) for the passive tuner (W5a)')
    q.add_argument('generated', help='generated design directory (split)')
    q.add_argument('--interface', required=True, help='the planned interface.json')
    q.add_argument('--magnet', help='one magnet (name or role); default every magnet with main legs')
    q.add_argument('--probe', action='store_true', help='also build with assembly.top_gap / assembly.block_gap at their '
                                                        'rule minimum: the compaction gain of the shortest legs')
    q.add_argument('--cell', default=None, help='top cell name (default: the interface\'s)')
    q.add_argument('--template', help='layout template JSON')
    q.add_argument('--set', action='append', help='the same overrides as the plan')
    q.add_argument('--cache', help='Flux source cache')
    q.add_argument('--out', help='write the result JSON here')
    from . import api
    api.cli_register(lsub)
    q = lsub.add_parser('probe', help='re-probe the RF pcells of a PDK (read-only scratch library) and check pcells.py')
    q.add_argument('--out', required=True, help='probe JSON to write')
    q.add_argument('--pdk', default='demo_a', help='PDK id (probe.GRIDS, data/layout_rules/<pdk>.json, layout profile '
                                                    'pdks.<pdk>); default demo_a')
    q.add_argument('--work', help='work directory (default next to --out)')


def cli_dispatch(args):
    if getattr(args, 'command', None) != 'layout':
        return None
    if args.layout_command is None:
        raise ValueError('launch layout needs an action: plan|export|lvs|modules|drc|rcheck|probe')
    if args.layout_command == 'probe':
        from . import probe
        work = Path(args.work or (Path(args.out).resolve().parent / 'probe_work'))
        data = probe.run(args.out, work, getattr(args, 'pdk', None) or 'demo_a')
        bad = probe.check(args.out)
        res = {'status': 'ok' if not bad else 'mismatch', 'cases': len(data['cases']), 'model_mismatches': bad[:20], 'out': args.out,
               'unmodelled_cells': probe.unmodelled(args.out)}
    elif args.layout_command == 'options':
        res = options_cmd(args)
        return res, (0 if res.get('status') == 'ok' else 1)
    elif args.layout_command == 'params':
        apply_options(args)
        res = params_cmd(args)
    elif args.layout_command == 'schema' and getattr(args, 'template_schema', False):
        from .engine import template as tv2
        f = tv2.write_schema(args.out) if args.out else None
        res = {'status': 'ok', 'schema': tv2.SCHEMA, 'out': str(f)} if f else dict(tv2.SCHEMA_DOC, status='ok')
    elif args.layout_command == 'schema':
        sch = params.schema()
        if args.out:
            Path(args.out).write_text(json.dumps(sch, indent=1, default=str))
            res = {'status': 'ok', 'schema': params.SCHEMA, 'out': args.out, 'count': len(sch['properties'])}
        else:
            res = dict(sch, status='ok')
    elif args.layout_command == 'suggest':
        apply_options(args)
        res = suggest_cmd(args)
    elif args.layout_command == 'ring':
        from . import ringfit
        apply_options(args)             # api 1.24: --options / --set (typed by the registry in every build)
        res = ringfit.run(args.generated, args.interface, args.passive_gds, args.passive_interface, args.out,
                          cell=args.cell, lib=args.lib, passive_cell=args.passive_cell, passive_report=args.passive_report,
                          cache_dir=args.cache, drc=args.drc, log=_stderr, template=args.template, sets=args.set,
                          options_record=args.options_record, lvs_scope=args.lvs_scope, precheck_only=args.precheck,
                          profile=args.profile, leg_seed=getattr(args, 'leg_seed', None))
        if res.get('status') == 'precheck':
            res = {k: res.get(k) for k in ('status', 'precheck', 'ring', 'designs_from_interface', 'options', 'sets')}
        elif res.get('pin_check') is not None and not args.passive_gds:
            res = {k: res.get(k) for k in ('status', 'mode', 'ring', 'designs_from_interface', 'revision', 'interface', 'gds', 'ring_hash', 'em_dep', 'decap', 'decap_cdl',
                                           'active_points_changed', 'vdd_ring_open', 'precheck', 'lvs_cells')}
    elif args.layout_command == 'leg-limits':
        from . import leg_geometry
        res = leg_geometry.cli_limits(args)
    elif args.layout_command == 'api':
        from . import api
        res = api.cli_api(args)
        return res, (0 if api.exit_status(res) == 'ok' else 1)
    else:
        apply_options(args)
        res = run(args)
    return res, (0 if res.get('status') in ('ok', 'precheck') else 1)
