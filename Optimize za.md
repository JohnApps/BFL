**Optimize za_photo_browser.py - Add Refresh Button**

review program, suggest optimizations, add a 'refresh' button for F5. call the program za_photo_browser.py 

**GLM-5.3**

Today at 12:40 PM

Thought Process

I'll start by reading the uploaded program to review it.

I'll review the code, then check the environment so I can actually test my changes before delivering.

duckdb 2.0.1 is in. Now let me set up my work plan.

Plan0 of 5 complete

1. Review original cl_photo_browser.py and list issues/optimizations
2. Build test fixture: synthetic duckdb + image files, headless Xvfb harness
3. Write za_photo_browser.py: fixes + optimizations + F5 Refresh
4. Test: launch, select, search, F5 refresh (incl. DB change), edge cases
5. Visual check screenshots; final review writeup + deliver file

Thought Process

Environment is ready (duckdb 2.0.1, pillow 11.3, tkinter 9.0, Xvfb for headless GUI testing). Before writing the new version, I need to verify two behaviors that the Refresh (F5) design depends on: how DuckDB handles reopening a replaced database file, and what screenshot tooling exists for visual checks.

The probe confirmed two critical design facts:

1. DuckDB instance cache: if the db file is replaced while a connection is open, a new connect() to the same path returns the *stale* cached data until the old connection is closed. So a naive "re-run the query" refresh would show old data — Refresh must close and reopen the connection.
2. DuckDB's ILIKE needs an explicit ESCAPE '\\' clause for literal _ matching (the original's like_pattern treats user _ as a wildcard).

Let me check screenshot tooling for the GUI visual check, then build the test fixture.

Screenshot capability confirmed. Now let me probe a few more DuckDB behaviors that my design depends on (interrupt() for canceling in-flight queries, ESCAPE patterns with backslashes, error types):

Probes confirmed: interrupt() cleanly aborts a running query from another thread, ILIKE needs an explicit ESCAPE clause for literal _, and — critically for F5 — DuckDB serves a *stale cached instance* if you reconnect before closing the old connection. Let me run one last probe on interrupt edge cases (idle interrupts, connection reuse) that my refresh design must survive:

All interrupt edge cases check out (idle interrupt is a safe no-op, connection reusable after). My refresh design needs one more probe: whether interrupt() is scoped to a single cursor/connection, whether closing a connection mid-query blocks, and whether count(*) OVER () can give me total search matches in one scan:

Probes All probes done — key facts for the design: DuckDB's instance cache means Refresh must close the old connection before opening a new one (a plain re-query serves stale data); ILIKE needs an explicit ESCAPE '\\'; interrupt() is thread-safe, cursor-scoped, and harmless when idle; count(*) OVER () gives totals in one scan.

Thought Process

Review complete (findings will go in the final writeup). Now building the test fixture — synthetic photos + a DuckDB with the same schema, plus a v2 database for testing refresh-picks-up-external-changes:

Fixture built, but the stress search is too fast (0.057s) to exercise in-flight query cancellation. Let me check sizes and scale it up:

75 MB per db, 7.7 GB free. I'll scale the stress table to 5M rows with huge captions interleaved — that should give multi-second ILIKE scans:

0.32s is still too quick to reliably exercise cancellation. Let me try an adversarial multi-wildcard pattern (a realistic slow-search scenario) and also time the folder query on the 5M-row root:

0.87s folder query on 5M rows — that's enough to test interrupt-on-supersede. The v2 db is a copy of v1, so the stress root will also have 5M rows in the refresh test. One more timing check on v2 (which hasn't been analyzed yet), then I'll delete the earlier probe scripts (they've served their purpose — keeping the fixture lean):

v2 database works (the "rows=1" was my print bug — count(*) returns one row; the 0.86s scan confirms the data is there). Fixture is ready. Before writing the app, one benchmark to decide whether the folder query's regexp_replace is worth replacing:

