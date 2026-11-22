"""Offline, read-only static cybersecurity scanner for APEX.

Checks structural zero-trust invariants across tracked source files without ever
touching live state, key material, environment files, or external networks.

Usage:
    python -m apex.security_audit
    python -m apex.security_audit --root /path/to/repo --json
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

# --------------------------------------------------------------------------- safety exclusions
# Never inspect runtime state, private keys, environment files, or binary artifacts.
EXCLUDED_DIR_NAMES = frozenset({
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
    "state",
    "data",
    "logs",
    "reports",
    "dist",
    "build",
    "tests",
})

EXCLUDED_FILE_NAMES = frozenset({
    "viewers.json",
    "remote.json",
    "run.ps1",
    "mainnet.env",
    "testnet.env",
})

EXCLUDED_SUFFIXES = frozenset({
    ".key",
    ".pem",
    ".p12",
    ".pfx",
    ".jks",
    ".der",
    ".crt",
    ".cer",
    ".env",
    ".parquet",
    ".joblib",
    ".pkl",
    ".pickle",
    ".sqlite",
    ".sqlite3",
    ".db",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".zip",
    ".tar",
    ".gz",
    ".bz2",
    ".xz",
    ".pdf",
    ".pyc",
    ".pyo",
    ".so",
    ".dll",
    ".exe",
})

SOURCE_DIRS = ("apex", "scripts", "deploy")
TEXT_SOURCE_SUFFIXES = frozenset({
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".tsx",
    ".html",
    ".htm",
    ".css",
    ".svg",
    ".json",
    ".yml",
    ".yaml",
    ".toml",
    ".ini",
    ".cfg",
    ".sh",
    ".ps1",
    ".bat",
    ".cmd",
    ".txt",
    ".template",
    ".webmanifest",
    "",  # e.g. Dockerfile
})

V2_WEB_ASSET_SUFFIXES = frozenset({
    ".html",
    ".htm",
    ".js",
    ".mjs",
    ".css",
    ".svg",
    ".json",
    ".webmanifest",
})

# Only these two documented outbound help links are permitted in static/v2 web assets.
ALLOWED_V2_HOSTS = frozenset({"tailscale.com", "hc-ping.com"})

# --------------------------------------------------------------------------- detection rules
SECRET_PATTERNS: Tuple[Tuple[str, re.Pattern[str], str], ...] = (
    (
        "hex64_key",
        re.compile(r"\b0x[0-9a-fA-F]{64}\b"),
        "Hardcoded 0x 64-hex private key or secret literal",
    ),
    (
        "bearer_token",
        re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"),
        "Hardcoded Bearer authentication token",
    ),
    (
        "pem_private_key",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
        "Embedded PEM private key block",
    ),
    (
        "api_sk_token",
        re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b"),
        "Hardcoded sk- API secret key",
    ),
    (
        "github_pat",
        re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
        "Hardcoded GitHub personal access token",
    ),
    (
        "aws_access_key",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "Hardcoded AWS access key ID",
    ),
    (
        "env_secret_literal",
        re.compile(
            r"""\b(?:HL_MAINNET_AGENT_KEY|HL_TESTNET_KEY|APEX_TOKEN|PRIVATE_KEY)\s*=\s*['"]([A-Za-z0-9_+/=-]{16,})['"]"""
        ),
        "Hardcoded secret credential assigned to key variable",
    ),
)

_PLACEHOLDER_MARKERS = ("YOUR_", "REPLACE_ME", "CHANGE_ME", "CHANGEME", "PLACEHOLDER", "EXAMPLE", "DUMMY", "REDACTED")

