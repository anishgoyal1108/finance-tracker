"""Downloads watcher/sweeper: find statement and export files, wait until they settle, sniff the
source, parse, archive into the store's raw/<source>/ and import into the ledger.

    files = ingest.settle(ingest.candidates(M.paths().downloads))
    res = ingest.run(files, rules, conn, dry=False)

Archived files are raw/<source>/<YYYYMMDD>_<sha8>_<original name> in the shared store (dirs
755, files 644; they travel with the vault) and are never overwritten; raw/_failed/ keeps
files a parser rejected; deposit-account statements are archived without parsing. A standby
machine does not import: forward() moves recognized downloads into the store's inbox/ under the
same naming, and the elected machine's run(None) imports them from there (archive, then remove).
Parsers and sniffers are resolved at call time (importlib)
through PARSERS and SNIFFERS, so a missing parser module never breaks the sweep and tests can
put callables there. Logs carry counts and statuses only (tracebacks go to logs/ through
M.log_exc); file names in results are digit-masked. Read-only toward money. Stdlib only.
"""
from __future__ import annotations

import datetime as dt
import errno
import importlib
import os
import re
import shutil
import sqlite3
import stat
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import ledger
import model as M

GLOBS = ("eStmt_*.pdf", "YearEndSummary_*.pdf", "*account*.csv", "Portfolio_Positions_*.csv",
         "History_for_Account_*.csv", "Accounts_History*.csv")

# source -> (module, function), imported on first use; tests may put callables here instead.
PARSERS: dict = {
    "bofa-csv": ("bofa", "parse_csv"),
    "bofa-estmt": ("bofa", "parse_estmt"),
    "bofa-yes": ("bofa", "parse_yes"),
    "fidelity-positions": ("fidelity", "parse_positions"),
    "fidelity-history": ("fidelity", "parse_history"),
    "simplefin": ("simplefin", "parse_pull"),  # ledger.rebuild only: parse_pull(data, rules, fetched_at)
}
SNIFFERS: dict = {
    "csv": ("bofa", "sniff_csv"),       # -> bool
    "pdf": ("bofa", "sniff_pdf"),       # -> 'bofa-estmt' | 'bofa-estmt-deposit' | 'bofa-yes' | None
    "fidelity": ("fidelity", "sniff"),  # -> 'fidelity-positions' | 'fidelity-history' | None
}
DEPOSIT = "bofa-estmt-deposit"  # deposit-account statements: archived, never parsed
FAILED = "_failed"
PARTIAL_SUFFIXES = (".part", ".crdownload", ".download", ".tmp")
SIBLING_SUFFIXES = (".part", ".crdownload", ".download")
SETTLE_SECONDS = 3.0  # a file is settled once (size, mtime_ns) stayed the same this long
POLL_SECONDS = 1.0

_ARCHIVED = re.compile(r"^(\d{8})_([0-9a-f]{8})(?:-\d+)?_(.+)$")
_PDF_SOURCES = ("bofa-estmt", DEPOSIT, "bofa-yes")
_FIDELITY_SOURCES = ("fidelity-positions", "fidelity-history")


# ------------------------------------------------------------------ discovery
def candidates(downloads: Path) -> list[Path]:
    """Regular files directly in `downloads` matching GLOBS (no partial-download names),
    oldest mtime first."""
    d = Path(downloads)
    if not d.is_dir():
        return []
    found: dict[Path, int] = {}
    for pattern in GLOBS:
        for p in d.glob(pattern):
            if p in found or p.name.endswith(PARTIAL_SUFFIXES):
                continue
            try:
                st = p.lstat()
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                found[p] = st.st_mtime_ns
    return sorted(found, key=lambda p: (found[p], p.name))


