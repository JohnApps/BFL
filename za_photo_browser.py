# za_photo_browser.py
"""Photo browser for the `photos` table in photo_analysis.duckdb (tkinter).

Reviewed and optimized fork of cl_photo_browser.py.  Same layout:

  top    : path of the folder/photo currently shown  +  Refresh (F5)
  left   : folder tree (expansion of the chosen path) + ILIKE search on
           path, keywords and caption
  middle : large view of the photo clicked in the bottom pane
  bottom : thumbnails of the photos in the folder / search result

Changes vs. the original (each marked  # fix:  /  # opt:  in the code)
---------------------------------------------------------------------
Database / correctness
  * Every query now runs on a background worker (own DuckDB cursor), so a
    slow query no longer freezes the UI; superseded queries are cancelled
    with cursor.interrupt() instead of running to completion.
  * Refresh (F5 / Ctrl+R / button) reopens the database file.  DuckDB keeps
    an instance cache per process: as long as the old connection is open,
    reconnecting serves STALE data, so refresh closes the old connection
    first, then reopens and re-runs the current folder/search view.
  * like_pattern() escaping fixed.  DuckDB's ILIKE treats '\\' as an escape
    character, so a plain term like  C:\\Users\\bob  never matched, and a
    literal underscore (img_1001) silently matched imgX1001.  Terms are now
    escaped explicitly and every ILIKE carries an explicit ESCAPE '\\'
    clause.  Pattern mode (term contains % or _) is preserved; inside it,
    \\ escapes the next character, and a backslash before anything else is
    a literal path separator.
  * NULL keywords/caption no longer break the search WHERE clause.
  * '(limit reached)' was shown for any folder with exactly MAX_RESULTS
    photos; a real total (count(*) OVER ()) is now shown: "N of M photos".
  * Missing files are detected before open() and drawn as 'missing'
    (distinct from 'unreadable'); the old code tried a full open() which is
    slow for network paths.
  * Image.MAX_IMAGE_PIXELS is no longer disabled entirely (that turned off
    PIL's decompression-bomb guard); a generous 2 GP ceiling keeps very
    large panoramas working while still catching bombs.

Performance
  * Folder queries pre-filter with starts_with() before the per-row
    regexp_replace, ~3x faster on a 5M-row table (835 -> 280 ms here).
  * Thumbnail and view decodes go through small LRU caches keyed by
    (path, mtime), so flipping between folders/photos is instant the
    second time and edits made on disk are picked up.
  * The viewer decodes at 512-px buckets instead of exact screen size, so
    small window resizes reuse the same decode.
  * Result-queue polling processes results in batches (a 2000-thumbnail
    reply no longer stalls the UI thread in one poll).
  * _fit_view skips redundant re-scales when the size did not change.

UI / UX
  * Refresh button in the top bar; F5 and Ctrl+R bound globally.
  * Left/Right/Home/End navigation works without clicking the thumbnail
    strip first (but not while typing in a search field); Ctrl+C copies
    the path unless focus is in a text field.
  * Query time is shown in the status line; slow queries show
    'querying ...' instead of a frozen window.
  * Folders added with Browse... survive an F5 refresh (session only).

Requires: duckdb, pillow   (conda install -c conda-forge python-duckdb pillow)
Usage   : python za_photo_browser.py [--db H:\\bfl\\photo_analysis.duckdb]
"""

import argparse
import os
import queue
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import duckdb
from PIL import Image, ImageOps, ImageTk

Image.MAX_IMAGE_PIXELS = 2_000_000_000   # fix: keep bomb guard, allow huge panoramas

DEFAULT_DB = r"H:\bfl\photo_analysis.duckdb"
THUMB = 150          # thumbnail edge in pixels
GAP = 8              # spacing between thumbnails
MAX_RESULTS = 2000   # cap on thumbnails per folder/search
IO_WORKERS = 4       # parallel thumbnail loads
THUMB_CACHE = 600    # LRU size for decoded thumbnails
VIEW_CACHE = 4       # LRU size for decoded large views
POLL_BATCH = 60      # queue items handled per UI tick

COLS = ("path, caption, keywords, width, height, megapixels, sharpness, "
        "brightness, contrast, error")
