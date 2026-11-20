"""Recorder retirement list: python scripts/recorder_usage.py [--root .]

Lists every recorder (a module that records data forward and writes under state/ or data/), what else reads each path it writes, and marks the
recorders nothing reads. It prints a table. It never deletes, moves or edits anything: a recorder with no reader is a candidate for the owner to
look at, not a verdict (a recorder kept for a test that is not written yet reads as unread here, as gate_recorder says of itself).

How it decides, all from the source with ast (nothing is imported or run):
  recorder   a .py file under apex/ or scripts/ whose name contains "record", or whose docstring's first line says it records, AND that has a
             path literal under state/ or data/ AND a write call (open for write, write_text, to_parquet, to_csv, write_durable, mkdir ...)
  writes     its path literals under state/ or data/ (a `Path("state") / "gates"` chain is joined)
  readers    every OTHER .py file under apex/ or scripts/, and every scripts/*.ps1, holding a literal that is the same path, under it, or (for a
             parent of three or more parts) above it, and that has a read call; plus files that import the recorder (listed as "via import",
             weaker: the constant may not be used)
It cannot see a path built from a variable, or a reader that takes the folder as an argument: those readers are missed, so a "no reader" line is a
question for a person, which is why nothing here acts on it. Tests are not readers.
"""
from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path
from typing import Dict, List, Optional, Set, Tuple

ROOTS = ("state", "data")
WRITE_ATTRS = {"write_text", "write_bytes", "to_parquet", "to_csv", "to_json", "write_durable", "write_parquet", "write_csv", "mkdir", "touch", "dump", "replace_retry"}
READ_ATTRS = {"read_text", "read_bytes", "read_parquet", "read_csv", "read_json", "read_json_safe", "read_parquet_safe", "read_parquet_or_aside", "glob", "rglob",
              "iterdir", "load", "loads", "exists", "stat", "listdir", "scandir", "read_path", "hour_paths"}
READ_NAMES = {"open", "read_json_safe", "read_parquet_safe", "hour_paths", "read_path"}
PS_READ = re.compile(r"Get-Content|Get-ChildItem|Test-Path|Get-Item|\bcat\b|ReadAll", re.I)
PS_PATH = re.compile(r"""(?<![\w/.-])((?:state|data)(?:[/\\][\w.\-<>]+)+)""")
RECORD_WORD = re.compile(r"\brecord(?:s|er|ed|ing)?\b", re.I)
PATH_RE = re.compile(r"^(state|data)(/[\w.\-<>{}]+)*/?$")


def norm(p: str) -> str:
    p = p.replace("\\", "/").strip().rstrip("/")
    p = re.sub(r"/\{[^}]*\}.*$", "", p)                  # an f-string hole ends the fixed part
    p = re.sub(r"/<[^>]*>.*$", "", p)
    return p


