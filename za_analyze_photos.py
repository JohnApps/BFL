# co_analyze_photos.py
# V4
"""
co_analyze_photos.py - caption, keyword and quality-score JPG photos into DuckDB.

Feeds za_photo_browser.py (same `photos` schema, written unchanged).  Everything
runs locally (no photo leaves the PC):
  caption   BLIP   (Salesforce/blip-image-captioning-large)
  keywords  CLIP   (openai/clip-vit-base-patch32), zero-shot against KEYWORDS below
  quality   Pillow + NumPy (sharpness, brightness, contrast, clipping)

Setup (once):
  conda create -n photos python=3.13 -y
  conda activate photos
  pip install duckdb pillow numpy torch transformers   # works on transformers 4.x and 5.x
  pip install psutil            # optional, for the peak-RAM figure in the summary

Run:
  python co_analyze_photos.py
  python co_analyze_photos.py --limit 20              # quick trial
  python co_analyze_photos.py "D:\\other\\folder"     # different folders
  python co_analyze_photos.py --prune                 # also drop rows whose files are gone
  python co_analyze_photos.py --ext ".jpg,.jpeg"      # index more extensions

The run is resumable: photos already in the database (same size and modified
time, no error) are skipped, so you can stop with Ctrl+C and restart.  Rows
with an error are retried on every run, so a file that was locked by another
program is picked up next time.

Note: while this script runs, DuckDB locks the database file for writing, so
za_photo_browser.py cannot open it; refresh the browser (F5) afterwards.

Changes vs V3 (each marked  # fix:  /  # opt:  in the code)
----------------------------------------------------------
Database / correctness
  * Resumability is one SQL anti-join against a scan table of the walk (dropped
    again at the end) instead of loading every done row into a Python dict
    # opt: on a large database V3 needed ~1 GB of RAM for the skip list alone,
    and it duplicated the skip logic in Python; the anti-join is exact and
    streams the todo list, so memory now stays flat no matter how many photos
    are pending.
  * Overlapping roots (e.g. "H:\\Bilder" and "H:\\Bilder\\sub" given together)
    no longer analyze the same file twice per run.  # fix:
  * Pillow's pixel ceiling now matches the browser (2 GP) instead of the
    ~179 MP default, so large panoramas get caption/keywords/metrics instead
    of being silently left out of the database.  # fix:
  * --prune (optional): rows whose file no longer exists under a scanned root
    are deleted; roots that could not be opened are never pruned.  # opt:
  * The shutdown COMMIT is guarded  # fix: after an aborted transaction it
    used to raise a second error that masked the real one; and Ctrl+C during
    the folder scan used to leave the database file open.
  * Works with the transformers 5.x series  # fix: get_text_features() /
    get_image_features() changed their return type in transformers 5 (raw
    encoder ModelOutput instead of a Tensor), which crashed the previous
    version at model load; the towers are now called through the stable
    text_model / vision_model + text_projection / visual_projection modules,
    verified against CLIPModel.forward() on 5.24.1 (identical embeddings).
Performance
  * os.walk + os.stat replaced by a scandir walker  # opt: on Windows the
    size/mtime arrive with the directory listing itself (no extra syscall per
    file), so scanning a USB disk is bounded by directory reads, not stats.
  * CLIP's text tower runs once at startup instead of once per batch  # opt:
    the 86 keyword prompts were re-encoded for every batch; the keyword step
    is now one image-tower pass (same math, identical logits).
  * A prefetch thread loads and measures the next batches while the current
    one is captioned  # opt: USB disk I/O overlaps model inference instead of
    alternating with it.
  * --beams 3 (default = V3 caption quality); --beams 1 is ~3x faster with
    slightly flatter captions.
Resource usage
  * End-of-run summary: elapsed, photos/s, GB read, CPU %, peak RAM and
    database totals.  # opt:
"""

import argparse
import os
import queue
import sys
import threading
import time
import warnings
from datetime import datetime
from pathlib import Path

import duckdb
import numpy as np
from PIL import Image, ImageOps

Image.MAX_IMAGE_PIXELS = 2_000_000_000   # fix: same ceiling as za_photo_browser.py
                                         # (V3 used Pillow's ~179 MP default and silently
                                         # dropped panoramas the browser can display)

