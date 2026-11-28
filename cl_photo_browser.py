# cl_photo_browser.py
# cl_photo_browser.py
"""Photo browser for the `photos` table in photo_analysis.duckdb (tkinter).

Layout
  top    : path of the folder currently shown
  left   : folder tree (expansion of the chosen path) + ILIKE search on
           path, keywords and caption
  middle : large view of the photo clicked in the bottom pane
  bottom : thumbnails of the photos in the folder / search result

Requires: duckdb, pillow   (conda install -c conda-forge python-duckdb pillow)
Usage   : python photo_browser.py [--db H:\\bfl\\photo_analysis.duckdb]
"""
import argparse
import os
import queue
from concurrent.futures import ThreadPoolExecutor
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import duckdb
from PIL import Image, ImageOps, ImageTk

Image.MAX_IMAGE_PIXELS = None   # allow very large photos (no decompression-bomb warning)

DEFAULT_DB = r"H:\bfl\photo_analysis.duckdb"
THUMB = 150          # thumbnail edge in pixels
GAP = 8              # spacing between thumbnails
MAX_RESULTS = 2000   # cap on thumbnails per folder/search
IO_WORKERS = 4       # parallel thumbnail loads (one per core)

COLS = ("path, caption, keywords, width, height, megapixels, sharpness, "
        "brightness, contrast, error")
# Folder part of a path, accepting both \ and / separators.
DIR_EXPR = r"regexp_replace(path, '[\\/][^\\/]*$', '')"


def like_pattern(text):
    """Wrap plain text in %...%; use the text verbatim if it has wildcards."""
    return text if ("%" in text or "_" in text) else f"%{text}%"


def norm_dir(path):
    return os.path.normpath(path).rstrip("\\/")


def load_image(path, max_size):
    """Open an image off disk, honour EXIF orientation, shrink to max_size."""
    with Image.open(path) as im:
        im.draft("RGB", max_size)            # fast JPEG decode at reduced size
        im = ImageOps.exif_transpose(im)
        im = im.convert("RGB")
        im.thumbnail(max_size, Image.Resampling.LANCZOS)
        return im


