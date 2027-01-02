"""The language of the windows: ``ui.language`` of the site profile (``zh`` or ``en``), for every window of this repository.

Each window is written in one language and keeps it when the profile says nothing. ``apply(root, window)`` puts a table
(``data/ui/<window>.<language>.json``, written text -> shown text) between the widgets and Tk: what a label, button, tab,
menu, table row or title shows, also through a variable, is looked up on its way to the screen, and the program goes on with
the text it wrote. So no value, key or file depends on the language, and a text without an entry appears as written. What a
field or a list holds is never translated. An entry may have ``%s`` in it: whatever stands there is looked up as well.
"""
from __future__ import annotations

import functools
import json
import re

from . import site

WRITTEN = {'studio': 'en', 'autodesign': 'zh'}
_SHOWN = ('-text', '-label', '-message', '-title', '-detail')
_JOINTS = ('\n', '    ', '  ', ' · ', '，', '；')
_LATIN = {'，': ', ', '；': '; '}


class Words:
    """The shown text of a written one."""

    def __init__(self, table=None):
        self.table = {}
        self._set(table or {})

    def add(self, names):
        """Names the program has in both languages itself; nothing in a window that appears as written."""
        if self.table:
            self._set({**names, **self.table})

    def _set(self, table):
        self.table = dict(table)
        self._forms = [(re.compile('(.+?)'.join(map(re.escape, k.split('%s'))), re.S), k.count('\n'), v)
                       for k, v in self.table.items() if '%s' in k]
        self._known = functools.lru_cache(maxsize=4096)(self._look_up)

    def __bool__(self):
        return bool(self.table)

    def __call__(self, text):
        return self._known(text) if self.table and isinstance(text, str) and text else text

    def _look_up(self, text):
        if text in self.table:
            return self.table[text]
        for form, breaks, shown in self._forms:
            found = form.fullmatch(text) if breaks == text.count('\n') else None         # several lines: each on its own
            if found:
                return shown % tuple(map(self, found.groups()))
        for joint in _JOINTS:
            if joint in text:
                parts = text.split(joint)
                shown = [self(p) for p in parts]
                return (_LATIN.get(joint, joint) if shown != parts else joint).join(shown)
        return text


def language(window):
    """The language ``window`` appears in. ValueError for a word of the profile that is no language."""
    from .vendored import workflow
    return workflow.language(site.load()) or WRITTEN[window]


class _Screen:
    """The Tk interpreter of a window with the shown texts looked up in ``words``."""

    def __init__(self, tk, words):
        self._tk, self._words, self._followed = tk, words, set()

    def __getattr__(self, name):
        return getattr(self._tk, name)

    def _follow(self, name):
        """The variable a label shows in place of ``name``: its text looked up, again after every change."""
        shown = 'shown_' + name
        if name not in self._followed:
            def update(*_):
                self._tk.globalsetvar(shown, self._words(self._tk.globalgetvar(name)))
            self._followed.add(name)
            self._tk.createcommand('follow_' + name, update)
            self._tk.call('trace', 'add', 'variable', name, 'write', 'follow_' + name)
            update()
        return shown

    def _shown(self, args, row):
        label = bool(args) and args[0] in ('label', 'ttk::label')
        out = list(args)
        for k, value in enumerate(out):
            if isinstance(value, tuple):
                out[k] = self._shown(value, row)
            elif isinstance(value, str) and k and out[k - 1] in _SHOWN:
                out[k] = self._words(value)
            elif label and k and out[k - 1] == '-textvariable' and str(value):
                out[k] = self._follow(str(value))
            elif row and k and out[k - 1] == '-values':
                out[k] = tuple(self._words(v) for v in self._tk.splitlist(value))
        return tuple(out)

    def call(self, *args):
        if len(args) == 4 and args[:2] == ('wm', 'title'):
            return self._tk.call(*args[:3], self._words(args[3]))
        return self._tk.call(*self._shown(args, len(args) > 2 and args[1] in ('insert', 'item')))


def apply(root, window):
    """Show ``window`` in the language of the profile; before its first widget is made. Returns the Words of the window, for
    the lists it fills itself."""
    lang = language(window)
    if lang == WRITTEN[window]:
        return Words()
    path = site.ROOT / 'data' / 'ui' / ('%s.%s.json' % (window, lang))
    words = Words(json.loads(path.read_text(encoding='utf-8')))
    root.tk = _Screen(root.tk, words)
    return words