HTTP_URL_RE = re.compile(r"https?://[^\s'\"`<>)]+")
PROTO_REL_LOAD_RE = re.compile(
    r"""(?:src|href|url)\s*(?:=|\()\s*['"]?//([A-Za-z0-9.-]+\.[A-Za-z]{2,})""",
    re.IGNORECASE,
)
INLINE_SCRIPT_RE = re.compile(
    r"<script\b([^>]*)>([\s\S]*?)</script>",
    re.IGNORECASE,
)
INLINE_EVENT_ATTR_RE = re.compile(
    r"""\bon(?:click|dblclick|load|error|mouseover|mouseenter|mouseleave|focus|blur|submit|change|input|keydown|keyup|pointerdown)\s*=""",
    re.IGNORECASE,
)
JS_URI_RE = re.compile(r"""(?:href|src)\s*=\s*['"]\s*javascript:""", re.IGNORECASE)
JS_UNSAFE_EXEC_RE = re.compile(
    r"""\b(?:eval\s*\(|new\s+Function\s*\(|document\.write(?:ln)?\s*\()|['"`]\s*javascript:""",
    re.IGNORECASE,
)

REQUIRED_SERVER_MARKERS: Tuple[Tuple[str, str], ...] = (
    ("Content-Security-Policy", "Missing Content-Security-Policy header in apex/app/server.py"),
    ("X-Frame-Options", "Missing X-Frame-Options header in apex/app/server.py"),
    ("X-Content-Type-Options", "Missing X-Content-Type-Options header in apex/app/server.py"),
    ("Referrer-Policy", "Missing Referrer-Policy header in apex/app/server.py"),
    ("HttpOnly", "Missing HttpOnly cookie attribute in apex/app/server.py"),
    ("hmac.compare_digest", "Missing constant-time hmac.compare_digest token check in apex/app/server.py"),
)

STRATEGY_FORBIDDEN_MODULES = frozenset({
    "eth_account",
    "web3",
    "ccxt",
    "hyperliquid",
    "solana",
    "solders",
    "bip_utils",
    "mnemonic",
    "ecdsa",
    "eth_keys",
    "coincurve",
    "nacl",
    "keyring",
})

STRATEGY_FORBIDDEN_PREFIXES = (
    "apex.live",
)

STRATEGY_KEY_REF_RE = re.compile(
    r"\b(?:HL_MAINNET_AGENT_KEY|HL_TESTNET_KEY|PRIVATE_KEY|sign_transaction|sign_message|Account\.from_key)\b"
)

SAFE_YAML_LOADERS = frozenset({"SafeLoader", "CSafeLoader", "BaseLoader", "CBaseLoader"})
SUBPROCESS_FUNCS = frozenset({"run", "Popen", "call", "check_call", "check_output", "getoutput", "getstatusoutput"})


@dataclass(frozen=True)
class Finding:
    check_id: str
    severity: str
    file: str
    line: int
    message: str
    snippet: str = ""

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


# --------------------------------------------------------------------------- path helpers
def is_excluded_path(rel_path: Path) -> bool:
    """Return True if rel_path points to any secret, runtime state, or non-source asset."""
    parts = [p.lower() for p in rel_path.parts]
    if any(part in EXCLUDED_DIR_NAMES for part in parts[:-1]):
        return True
    name = rel_path.name.lower()
    if name in EXCLUDED_FILE_NAMES:
        return True
    if name.startswith(".env") or name.startswith("token"):
        return True
    if name.endswith(".env") or ".env." in name:
        return True
    if rel_path.suffix.lower() in EXCLUDED_SUFFIXES:
        return True
    return False


