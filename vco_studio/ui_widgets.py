"""Small shared Tk widgets of the Studio dialogs."""
from . import fieldwork_tk as fw


class Tooltip:
    """Hover text of a widget; ``text_fn`` returns the text (empty = no tooltip)."""

    def __init__(self, widget, text_fn):
        self.widget, self.text_fn, self.tip = widget, text_fn, None
        widget.bind('<Enter>', self.show, add='+')
        widget.bind('<Leave>', self.hide, add='+')
        widget.bind('<ButtonPress>', self.hide, add='+')

    def show(self, _event=None):
        import tkinter as tk
        self.hide()
        text = self.text_fn()
        if not text:
            return
        x = self.widget.winfo_rootx() + 12
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        self.tip = tk.Toplevel(self.widget)
        self.tip.wm_overrideredirect(True)
        self.tip.wm_geometry('+%d+%d' % (x, y))
        tk.Label(self.tip, text=text, justify='left', wraplength=420, background=fw.PANEL, foreground=fw.TEXT,
                 relief='solid', borderwidth=1, padx=8, pady=4).pack()

    def hide(self, _event=None):
        if self.tip is not None:
            try:
                self.tip.destroy()
            except Exception:  # noqa: BLE001 - window already gone
                pass
            self.tip = None


def dialog_header(top, title, subtitle=''):
    """``fw.header`` of a Toplevel dialog with the main window's product accent and fonts (a Toplevel does not carry
    the attributes ``fw.apply`` set on the root)."""
    master = top.master.winfo_toplevel() if top.master is not None else top
    for attr in ('_fw_accent', 'fw_fonts'):
        if hasattr(master, attr) and not hasattr(top, attr):
            setattr(top, attr, getattr(master, attr))
    top.configure(background=fw.BG)
    return fw.header(top, title, subtitle, product=None if hasattr(top, '_fw_accent') else 'vco')