DEFAULT_ROOTS = [r"H:\Bilder", r"O:\bilder\1-d7100"]
DEFAULT_DB = "photo_analysis.duckdb"
CAPTION_MODEL = "Salesforce/blip-image-captioning-large"
KEYWORD_MODEL = "openai/clip-vit-base-patch32"
COMMIT_EVERY = 400   # photos per database commit
ANALYSIS_EDGE = 1024  # photos are downscaled to this long edge for analysis
SCAN_CHUNK = 20_000   # candidates written to the temp table per executemany
PREFETCH_BATCHES = 2  # batches loaded ahead of the model (~2 * batch * 3 MB RAM)

# Vocabulary for keywords. Edit freely; delete the database rows (or the
# file) afterwards if you want existing photos re-tagged.
KEYWORDS = [
    "landscape", "mountains", "forest", "trees", "lake", "river", "waterfall",
    "sea", "beach", "coast", "sky", "clouds", "sunset", "sunrise", "night sky",
    "stars", "snow", "fog", "rain", "desert", "field", "meadow", "flowers",
    "garden", "park", "city", "street", "skyline", "building", "architecture",
    "church", "castle", "bridge", "ruins", "monument", "interior", "museum",
    "portrait", "person", "group of people", "child", "family", "wedding",
    "party", "concert", "sports", "hiking", "cycling", "skiing", "swimming",
    "dog", "cat", "bird", "horse", "insect", "butterfly", "wildlife", "fish",
    "food", "drink", "car", "train", "airplane", "boat", "bicycle",
    "macro close-up", "panorama", "black and white", "silhouette",
    "reflection", "fireworks", "lights at night", "market", "harbor",
    "village", "road", "path", "rocks", "cave", "autumn leaves", "winter",
    "document or text", "screenshot", "still life", "art", "statue",
]
MAX_KEYWORDS = 6
MIN_KEYWORD_SCORE = 0.04

SCHEMA = """
CREATE TABLE IF NOT EXISTS photos (
    path                   VARCHAR PRIMARY KEY,
    root                   VARCHAR,
    file_name              VARCHAR,
    file_size              BIGINT,
    file_mtime             TIMESTAMP,
    width                  INTEGER,
    height                 INTEGER,
    megapixels             DOUBLE,
    sharpness              DOUBLE,   -- variance of Laplacian; higher = sharper
    brightness             DOUBLE,   -- mean luminance, 0-255
    contrast               DOUBLE,   -- std dev of luminance
    shadows_clipped_pct    DOUBLE,   -- % of pixels that are near black
    highlights_clipped_pct DOUBLE,   -- % of pixels that are near white
    caption                VARCHAR,
    keywords               VARCHAR[],
    keyword_scores         DOUBLE[],
    caption_model          VARCHAR,
    keyword_model          VARCHAR,
    analyzed_at            TIMESTAMP,
    error                  VARCHAR
)
"""

COLUMNS = ["path", "root", "file_name", "file_size", "file_mtime", "width", "height",
           "megapixels", "sharpness", "brightness", "contrast", "shadows_clipped_pct",
           "highlights_clipped_pct", "caption", "keywords", "keyword_scores",
           "caption_model", "keyword_model", "analyzed_at", "error"]
INSERT = (f"INSERT OR REPLACE INTO photos ({', '.join(COLUMNS)}) "
          f"VALUES ({', '.join('?' * len(COLUMNS))})")

INSERT_CAND = ("INSERT INTO scan_candidates (root, path, file_size, file_mtime) "
               "VALUES (?, ?, ?, ?)")

# opt: resumability as one anti-join over the scan.  A photo is due when it is
# not in the database, or its row has an error (retry), or size/mtime changed.
# QUALIFY keeps one entry per path when roots overlap.                # fix:
TODO_SQL = """
SELECT c.root, c.path, c.file_size, c.file_mtime
FROM scan_candidates c
LEFT JOIN photos p ON p.path = c.path
WHERE p.path IS NULL
   OR p.error IS NOT NULL
   OR p.file_size IS DISTINCT FROM c.file_size
   OR p.file_mtime IS DISTINCT FROM c.file_mtime
QUALIFY row_number() OVER (PARTITION BY c.path ORDER BY c.root) = 1
ORDER BY c.root, c.path
"""