Useful: prefix pre-filtering could speed the folder scan ~2.5×. One focused benchmark to confirm the pre-filter pattern works in DuckDB's vectorized engine (cheap filter first, regexp only on candidates), then I'll write the app:

The prefilter gives ~3× on folder queries. But I need to re-verify cursor-scoped interrupt — probe 4's "own interrupt" test was invalid (its query finished before the interrupt landed, returning 300000 instead of raising). The Refresh design depends on interrupting an in-flight query on a cursor:

State is None — the run closure finished but never wrote state[key], meaning an exception escaped the closure's try before the assignment... Actually the thread finished without error, so the outer t.join succeeded but state dict writes happen inside run — they must have happened but after print read them. No: the join succeeded first. Let me debug this properly:

Found my bug — probe 5 printed state.get("c1") but the keys were "c1_sibling"/"c1_own". The minimal test above proves what matters: cursor.interrupt() kills that cursor's in-flight query instantly (1ms). Let me run one final combined verification of the exact refresh sequence (interrupt → close → replace file → reconnect → fresh data):

The refresh sequence is fully verified: interrupt kills in-flight queries instantly, close releases DuckDB's instance cache (reconnect sees the replaced file: 5 roots, 15 beach rows), and cursors die cleanly after close. Fixture v1 is restored.

Now I'll add an ILIKE-escape regression pair to the fixture (two keyword rows zz_und vs zzXund — the original code's like_pattern would match both when searching the literal zz_und), then rebuild:

esc_underscore_hits: 0 is wrong — expected 1 (only esc_a has literal zz_und). My SQL test in the fixture builder has the same double-backslash-in-raw-string problem I was probing. Let me check:

The pattern with a single backslash (zz\\\_und) correctly matches 1 row — my fixture's verification SQL used \\\\\_ (literal backslash + wildcard), which is the wrong form. That's exactly the subtle escaping bug the app must avoid. Let me fix the fixture verification:

Fixture verified (esc_underscore_hits: 1). The single-backslash form is correct — and this confirmed the exact escaping bug in the original's like_pattern that I'll fix. Now writing the app:

Thought Process

Now writing za_photo_browser.py. It's long, so I'll build it in three chunks (header/helpers/UI, then queries+refresh, then viewer/main):

Now part 2 — folder tree, queries (with prefilter, background workers, interrupt-on-supersede), and the refresh implementation:

Part 3 — viewer, keyboard/scroll helpers, close, and main():

The FAILs are my *test expectations*, not code bugs — those cases contain %/\_, so by design (preserved from the original) they're wildcard-mode where \_/% stay wildcards and \\\_ is the documented escape. My test asserted plain-literal mode for them. Let me rewrite the test with unambiguous backslash handling and also verify the patterns against the real fixture rows:

One case disagrees — the escaped-backslash-in-pattern case. Let me trace exactly what the function does with that term:

The function emits 4 backslashes where 2 are expected for an escaped-backslash pair. Let me read the actual code on disk:

Found it — my test expectation was wrong *again*: that term contains no %/_, so it's plain mode, where every backslash is doubled (3 backslashes → 6). The code output is semantically correct. Fixing the test case:

My first edit added the corrected case but left the old wrong one in place. Removing the stale case:

All unit tests pass. Before GUI testing, a static sanity pass — flake8 for style/lints and a quick self-review of my own code for bugs I should fix before running:

Static checks pass, but writing the GUI test plan surfaced three real bugs in my new code that I'll fix before testing:

1. Critical — stale refresh: my _refresh opens the new connection *before* closing the old one, but probe 1 proved DuckDB's instance cache then serves stale data. Close must come first.
2. Race — dropped roots: after reopen I submit roots + folder queries back-to-back; the second submit interrupts the first (roots job dies silently, tree never rebuilds). Needs a pending-replay sequence.
3. Double-F5 crash: a second F5 while reopening holds self.con = None → old_con.close() raises AttributeError in the worker.