class PhotoBrowser(tk.Tk):
    def __init__(self, db_path):
        super().__init__()
        self.title(f"Photo browser - {db_path}")
        self.geometry("1400x900")
        self.con = duckdb.connect(db_path, read_only=True)

        self.pool = ThreadPoolExecutor(max_workers=IO_WORKERS)
        self.view_pool = ThreadPoolExecutor(max_workers=1)   # large view never waits behind thumbnails
        self.results = queue.Queue()     # (kind, generation, index, PIL image | error)
        self.generation = 0              # bumped on every new thumbnail set
        self.view_token = 0              # bumped on every photo click
        self.rows = []
        self.thumb_refs = {}
        self.selected = None
        self.view_pil = None
        self.view_ref = None
        self._resize_job = None

        self._build_ui()
        self._load_roots()
        self.after(50, self._poll_results)
        self.protocol("WM_DELETE_WINDOW", self._close)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        # 4. path of the selected photo (or folder) at the very top; selectable for copying
        self.path_var = tk.StringVar(value="(no folder selected)")
        top = tk.Frame(self, bg="#20232a")
        top.pack(side="top", fill="x")
        ttk.Button(top, text="Copy", command=self._copy_path).pack(side="right", padx=6, pady=3)
        tk.Entry(top, textvariable=self.path_var, state="readonly", font=("Segoe UI", 11, "bold"),
                 readonlybackground="#20232a", fg="white", relief="flat",
                 highlightthickness=0).pack(side="left", fill="x", expand=True, padx=8, pady=4)

        self.status_var = tk.StringVar()
        ttk.Label(self, textvariable=self.status_var, anchor="w", padding=(6, 2)).pack(
            side="bottom", fill="x")

        outer = ttk.PanedWindow(self, orient="horizontal")
        outer.pack(fill="both", expand=True)

        # 1. left pane: folder tree + search
        left = ttk.Frame(outer, padding=4)
        outer.add(left, weight=0)

        tree_hdr = ttk.Frame(left)
        tree_hdr.pack(fill="x")
        ttk.Label(tree_hdr, text="Folders").pack(side="left")
        ttk.Button(tree_hdr, text="Browse…", command=self._browse).pack(side="right")

        tree_frame = ttk.Frame(left)
        tree_frame.pack(fill="both", expand=True, pady=(2, 6))
        self.tree = ttk.Treeview(tree_frame, show="tree", selectmode="browse")
        ysb = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        xsb = ttk.Scrollbar(tree_frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        ysb.grid(row=0, column=1, sticky="ns")
        xsb.grid(row=1, column=0, sticky="ew")
        tree_frame.rowconfigure(0, weight=1)
        tree_frame.columnconfigure(0, weight=1)
        self.tree.bind("<<TreeviewOpen>>", self._on_tree_open)
        self.tree.bind("<<TreeviewSelect>>", self._on_tree_select)

        search = ttk.LabelFrame(left, text="Search (ILIKE)", padding=6)
        search.pack(fill="x")
        self.search_vars = {}
        for r, name in enumerate(("path", "keywords", "caption")):
            ttk.Label(search, text=name.capitalize()).grid(row=r, column=0, sticky="w", pady=2)
            var = tk.StringVar()
            ent = ttk.Entry(search, textvariable=var, width=28)
            ent.grid(row=r, column=1, sticky="ew", pady=2)
            ent.bind("<Return>", lambda e: self._search())
            self.search_vars[name] = var
        search.columnconfigure(1, weight=1)
        btns = ttk.Frame(search)
        btns.grid(row=3, column=0, columnspan=2, sticky="e", pady=(4, 0))
        ttk.Button(btns, text="Clear", command=self._clear_search).pack(side="right")
        ttk.Button(btns, text="Search", command=self._search).pack(side="right", padx=4)

        # right side: 3. large viewer (middle) above 2. thumbnails (bottom)
        right = ttk.PanedWindow(outer, orient="vertical")
        outer.add(right, weight=1)

        viewer = ttk.Frame(right)
        right.add(viewer, weight=1)
        self.view = tk.Canvas(viewer, bg="#111", highlightthickness=0)
        self.view.pack(fill="both", expand=True)
        self.view.bind("<Configure>", self._on_view_resize)
        self.info_var = tk.StringVar()
        ttk.Label(viewer, textvariable=self.info_var, anchor="w", justify="left",
                  wraplength=1000, padding=(6, 4)).pack(fill="x")

        bottom = ttk.Frame(right, height=THUMB + 2 * GAP + 40)
        right.add(bottom, weight=0)
        self.thumbs = tk.Canvas(bottom, height=THUMB + 2 * GAP + 18, bg="#2b2b2b",
                                highlightthickness=0)
        tsb = ttk.Scrollbar(bottom, orient="horizontal", command=self.thumbs.xview)
        self.thumbs.configure(xscrollcommand=tsb.set)
        self.thumbs.pack(fill="both", expand=True)
        tsb.pack(fill="x")
        self.thumbs.bind("<MouseWheel>", lambda e: self.thumbs.xview_scroll(
            -1 if e.delta > 0 else 1, "pages" if e.state & 0x1 else "units"))
        # arrow keys move between thumbnails once the strip has focus (click a thumbnail)
        self.thumbs.bind("<Button-1>", lambda e: self.thumbs.focus_set())
        self.thumbs.bind("<Left>", lambda e: self._step(-1))
        self.thumbs.bind("<Right>", lambda e: self._step(1))

    # --------------------------------------------------------- folder tree
    def _load_roots(self):
        roots = [r for (r,) in self.con.execute(
            "SELECT DISTINCT root FROM photos WHERE root IS NOT NULL ORDER BY 1").fetchall()]
        for r in roots:
            self._add_root(r)
        self.status_var.set(f"{len(roots)} root folder(s) in database")

    def _add_root(self, path):
        node = self.tree.insert("", "end", text=path, values=(path,), open=False)
        self._add_placeholder(node, path)
        return node

    def _add_placeholder(self, node, path):
        try:
            if any(e.is_dir() for e in os.scandir(path)):
                self.tree.insert(node, "end", text="…", values=("",))
        except OSError:
            pass  # drive not mounted / no access: node just has no children

    def _on_tree_open(self, _event):
        node = self.tree.focus()
        children = self.tree.get_children(node)
        if len(children) == 1 and self.tree.item(children[0], "text") == "…":
            self.tree.delete(children[0])
            path = self.tree.item(node, "values")[0]
            try:
                subdirs = sorted((e for e in os.scandir(path) if e.is_dir()
                                  and not e.name.startswith(("$", "."))),
                                 key=lambda e: e.name.lower())
            except OSError as exc:
                self.status_var.set(f"Cannot read {path}: {exc}")
                return
            for e in subdirs:
                child = self.tree.insert(node, "end", text=e.name, values=(e.path,))
                self._add_placeholder(child, e.path)

    def _on_tree_select(self, _event):
        sel = self.tree.selection()
        if not sel:
            return
        path = self.tree.item(sel[0], "values")[0]
        if path:
            self._show_folder(path)

    def _browse(self):
        path = filedialog.askdirectory(title="Choose photo folder")
        if path:
            node = self._add_root(os.path.normpath(path))
            self.tree.selection_set(node)
            self.tree.see(node)

    # ------------------------------------------------------------- queries
    def _show_folder(self, folder):
        folder = norm_dir(folder)
        self.path_var.set(folder)
        rows = self.con.execute(
            f"SELECT {COLS} FROM photos WHERE lower({DIR_EXPR}) = lower(?) "
            f"ORDER BY path LIMIT {MAX_RESULTS}", [folder]).fetchall()
        self._set_results(rows, f"{folder}")

    def _search(self):
        conds, params = [], []
        exprs = {"path": "path",
                 "keywords": "array_to_string(keywords, ', ')",
                 "caption": "caption"}
        for name, expr in exprs.items():
            text = self.search_vars[name].get().strip()
            if text:
                conds.append(f"{expr} ILIKE ?")
                params.append(like_pattern(text))
        if not conds:
            self.status_var.set("Enter at least one search term")
            return
        try:
            rows = self.con.execute(
                f"SELECT {COLS} FROM photos WHERE {' AND '.join(conds)} "
                f"ORDER BY path LIMIT {MAX_RESULTS}", params).fetchall()
        except duckdb.Error as exc:
            messagebox.showerror("Search failed", str(exc))
            return
        self._set_results(rows, "search")

    def _clear_search(self):
        for var in self.search_vars.values():
            var.set("")

    # ---------------------------------------------------------- thumbnails
    def _set_results(self, rows, label):
        self.generation += 1
        gen = self.generation
        self.rows = rows
        self.thumb_refs.clear()
        self.selected = None
        self.thumbs.delete("all")
        self.thumbs.xview_moveto(0)

        step = THUMB + GAP
        for i, row in enumerate(rows):
            x = GAP + i * step
            tag = f"t{i}"
            self.thumbs.create_rectangle(x, GAP, x + THUMB, GAP + THUMB, fill="#3a3a3a",
                                         outline="", tags=(tag, f"bg{i}"))
            self.thumbs.create_text(x + THUMB / 2, GAP + THUMB + 10, fill="#ccc",
                                    text=os.path.basename(row[0])[:22], font=("Segoe UI", 8),
                                    tags=(tag,))
            self.thumbs.tag_bind(tag, "<Button-1>", lambda e, i=i: self._select(i))
            self.pool.submit(self._thumb_job, gen, i, row[0])
        self.thumbs.configure(scrollregion=(0, 0, GAP + len(rows) * step, THUMB + 2 * GAP + 18))

        more = " (limit reached)" if len(rows) == MAX_RESULTS else ""
        self.status_var.set(f"{len(rows)} photo(s){more} - {label}")
        if rows:
            self._select(0)
        else:
            self._clear_view()

    def _thumb_job(self, gen, index, path):
        if gen != self.generation:          # superseded by a newer folder/search
            return
        try:
            img = load_image(path, (THUMB, THUMB))
        except Exception as exc:            # unreadable/missing file: show a marker
            img = exc
        self.results.put(("thumb", gen, index, img))

    def _view_job(self, token, path, size):
        if token != self.view_token:        # skipped past (e.g. arrow key held down)
            return
        try:
            img = load_image(path, size)
        except Exception as exc:
            img = exc
        self.results.put(("view", token, None, img))

    def _poll_results(self):
        try:
            while True:
                kind, token, index, img = self.results.get_nowait()
                if kind == "thumb" and token == self.generation:
                    self._draw_thumb(index, img)
                elif kind == "view" and token == self.view_token:
                    if isinstance(img, Exception):
                        self.view_pil = None
                        self.view.delete("all")
                        self.view.create_text(self.view.winfo_width() / 2,
                                              self.view.winfo_height() / 2, fill="#f66",
                                              text=f"Cannot open image:\n{img}")
                    else:
                        self.view_pil = img
                        self._fit_view()
        except queue.Empty:
            pass
        self.after(50, self._poll_results)

    def _draw_thumb(self, i, img):
        x = GAP + i * (THUMB + GAP)
        tag = f"t{i}"
        if isinstance(img, Exception):
            self.thumbs.create_text(x + THUMB / 2, GAP + THUMB / 2, text="unreadable",
                                    fill="#f66", tags=(tag,))
            return
        ref = ImageTk.PhotoImage(img)
        self.thumb_refs[i] = ref
        self.thumbs.create_image(x + THUMB / 2, GAP + THUMB / 2, image=ref, tags=(tag,))
        self.thumbs.tag_raise("sel")

    # -------------------------------------------------------------- viewer
    def _select(self, i):
        self.selected = i
        self.thumbs.delete("sel")
        x = GAP + i * (THUMB + GAP)
        self.thumbs.create_rectangle(x - 3, GAP - 3, x + THUMB + 3, GAP + THUMB + 3,
                                     outline="#4da3ff", width=3, tags=("sel",))

        path, caption, keywords, w, h, mp, sharp, bright, contrast, error = self.rows[i]
        self.path_var.set(path)
        parts = [path]
        if w and h:
            parts.append(f"{w}×{h}" + (f"  {mp:.1f} MP" if mp else ""))
        metrics = [f"{n} {v:.1f}" for n, v in
                   (("sharpness", sharp), ("brightness", bright), ("contrast", contrast))
                   if v is not None]
        if metrics:
            parts.append("  ".join(metrics))
        text = "    ".join(parts)
        if caption:
            text += f"\nCaption: {caption}"
        if keywords:
            text += f"\nKeywords: {', '.join(keywords)}"
        if error:
            text += f"\nError: {error}"
        self.info_var.set(text)

        self.view_token += 1
        self.view_pil = None
        self.view.delete("all")
        self.view.create_text(self.view.winfo_width() / 2, self.view.winfo_height() / 2,
                              text="loading…", fill="#888")
        # decode at screen size so later window enlargements still look sharp
        size = (self.winfo_screenwidth(), self.winfo_screenheight())
        self.view_pool.submit(self._view_job, self.view_token, path, size)

    def _step(self, delta):
        if self.selected is None:
            return
        i = self.selected + delta
        if not 0 <= i < len(self.rows):
            return
        self._select(i)
        # scroll the strip so the selected thumbnail stays visible
        total = GAP + len(self.rows) * (THUMB + GAP)
        x0 = GAP + i * (THUMB + GAP)
        width = self.thumbs.winfo_width()
        left = self.thumbs.canvasx(0)
        if x0 - GAP < left:
            self.thumbs.xview_moveto((x0 - GAP) / total)
        elif x0 + THUMB + GAP > left + width:
            self.thumbs.xview_moveto((x0 + THUMB + GAP - width) / total)

    def _copy_path(self):
        self.clipboard_clear()
        self.clipboard_append(self.path_var.get())
        self.status_var.set(f"Copied: {self.path_var.get()}")

    def _clear_view(self):
        self.view_token += 1
        self.view_pil = None
        self.view.delete("all")
        self.info_var.set("")

    def _on_view_resize(self, _event):
        if self._resize_job:
            self.after_cancel(self._resize_job)
        self._resize_job = self.after(80, self._fit_view)

    def _fit_view(self):
        self._resize_job = None
        if self.view_pil is None:
            return
        cw, ch = max(self.view.winfo_width(), 1), max(self.view.winfo_height(), 1)
        img = self.view_pil.copy()
        img.thumbnail((cw, ch), Image.Resampling.LANCZOS)
        self.view_ref = ImageTk.PhotoImage(img)
        self.view.delete("all")
        self.view.create_image(cw / 2, ch / 2, image=self.view_ref)

    def _close(self):
        self.generation += 1                 # makes queued thumbnail jobs exit early
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.view_pool.shutdown(wait=False, cancel_futures=True)
        self.con.close()
        self.destroy()


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=DEFAULT_DB, help=f"DuckDB file (default {DEFAULT_DB})")
    args = ap.parse_args()
    if not os.path.exists(args.db):
        raise SystemExit(f"Database not found: {args.db}")
    PhotoBrowser(args.db).mainloop()


if __name__ == "__main__":
    main()