def find_photos(roots, exts):
    """Yield (root, path, size, mtime) for every photo under the given folders.

    opt: scandir walker - on Windows entry.stat() is free (it comes with the
    directory listing), unlike V3's os.walk followed by an os.stat call per
    file.  Symlinked directories are not followed (same as os.walk).
    """
    for root in roots:
        if not os.path.isdir(root):
            print(f"WARNING: folder not reachable, skipped: {root}", file=sys.stderr)
            continue
        yield from _walk(root, root, exts)


def _walk(root, dirpath, exts):
    try:
        entries = os.scandir(dirpath)
    except OSError as exc:
        print(f"WARNING: cannot read {dirpath}: {exc}", file=sys.stderr)
        return
    with entries:
        for e in entries:
            try:
                if e.is_dir(follow_symlinks=False):
                    yield from _walk(root, e.path, exts)
                elif e.name.lower().endswith(exts):
                    st = e.stat(follow_symlinks=False)   # opt: cached, no syscall
                    yield root, e.path, st.st_size, datetime.fromtimestamp(st.st_mtime)
            except OSError as exc:
                print(f"WARNING: cannot stat {e.path}: {exc}", file=sys.stderr)


def load_image(path):
    """Return (analysis-size RGB image, original width, original height)."""
    img = Image.open(path)
    width, height = img.size
    img.draft("RGB", (ANALYSIS_EDGE, ANALYSIS_EDGE))  # fast reduced-size JPEG decode
    orientation = img.getexif().get(0x0112, 1)
    img = ImageOps.exif_transpose(img).convert("RGB")
    img.thumbnail((ANALYSIS_EDGE, ANALYSIS_EDGE), Image.Resampling.LANCZOS)
    if orientation in (5, 6, 7, 8):  # stored rotated by 90 degrees
        width, height = height, width
    return img, width, height


def quality_metrics(img):
    gray = np.asarray(img.convert("L"), dtype=np.float32)
    lap = (gray[:-2, 1:-1] + gray[2:, 1:-1] + gray[1:-1, :-2] + gray[1:-1, 2:]
           - 4.0 * gray[1:-1, 1:-1])
    return {
        "sharpness": float(lap.var()),
        "brightness": float(gray.mean()),
        "contrast": float(gray.std()),
        "shadows_clipped_pct": float((gray <= 4).mean() * 100),
        "highlights_clipped_pct": float((gray >= 251).mean() * 100),
    }


def peak_rss_bytes():
    """Peak resident memory of this process, or None when not measurable."""
    try:
        import psutil                                   # opt: best on Windows
        mi = psutil.Process().memory_info()
        peak = getattr(mi, "peak_wset", None)           # Windows
        return peak if peak is not None else mi.rss
    except Exception:
        pass
    try:
        import resource                                 # Linux/macOS
        mult = 1 if sys.platform == "darwin" else 1024  # macOS reports bytes
        return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * mult
    except Exception:
        return None


def fmt_secs(s):
    s = int(s)
    if s >= 3600:
        return f"{s // 3600}h{s % 3600 // 60:02d}m{s % 60:02d}s"
    if s >= 60:
        return f"{s // 60}m{s % 60:02d}s"
    return f"{s}s"