def settle(paths: list[Path], max_wait: float = 300) -> list[Path]:
    """Wait (polling every POLL_SECONDS) until every file is settled: size > 0, no
    <name>.part/.crdownload/.download sibling, and (size, mtime_ns) unchanged for SETTLE_SECONDS
    (observed, or implied by an older mtime since every write bumps it). Returns the settled
    files once all are, or whatever is settled when max_wait runs out."""
    items = list(dict.fromkeys(Path(p) for p in paths))
    if not items:
        return []
    t0 = time.monotonic()
    seen: dict[Path, tuple[tuple[int, int], float]] = {}
    while True:
        now, wall = time.monotonic(), time.time()
        ready = []
        for p in list(items):
            sig = _signature(p)
            if sig is None and not _partial_sibling(p):
                # missing (a cancelled download, or moved away): stop waiting for it
                items.remove(p)
                seen.pop(p, None)
                continue
            if sig is None or sig[0] <= 0 or _partial_sibling(p):
                seen.pop(p, None)
                continue
            if p not in seen or seen[p][0] != sig:
                seen[p] = (sig, now)
            if max(now - seen[p][1], wall - sig[1] / 1e9) >= SETTLE_SECONDS:
                ready.append(p)
        left = max_wait - (now - t0)
        if len(ready) == len(items) or left <= 0:
            break
        time.sleep(min(POLL_SECONDS, left))
    if len(ready) < len(items):
        M.log(f"ingest: {len(items) - len(ready)} file(s) not settled after {max_wait:g}s, skipped this run")
    return ready


def sniff(path: Path) -> str | None:
    """Source key for a file, or None when no parser claims it: .csv -> bofa.sniff_csv ->
    'bofa-csv', else fidelity.sniff; .pdf -> bofa.sniff_pdf. A missing or failing sniffer
    counts as 'not mine'."""
    p = Path(path)
    ext = p.suffix.lower()
    if ext == ".csv":
        if _sniff_with("csv", p):
            return "bofa-csv"
        r = _sniff_with("fidelity", p)
        return r if r in _FIDELITY_SOURCES else None
    if ext == ".pdf":
        r = _sniff_with("pdf", p)
        return r if r in _PDF_SOURCES else None
    return None


def parser_for(source: str):
    """The parse function for `source` (KeyError/ImportError/AttributeError if unavailable)."""
    return _resolve(PARSERS[source])


# ---------------------------------------------------------------------- import
def run(files: list[Path] | None, rules: dict, conn, dry: bool) -> dict:
    """Import files (None: the settled candidates in Downloads plus the files waiting in the
    store's inbox/, waiting at most $FINANCE_SETTLE_MAX seconds, default 30). Higher-ranked
    sources go first, so a row both a statement and a lower-ranked export contain keeps the
    statement's rank. Per file: imported (archived + inserted) | duplicate (sha already imported:
    archived, download removed) | archived (deposit statement) | failed (moved to raw/_failed/) |
    not-mine (left in place) | dry-ok | dry-fail (dry: nothing is moved or written). Returns
    {'new','dup','failed','rejected','files':[{'name','status','source','rows','new','dup'}]}."""
    if files is None:
        files = settle(candidates(M.paths().downloads) + inbox_files(), max_wait=_settle_max())
    if conn is None and not dry:
        raise ValueError("ingest.run needs a ledger connection unless dry")
    queue = []
    for i, f in enumerate(dict.fromkeys(Path(os.path.abspath(x)) for x in files)):
        src = sniff(f)
        queue.append((-M.RANK.get(src, 0) if src else 1, i, f, src))
    queue.sort(key=lambda q: q[:2])
    out = {"new": 0, "dup": 0, "failed": 0, "rejected": 0, "files": []}
    for _, _, f, src in queue:
        rec = _process(f, src, rules, conn, dry)
        out["files"].append(rec)
        out["new"] += rec["new"]
        out["dup"] += rec["dup"]
        out["failed"] += rec["status"] in ("failed", "dry-fail")
        out["rejected"] += rec["status"] == "not-mine"
    return out


