# gui/gui_picker_popup.py
"""
Reusable dark-mode scrollable popup list picker (tk.Toplevel + tk.Listbox + CTkScrollbar)
anchored below a trigger/selector button with keyboard, mouse-wheel, focus-out, and
screen-edge clamping support.
"""
import tkinter as tk
import customtkinter as ctk


def close_picker_popup(win):
    """Safely destroys a popup Toplevel if it still exists."""
    if win is not None:
        try:
            if win.winfo_exists():
                win.destroy()
        except Exception:
            pass


def open_scrollable_picker_popup(
    parent_app,
    anchor_widget,
    header_text: str,
    items: list,
    on_pick,
    on_close=None,
    min_width: int = 370,
    max_visible_rows: int = 8,
):
    """
    Opens a dark-mode scrollable popup list below `anchor_widget` and returns the `tk.Toplevel`
    (or `None` if `items` is empty or `anchor_widget` no longer exists).

    Each item dict in `items` supports:
      - 'label': str (required)
      - 'fg': str (optional item text color)
      - 'selected': bool (optional initial selection highlight)
      - arbitrary payload keys passed back to `on_pick(item_dict)`
    """
    if not items or anchor_widget is None or not anchor_widget.winfo_exists():
        return None

    win = tk.Toplevel(parent_app)
    win.withdraw()
    win.overrideredirect(True)
    try:
        win.attributes("-topmost", True)
    except Exception:
        pass
    win.configure(bg="#37474F")

    def _dismiss():
        close_picker_popup(win)
        if callable(on_close):
            try:
                on_close(win)
            except Exception:
                pass

    def _close_if_unfocused():
        if not win.winfo_exists():
            return
        try:
            foc = win.focus_get()
            if foc is None or foc.winfo_toplevel() is not win:
                _dismiss()
        except Exception:
            _dismiss()

    outer = tk.Frame(win, bg="#13181D", bd=0, highlightthickness=0)
    outer.pack(fill="both", expand=True, padx=1, pady=1)

    hdr = tk.Label(
        outer,
        text=header_text,
        bg="#1B232B",
        fg="#80CBC4",
        font=("Consolas", 9, "bold"),
        anchor="w",
        padx=8,
        pady=3,
    )
    hdr.pack(fill="x")

    list_wrap = tk.Frame(outer, bg="#181E24", bd=0, highlightthickness=0)
    list_wrap.pack(fill="both", expand=True, padx=2, pady=2)

    vis_rows = min(max_visible_rows, max(3, len(items)))
    lb = tk.Listbox(
        list_wrap,
        bg="#181E24",
        fg="#E0E6ED",
        selectbackground="#0277BD",
        selectforeground="#FFFFFF",
        font=("Consolas", 10),
        activestyle="none",
        borderwidth=0,
        highlightthickness=0,
        exportselection=False,
        height=vis_rows,
        width=48,
    )
    sb = ctk.CTkScrollbar(list_wrap, orientation="vertical", width=12, command=lb.yview)
    lb.configure(yscrollcommand=sb.set)
    lb.pack(side="left", fill="both", expand=True, padx=(4, 0), pady=2)
    sb.pack(side="right", fill="y", padx=2, pady=2)

    sel_idx = 0
    for idx, it in enumerate(items):
        lb.insert("end", f" {it['label']}")
        if it.get("fg"):
            try:
                lb.itemconfig(idx, fg=it["fg"])
            except tk.TclError:
                pass
        if it.get("selected"):
            sel_idx = idx
    lb.selection_set(sel_idx)
    lb.see(sel_idx)

    def _choose(_evt=None):
        cur = lb.curselection()
        pick_i = cur[0] if cur else -1
        _dismiss()
        if 0 <= pick_i < len(items):
            on_pick(items[pick_i])

    def _on_wheel(evt):
        delta = -1 if getattr(evt, "delta", 0) > 0 else 1
        lb.yview_scroll(delta, "units")
        return "break"

    lb.bind("<ButtonRelease-1>", _choose)
    lb.bind("<Return>", _choose)
    lb.bind("<Escape>", lambda _e: _dismiss())
    lb.bind("<MouseWheel>", _on_wheel)
    win.bind("<Escape>", lambda _e: _dismiss())
    lb.bind("<FocusOut>", lambda _e: win.after(120, _close_if_unfocused))

    win.update_idletasks()
    req_w = max(anchor_widget.winfo_width(), min_width)
    req_h = win.winfo_reqheight()
    rx = anchor_widget.winfo_rootx()
    ry = anchor_widget.winfo_rooty() + anchor_widget.winfo_height() + 2
    scr_w = win.winfo_screenwidth()
    scr_h = win.winfo_screenheight()
    if rx + req_w > scr_w - 8:
        rx = max(8, scr_w - req_w - 8)
    if ry + req_h > scr_h - 40:
        ry = max(8, anchor_widget.winfo_rooty() - req_h - 2)
    win.geometry(f"{req_w}x{req_h}+{rx}+{ry}")
    win.deiconify()
    lb.focus_set()
    return win