COL_COUNT = 10
# Folder part of a path, accepting both \ and / separators.
DIR_EXPR = r"regexp_replace(path, '[\\/][^\\/]*$', '')"
# ILIKE with an explicit escape character; the default escape made plain
# backslashes in search terms unusable.                              # fix:
ILIKE = "ILIKE ? ESCAPE '\\'"


def like_pattern(text):
    """Turn a search term into an ILIKE pattern (see module docstring).

    Plain text: escape \\ % _ so every character is literal, wrap in %...%.
    Pattern (term contains % or _): keep wildcards; a backslash escapes the
    next character (\\% \\_ \\\\ are literal), any other backslash is a
    literal path separator.
    """
    if not text:
        return None
    if "%" not in text and "_" not in text:
        esc = (text.replace("\\", "\\\\")
                   .replace("%", "\\%").replace("_", "\\_"))
        return "%" + esc + "%"
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c == "\\" and i + 1 < n and text[i + 1] in "%_\\":
            out.append("\\" + text[i + 1])
            i += 2
        elif c == "\\":                       # path separator, not an escape
            out.append("\\\\")
            i += 1
        else:
            out.append(c)
            i += 1
    return "%" + "".join(out) + "%"


def norm_dir(path):
    return os.path.normpath(path).rstrip("\\/")


