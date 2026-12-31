"""Small shared Tk widgets of the Studio dialogs."""
from ..kernel.vendored import fieldwork_tk as fw


def scale(widget):
    """Pixels per 96 dpi pixel of the screen (at least 1): fonts follow the screen resolution, so fixed sizes must too."""
    return max(1.0, widget.winfo_fpixels('1i') / 96)


def size(window, width, height, minimum=None, at=''):
    """Give a window the size it needs at 96 dpi, scaled to the screen resolution and no larger than the screen."""
    k, screen = scale(window), (window.winfo_screenwidth(), window.winfo_screenheight() - 60)
    w, h = (min(int(v * k), limit) for v, limit in zip((width, height), screen))
    window.geometry('%dx%d%s' % (w, h, at))
    if minimum:
        window.minsize(*(min(int(v * k), limit) for v, limit in zip(minimum, screen)))


class Tooltip:
    """Hover text of a widget: ``text_fn`` is the text or a function returning it (empty = no tooltip)."""

    def __init__(self, widget, text_fn):
        self.widget, self.tip = widget, None
        self.text_fn = text_fn if callable(text_fn) else lambda: text_fn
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


def guard_combobox_wheel(root):
    """A combobox changes its value with the mouse wheel only while it has the keyboard focus; otherwise the wheel
    scrolls the panel under the pointer, so scrolling the sidebar cannot change a device by accident."""
    def scroll_parent(widget, step):
        parent = widget.master
        while parent is not None:
            if parent.winfo_class() == 'Canvas' and str(parent.cget('yscrollcommand')):
                parent.yview_scroll(3 * step, 'units')
                return
            parent = parent.master

    def wheel(event, step=None):
        widget = event.widget
        if step is None:
            step = -1 if event.delta > 0 else 1
        try:
            focused = widget.focus_get() is widget
        except (KeyError, AttributeError):          # focus in a closed popdown
            focused = False
        if focused:
            widget.tk.call('ttk::combobox::Scroll', widget, step)
        else:
            scroll_parent(widget, step)
        return 'break'

    root.bind_class('TCombobox', '<MouseWheel>', wheel)
    root.bind_class('TCombobox', '<Button-4>', lambda e: wheel(e, -1))
    root.bind_class('TCombobox', '<Button-5>', lambda e: wheel(e, 1))
    return wheel
