"""The language of the windows follows ``ui.language`` of the site profile (vco_studio/kernel/uilang.py)."""
import json
import os
import tempfile
import tkinter as tk
import unittest
from pathlib import Path
from tkinter import ttk
from unittest import mock

from vco_studio.kernel import site, uilang

TABLES = {'studio': 'zh', 'autodesign': 'en'}


def has_han(text):
    return any('\u4e00' <= c <= '\u9fff' for c in text)


class Tables(unittest.TestCase):
    def profile(self, word):
        return mock.patch.object(site, 'load', return_value={'ui': {'language': word}} if word else {})

    def test_each_window_keeps_its_own_language_without_the_key(self):
        with self.profile(None):
            self.assertEqual((uilang.language('studio'), uilang.language('autodesign')), ('en', 'zh'))
        for word in ('zh', 'en'):
            with self.profile(word):
                self.assertEqual({uilang.language(w) for w in uilang.WRITTEN}, {word})
        with self.profile('fr'), self.assertRaisesRegex(ValueError, 'ui.language'):
            uilang.language('studio')

    def test_entries_are_in_the_right_language_and_keep_their_places(self):
        for window, lang in TABLES.items():
            table = json.loads((site.ROOT / 'data/ui' / ('%s.%s.json' % (window, lang))).read_text(encoding='utf-8'))
            for written, shown in table.items():
                with self.subTest(window=window, text=written):
                    self.assertEqual(written.count('%s'), shown.count('%s'))
                    self.assertEqual(has_han(shown), lang == 'zh') if has_han(written) != has_han(shown) else None
                    self.assertFalse(lang == 'en' and has_han(shown))

    def test_the_fixed_texts_of_the_hand_off_page_have_an_entry(self):
        from vco_studio.studio import ui_handoff as page
        words = uilang.Words(json.loads((site.ROOT / 'data/ui/studio.zh.json').read_text(encoding='utf-8')))
        for text in (page.EMPTY, page.READY, page.TEMPLATE_HINT, 'External layout profile at /x/profile.json',
                     'Save layout profile…', 'Generate circuit files'):
            self.assertEqual(has_han(words(text)), text != 'Generate circuit files', text)

    def test_forms_and_joined_texts(self):
        words = uilang.Words({'Ready': '就绪', 'Bank': '阵列', '%s running': '%s：运行中', 'done (%s of %s)': '完成（%s / %s）'})
        for text, shown in {'Ready': '就绪', 'Bank running': '阵列：运行中', 'Ready · Bank': '就绪 · 阵列', 'LIB1 · Bank': 'LIB1 · 阵列',
                            'Ready running\nBank running': '就绪：运行中\n阵列：运行中', 'done (3 of 4)': '完成（3 / 4）', 'Ready\nsomething': '就绪\nsomething', 'else': 'else', '': '', 'bank': 'bank'}.items():
            self.assertEqual(words(text), shown)
        self.assertEqual(words(None), None)
        words.add({'Ready': 'x', 'Tank': '谐振腔'})
        self.assertEqual((words('Ready'), words('Tank running')), ('就绪', '谐振腔：运行中'))
        same = uilang.Words()
        same.add({'Ready': '就绪'})
        self.assertEqual(same('Ready'), 'Ready')
        self.assertEqual(uilang.Words({'失败': 'failed'})('失败，其他'), 'failed, 其他')
        self.assertEqual(uilang.Words({'失败': 'failed'})('其他，文字'), '其他，文字')


@unittest.skipUnless(os.environ.get('DISPLAY'), 'needs a display')
class Windows(unittest.TestCase):
    def shown(self, root):
        out = []

        def walk(w):
            for option in ('text',):
                try:
                    out.append(str(w.cget(option)))
                except tk.TclError:
                    pass
            if isinstance(w, ttk.Notebook):
                out.extend(w.tab(t, 'text') for t in w.tabs())
            for child in w.winfo_children():
                walk(child)
        walk(root)
        return out

    def open(self, word, make):
        root = tk.Tk()
        self.addCleanup(self.close, root)
        with mock.patch.object(site, 'load', return_value=dict(site.load(), ui={'language': word} if word else {})):
            app = make(root)
            root.update()
        return root, app

    @staticmethod
    def close(root):
        try:
            root.destroy()
        except tk.TclError:             # the test closed it
            pass

    def studio(self, root):
        from vco_studio.studio.ui import StudioApp
        uilang.apply(root, 'studio')
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        return StudioApp(root, runtime=Path(temp.name))

    def test_the_studio_in_chinese_works_with_the_same_values(self):
        root, app = self.open(None, self.studio)
        written = self.shown(root)
        app.load_example()
        root.update()
        plain = app.collect_project()
        root.destroy()
        root, app = self.open('zh', self.studio)
        shown = self.shown(root)
        self.assertIn('Generate', written)
        self.assertIn('生成', shown)
        self.assertFalse({'Generate', 'Configuration', 'Device binding', 'Open project', 'Passive structures…'} & set(shown))
        app.load_example()
        root.update()
        self.assertEqual(app.collect_project(), plain)
        self.assertIn('示例', root.title())

    def test_the_automatic_design_in_english_has_no_chinese_left(self):
        from vco_studio.autodesign.ui.app import App
        root, app = self.open('en', App)
        left = [t for t in self.shown(root) if has_han(t)]
        self.assertEqual(left, [])
        self.assertEqual(root.title(), 'VCO automatic design')
        # the names of the steps come with the step list, after the rows were drawn
        tree = app.t_steps
        app.put(tree, '', 'a', '冻结', ('完成', '通过 (pass)'), 'done')
        self.assertEqual(tree.item('a', 'values'), ('done', 'passed (pass)'))
        app.words.add({'冻结': 'Freeze'})
        app.put(tree, '', 'a', '冻结', ('完成', '通过 (pass)'), 'done')
        self.assertEqual(tree.item('a', 'text'), 'Freeze')
        self.assertEqual(app.words('016  冻结'), '016  Freeze')

    def test_a_table_row_is_shown_translated_and_keeps_the_rest(self):
        root = tk.Tk()
        self.addCleanup(root.destroy)
        root.tk = uilang._Screen(root.tk, uilang.Words({'失败': 'failed', '步骤': 'Step'}))
        tree = ttk.Treeview(root, columns=('a', 'b'))
        tree.heading('a', text='步骤')
        tree.insert('', 'end', iid='x', text='步骤', values=('失败', '/some where/{a} b'))
        self.assertEqual((tree.heading('a', 'text'), tree.item('x', 'text')), ('Step', 'Step'))
        self.assertEqual(tree.item('x', 'values'), ('failed', '/some where/{a} b'))
        line = tk.StringVar(root, '失败')
        labels = [ttk.Label(root, textvariable=line), tk.Label(root, textvariable=line)]
        for text, shown in (('失败', 'failed'), ('步骤', 'Step'), ('x y', 'x y')):
            line.set(text)
            self.assertEqual(line.get(), text)
            self.assertEqual({root.getvar(str(w.cget('textvariable'))) for w in labels}, {shown})
        value = tk.StringVar(root, '失败')
        box = ttk.Combobox(root, textvariable=value, values=['失败', '步骤'])
        self.assertEqual((value.get(), box.cget('values')), ('失败', ('失败', '步骤')))


if __name__ == '__main__':
    unittest.main()