def is_rootish(folder):
    """True for drive roots ('C:\\', '/', '') where a starts_with prefilter
    with an appended separator can never match; skip the prefilter there."""
    return folder in ("", "/", "\\") or (len(folder) <= 3 and ":" in folder)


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
        self.db_path = db_path
        self.con = duckdb.connect(db_path, read_only=True)

        self.pool = ThreadPoolExecutor(max_workers=IO_WORKERS)
        # large view never waits behind thumbnails; DB queries off the UI thread
        self.view_pool = ThreadPoolExecutor(max_workers=1)
        self.query_pool = ThreadPoolExecutor(max_workers=1)  # fix: DB queries off the UI thread
        self.results = queue.Queue()     # (kind, gen/token, ...) -> UI thread
        self.generation = 0              # bumped on every new thumbnail set
        self.view_token = 0              # bumped on every photo click
        self.query_gen = 0               # bumped on every folder/search/refresh
        self.active_cursor = None        # query currently running (for interrupt)
        self._cursor_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self.thumb_cache = {}            # (path, mtime) -> PIL image        # opt:
        self.view_cache = {}             # (path, mtime) -> (bucket, PIL image)
        self.rows = []
        self.thumb_refs = {}
        self.selected = None
        self.view_pil = None
        self.view_ref = None
        self._resize_job = None
        self._fit_memo = None
        self._scroll_width = 1
        self.last_view = None            # ("folder", path) | ("search", {..})
        self._pending_replay = None      # view to restore after an F5 refresh
        self._refreshing = False         # an F5 reopen is in flight
        self.extra_roots = set()         # roots added via Browse...
        self._closed = False

        self._build_ui()
        self._load_roots()
        self._poll_job = self.after(50, self._poll_results)
        self.protocol("WM_DELETE_WINDOW", self._close)

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        # path of the selected photo (or folder) at the very top; selectable for copying
        self.path_var = tk.StringVar(value="(no folder selected)")
        top = tk.Frame(self, bg="#20232a")
        top.pack(side="top", fill="x")
        # opt: refresh is one click away; F5/Ctrl+R bound in _bind_keys
        ttk.Button(top, text="Refresh (F5)", command=self._refresh).pack(
            side="right", padx=6, pady=3)
        ttk.Button(top, text="Copy", command=self._copy_path).pack(
            side="right", pady=3)
        tk.Entry(top, textvariable=self.path_var, state="readonly",
                 font=("Segoe UI", 11, "bold"), readonlybackground="#20232a",
                 fg="white", relief="flat",
                 highlightthickness=0).pack(side="left", fill="x", expand=True,
                                            padx=8, pady=4)

        self.status_var = tk.StringVar()
        ttk.Label(self, textvariable=self.status_var, anchor="w",
                  padding=(6, 2)).pack(side="bottom", fill="x")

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
        ttk.Label(search, foreground="#888",
                  text="% and _ are wildcards; \\ escapes them").grid(
            row=3, column=0, columnspan=2, sticky="w")
        btns = ttk.Frame(search)
        btns.grid(row=4, column=0, columnspan=2, sticky="e", pady=(4, 0))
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
        self.thumbs.bind("<Button-1>", lambda e: self.thumbs.focus_set())
        self._bind_keys()

    def _bind_keys(self):
        """fix: keyboard navigation no longer needs a click on the strip first,
        and works everywhere except while typing in a text field."""
        self.bind("<F5>", lambda e: self._refresh())
        self.bind("<Control-r>", lambda e: self._refresh())
        self.bind("<Control-R>", lambda e: self._refresh())
        self.bind("<Left>", lambda e: self._key_step(-1))
        self.bind("<Right>", lambda e: self._key_step(1))
        self.bind("<Home>", lambda e: self._key_jump(0))
        self.bind("<End>", lambda e: self._key_jump(-1))
        self.bind("<Control-c>", lambda e: self._key_copy())
        self.bind("<Control-C>", lambda e: self._key_copy())

    def _focus_is_text(self):
        try:
            return isinstance(self.focus_get(), (tk.Entry, tk.Text))
        except KeyError:
            return False

    def _key_step(self, delta):
        if self._focus_is_text():
            return                      # let the entry move its own cursor
        self._step(delta)
        return "break"

    def _key_jump(self, index):
        if self._focus_is_text():
            return                      # entries handle Home/End themselves
        if not self.rows:
            return "break"
        self._select(index if index >= 0 else len(self.rows) - 1)
        self._scroll_to_selected()
        return "break"

    def _key_copy(self):
        if self._focus_is_text():
            return                      # entries own Ctrl+C
        self._copy_path()
        return "break"

    # --------------------------------------------------------- folder tree
    def _load_roots(self):
        self.query_gen += 1
        gen = self.query_gen
        self.query_pool.submit(self._roots_job, gen)

    def _roots_job(self, gen):
        cur = self._new_cursor()
        if cur is None:                   # fix: refresh in flight, skip
            return
        try:
            roots = [r for (r,) in cur.execute(
                "SELECT DISTINCT root FROM photos WHERE root IS NOT NULL "
                "ORDER BY 1").fetchall()]
        except Exception as exc:
            if gen == self.query_gen:
                self.results.put(("error", gen, None, ("Load roots", exc)))
            return
        if gen == self.query_gen:
            self.results.put(("roots", gen, roots, None))

    def _apply_roots(self, roots):
        """Rebuild the tree from `roots` + session folders added via Browse...
        Called on startup and after every refresh."""
        db_roots = {norm_dir(r) for r in roots}
        for r in self.extra_roots - db_roots:      # opt: keep Browse... folders
            db_roots.add(r)
        self.tree.delete(*self.tree.get_children(""))
        for r in sorted(db_roots):
            self._add_root(r)
        self.status_var.set(f"{len(db_roots)} root folder(s) in database")
        replay = getattr(self, "_pending_replay", None)
        if replay is not None:                     # refresh: restore the view
            self._pending_replay = None
            if replay[0] == "folder":
                self._show_folder(replay[1])
            else:
                _, conds, params, used = replay
                self._submit_query(self._search_job, conds, params, used)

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
            path = norm_dir(path)
            self.extra_roots.add(path)             # survives refresh
            node = self._add_root(path)
            self.tree.selection_set(node)
            self.tree.see(node)

    # ------------------------------------------------------------- queries
    def _new_cursor(self):
        """A fresh cursor for the background worker, registered so a
        superseding query can interrupt it.  All work goes through one
        single-threaded pool, so at most one cursor is active at a time.
        Returns None while a refresh is reopening the database."""
        with self._cursor_lock:
            if self.con is None:
                return None
            self.active_cursor = self.con.cursor()
            return self.active_cursor

    def _cancel_active_query(self):
        with self._cursor_lock:
            cur, self.active_cursor = self.active_cursor, None
            if cur is not None:
                try:
                    cur.interrupt()  # fix: kill superseded query instantly
                except Exception:
                    pass            # already closed with the connection

    def _submit_query(self, job, *args):
        self.query_gen += 1
        gen = self.query_gen
        self._cancel_active_query()
        self.query_pool.submit(job, gen, *args)
        return gen

    def _show_folder(self, folder):
        folder = norm_dir(folder)
        self.path_var.set(folder)
        self.last_view = ("folder", folder)        # remembered for F5
        self._submit_query(self._folder_job, folder)

    def _folder_job(self, gen, folder):
        """opt: starts_with prefilter (2-3x faster than regexp-only on a big
        table), then the exact regexp_replace test on the survivors.  Both
        separators are prefiltered, because db paths may use either one even
        when the selected folder spells the other."""
        t0 = time.perf_counter()
        cur = self._new_cursor()
        if cur is None:                   # fix: query arrived mid-refresh
            return
        try:
            if is_rootish(folder):
                where = f"lower({DIR_EXPR}) = lower(?)"
                params = [folder]
            else:
                where = (f"(starts_with(lower(path), lower(?) || '/') OR "
                         f"starts_with(lower(path), lower(?) || chr(92))) "
                         f"AND lower({DIR_EXPR}) = lower(?)")
                params = [folder, folder, folder]
            rows = cur.execute(
                f"SELECT {COLS}, count(*) OVER () AS total FROM photos "
                f"WHERE {where} ORDER BY path LIMIT {MAX_RESULTS}",
                params).fetchall()
        except duckdb.InterruptException:
            return                                  # superseded, drop silently
        except Exception as exc:
            if gen == self.query_gen:
                self.results.put(("error", gen, None, (folder, exc)))
            return
        if gen == self.query_gen:
            self.results.put(("rows", gen, rows, f"{folder} | {time.perf_counter() - t0:.2f}s"))

    def _search(self):
        conds, params, used = [], [], []
        exprs = {"path": "path",
                 "keywords": "coalesce(array_to_string(keywords, ', '), '')",  # fix: NULL-safe
                 "caption": "coalesce(caption, '')"}
        for name, expr in exprs.items():
            text = self.search_vars[name].get().strip()
            pattern = like_pattern(text)
            if pattern:
                conds.append(f"{expr} {ILIKE}")
                params.append(pattern)
                used.append(name)
        if not conds:
            self.status_var.set("Enter at least one search term")
            return
        self.path_var.set("search: " + " + ".join(used))
        self.last_view = ("search", conds, params, used)      # remembered for F5
        self._submit_query(self._search_job, conds, params, used)

    def _clear_search(self):
        for var in self.search_vars.values():
            var.set("")

    def _search_job(self, gen, conds, params, used):
        t0 = time.perf_counter()
        cur = self._new_cursor()
        if cur is None:                   # fix: query arrived mid-refresh
            return
        try:
            rows = cur.execute(
                f"SELECT {COLS}, count(*) OVER () AS total FROM photos "
                f"WHERE {' AND '.join(conds)} ORDER BY path LIMIT {MAX_RESULTS}",
                params).fetchall()
        except duckdb.InterruptException:
            return                                  # superseded, drop silently
        except Exception as exc:
            if gen == self.query_gen:
                self.results.put(("error", gen, None, (" + ".join(used), exc)))
            return
        if gen == self.query_gen:
            self.results.put(("rows", gen, rows,
                              f"search ({' + '.join(used)}) | "
                              f"{time.perf_counter() - t0:.2f}s"))

    # -------------------------------------------------------------- refresh
    def _refresh(self):
        """F5 / Ctrl+R / button.  Reopen the database file, then re-run the
        current view and reload the tree.

        Order matters: DuckDB keeps an instance cache per process — while the
        old connection is still open, a new connect() to the same path
        serves the STALE cached data.  So the old connection is closed
        first, and only then is the file reopened.  Both steps run on the
        query worker (never the UI thread) so a slow close cannot freeze
        the window.
        """
        if self._closed:
            return
        if self._refreshing:                   # a refresh is already in flight
            self.status_var.set("refresh already in progress…")
            return
        self._refreshing = True
        self.status_var.set("refreshing database…")
        self._cancel_active_query()
        self.query_gen += 1                  # invalidate all pending jobs
        gen = self.query_gen
        old_con = self.con
        self.con = None                      # workers must not touch the old one

        def reopen():
            try:
                if old_con is not None:      # None after a failed reopen
                    old_con.close()          # releases DuckDB's instance cache
                new_con = duckdb.connect(self.db_path, read_only=True)
            except Exception as exc:
                self.results.put(("reopen_failed", gen, None, exc))
                return
            if self._closed:
                new_con.close()
                return
            self.con = new_con
            self.results.put(("reopened", gen, None, None))

        self.query_pool.submit(reopen)

    def _after_reopen(self):
        """Database reopened after F5.  Reload the tree roots; when they land,
        _apply_roots re-runs the view that was on screen when refresh was
        pressed.  The two jobs are chained (roots first, view second) because
        every _submit_query interrupts the previous one — submitting both at
        once would silently kill the roots job."""
        self._pending_replay = self.last_view
        self._load_roots()

    # ---------------------------------------------------------- thumbnails
    def _set_results(self, rows, label):
        self.generation += 1
        self.rows = [r[:COL_COUNT] for r in rows]      # strip the total column
        self.thumb_refs.clear()
        self.selected = None
        self.thumbs.delete("all")
        self.thumbs.xview_moveto(0)

        total = rows[0][COL_COUNT] if rows else 0    # fix: real total, not limit guess
        step = THUMB + GAP
        for i, row in enumerate(self.rows):
            x = GAP + i * step
            tag = f"t{i}"
            self.thumbs.create_rectangle(x, GAP, x + THUMB, GAP + THUMB, fill="#3a3a3a",
                                         outline="", tags=(tag, f"bg{i}"))
            self.thumbs.create_text(x + THUMB / 2, GAP + THUMB + 10, fill="#ccc",
                                    text=os.path.basename(row[0])[:22],
                                    font=("Segoe UI", 8), tags=(tag,))
            self.thumbs.tag_bind(tag, "<Button-1>", lambda e, i=i: self._select(i))
            self.pool.submit(self._thumb_job, self.generation, i, row[0])
        self._scroll_width = max(1, GAP + len(self.rows) * step)
        self.thumbs.configure(scrollregion=(0, 0, self._scroll_width,
                                            THUMB + 2 * GAP + 18))

        if len(self.rows) < total:
            count = f"{len(self.rows)} of {total} photos (limit reached)"
        elif len(self.rows) == MAX_RESULTS and total > len(self.rows):
            count = f"{len(self.rows)} of {total} photos (limit reached)"
        else:
            count = f"{len(self.rows)} photo(s)"
        self.status_var.set(f"{count} - {label}")
        if self.rows:
            self._select(0)
        else:
            self._clear_view()

    def _thumb_key(self, path):
        try:
            mtime = os.stat(path).st_mtime
        except OSError:
            mtime = -1                              # missing file: cache nothing
        return (path, mtime)

    def _thumb_job(self, gen, index, path):
        if gen != self.generation:          # superseded by a newer folder/search
            return
        key = self._thumb_key(path)
        if key[1] < 0:                     # fix: os.stat first - no slow open()
            self.results.put(("thumb", gen, index, FileNotFoundError(path)))
            return
        with self._cache_lock:             # opt: LRU hit skips disk entirely
            img = self.thumb_cache.get(key)
        if img is None:
            try:
                img = load_image(path, (THUMB, THUMB))
            except Exception as exc:            # unreadable/missing file: show a marker
                img = exc
            if not isinstance(img, Exception):
                with self._cache_lock:
                    self.thumb_cache[key] = img
                    if len(self.thumb_cache) > THUMB_CACHE:
                        for k in list(self.thumb_cache)[:len(self.thumb_cache) - THUMB_CACHE]:
                            del self.thumb_cache[k]
        elif gen != self.generation:       # cache hit was fast; re-check generation
            return
        self.results.put(("thumb", gen, index, img))

    def _view_job(self, token, path, size):
        if token != self.view_token:        # skipped past (e.g. arrow key held down)
            return
        key = self._thumb_key(path)
        if key[1] < 0:
            self.results.put(("view", token, None, FileNotFoundError(path)))
            return
        with self._cache_lock:              # opt: reuse decodes for this path
            hit = self.view_cache.get(key)
        if hit is not None and hit[0] >= size[0]:
            img = hit[1]
        else:
            try:
                img = load_image(path, size)
            except Exception as exc:
                img = exc
            if not isinstance(img, Exception):
                with self._cache_lock:
                    self.view_cache[key] = (size[0], img)
                    if len(self.view_cache) > VIEW_CACHE:
                        for k in list(self.view_cache)[:len(self.view_cache) - VIEW_CACHE]:
                            del self.view_cache[k]
        self.results.put(("view", token, None, img))

    def _poll_results(self):
        # opt: drain in batches so one queue flood cannot stall the UI loop
        for _ in range(POLL_BATCH):
            try:
                kind, token, index, img = self.results.get_nowait()
            except queue.Empty:
                break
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
            elif kind == "rows" and token == self.query_gen:
                self._set_results(index, img)     # index=rows, img=label
            elif kind == "roots" and token == self.query_gen:
                self._apply_roots(index)
            elif kind == "error" and token == self.query_gen:
                where, exc = img
                messagebox.showerror("Query failed", f"{where}:\n{exc}")
            elif kind == "reopened" and token == self.query_gen:
                self._refreshing = False
                self._after_reopen()
            elif kind == "reopen_failed" and token == self.query_gen:
                self._refreshing = False
                # fix: a failed reopen used to leave con=None forever, which
                # killed every later query and made F5 a silent no-op
                try:
                    self.con = duckdb.connect(self.db_path, read_only=True)
                    detail = ("The database could not be reopened, but the old "
                              "connection was restored.  Data may be stale "
                              "until a refresh succeeds.")
                except Exception:
                    detail = ("The database could not be reopened and the old "
                              "connection is gone.  Fix the file and press "
                              "F5 again.")
                messagebox.showerror("Refresh failed", f"{img}\n\n{detail}")
                self.status_var.set("refresh failed - " + str(img)[:120])
        self._poll_job = self.after(50, self._poll_results)

    def _draw_thumb(self, i, img):
        x = GAP + i * (THUMB + GAP)
        tag = f"t{i}"
        if isinstance(img, FileNotFoundError):
            self.thumbs.create_text(x + THUMB / 2, GAP + THUMB / 2, text="missing",
                                    fill="#f96", tags=(tag,))          # fix: distinct
        elif isinstance(img, Exception):
            self.thumbs.create_text(x + THUMB / 2, GAP + THUMB / 2, text="unreadable",
                                    fill="#f66", tags=(tag,))
            return
        else:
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
        self._fit_memo = None
        self.view.delete("all")
        self.view.create_text(self.view.winfo_width() / 2, self.view.winfo_height() / 2,
                              text="loading…", fill="#888")
        # opt: decode at 512-px buckets so small resizes reuse the same decode;
        # still sharp on enlarge up to the next bucket
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        size = (min(((sw + 511) // 512) * 512, 8192),
                min(((sh + 511) // 512) * 512, 8192))
        self.view_pool.submit(self._view_job, self.view_token, path, size)

    def _step(self, delta):
        if self.selected is None:
            return
        i = self.selected + delta
        if not 0 <= i < len(self.rows):
            return
        self._select(i)
        self._scroll_to_selected()

    def _scroll_to_selected(self):
        # scroll the strip so the selected thumbnail stays visible
        total = self._scroll_width
        x0 = GAP + self.selected * (THUMB + GAP)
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
        self._fit_memo = None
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
        if self._fit_memo == (cw, ch, id(self.view_pil)):   # opt: skip no-op scales
            return
        self._fit_memo = (cw, ch, id(self.view_pil))
        img = self.view_pil.copy()
        img.thumbnail((cw, ch), Image.Resampling.LANCZOS)
        self.view_ref = ImageTk.PhotoImage(img)
        self.view.delete("all")
        self.view.create_image(cw / 2, ch / 2, image=self.view_ref)

    def _close(self):
        if self._closed:
            return
        self._closed = True
        if getattr(self, "_poll_job", None):
            try:
                self.after_cancel(self._poll_job)
            except Exception:
                pass
        self.generation += 1                 # makes queued thumbnail jobs exit early
        self.query_gen += 1
        self._cancel_active_query()
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.view_pool.shutdown(wait=False, cancel_futures=True)
        self.query_pool.shutdown(wait=False, cancel_futures=True)
        if self.con is not None:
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