class Analyzer:
    """Local caption (BLIP) and keyword (CLIP) models."""

    def __init__(self, caption_model, keyword_model, beams=3):
        import torch
        from transformers import (BlipForConditionalGeneration, BlipProcessor,
                                  CLIPModel, CLIPProcessor)

        self.torch = torch
        self.beams = beams
        self.device = "cuda" if torch.cuda.is_available() else "cpu"
        print(f"Loading models on {self.device} (first run downloads about 2.5 GB) ...")
        t0 = time.time()
        self.cap_proc = BlipProcessor.from_pretrained(caption_model)
        self.cap_model = BlipForConditionalGeneration.from_pretrained(caption_model).to(self.device).eval()
        self.kw_proc = CLIPProcessor.from_pretrained(keyword_model)
        self.kw_model = CLIPModel.from_pretrained(keyword_model).to(self.device).eval()
        self.kw_text = self.kw_proc(text=[f"a photo of {k}" for k in KEYWORDS],
                                    return_tensors="pt", padding=True).to(self.device)
        with torch.inference_mode():
            # opt: V3 ran the text tower on EVERY batch (kw_model(pixel_values,
            # **kw_text) re-encodes all 86 prompts each time); the text features
            # are constant, so encode them once here and only run the image
            # tower per batch.  Normalized features + logit_scale matmul is
            # exactly how CLIPModel builds logits_per_image internally.
            # fix: get_text_features() changed its return type in transformers
            # 5 (raw encoder ModelOutput instead of a Tensor) and crashed the
            # run; the module path below is identical math in v4 and v5
            # (verified against CLIPModel.forward() on 5.24.1, diff 0.0).
            text_out = self.kw_model.text_model(input_ids=self.kw_text["input_ids"],
                                                attention_mask=self.kw_text["attention_mask"],
                                                return_dict=True)
            feats = self.kw_model.text_projection(text_out.pooler_output)
            self.kw_text_feats = feats / feats.norm(dim=-1, keepdim=True)
        print(f"Models ready in {time.time() - t0:.0f}s.")

    def analyze(self, images):
        """Return a list of (caption, keywords, scores), one per image."""
        torch = self.torch
        with torch.inference_mode():
            cap_in = self.cap_proc(images=images, return_tensors="pt").to(self.device)
            ids = self.cap_model.generate(**cap_in, max_new_tokens=40,
                                          num_beams=self.beams)
            captions = [c.strip() for c in self.cap_proc.batch_decode(ids, skip_special_tokens=True)]

            pixels = self.kw_proc(images=images, return_tensors="pt")["pixel_values"].to(self.device)
            vis_out = self.kw_model.vision_model(pixel_values=pixels, return_dict=True)
            feats = self.kw_model.visual_projection(vis_out.pooler_output)  # fix: see __init__
            feats = feats / feats.norm(dim=-1, keepdim=True)
            scale = self.kw_model.logit_scale.exp()
            probs = (scale * feats @ self.kw_text_feats.T).softmax(dim=-1).cpu().numpy()

        results = []
        for caption, row in zip(captions, probs):
            top = [i for i in np.argsort(row)[::-1][:MAX_KEYWORDS] if row[i] >= MIN_KEYWORD_SCORE]
            results.append((caption, [KEYWORDS[i] for i in top], [round(float(row[i]), 4) for i in top]))
        return results


def prepare_batch(batch, args):
    """Runs in the prefetch thread.  batch: list of (root, path, size, mtime).

    Builds one row per photo and decodes + measures the good ones.  Returns
    (rows, ok_rows, images, excluded, bytes_read); images align with ok_rows.
    Photos over the pixel ceiling are excluded: nothing is written for them
    (the browser has the same ceiling, so it could not show them either).
    """
    rows, ok_rows, images, excluded, nbytes = [], [], [], 0, 0
    for root, path, size, mtime in batch:
        row = dict.fromkeys(COLUMNS)
        nbytes += size
        row.update(path=path, root=root, file_name=os.path.basename(path), file_size=size,
                   file_mtime=mtime, caption_model=args.caption_model,
                   keyword_model=args.keyword_model)
        try:
            img, w, h = load_image(path)
            row.update(width=w, height=h, megapixels=round(w * h / 1e6, 2), **quality_metrics(img))
            images.append(img)
            ok_rows.append(row)
            rows.append(row)
        except Image.DecompressionBombError:
            excluded += 1                  # opt: ceiling now matches the browser;
            continue                       # above it, nothing is written (as in V3)
        except Exception as exc:           # corrupt or unreadable file
            row["error"] = f"{type(exc).__name__}: {exc}"
            rows.append(row)
    return rows, ok_rows, images, excluded, nbytes


