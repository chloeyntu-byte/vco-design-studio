"""Connection-point pin modes of vco.interface.v1 (format rule, checked by every reader).

* ``legacy``: pins as drawn by older layout-gen versions (no extra rule).
* ``contact_center_1um`` (default for new interfaces): each connection point has exactly one pin box, the physical
  ``contact_rects``, and ``bbox`` = ``rects[0]`` with ``at`` at its centre (1e-6 um tolerance); the box is non-empty
  and at most 1 x 1 um (1e-9 tolerance).

A document without ``active.pin_mode`` predates contact-centre pins and reads as ``legacy``.
The checks and messages are those of Flux ``interface_v1.read_connection_points`` (golden: ``golden/interface``).
"""

PIN_MODES = ('legacy', 'contact_center_1um')
DEFAULT_PIN_MODE = 'contact_center_1um'


def interface_pin_mode(document):
    """The recorded mode of an interface; absent -> 'legacy'."""
    return ((document or {}).get('active') or {}).get('pin_mode') or 'legacy'


def box2(box):
    """A rectangle as [[x0, y0], [x1, y1]] from that form, ``{bbox|cut: ...}`` or the four-number [x0, y0, x1, y1]."""
    if isinstance(box, dict):
        box = box.get('bbox') or box.get('cut')
    if isinstance(box, (list, tuple)) and len(box) == 4 and all(isinstance(v, (int, float)) for v in box):
        return [[box[0], box[1]], [box[2], box[3]]]
    return box


def point_errors(point, mode):
    """Problems of one ``active.connection_points`` row under ``mode`` ([] = fine)."""
    if not point.get('magnet') or not point.get('leg'):
        return ['Connection point %s names no magnet/leg.' % point.get('name')]
    if mode != 'contact_center_1um':
        return []
    rects = point.get('rects') or ([point['bbox']] if point.get('bbox') is not None else [])
    if len(rects) != 1 or not point.get('contact_rects'):
        return ['%s requires one pin box and physical contact rectangles.' % point['name']]
    (x0, y0), (x1, y1) = box2(rects[0])
    if box2(point.get('bbox')) != box2(rects[0]) or not all(
            abs(a - b) <= 1e-6 for a, b in zip(point['at'], ((x0 + x1) / 2, (y0 + y1) / 2))):
        return ['%s bbox, rects and at must describe the same centered pin.' % point['name']]
    if not all(0 < hi - lo <= 1.0 + 1e-9 for lo, hi in [(x0, x1), (y0, y1)]):
        return ['%s pin box exceeds 1 x 1 um or is empty.' % point['name']]
    return []


def pin_mode_errors(iface, first_only=False):
    """Every problem of the interface's connection points under its pin mode (Flux raises the first one)."""
    active = (iface or {}).get('active') or {}
    mode = active.get('pin_mode', 'legacy')
    if mode not in PIN_MODES:
        return ['Unknown connection-point pin mode %r.' % (mode,)]
    out = []
    for point in active.get('connection_points', []):
        out.extend(point_errors(point, mode))
        if out and first_only:
            break
    return out


def check_pin_mode(iface):
    """Raise ValueError with the first problem (Flux's behaviour); return the mode otherwise."""
    errors = pin_mode_errors(iface, first_only=True)
    if errors:
        raise ValueError(errors[0])
    return ((iface or {}).get('active') or {}).get('pin_mode', 'legacy')
