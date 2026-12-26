"""Pre-layout model options of a PDK (docs/NEW_PDK.md "Pre-layout model options").

A PDK may have device models that leave a parasitic to the layout extraction and offer an option that estimates it before
there is a layout. Its binding then names a model file that turns the option on::

    "pre_layout_models": {"include": "data/pdk_models/<file>.scs", "note": "..."}

The project key ``pre_layout_models`` (true / false) says whether this design uses it: true adds the file after the model
includes of the resolved binding, so the command-line solver and Maestro read the same list. No key means off (every
project written before the key existed), and so does a binding without the block: nothing changes then, no file, no
identity, no message. The file never enters a circuit that carries extracted parasitics (native views, the post-layout
netlist package): the option would count them twice."""
from __future__ import annotations

import re
from pathlib import Path

from .common import sha256

KEY = 'pre_layout_models'


def _block(binding):
    block = binding.get(KEY) if isinstance(binding, dict) else None
    return block if isinstance(block, dict) and block.get('include') else None


def available(binding):
    """Does the PDK binding state pre-layout model options?"""
    return _block(binding) is not None


def path(binding):
    """The model file of the options as a path of this host."""
    from . import overlay
    from .site import resolve
    include = str(_block(binding)['include'])
    return Path(resolve(include)) if include.startswith('@') else overlay.repo_file(include)


def chosen(project):
    """The project's choice: True, False, or None when it states none (off)."""
    value = project.get(KEY)
    if value is not None and not isinstance(value, bool):
        raise ValueError('%s is true or false, not %r' % (KEY, value))
    return value


def strip(binding):
    """The binding without the options' model file (the same object when it has none)."""
    block = _block(binding)
    if block is None:
        return binding
    name = Path(str(block['include'])).name
    rows = binding.get('model_includes') or []
    kept = [row for row in rows if row.get('section') or Path(str(row['path'])).name != name]
    return binding if len(kept) == len(rows) else dict(binding, model_includes=kept)


def for_extracted(project):
    """The project for a run on an extracted netlist: the options off (the parasitic is in the netlist)."""
    return dict(project, **{KEY: False}) if chosen(project) else project


def resolve_binding(project, binding):
    """The binding of a resolved project: the options' file last among the model includes when the project uses it."""
    use = chosen(project)
    binding = strip(binding)
    if not use or not available(binding):
        return binding
    file = path(binding)
    if not file.is_file():
        raise FileNotFoundError('The binding names a file of pre-layout model options that is missing: %s. Restore it, or set '
                                '"%s": false in the project' % (file, KEY))
    return dict(binding, model_includes=list(binding.get('model_includes') or []) + [{'path': str(file)}])


def parameters(file):
    """{name: value text} of the ``parameters`` statements of the options' file."""
    text = re.sub(r'//.*', '', Path(file).read_text(errors='replace'))
    text = re.sub(r'\n[ \t]*\+', ' ', text)
    out = {}
    for line in re.findall(r'^[ \t]*parameters\b(.*)$', text, re.M):
        out.update(re.findall(r'([A-Za-z_]\w*)\s*=\s*(\S+)', line))
    return out


def record(project, binding):
    """What a generated design records: None when the project states no choice; else whether the options are applied,
    from which file and with which parameter values, or why not."""
    use = chosen(project)
    if use is None:
        return None
    if not use:
        return {'applied': False, 'reason': 'off in the project'}
    if not available(binding):
        return {'applied': False, 'reason': 'the PDK binding states none'}
    from .identities import model_ref
    file = path(binding)
    return {'applied': True, 'file': model_ref(str(file)), 'sha256': sha256(file), 'parameters': parameters(file)}