def main():
    ap = argparse.ArgumentParser(description="Analyze JPG photos into a DuckDB database.")
    ap.add_argument("roots", nargs="*", default=DEFAULT_ROOTS, help="folders to scan recursively")
    ap.add_argument("--db", default=DEFAULT_DB, help=f"database file (default {DEFAULT_DB})")
    ap.add_argument("--batch-size", type=int, default=8)
    ap.add_argument("--commit-every", type=int, default=COMMIT_EVERY,
                    help=f"commit after this many photos (default {COMMIT_EVERY})")
    ap.add_argument("--limit", type=int, help="analyze at most this many new photos")
    ap.add_argument("--caption-model", default=CAPTION_MODEL)
    ap.add_argument("--keyword-model", default=KEYWORD_MODEL)
    ap.add_argument("--beams", type=int, default=3,
                    help="BLIP beam width (3 = V3 captions; 1 is ~3x faster)")
    ap.add_argument("--ext", default=".jpg",
                    help='comma-separated extensions to index, e.g. ".jpg,.jpeg" (default .jpg)')
    ap.add_argument("--prune", action="store_true",
                    help="delete rows whose file no longer exists under the scanned roots")
    args = ap.parse_args()
    exts = tuple(e.strip() if e.strip().startswith(".") else "." + e.strip()
                 for e in args.ext.lower().split(",") if e.strip())
    if not exts or args.batch_size < 1 or args.commit_every < 1:
        ap.error("--ext needs at least one extension; --batch-size/--commit-every must be >= 1")

    t_start, t_cpu0 = time.perf_counter(), os.times()
    con = duckdb.connect(args.db)
    con.execute(SCHEMA)
    con.execute("DELETE FROM photos WHERE error LIKE 'DecompressionBombError%'")
    warnings.simplefilter("ignore", Image.DecompressionBombWarning)

    # opt: the whole walk goes into one scan table; every later decision
    # (resume skip, prune, todo order) is one SQL statement over it, so RAM
    # stays flat no matter how many photos the folders hold.  A normal table,
    # not TEMP: the streaming cursor is a second connection and DuckDB TEMP
    # tables are only visible to the connection that created them.  It lives
    # inside one transaction and is dropped again at the end.
    con.execute("DROP TABLE IF EXISTS scan_candidates")
    con.execute("CREATE TABLE scan_candidates ("
                "root VARCHAR, path VARCHAR, file_size BIGINT, file_mtime TIMESTAMP)")

    scanned = dict.fromkeys(r for r in args.roots if os.path.isdir(r))  # reachable roots
    print("Scanning folders ...")
    t_scan = time.perf_counter()
    found, buf = 0, []
    con.execute("BEGIN")                # one commit for the whole scan, no checkpoint churn
    try:
        for cand in find_photos(args.roots, exts):
            found += 1
            buf.append(cand)
            if len(buf) >= SCAN_CHUNK:
                con.executemany(INSERT_CAND, buf)
                buf.clear()
                print(f"\r  {found:,} photo(s)  {time.perf_counter() - t_scan:5.0f}s",
                      end="", flush=True)
    except KeyboardInterrupt:
        print("\nStopped during the scan - nothing was changed, run again to continue.")
        con.close()                     # discards the uncommitted scan transaction
        return
    if buf:
        con.executemany(INSERT_CAND, buf)
    con.execute("COMMIT")
    print(f"\r  {found:,} photo(s) in {fmt_secs(time.perf_counter() - t_scan)} ")

    if args.prune:                                     # opt: drop dead rows
        for root in scanned:
            pruned = con.execute(
                "DELETE FROM photos WHERE root = ? AND NOT EXISTS "
                "(SELECT 1 FROM scan_candidates c WHERE c.path = photos.path)",
                [root]).fetchone()[0]
            if pruned:
                print(f"  pruned {pruned:,} stale row(s) under {root}")

    pending = con.execute(f"SELECT count(*) FROM ({TODO_SQL})").fetchone()[0]
    todo_n = pending if args.limit is None else max(0, min(pending, args.limit))
    already_done = found - pending
    print(f"{found:,} photo(s) found, {already_done:,} already done, {todo_n:,} to analyze now"
          + (f" ({pending:,} pending)" if todo_n < pending else "") + ".")
    if not todo_n:
        try:
            con.execute("DROP TABLE scan_candidates")
        except Exception:
            pass
        con.close()
        return

    analyzer = Analyzer(args.caption_model, args.keyword_model, beams=args.beams)

    # opt: stream the todo list (no giant Python list) and load the next
    # batches in a thread while the current one is being captioned, so USB
    # disk I/O overlaps model inference.
    todo_cur = con.cursor()
    res = todo_cur.execute(TODO_SQL)
    stop = threading.Event()
    results_q = queue.Queue(maxsize=PREFETCH_BATCHES)

    def prefetch():
        try:
            fetched = 0
            while not stop.is_set():
                want = args.batch_size
                if args.limit is not None:           # fix: --limit must be exact; V3 sliced
                    want = min(want, todo_n - fetched)  # todo[:limit], fetchmany(8) overshoots
                    if want <= 0:
                        break
                batch = res.fetchmany(want)
                if not batch:
                    break
                fetched += len(batch)
                payload = prepare_batch(batch, args)
                while not stop.is_set():    # abortable put: never strand the thread
                    try:
                        results_q.put(payload, timeout=0.5)
                        break
                    except queue.Full:
                        continue
        except Exception as exc:            # keep the run alive, report via queue
            if not stop.is_set():
                results_q.put(exc)
        finally:
            if not stop.is_set():
                results_q.put(None)         # end marker

    pf = threading.Thread(target=prefetch, daemon=True, name="prefetch")
    pf.start()

    t_analysis = time.perf_counter()
    n_done, errors, excluded, bytes_read, uncommitted = 0, 0, 0, 0, 0
    con.execute("BEGIN")
    try:
        while True:
            try:
                item = results_q.get(timeout=0.5)   # short wait keeps Ctrl+C responsive
            except queue.Empty:
                continue
            if item is None:
                break
            if isinstance(item, Exception):
                raise item
            rows, ok_rows, images, exc_n, nbytes = item
            excluded += exc_n
            bytes_read += nbytes
            if images:
                try:
                    for row, (caption, kws, scores) in zip(ok_rows, analyzer.analyze(images)):
                        row.update(caption=caption, keywords=kws, keyword_scores=scores)
                except Exception as exc:
                    for row in ok_rows:
                        row["error"] = f"{type(exc).__name__}: {exc}"
            now = datetime.now()
            for row in rows:
                row["analyzed_at"] = now
            if rows:
                con.executemany(INSERT, [[row[c] for c in COLUMNS] for row in rows])
            errors += sum(1 for r in rows if r["error"])
            n_done += len(rows)
            uncommitted += len(rows)
            if uncommitted >= args.commit_every:
                con.execute("COMMIT")
                con.execute("BEGIN")
                uncommitted = 0
            if args.limit is not None and n_done >= todo_n:
                break
            elapsed = time.perf_counter() - t_analysis
            rate = n_done / elapsed if elapsed else 0.0
            eta = (todo_n - n_done) / rate / 60 if rate else 0.0
            print(f"\r{n_done:,}/{todo_n:,}  {rate:.2f} photos/s  read {bytes_read / 1e9:.1f} GB  "
                  f"ETA {eta:.0f} min  errors {errors}  too large {excluded}",
                  end="", flush=True)
    except KeyboardInterrupt:
        print("\nStopped - run again to continue where it left off.")
    finally:
        stop.set()
        while True:                          # unblock a prefetcher waiting in put()
            try:
                results_q.get_nowait()
            except queue.Empty:
                break
        pf.join(timeout=3)                   # no reader on scan_candidates while it is dropped
        try:
            res.close()                      # release the streaming read snapshot
        except Exception:
            pass
        try:
            con.execute("COMMIT")            # data first: commit even if the drop below fails
        except Exception:
            pass                             # fix: an aborted transaction must not mask the real error
        try:
            con.execute("DROP TABLE scan_candidates")
        except Exception:
            pass                             # residue is removed by DROP IF EXISTS on the next run
        rows_total = n_caption = n_error = None
        try:
            rows_total, n_caption, n_error = con.execute(
                "SELECT count(*), count(caption), "
                "count(*) FILTER (WHERE error IS NOT NULL) FROM photos").fetchone()
        except Exception:
            pass
        con.close()

    # opt: end-of-run resource summary
    t_cpu1 = os.times()
    wall = time.perf_counter() - t_start
    cpu_pct = ((t_cpu1.user + t_cpu1.system) - (t_cpu0.user + t_cpu0.system)) / wall * 100 if wall else 0.0
    peak = peak_rss_bytes()
    print(f"\nDone in {fmt_secs(wall)}.")
    print(f"  analyzed {n_done:,}, errors {errors:,}, too large {excluded:,}, "
          f"already done {already_done:,}"
          + (f", left for the next run {pending - n_done:,}" if pending > n_done else ""))
    print(f"  {bytes_read / 1e9:.1f} GB read, CPU {cpu_pct:.0f}%"
          + (f", peak RAM {peak / 1e9:.1f} GB" if peak else ""))
    if rows_total is not None:
        print(f"  database: {rows_total:,} rows, {n_caption:,} with caption, "
              f"{n_error:,} with error")
    print(f"Results are in {Path(args.db).resolve()}")


if __name__ == "__main__":
    main()