def _join(node: ast.AST) -> Optional[str]:
    """A string literal, or a `Path("state") / "a" / "b"` chain, as one path."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        out = ""
        for v in node.values:
            out += v.value if isinstance(v, ast.Constant) and isinstance(v.value, str) else "{}"
        return out
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        a, b = _join(node.left), _join(node.right)
        if a is not None and b is not None:
            return a.rstrip("/") + "/" + b.lstrip("/")
    if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", "")) in ("Path", "PurePath") and len(node.args) == 1:
        return _join(node.args[0])
    return None


class Module:
    def __init__(self, path: Path, rel: str, text: str):
        self.rel, self.paths, self.writes, self.reads, self.imports, self.doc = rel, set(), False, False, set(), ""
        self.stem = path.stem
        try:
            tree = ast.parse(text)
        except SyntaxError:
            return
        self.doc = ast.get_docstring(tree) or ""
        inner: Set[int] = set()
        for n in ast.walk(tree):                          # a joined chain's own pieces are not paths of their own
            if isinstance(n, ast.BinOp) and isinstance(n.op, ast.Div):
                for c in (n.left, n.right):
                    inner.add(id(c))
        for n in ast.walk(tree):
            if id(n) not in inner:
                s = _join(n) if isinstance(n, (ast.Constant, ast.JoinedStr, ast.BinOp)) else None
                if s and PATH_RE.match(s.replace("\\", "/").strip()):
                    self.paths.add(norm(s))
            if isinstance(n, ast.Call):
                name = n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", "")
                if name in WRITE_ATTRS:
                    self.writes = True
                if name in READ_ATTRS or name in READ_NAMES:
                    self.reads = True
                if name == "open":
                    mode = n.args[1] if len(n.args) > 1 else next((k.value for k in n.keywords if k.arg == "mode"), None)
                    if isinstance(mode, ast.Constant) and isinstance(mode.value, str) and any(c in mode.value for c in "wax+"):
                        self.writes = True
            if isinstance(n, ast.ImportFrom):
                self.imports.add((n.module or "").split(".")[-1])
                self.imports.update(a.name for a in n.names)
            elif isinstance(n, ast.Import):
                self.imports.update(a.name.split(".")[-1] for a in n.names)
        self.paths.discard("state")
        self.paths.discard("data")


def is_recorder(m: Module) -> bool:
    named = "record" in m.stem.lower()
    says = bool(RECORD_WORD.search(m.doc.strip().split("\n")[0][:200]))        # the first line only: a shadow book that "records" a score is not a recorder
    return (named or says) and bool(m.paths) and m.writes


def parts(p: str) -> int:
    return len(p.split("/"))


def touches(reader_path: str, written: str) -> bool:
    if reader_path == written:
        return True
    if reader_path.startswith(written + "/"):
        return True
    return written.startswith(reader_path + "/") and parts(reader_path) >= 3


AUDITORS = {"apex/data_contracts.py", "apex/pit_audit.py"}        # they open every recorder's files to check them; counting them as readers would hide the unread recorders


def scan(root: Path) -> Tuple[List[Module], List[Module]]:
    mods: List[Module] = []
    for sub in ("apex", "scripts"):
        for p in sorted((Path(root) / sub).rglob("*.py")):
            if "__pycache__" in p.parts or p.relative_to(root).as_posix() in AUDITORS:
                continue
            try:
                mods.append(Module(p, p.relative_to(root).as_posix(), p.read_text(encoding="utf-8")))
            except (OSError, UnicodeDecodeError):
                continue
    ps: List[Module] = []
    for p in sorted((Path(root) / "scripts").glob("*.ps1")):
        try:
            t = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        m = Module(p, p.relative_to(root).as_posix(), "")
        m.paths = {norm(x) for x in PS_PATH.findall(t)}
        m.reads = bool(PS_READ.search(t))
        ps.append(m)
    return mods, ps


def usage(root: Path) -> List[dict]:
    mods, ps = scan(root)
    out = []
    for rec in (m for m in mods if is_recorder(m)):
        readers: Dict[str, Set[str]] = {}
        for m in mods + ps:
            if m.rel == rec.rel or not m.reads:
                continue
            hit = {w for w in rec.paths for q in m.paths if touches(q, w)}
            if hit:
                readers[m.rel] = hit
        importers = sorted(m.rel for m in mods if m.rel != rec.rel and rec.stem in m.imports and m.rel not in readers)
        direct = sorted(readers)
        out.append({"recorder": rec.rel, "writes": sorted(rec.paths), "readers": direct, "via_import": importers,
                    "status": "READ" if direct else ("IMPORT ONLY" if importers else "NO READER")})
    return sorted(out, key=lambda r: ({"NO READER": 0, "IMPORT ONLY": 1, "READ": 2}[r["status"]], r["recorder"]))


def table(rows: List[dict]) -> List[str]:
    lines = [f"{'status':12s} {'recorder':34s} writes -> readers"]
    for r in rows:
        who = ", ".join(r["readers"]) or "-"
        if r["via_import"]:
            who += (" | via import: " if r["readers"] else " | via import: ") + ", ".join(r["via_import"])
        lines.append(f"{r['status']:12s} {r['recorder']:34s} {', '.join(r['writes'])} -> {who}")
    n = sum(r["status"] == "NO READER" for r in rows)
    lines.append(f"{len(rows)} recorders, {n} with no reader found (a question for the owner, nothing is deleted)")
    return lines


def main(argv: Optional[List[str]] = None) -> int:
    a = argparse.ArgumentParser(description="Which recorders does nothing read? Prints a table; never deletes.")
    a.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
    r = a.parse_args(argv)
    print("\n".join(table(usage(Path(r.root)))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