def _rel_posix(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _iter_source_files(root: Path, subdirs: Sequence[str] = SOURCE_DIRS) -> List[Path]:
    """Deterministically collect non-secret text source files under selected directories."""
    files: List[Path] = []
    for sub in subdirs:
        base = root / sub
        if not base.exists() or not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file() or p.is_symlink():
                continue
            rel = p.relative_to(root)
            if is_excluded_path(rel):
                continue
            if p.suffix.lower() not in TEXT_SOURCE_SUFFIXES:
                continue
            files.append(p)
    return files


def _read_text_safe(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _line_number_for_offset(text: str, offset: int) -> int:
    return text.count("\n", 0, offset) + 1


def _host_allowed(host: str, allowlist: frozenset[str]) -> bool:
    h = host.strip().lower().rstrip(".")
    if not h:
        return False
    return any(h == domain or h.endswith("." + domain) for domain in allowlist)


# --------------------------------------------------------------------------- check 1: hardcoded secrets
def check_hardcoded_secrets(root: Path) -> Tuple[List[Finding], int]:
    findings: List[Finding] = []
    files = _iter_source_files(root, SOURCE_DIRS)
    for path in files:
        rel = _rel_posix(path, root)
        text = _read_text_safe(path)
        for lineno, line in enumerate(text.splitlines(), 1):
            for rule_id, pat, msg in SECRET_PATTERNS:
                m = pat.search(line)
                if m:
                    if rule_id == "env_secret_literal":
                        val = (m.group(1) if m.lastindex else m.group(0)).upper()
                        if any(marker in val for marker in _PLACEHOLDER_MARKERS):
                            continue
                    findings.append(
                        Finding(
                            check_id=f"hardcoded_secrets.{rule_id}",
                            severity="CRITICAL",
                            file=rel,
                            line=lineno,
                            message=msg,
                            snippet=line.strip()[:120],
                        )
                    )
    return findings, len(files)


# --------------------------------------------------------------------------- check 2: static/v2 zero-CDN & URLs
def check_static_v2_external_urls(root: Path) -> Tuple[List[Finding], int]:
    findings: List[Finding] = []
    v2_dir = root / "apex" / "app" / "static" / "v2"
    if not v2_dir.is_dir():
        return findings, 0

    files = [
        p
        for p in sorted(v2_dir.rglob("*"))
        if p.is_file()
        and not p.is_symlink()
        and not is_excluded_path(p.relative_to(root))
        and p.suffix.lower() in V2_WEB_ASSET_SUFFIXES
    ]

    for path in files:
        rel = _rel_posix(path, root)
        text = _read_text_safe(path)
        for lineno, line in enumerate(text.splitlines(), 1):
            for m in HTTP_URL_RE.finditer(line):
                raw_url = m.group(0)
                # Ignore JS template placeholders like https://${esc(P.host)}/v2/
                after_scheme = raw_url.split("://", 1)[1]
                if after_scheme.startswith("${"):
                    continue
                parsed = urlparse(raw_url)
                host = parsed.hostname or ""
                if not _host_allowed(host, ALLOWED_V2_HOSTS):
                    findings.append(
                        Finding(
                            check_id="static_v2_external_urls.disallowed_host",
                            severity="CRITICAL",
                            file=rel,
                            line=lineno,
                            message=f"Disallowed external URL host '{host or raw_url}' in v2 web asset",
                            snippet=raw_url[:120],
                        )
                    )
            for m in PROTO_REL_LOAD_RE.finditer(line):
                host = m.group(1)
                if not _host_allowed(host, ALLOWED_V2_HOSTS):
                    findings.append(
                        Finding(
                            check_id="static_v2_external_urls.protocol_relative",
                            severity="CRITICAL",
                            file=rel,
                            line=lineno,
                            message=f"Disallowed protocol-relative external resource host '{host}' in v2 web asset",
                            snippet=line.strip()[:120],
                        )
                    )
    return findings, len(files)


# --------------------------------------------------------------------------- check 3: static/v2 XSS & inline scripts
def check_static_v2_xss(root: Path) -> Tuple[List[Finding], int]:
    findings: List[Finding] = []
    v2_dir = root / "apex" / "app" / "static" / "v2"
    if not v2_dir.is_dir():
        return findings, 0

    files = [
        p
        for p in sorted(v2_dir.rglob("*"))
        if p.is_file()
        and not p.is_symlink()
        and not is_excluded_path(p.relative_to(root))
        and p.suffix.lower() in {".html", ".htm", ".js", ".mjs"}
    ]

    for path in files:
        rel = _rel_posix(path, root)
        text = _read_text_safe(path)
        suffix = path.suffix.lower()
        if suffix in {".html", ".htm"}:
            for m in INLINE_SCRIPT_RE.finditer(text):
                attrs, body = m.group(1), m.group(2)
                has_src = bool(re.search(r"\bsrc\s*=", attrs, re.IGNORECASE))
                if not has_src or body.strip():
                    lineno = _line_number_for_offset(text, m.start())
                    findings.append(
                        Finding(
                            check_id="static_v2_xss.inline_script",
                            severity="CRITICAL",
                            file=rel,
                            line=lineno,
                            message="Inline <script> body detected in static/v2 HTML (violates strict CSP)",
                            snippet=m.group(0).strip().splitlines()[0][:120],
                        )
                    )
            for lineno, line in enumerate(text.splitlines(), 1):
                if INLINE_EVENT_ATTR_RE.search(line):
                    findings.append(
                        Finding(
                            check_id="static_v2_xss.inline_event_handler",
                            severity="CRITICAL",
                            file=rel,
                            line=lineno,
                            message="Inline DOM event handler attribute detected in static/v2 HTML",
                            snippet=line.strip()[:120],
                        )
                    )
                if JS_URI_RE.search(line):
                    findings.append(
                        Finding(
                            check_id="static_v2_xss.javascript_uri",
                            severity="CRITICAL",
                            file=rel,
                            line=lineno,
                            message="javascript: URI detected in static/v2 HTML",
                            snippet=line.strip()[:120],
                        )
                    )
        else:
            for lineno, line in enumerate(text.splitlines(), 1):
                stripped = line.lstrip()
                if stripped.startswith("//") or stripped.startswith("*"):
                    continue
                if JS_UNSAFE_EXEC_RE.search(line):
                    findings.append(
                        Finding(
                            check_id="static_v2_xss.unsafe_js_sink",
                            severity="CRITICAL",
                            file=rel,
                            line=lineno,
                            message="Unsafe dynamic JS execution or javascript: URI in static/v2 script",
                            snippet=line.strip()[:120],
                        )
                    )
    return findings, len(files)


# --------------------------------------------------------------------------- check 4: unsafe python calls in app & desk
def _call_is_shell_true(node: ast.Call) -> bool:
    for kw in node.keywords:
        if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
            return True
    return False


def _yaml_has_safe_loader(node: ast.Call) -> bool:
    for kw in node.keywords:
        if kw.arg == "Loader":
            loader_expr = ast.unparse(kw.value)
            if any(safe in loader_expr for safe in SAFE_YAML_LOADERS):
                return True
    if len(node.args) >= 2:
        loader_expr = ast.unparse(node.args[1])
        if any(safe in loader_expr for safe in SAFE_YAML_LOADERS):
            return True
    return False


def check_unsafe_python_calls(root: Path) -> Tuple[List[Finding], int]:
    findings: List[Finding] = []
    targets: List[Path] = []
    for rel_dir in (Path("apex/app"), Path("apex/desk")):
        base = root / rel_dir
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*.py")):
            if p.is_file() and not p.is_symlink() and not is_excluded_path(p.relative_to(root)):
                targets.append(p)

    for path in targets:
        rel = _rel_posix(path, root)
        src = _read_text_safe(path)
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError as exc:
            findings.append(
                Finding(
                    check_id="unsafe_python_calls.syntax_error",
                    severity="CRITICAL",
                    file=rel,
                    line=exc.lineno or 1,
                    message=f"Could not parse Python module: {exc.msg}",
                )
            )
            continue

        # Track imported aliases so `from subprocess import run` or `from yaml import load` are caught too.
        subprocess_aliases: set[str] = set()
        yaml_load_aliases: set[str] = set()
        yaml_unsafe_aliases: set[str] = set()
        pickle_load_aliases: set[str] = set()
        os_exec_aliases: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                mod = node.module.split(".")[0]
                for alias in node.names:
                    local = alias.asname or alias.name
                    if mod == "subprocess" and alias.name in SUBPROCESS_FUNCS:
                        subprocess_aliases.add(local)
                    elif mod == "yaml" and alias.name == "load":
                        yaml_load_aliases.add(local)
                    elif mod == "yaml" and alias.name == "unsafe_load":
                        yaml_unsafe_aliases.add(local)
                    elif mod in {"pickle", "marshal"} and alias.name in {"load", "loads"}:
                        pickle_load_aliases.add(local)
                    elif mod == "os" and alias.name in {"system", "popen"}:
                        os_exec_aliases.add(local)

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fn = node.func
            lineno = getattr(node, "lineno", 1)
            snippet = ast.unparse(node)[:120]

            # Direct eval() / exec() or builtins.eval() / builtins.exec()
            if isinstance(fn, ast.Name) and fn.id in {"eval", "exec"}:
                findings.append(
                    Finding(
                        check_id=f"unsafe_python_calls.{fn.id}",
                        severity="CRITICAL",
                        file=rel,
                        line=lineno,
                        message=f"Unsafe builtin {fn.id}() call in runtime web/desk module",
                        snippet=snippet,
                    )
                )
            elif (
                isinstance(fn, ast.Attribute)
                and isinstance(fn.value, ast.Name)
                and fn.value.id in {"builtins", "__builtins__"}
                and fn.attr in {"eval", "exec"}
            ):
                findings.append(
                    Finding(
                        check_id=f"unsafe_python_calls.{fn.attr}",
                        severity="CRITICAL",
                        file=rel,
                        line=lineno,
                        message=f"Unsafe {fn.value.id}.{fn.attr}() call in runtime web/desk module",
                        snippet=snippet,
                    )
                )

            # yaml.load without SafeLoader / yaml.unsafe_load
            if (
                isinstance(fn, ast.Attribute)
                and isinstance(fn.value, ast.Name)
                and fn.value.id == "yaml"
                and fn.attr == "load"
            ) or (isinstance(fn, ast.Name) and fn.id in yaml_load_aliases):
                if not _yaml_has_safe_loader(node):
                    findings.append(
                        Finding(
                            check_id="unsafe_python_calls.yaml_load",
                            severity="CRITICAL",
                            file=rel,
                            line=lineno,
                            message="Unsafe yaml.load() without SafeLoader/CSafeLoader",
                            snippet=snippet,
                        )
                    )
            elif (
                isinstance(fn, ast.Attribute)
                and isinstance(fn.value, ast.Name)
                and fn.value.id == "yaml"
                and fn.attr == "unsafe_load"
            ) or (isinstance(fn, ast.Name) and fn.id in yaml_unsafe_aliases):
                findings.append(
                    Finding(
                        check_id="unsafe_python_calls.yaml_unsafe_load",
                        severity="CRITICAL",
                        file=rel,
                        line=lineno,
                        message="Unsafe yaml.unsafe_load() call",
                        snippet=snippet,
                    )
                )

            # subprocess(..., shell=True)
            is_subproc = (
                isinstance(fn, ast.Attribute)
                and isinstance(fn.value, ast.Name)
                and fn.value.id == "subprocess"
                and fn.attr in SUBPROCESS_FUNCS
            ) or (isinstance(fn, ast.Name) and fn.id in subprocess_aliases)
            if is_subproc and _call_is_shell_true(node):
                findings.append(
                    Finding(
                        check_id="unsafe_python_calls.subprocess_shell_true",
                        severity="CRITICAL",
                        file=rel,
                        line=lineno,
                        message="Shell injection risk: subprocess invoked with shell=True",
                        snippet=snippet,
                    )
                )

            # os.system / os.popen
            is_os_exec = (
                isinstance(fn, ast.Attribute)
                and isinstance(fn.value, ast.Name)
                and fn.value.id == "os"
                and fn.attr in {"system", "popen"}
            ) or (isinstance(fn, ast.Name) and fn.id in os_exec_aliases)
            if is_os_exec:
                findings.append(
                    Finding(
                        check_id="unsafe_python_calls.os_shell",
                        severity="CRITICAL",
                        file=rel,
                        line=lineno,
                        message="Shell injection risk: os.system()/os.popen() invoked",
                        snippet=snippet,
                    )
                )

            # pickle/marshal load in app or desk
            is_pickle = (
                isinstance(fn, ast.Attribute)
                and isinstance(fn.value, ast.Name)
                and fn.value.id in {"pickle", "marshal"}
                and fn.attr in {"load", "loads"}
            ) or (isinstance(fn, ast.Name) and fn.id in pickle_load_aliases)
            if is_pickle:
                findings.append(
                    Finding(
                        check_id="unsafe_python_calls.pickle_deserialization",
                        severity="CRITICAL",
                        file=rel,
                        line=lineno,
                        message="Unsafe pickle/marshal deserialization in web/desk module",
                        snippet=snippet,
                    )
                )
    return findings, len(targets)


# --------------------------------------------------------------------------- check 5: server security headers & auth
def check_server_security_headers(root: Path) -> Tuple[List[Finding], int]:
    findings: List[Finding] = []
    server_path = root / "apex" / "app" / "server.py"
    if not server_path.is_file():
        findings.append(
            Finding(
                check_id="server_security_headers.missing_file",
                severity="CRITICAL",
                file="apex/app/server.py",
                line=1,
                message="apex/app/server.py not found",
            )
        )
        return findings, 0

    rel = _rel_posix(server_path, root)
    text = _read_text_safe(server_path)
    for marker, msg in REQUIRED_SERVER_MARKERS:
        if marker not in text:
            findings.append(
                Finding(
                    check_id=f"server_security_headers.{marker.lower().replace('-', '_').replace('.', '_')}",
                    severity="CRITICAL",
                    file=rel,
                    line=1,
                    message=msg,
                )
            )

    # Check CSP header line does not permit unsafe-eval or script-src 'unsafe-inline'
    for lineno, line in enumerate(text.splitlines(), 1):
        if "Content-Security-Policy" in line:
            if "unsafe-eval" in line:
                findings.append(
                    Finding(
                        check_id="server_security_headers.csp_unsafe_eval",
                        severity="CRITICAL",
                        file=rel,
                        line=lineno,
                        message="CSP permits 'unsafe-eval'",
                        snippet=line.strip()[:120],
                    )
                )
            if re.search(r"script-src[^;'\"]*unsafe-inline", line):
                findings.append(
                    Finding(
                        check_id="server_security_headers.csp_script_unsafe_inline",
                        severity="CRITICAL",
                        file=rel,
                        line=lineno,
                        message="CSP script-src permits 'unsafe-inline'",
                        snippet=line.strip()[:120],
                    )
                )
    return findings, 1


# --------------------------------------------------------------------------- check 6: viewer isolation invariants
def check_viewer_isolation(root: Path) -> Tuple[List[Finding], int]:
    findings: List[Finding] = []
    files_checked = 0

    server_path = root / "apex" / "app" / "server.py"
    if server_path.is_file():
        files_checked += 1
        rel = _rel_posix(server_path, root)
        src = _read_text_safe(server_path)
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError:
            tree = None

        has_for_viewer_def = False
        has_for_viewer_call = False
        owner_only_values: Optional[List[str]] = None

        if tree is not None:
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name == "for_viewer":
                    has_for_viewer_def = True
                elif isinstance(node, ast.Call):
                    if isinstance(node.func, ast.Name) and node.func.id == "for_viewer":
                        has_for_viewer_call = True
                elif isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id == "OWNER_ONLY":
                            if isinstance(node.value, (ast.Tuple, ast.List, ast.Set)):
                                owner_only_values = [
                                    elt.value
                                    for elt in node.value.elts
                                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                                ]
                            elif isinstance(node.value, ast.Call) and isinstance(node.value.func, ast.Name) and node.value.func.id in {"frozenset", "set", "tuple"}:
                                if node.value.args and isinstance(node.value.args[0], (ast.Tuple, ast.List, ast.Set)):
                                    owner_only_values = [
                                        elt.value
                                        for elt in node.value.args[0].elts
                                        if isinstance(elt, ast.Constant) and isinstance(elt.value, str)
                                    ]

        if not has_for_viewer_def or not has_for_viewer_call:
            findings.append(
                Finding(
                    check_id="viewer_isolation.for_viewer",
                    severity="CRITICAL",
                    file=rel,
                    line=1,
                    message="Viewer redaction invariant broken: for_viewer() must be defined and invoked in apex/app/server.py",
                )
            )
        if not owner_only_values or "/api/log" not in owner_only_values or "/api/audit" not in owner_only_values:
            findings.append(
                Finding(
                    check_id="viewer_isolation.owner_only",
                    severity="CRITICAL",
                    file=rel,
                    line=1,
                    message="Viewer isolation invariant broken: OWNER_ONLY must block /api/log and /api/audit in apex/app/server.py",
                )
            )
    else:
        findings.append(
            Finding(
                check_id="viewer_isolation.missing_server",
                severity="CRITICAL",
                file="apex/app/server.py",
                line=1,
                message="apex/app/server.py not found",
            )
        )

    licensing_path = root / "apex" / "app" / "licensing.py"
    if licensing_path.is_file():
        files_checked += 1
        rel = _rel_posix(licensing_path, root)
        src = _read_text_safe(licensing_path)
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError:
            tree = None

        has_resolve_ws = False
        has_hard_lock_false = False
        if tree is not None:
            for node in ast.walk(tree):
                if isinstance(node, ast.FunctionDef) and node.name == "resolve_workspace":
                    has_resolve_ws = True
                    for sub in ast.walk(node):
                        if isinstance(sub, ast.Assign):
                            for target in sub.targets:
                                if (
                                    isinstance(target, ast.Name)
                                    and target.id == "can_control"
                                    and isinstance(sub.value, ast.Constant)
                                    and sub.value.value is False
                                ):
                                    has_hard_lock_false = True
                        elif isinstance(sub, ast.Dict):
                            for k, v in zip(sub.keys, sub.values):
                                if (
                                    isinstance(k, ast.Constant)
                                    and k.value == "can_control"
                                    and isinstance(v, ast.Constant)
                                    and v.value is False
                                ):
                                    has_hard_lock_false = True

        if not has_resolve_ws or not has_hard_lock_false:
            findings.append(
                Finding(
                    check_id="viewer_isolation.licensing_can_control_false",
                    severity="CRITICAL",
                    file=rel,
                    line=1,
                    message="Licensing viewer isolation broken: resolve_workspace() must enforce can_control=False hard lock",
                )
            )
    else:
        findings.append(
            Finding(
                check_id="viewer_isolation.missing_licensing",
                severity="CRITICAL",
                file="apex/app/licensing.py",
                line=1,
                message="apex/app/licensing.py not found",
            )
        )

    return findings, files_checked


# --------------------------------------------------------------------------- check 7: pure strategy modules
def check_strategy_purity(root: Path) -> Tuple[List[Finding], int]:
    findings: List[Finding] = []
    strat_dir = root / "apex" / "strategies"
    if not strat_dir.is_dir():
        return findings, 0

    files = [
        p
        for p in sorted(strat_dir.rglob("*.py"))
        if p.is_file() and not p.is_symlink() and not is_excluded_path(p.relative_to(root))
    ]

    for path in files:
        rel = _rel_posix(path, root)
        src = _read_text_safe(path)
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError as exc:
            findings.append(
                Finding(
                    check_id="strategy_purity.syntax_error",
                    severity="CRITICAL",
                    file=rel,
                    line=exc.lineno or 1,
                    message=f"Could not parse strategy module: {exc.msg}",
                )
            )
            continue

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top in STRATEGY_FORBIDDEN_MODULES or any(
                        alias.name == pref or alias.name.startswith(pref + ".")
                        for pref in STRATEGY_FORBIDDEN_PREFIXES
                    ):
                        findings.append(
                            Finding(
                                check_id="strategy_purity.forbidden_import",
                                severity="CRITICAL",
                                file=rel,
                                line=node.lineno,
                                message=f"Pure strategy module imports forbidden wallet/signing/live module '{alias.name}'",
                                snippet=f"import {alias.name}",
                            )
                        )
            elif isinstance(node, ast.ImportFrom) and node.module:
                top = node.module.split(".")[0]
                if top in STRATEGY_FORBIDDEN_MODULES or any(
                    node.module == pref or node.module.startswith(pref + ".")
                    for pref in STRATEGY_FORBIDDEN_PREFIXES
                ):
                    findings.append(
                        Finding(
                            check_id="strategy_purity.forbidden_import",
                            severity="CRITICAL",
                            file=rel,
                            line=node.lineno,
                            message=f"Pure strategy module imports from forbidden wallet/signing/live module '{node.module}'",
                            snippet=f"from {node.module} import ...",
                        )
                    )

        for lineno, line in enumerate(src.splitlines(), 1):
            if STRATEGY_KEY_REF_RE.search(line):
                findings.append(
                    Finding(
                        check_id="strategy_purity.key_reference",
                        severity="CRITICAL",
                        file=rel,
                        line=lineno,
                        message="Pure strategy module references private-key or signing primitive",
                        snippet=line.strip()[:120],
                    )
                )

    return findings, len(files)


# --------------------------------------------------------------------------- orchestrator & CLI
def run_audit(root: Path = Path(".")) -> Dict[str, object]:
    """Run all offline static security invariant checks against ``root``."""
    root_path = Path(root).resolve()
    suite = (
        ("hardcoded_secrets", check_hardcoded_secrets),
        ("static_v2_external_urls", check_static_v2_external_urls),
        ("static_v2_xss", check_static_v2_xss),
        ("unsafe_python_calls", check_unsafe_python_calls),
        ("server_security_headers", check_server_security_headers),
        ("viewer_isolation", check_viewer_isolation),
        ("strategy_purity", check_strategy_purity),
    )

    all_findings: List[Finding] = []
    checks_summary: Dict[str, Dict[str, object]] = {}
    for name, fn in suite:
        found, scanned = fn(root_path)
        all_findings.extend(found)
        checks_summary[name] = {
            "passed": len(found) == 0,
            "files_scanned": scanned,
            "violations": len(found),
        }

    counts = {"CRITICAL": 0, "HIGH": 0, "MEDIUM": 0, "LOW": 0}
    for f in all_findings:
        counts[f.severity] = counts.get(f.severity, 0) + 1

    critical = [f.to_dict() for f in all_findings if f.severity == "CRITICAL"]
    return {
        "ok": len(critical) == 0,
        "root": root_path.as_posix(),
        "counts": counts,
        "checks": checks_summary,
        "critical_violations": critical,
        "findings": [f.to_dict() for f in all_findings],
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m apex.security_audit",
        description="Run APEX offline static cybersecurity invariant checks.",
    )
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository root directory to audit.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON report to stdout.")
    args = parser.parse_args(argv)

    report = run_audit(args.root)
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        status = "PASS" if report["ok"] else "FAIL"
        print(f"APEX Static Security Audit: {status} (root={report['root']})")
        for name, info in report["checks"].items():
            mark = "PASS" if info["passed"] else "FAIL"
            print(f"  [{mark}] {name}: scanned={info['files_scanned']} violations={info['violations']}")
        for f in report["findings"]:
            print(f"  - [{f['severity']}] {f['check_id']} {f['file']}:{f['line']} -> {f['message']}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