def inbox_files() -> list[Path]:
    """Regular files waiting in the store's inbox/ (forwarded by a standby machine, or dropped
    there by hand), oldest first. A forwarded file is named <YYYYMMDD>_<sha8>[-n]_<original>;
    while its bytes don't match that sha8 it is still syncing and is left for a later run."""
    try:
        entries = list(M.paths().inbox.iterdir())
    except OSError:
        return []
    found: dict[Path, int] = {}
    syncing = 0
    for p in entries:
        if p.name.startswith(".") or p.name.endswith(PARTIAL_SUFFIXES):
            continue
        try:
            st = p.lstat()
            if not stat.S_ISREG(st.st_mode):
                continue
            parts = archive_parts(p.name)
            if parts and not M.sha256_file(p).startswith(parts[1]):
                syncing += 1
                continue
        except OSError:
            continue
        found[p] = st.st_mtime_ns
    if syncing:
        M.log(f"ingest: {syncing} inbox file(s) still syncing, left for the next run")
    return sorted(found, key=lambda p: (found[p], p.name))


def forward(files: list[Path] | None, dry: bool = False) -> dict:
    """Standby machine: move recognized statement/export files (None: the settled candidates in
    Downloads) into the store's inbox/ as <YYYYMMDD>_<sha8>_<original name> (644, dir 755, never
    overwriting; when an identical copy is already waiting the download is just removed), for the
    elected machine to import. Unrecognized files stay where they are, and the ledger is never
    touched. Returns {'forwarded','duplicate','rejected','failed','files':[{'name','status',
    'source'}]}, status forwarded | duplicate | not-mine | failed | dry-ok (dry: nothing moves)."""
    if files is None:
        files = settle(candidates(M.paths().downloads), max_wait=_settle_max())
    out = {"forwarded": 0, "duplicate": 0, "rejected": 0, "failed": 0, "files": []}
    for f in dict.fromkeys(Path(os.path.abspath(x)) for x in files):
        src = sniff(f)
        name = original_name(f)
        rec = {"name": M.mask_digits(name), "status": "not-mine", "source": src}
        out["files"].append(rec)
        if src is None:
            out["rejected"] += 1
            continue
        if dry:
            rec["status"] = "dry-ok"
            continue
        try:
            _, moved = _archive_to(M.shared_dir(M.paths().inbox), f, M.sha256_file(f), name)
        except OSError as e:
            M.log_exc(f"forward {src}", e)
            rec["status"] = "failed"
            out["failed"] += 1
            continue
        rec["status"] = "forwarded" if moved else "duplicate"
        out[rec["status"]] += 1
    return out


def failed_files() -> list[dict]:
    """[{'name', 'date'}] for raw/_failed (original name, digit-masked; date it failed)."""
    d = M.paths().raw / FAILED
    try:
        entries = list(d.iterdir())
    except OSError:
        return []
    out = []
    for p in entries:
        if p.name.startswith(".") or not p.is_file():
            continue
        parts = archive_parts(p.name)
        day = None
        if parts:
            try:
                day = dt.datetime.strptime(parts[0], "%Y%m%d").date().isoformat()
            except ValueError:
                pass
        if day is None:
            day = dt.date.fromtimestamp(p.stat().st_mtime).isoformat()
        out.append({"name": M.mask_digits(parts[2] if parts else p.name), "date": day})
    return sorted(out, key=lambda r: (r["date"], r["name"]))


# ------------------------------------------------------------- archive names
def archive_parts(name: str) -> tuple[str, str, str] | None:
    """'<YYYYMMDD>_<sha8>[-n]_<original>' -> (YYYYMMDD, sha8, original), else None."""
    m = _ARCHIVED.match(name)
    return (m.group(1), m.group(2), m.group(3)) if m else None


