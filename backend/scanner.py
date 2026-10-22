"""
QDD - File scanner & classifier
Walks the scan_root directory, builds a list of file entries with metadata.
"""
import os
import time
from pathlib import Path
from datetime import datetime

from config import classify_by_type, classify_by_keywords, get_scan_roots


def scan_files(cfg: dict) -> list[dict]:
    """
    Walk all effective scan roots (configured dirs + upload dir if enabled)
    and return the merged list of file entries:
    {
        "name": "...", "path": "...", "rel_path": "...",
        "ext": ".pdf", "size": 12345, "size_human": "12.1 KB",
        "mtime": 1700000000, "mtime_str": "2026-10-01 12:00:00",
        "category": "文档", "keyword_category": "合同" | None,
    }
    """
    roots = [r for r in get_scan_roots(cfg) if os.path.isdir(r)]
    if not roots:
        return []

    type_map = cfg.get("type_map", {})
    rules = cfg.get("keyword_rules", [])
    depth = cfg.get("scan_depth", 0)
    exclude_hidden = cfg.get("exclude_hidden", True)

    results = []
    for scan_root in roots:
        root = Path(scan_root).resolve()
        for dirpath, dirnames, filenames in os.walk(root):
            # prune hidden dirs if needed
            if exclude_hidden:
                dirnames[:] = [d for d in dirnames if not d.startswith(".") and d != "__pycache__"]

            # depth filter
            rel_dir = os.path.relpath(dirpath, root)
            if depth > 0:
                cur_depth = 0 if rel_dir == "." else rel_dir.count(os.sep) + 1
                if cur_depth >= depth:
                    dirnames[:] = []

            for fn in filenames:
                if exclude_hidden and fn.startswith("."):
                    continue
                full = os.path.join(dirpath, fn)
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                if not os.path.isfile(full):
                    continue

                ext = os.path.splitext(fn)[1]
                cat = classify_by_type(ext, type_map)
                kw_cat = classify_by_keywords(fn, rules)

                rel = os.path.relpath(full, root)
                results.append({
                    "name": fn,
                    "path": full,
                    "root": str(root),
                    "rel_path": rel.replace("\\", "/"),
                    "ext": ext.lower(),
                    "size": st.st_size,
                    "size_human": human_size(st.st_size),
                    "mtime": int(st.st_mtime),
                    "mtime_str": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                    "category": cat,
                    "keyword_category": kw_cat,
                })

    results.sort(key=lambda x: x["mtime"], reverse=True)
    return results


def human_size(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    for unit in ["KB", "MB", "GB", "TB"]:
        n /= 1024.0
        if n < 1024:
            return f"{n:.1f} {unit}"
    return f"{n:.1f} PB"


def filter_files(files: list[dict], q: str = "", category: str = "",
                 kw_category: str = "", date_from: str = "", date_to: str = "",
                 size_min: int = 0, size_max: int = 0) -> list[dict]:
    """Apply filters to a list of file entries. All filters are optional."""
    out = files
    if q:
        ql = q.lower()
        out = [f for f in out if ql in f["name"].lower() or ql in f["rel_path"].lower()]
    if category:
        out = [f for f in out if f["category"] == category]
    if kw_category:
        out = [f for f in out if f["keyword_category"] == kw_category]
    if date_from:
        try:
            ts = datetime.strptime(date_from, "%Y-%m-%d").timestamp()
            out = [f for f in out if f["mtime"] >= ts]
        except ValueError:
            pass
    if date_to:
        try:
            ts = datetime.strptime(date_to, "%Y-%m-%d").timestamp() + 86400
            out = [f for f in out if f["mtime"] < ts]
        except ValueError:
            pass
    if size_min > 0:
        out = [f for f in out if f["size"] >= size_min]
    if size_max > 0:
        out = [f for f in out if f["size"] <= size_max]
    return out