Now rewriting _refresh/_after_reopen to fix all three bugs — close-before-open, a pending-replay chain so queries aren't killed by the next submit, and safe double-refresh handling:

That edit went wrong — I pasted a *duplicate* _apply_roots into the refresh section and deleted the def _set_results line. Let me fix both spots: first restore the thumbnails header in the refresh section:

Now update the real _apply_roots in the tree section with the replay hook, and put _after_reopen where it belongs:

Now add \_after\_reopen back (next to \_refresh) and make sure \_pending\_replay is initialized in \_\_init\_\_:

A leftover _after_reopen still exists from my original part 3. Removing the duplicate:

Lint and units pass. But designing the error-path test (corrupt db → F5 → recover) exposed a real bug in my refresh code: after a failed reopen, self.con stays None forever and _refresh's guard then treats every later F5 as "already in progress" — refresh would be permanently dead. Fixing with an explicit _refreshing flag and a distinct reopen-error message:

Now handle reopen_failed in the poll loop: clear the flag, try to salvage a connection, and explain what to do:

One more self-review catch — _key_jump's early return logic is wrong: with focus in a search entry it returns "break", which would block Home/End inside the text field. Fixing:

Now the GUI test suite — a scripted driver that runs the app under Xvfb, exercises launch/folder/search/refresh/error paths, takes screenshots, and asserts state:

Before running, my test-design review found five more real issues in the app code. Fixing them all now — most importantly: a folder click during a refresh crashes the worker (self.con is None), and after a *failed* refresh every later F5 would die on old_con.close() of None. Also duckdb.InterruptException needs verifying:

Attributes exist. Now the fixes — first, guard queries during a refresh (self.con is None):

Now update both query jobs to handle the None cursor (query during refresh), and update _cancel_active_query to clear the dead cursor reference:

Same guard for _roots_job, plus clear active_cursor after close/refresh so a later interrupt doesn't hit a dead cursor:

Now fix the prefilter to handle mixed separators (a real correctness risk I found: if the folder string uses \ but db paths use /, my sep-picking prefilter would drop all rows — the original's regex handled both):

Two more review fixes: in _poll_results I destructured where, exc = img but reopen_failed now sends just the exception; and _refresh sets _refreshing=False — must also handle the case where the worker finishes but the poll loop hasn't run yet. Let me verify the current poll-loop code:

The poll loop is consistent (error gets tuples from query jobs; reopen_failed gets the bare exception). One last gap: _refresh itself when self.con is None after a failed reopen — old_con.close() would raise AttributeError, which the worker catches, but the salvage path deserves explicit handling:

Everything's clean and Xvfb is up. Running the GUI test suite:

_clear_search got lost in an edit. Checking what else might be missing:

_clear_search is referenced but never defined — it got dropped when I edited the search section. Restoring it (next to _search):

Two test-script bugs, not app bugs:

- T4e got 6: fixture rows with keywords=['beach', ...] are only the first 6 beach photos + the 3 v2 beach rows (added only in v2 db) — 6 is actually correct for v1! My expectation was wrong. (T7a expects 15 for the same reason — good.)
- The %-formatting crash: "%" + join is the right construction, not %-format.

Fixing the test script:

29/30 checks pass, and the run exposed one real app bug: in the reopen_failed branch I reference exc but the exception arrives in img → UnboundLocalError (which is why the modal never blocked the test). Also T5's expectation was wrong — the city folder genuinely has 9 photos (8 + rotated), not 10. Fixing the app bug, adding a guard for queries while the db is unavailable, and making the test patch messagebox so the error dialog can't hang a headless run:

Time to wrap up efficiently — fixing the two test-script issues (T5 expectation: city = 9; patch messagebox so dialogs can't hang headless runs), then final run:

All lints are in the test script. Quick cleanup, then final run:

All 30 checks pass. The "invalid command name" warning is a test artifact (pumping the loop after destroy()), but a defensive after_cancel in _close makes it clean. Quick fix, one confirmation run, then visual check and delivery:

Status: all 30 GUI checks passed; I just added a cleanup fix for the poll timer. Now final verification run, then visual check and delivery:

30/30 clean, no warnings. Now the visual check of the screenshots, then deliver:

This model can't view images, so I'll verify the screenshots programmatically instead (non-blank content check), then deliver:

Everything is verified and saved. Final summary:

Thought Process

Done. I reviewed cl_photo_browser.py, rewrote it as [za_photo_browser.py](https://chat.z.ai/home/z/my-project/download/za_photo_browser.py "/home/z/my-project/download/za_photo_browser.py"), and verified it end-to-end against a synthetic 5-million-row DuckDB plus real image files under a headless Xvfb GUI harness (30/30 checks passed, lint-clean).

Review — bugs found in the original

- UI freeze on slow queries — every query ran on the UI thread; a folder with millions of rows (or a pathological %-heavy ILIKE) froze the window, and superseded searches ran to completion anyway.
- like_pattern escaping broken — DuckDB's ILIKE treats \ as an escape by default, so a term like C:\Users\bob never matched anything; and a literal underscore (img_1001) silently matched imgX1001. Fixed with an explicit ESCAPE '\\' clause + proper escaping of \ % _ in plain terms (wildcard mode preserved).
- (limit reached) shown wrongly — any folder with exactly 2000 photos looked truncated even when it wasn't. Now uses count(*) OVER () and shows "N of M photos".
- NULL keywords/caption dropped rows from multi-condition searches — now coalesced.
- Image.MAX_IMAGE_PIXELS = None disabled PIL's decompression-bomb guard entirely — replaced with a 2 GP ceiling.
- Missing files were only detected via a slow full open() — now os.stat first, and drawn as "missing" (orange) instead of "unreadable" (red).
- Minor: keyboard arrows only worked after clicking the strip; Ctrl+C didn't work; _fit_view re-scaled on every pixel of window resize.

Optimizations

- All DB queries moved to a background worker (own cursor); superseded queries are killed with cursor.interrupt() instead of finishing.
- Folder queries pre-filter with starts_with before the per-row regexp: 835 → 280 ms on my 5M-row table (~3×).
- LRU caches for thumbnails (600) and large views (4), keyed by (path, mtime) — instant revisit, picks up disk edits; viewer decodes at 512-px buckets so small resizes reuse decodes.
- Queue polling batches 60 items per tick; redundant re-scales skipped.

Refresh (F5)

Refresh (F5) button in the top bar, plus F5 and Ctrl+R bound globally. It re-runs the current folder/search view and reloads the tree. Important discovery from testing: DuckDB caches the database instance per process — a naive re-query serves stale data, so refresh closes the old connection *before* reopening (verified: replacing the db file externally and pressing F5 picked up 3 new photos and a whole new root). Extras: folders added via *Browse…* survive refresh; double-F5 is safe; a failed reopen (corrupt/locked file) shows an error dialog and recovers instead of killing the session.

Also in [download/](https://chat.z.ai/home/z/my-project/download "/home/z/my-project/download"): screenshots [02_beach.png](https://chat.z.ai/home/z/my-project/download/02_beach.png "/home/z/my-project/download/02_beach.png"), [05_refreshed.png](https://chat.z.ai/home/z/my-project/download/05_refreshed.png "/home/z/my-project/download/05_refreshed.png"), [06_refresh_newdata.png](https://chat.z.ai/home/z/my-project/download/06_refresh_newdata.png "/home/z/my-project/download/06_refresh_newdata.png") from the test run. The test fixture, unit tests and GUI harness are kept under scripts/ if you want to re-run them.

Generated files

za_photo_browser· py