def original_name(path: Path) -> str:
    """The download name of a file: archived files under raw/ and forwarded files in the inbox
    lose their date/sha prefix."""
    p = Path(path)
    parts = archive_parts(p.name)
    if parts and (_inside(p, M.paths().raw) or _inside(p, M.paths().inbox)):
        return parts[2]
    return p.name


@contextmanager
def named_view(path: Path, name: str, workdir: Path):
    """Yield `path` under the basename `name`: the file itself when the name already matches,
    else a hard link (or copy) in a private temp dir inside `workdir`, so parsers that read the
    account from the file name see the original download name."""
    p, name = Path(path), Path(name).name
    if p.name == name:
        yield p
        return
    with tempfile.TemporaryDirectory(prefix=".finance-view-", dir=workdir) as td:
        q = Path(td) / name
        try:
            os.link(p, q)
        except OSError:
            shutil.copyfile(p, q)
        yield q


# --------------------------------------------------------------------- private
def _process(f: Path, src: str | None, rules: dict, conn, dry: bool) -> dict:
    name = original_name(f)
    rec = {"name": M.mask_digits(name), "status": "not-mine", "source": src, "rows": 0, "new": 0, "dup": 0}
    if src is None:
        return rec
    fail = "dry-fail" if dry else "failed"
    where = f"ingest {src}"
    try:
        sha = M.sha256_file(f)
    except OSError as e:
        M.log_exc(where, e)
        rec["status"] = fail
        return rec
    if src == DEPOSIT:
        rec["status"] = "dry-ok" if dry else "archived"
        if not dry:
            try:
                _archive(f, src, sha, name)
            except OSError as e:
                M.log_exc(where, e)
                rec["status"] = "failed"
        return rec
    if conn is not None and ledger.is_imported(conn, sha):
        rec["status"] = "duplicate"
        if not dry:
            try:
                _archive(f, src, sha, name)
            except OSError as e:
                M.log_exc(where, e)
        return rec
    try:
        parse = parser_for(src)
    except Exception as e:  # parser module missing or broken: not the file's fault, leave it
        M.log_exc(where, e)
        rec["status"] = fail
        return rec
    try:
        with named_view(f, name, M.paths().data) as view:
            pf = parse(view, rules)
        _check_parsed(pf)
        pf.file_name, pf.sha256 = name, sha
    except Exception as e:  # ParseError, NotMine, parser bugs
        M.log_exc(where, e)
        rec["status"] = fail
        if not dry:
            try:
                _archive(f, FAILED, sha, name)
            except OSError as e2:
                M.log_exc(where, e2)
        return rec
    rec["rows"] = sum(1 for t in pf.txns if not t.pending) + len(pf.holdings)
    if dry:
        rec["status"] = "dry-ok"
        return rec
    try:
        dst = _archive(f, src, sha, name)
    except OSError as e:
        M.log_exc(where, e)
        rec["status"] = "failed"
        return rec
    try:
        res = ledger.insert_parsed(conn, pf, archived=dst.relative_to(M.paths().raw).as_posix())
    except M.AlreadyImported:
        rec["status"] = "duplicate"
        return rec
    except Exception as e:
        M.log_exc(where, e)
        rec["status"] = "failed"
        try:  # a busy or full database is not the file's fault: put it back for the next run
            if isinstance(e, sqlite3.OperationalError):
                _link_or_copy(dst, f)
                dst.unlink()
            else:
                _archive(dst, FAILED, sha, name)
        except OSError as e2:
            M.log_exc(where, e2)
        return rec
    rec.update(status="imported", new=res["new"], dup=res["dup"])
    return rec


def _check_parsed(pf) -> None:
    """Cheap shape check before anything moves, so a parser bug fails the file, not the insert."""
    if not isinstance(pf, M.ParsedFile):
        raise M.ParseError("parser did not return a ParsedFile")
    for t in pf.txns:
        M.to_date(t.posted)
        M.to_date(t.date or t.posted)
        if type(t.cents) is not int:
            raise M.ParseError("transaction amount is not integer cents")
    for b in pf.balances:
        M.to_date(b.date)
        if type(b.cents) is not int:
            raise M.ParseError("balance is not integer cents")
    for start, end in (pf.windows or {}).values():
        M.to_date(start)
        M.to_date(end)


