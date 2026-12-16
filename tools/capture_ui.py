"""Capture synthetic UI states on an explicitly selected display; no EDA process.

Usage: python tools/capture_ui.py --runtime /path/to/new-runtime
Set DISPLAY yourself. Output paths are shortened in the preview only; full logs remain on disk. The passive-structure
dialog is captured with a stand-in structure library (fictional parameters, same interface as Flux Studio).
"""
import argparse
import os
from pathlib import Path
import sys
import time
import tkinter as tk
from PIL import ImageGrab

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from vco_studio.ui import StudioApp

STANDIN_FLUX = '''
def _p(name, part, typ, default, **kw):
    return dict(name=name, label=name.replace('_', ' '), part=part, type=typ, default=default, **kw)

BODY = [_p('inner_diameter', 'body', 'float', 120, min=30, max=1000, step=0.5, unit='um'),
        _p('width', 'body', 'float', 10, min=1, max=40, step=0.5, unit='um'),
        _p('spacing', 'body', 'float', 2, min=1, max=20, step=0.5, unit='um'),
        _p('turns', 'body', 'int', 2, min=1, max=6, step=1),
        _p('leg_length', 'body', 'float', 20, min=5, max=500, step=0.5, unit='um'),
        _p('terminal_gap', 'body', 'float', 12, min=1, max=200, step=0.5, unit='um'),
        _p('center_tap', 'body', 'bool', False),
        _p('pgs_enabled', 'pgs', 'bool', False), _p('pgs_width', 'pgs', 'float', 1.0, min=0.2, max=5),
        _p('ring_enabled', 'ring', 'bool', False), _p('ring_width', 'ring', 'float', 10, min=1, max=50)]
IDS = {'differential_inductor': ('inductor', 'inductor_symmetric'), 'octagonal_inductor': ('inductor', 'inductor_symmetric'),
       'spiral_inductor': ('inductor', 'inductor_spiral')}

def catalog():
    return {'schema': 'flux.catalog.v1', 'reason_codes': {},
            'structures': [dict(id=k, title=k.replace('_', ' '), parameters=BODY, combinations=[]) for k in IDS]}

def passive_registry():
    lay = [dict(id='same_side', ports={'P': ['bottom', -1], 'N': ['bottom', 1]}, when=[], set={})]
    return {'schema': 'flux.passive.registry.v1', 'classes': {'inductor': {'ports': ['P', 'N', 'CT']}},
            'shared': {'pgs': {'enabled': 'pgs_enabled', 'width': 'pgs_width'},
                       'ring': {'enabled': 'ring_enabled', 'width': 'ring_width'}},
            'structures': [dict(id=k, **{'class': v[0]}, symbol_shape=v[1], leg_fields=['terminal_gap', 'leg_length'],
                                ports={'CT': {'switch': 'center_tap'}}, port_layouts=lay,
                                model_pack={'status': 'planned'}) for k, v in IDS.items()]}

def check(design, technology=None):
    ok = design.get('model') in IDS
    return {'ok': ok, 'errors': [] if ok else [{'part': 'design', 'code': 'unknown_model', 'message': 'unknown',
                                                'fields': []}], 'warnings': []}
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', required=True)
    args = parser.parse_args()
    if not os.environ.get('DISPLAY'):
        parser.error('Set DISPLAY to your allocated X display')
    runtime = Path(args.runtime).resolve()
    standin = runtime.parent / 'standin-structure-library'
    standin.mkdir(parents=True, exist_ok=True)
    (standin / 'flux_api.py').write_text(STANDIN_FLUX)
    os.environ['VCO_FLUX_PATH'] = str(standin)
    root = tk.Tk()
    app = StudioApp(root, runtime=runtime)
    os.chdir(runtime.parent)
    app.output_root.set(runtime.name + '/runs')
    screenshots = ROOT / 'docs/screenshots'
    screenshots.mkdir(parents=True, exist_ok=True)

    def pump(seconds=.2):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            root.update()
            time.sleep(.01)

    def capture(name):
        root.update_idletasks()
        ImageGrab.grab(xdisplay=os.environ['DISPLAY']).save(screenshots / name)

    try:
        pump()
        capture('empty.png')
        app.load_example()
        app.pages.select(app.guide_pages)
        app.guide_pages.select(app.concept)
        pump()
        app.concept.fit()
        pump()
        capture('example.png')
        app.generate(False)
        assert app.busy, 'Expected an actual background generation task'
        capture('running.png')
        stop = time.monotonic() + 10
        while app.busy and time.monotonic() < stop:
            pump(.05)
        assert not app.busy and app.generated_dir, app.status.get()
        app.pages.select(app.viewer)
        # Preserve actual messages, abbreviate runtime location for public screenshots.
        app._set_text(app.log_text, app.log_text.get('1.0', 'end').replace(str(runtime), '<runtime>'))
        pump()
        capture('result.png')
        root.geometry('1280x800+0+0')
        pump()
        root.update_idletasks()
        canvas_width = app.viewer.canvas.winfo_width()
        assert app.pages.winfo_width() / root.winfo_width() >= .60
        assert app.log_text.winfo_rooty()+app.log_text.winfo_height() <= root.winfo_rooty()+root.winfo_height()
        capture('compact.png')
        fraction = app.pages.winfo_width() / root.winfo_width()
        root.geometry('1600x1000+0+0')
        pump()
        dialog = app.open_packs()
        dialog.top.geometry('1040x520+280+200')
        pump(.8)
        capture('packs.png')
        dialog.top.destroy()
        pump()
        passive = app.open_passive().wait_loaded()
        passive.top.geometry('1180x860+210+70')
        pump(1.5)
        capture('passive.png')
        passive.cancel()
        print('Captured empty, example, running, result, compact, packs and passive; 1280x800 main view fraction=%.3f' % fraction)
    finally:
        root.destroy()


if __name__ == '__main__':
    main()