def _resolve(entry):
    if callable(entry):
        return entry
    module, func = entry
    return getattr(importlib.import_module(module), func)


def _sniff_with(key: str, path: Path):
    try:
        fn = _resolve(SNIFFERS[key])
    except ModuleNotFoundError:  # that parser module is not installed (yet)
        return None
    except Exception as e:
        M.log_exc(f"ingest sniff {key}", e)
        return None
    try:
        return fn(path)
    except Exception as e:
        M.log_exc(f"ingest sniff {key}", e)
        return None


def _settle_max() -> float:
    try:
        return float(os.environ.get("FINANCE_SETTLE_MAX", "30"))
    except ValueError:
        return 30.0


def _signature(p: Path) -> tuple[int, int] | None:
    try:
        st = p.stat()
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns) if stat.S_ISREG(st.st_mode) else None


def _partial_sibling(p: Path) -> bool:
    return any(os.path.lexists(f"{p}{s}") for s in SIBLING_SUFFIXES)


def _inside(p: Path, root: Path) -> bool:
    try:
        p.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _same_file(a: Path, b: Path) -> bool:
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _store_dir(folder: str) -> Path:
    raw = M.paths().raw
    M.shared_dir(raw)
    return M.shared_dir(raw / folder)


def _archive(path: Path, folder: str, sha: str, name: str) -> Path:
    """Move `path` to raw/<folder>/<YYYYMMDD>_<sha8>[-n]_<name> (644, dirs 755), never
    overwriting. When an identical copy (same sha256) is already there, just remove `path`."""
    return _archive_to(_store_dir(folder), path, sha, name)[0]


def _archive_to(d: Path, path: Path, sha: str, name: str) -> tuple[Path, bool]:
    """Move `path` into `d` as <YYYYMMDD>_<sha8>[-n]_<name> (644), never overwriting. When an
    identical copy (same sha256) is already there, just remove `path`. -> (file in d, moved)."""
    for q in sorted(d.iterdir()):
        parts = archive_parts(q.name)
        if parts and parts[1] == sha[:8] and q.is_file() and M.sha256_file(q) == sha:
            if not _same_file(q, path):
                path.unlink()
            os.chmod(q, 0o644)
            return q, False
    stamp = f"{M.today():%Y%m%d}_{sha[:8]}"
    for n in range(1000):
        dst = d / (f"{stamp}_{name}" if n == 0 else f"{stamp}-{n}_{name}")
        try:
            _link_or_copy(path, dst)
        except FileExistsError:  # a different file holds this name (identical ones were found above)
            continue
        try:
            os.chmod(dst, 0o644)
            path.unlink()
        except OSError:
            dst.unlink(missing_ok=True)
            raise
        return dst, True
    raise FileExistsError(errno.EEXIST, "no free archive name")


def _link_or_copy(src: Path, dst: Path) -> None:
    """Make `dst` a copy of `src` without ever replacing an existing `dst` (FileExistsError):
    a hard link, or (other filesystem / no hard links) a copy (644) linked into place."""
    try:
        os.link(src, dst)
        return
    except (FileExistsError, FileNotFoundError):
        raise
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(prefix=".ingest-", suffix=".tmp", dir=dst.parent)
    os.close(fd)
    try:
        shutil.copy2(src, tmp)
        os.chmod(tmp, 0o644)
        try:
            os.link(tmp, dst)
        except FileExistsError:
            raise
        except OSError:  # this filesystem has no hard links at all
            if os.path.lexists(dst):
                raise FileExistsError(errno.EEXIST, "target exists") from None
            os.rename(tmp, dst)
    finally:
        Path(tmp).unlink(missing_ok=True)
