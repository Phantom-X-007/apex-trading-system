"""Mechanical guard for modular APEX skills and Control Center feature map parity (Wave 68 BP PR 4).

Auto-discovered by Fast Gate via `tests/fast_gate_suites.py`:
  1. Every `skills/*/SKILL.md` has valid YAML frontmatter (`name`, `description`), matching folder name,
     and never instructs direct edits to owner-protected `docs/HL_EDGE.md` or `apex/trials.py`.
  2. `docs/CONTROL_CENTER_MAP.md` stays synced with live code:
     - Every `/api/...` route documented in the map exists in `apex/app/server.py`.
     - Every `OWNER_ONLY` route in `apex/app/server.py` is documented in the map.
     - Every top-level workspace `href` in `WORKSPACES` (`apex/app/static/v2/app.js`) is documented in the map.
     - Does not hardcode a stale Control Center version string (points to `apex/app/version.py`).
  3. `docs/CONTROL_CENTER.md` carries a redirect notice pointing to `CONTROL_CENTER_MAP.md`.

Includes negative-control unit tests proving every validator catches planted drift.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---\r?\n", re.S)
_API_ROUTE_RE = re.compile(r"(/api/[a-zA-Z0-9_/-]+)")
_DIRECT_PROTECTED_EDIT_RE = re.compile(
    r"register\s+in\s+`?docs/HL_EDGE\.md`?\s+and\s+bump\s+`?apex/trials\.py`?",
    re.IGNORECASE,
)
_REQUIRED_SKILLS = (
    "apex-session-handoff",
    "apex-lane-b-change",
    "apex-ui-verify",
    "apex-quant-study",
)


def parse_skill_frontmatter(text: str) -> dict[str, str]:
    m = _FRONTMATTER_RE.match(text)
    if not m:
        return {}
    out: dict[str, str] = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def validate_skill_text(folder_name: str, text: str) -> list[str]:
    errors: list[str] = []
    fm = parse_skill_frontmatter(text)
    if not fm.get("name"):
        errors.append(f"{folder_name}: missing frontmatter 'name'")
    elif fm["name"] != folder_name:
        errors.append(f"{folder_name}: frontmatter name {fm['name']!r} != folder name")
    if not fm.get("description"):
        errors.append(f"{folder_name}: missing frontmatter 'description'")
    body = _FRONTMATTER_RE.sub("", text, count=1).strip()
    if len(body) < 80:
        errors.append(f"{folder_name}: skill body unexpectedly short ({len(body)} chars)")
    if _DIRECT_PROTECTED_EDIT_RE.search(text):
        errors.append(f"{folder_name}: instructs direct edit to protected docs/HL_EDGE.md + apex/trials.py")
    return errors


def _extract_server_routes_and_owner_only(server_text: str) -> tuple[set[str], set[str]]:
    routes = set(_API_ROUTE_RE.findall(server_text))
    tree = ast.parse(server_text)
    owner_only: set[str] = set()
    for node in tree.body:
        targets = []
        value = None
        if isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
            value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target.id]
            value = node.value
        if "OWNER_ONLY" in targets and isinstance(value, (ast.Tuple, ast.List, ast.Set)):
            for elt in value.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    owner_only.add(elt.value)
    return routes, owner_only


def _extract_workspace_hrefs(appjs_text: str) -> set[str]:
    m = re.search(r"const\s+WORKSPACES\s*=\s*\[(.*?)\];", appjs_text, re.S)
    if not m:
        return set()
    return set(re.findall(r'\bhref:\s*"(#/[^"]+)"', m.group(1)))


def validate_control_center_map(
    map_text: str,
    *,
    server_routes: set[str],
    owner_only_routes: set[str],
    workspace_hrefs: set[str],
) -> list[str]:
    errors: list[str] = []
    if "apex/app/version.py" not in map_text:
        errors.append("CONTROL_CENTER_MAP.md must reference apex/app/version.py as version source of truth")

    # Ignore wildcard documentation patterns like /api/live/* or /api/* when checking exact routes
    doc_routes = {
        r for r in _API_ROUTE_RE.findall(map_text)
        if not r.endswith("/") and r not in {"/api/live", "/api/desk"}
    }
    unknown_routes = sorted(r for r in doc_routes if r not in server_routes)
    if unknown_routes:
        errors.append(f"CONTROL_CENTER_MAP.md documents unknown server routes: {unknown_routes}")

    missing_owner = sorted(r for r in owner_only_routes if r not in map_text)
    if missing_owner:
        errors.append(f"CONTROL_CENTER_MAP.md missing OWNER_ONLY routes: {missing_owner}")

    missing_ws = sorted(h for h in workspace_hrefs if h not in map_text)
    if missing_ws:
        errors.append(f"CONTROL_CENTER_MAP.md missing WORKSPACES hrefs: {missing_ws}")

    return errors


# ---------------------------------------------------------------------------
# Live repository checks
# ---------------------------------------------------------------------------

def test_all_required_skills_exist_and_are_valid():
    skills_dir = ROOT / "skills"
    assert skills_dir.is_dir()
    found = {p.parent.name: p for p in sorted(skills_dir.glob("*/SKILL.md"))}
    for req in _REQUIRED_SKILLS:
        assert req in found, f"Missing required skill: skills/{req}/SKILL.md"
    for folder_name, path in found.items():
        text = path.read_text(encoding="utf-8")
        assert validate_skill_text(folder_name, text) == []


def test_control_center_map_matches_server_and_workspaces():
    map_text = (ROOT / "docs" / "CONTROL_CENTER_MAP.md").read_text(encoding="utf-8")
    server_text = (ROOT / "apex" / "app" / "server.py").read_text(encoding="utf-8")
    appjs_text = (ROOT / "apex" / "app" / "static" / "v2" / "app.js").read_text(encoding="utf-8")

    server_routes, owner_only = _extract_server_routes_and_owner_only(server_text)
    ws_hrefs = _extract_workspace_hrefs(appjs_text)
    assert owner_only, "Failed to extract OWNER_ONLY from apex/app/server.py"
    assert ws_hrefs, "Failed to extract WORKSPACES hrefs from apex/app/static/v2/app.js"

    assert validate_control_center_map(
        map_text,
        server_routes=server_routes,
        owner_only_routes=owner_only,
        workspace_hrefs=ws_hrefs,
    ) == []


def test_legacy_control_center_doc_points_to_current_map():
    legacy = (ROOT / "docs" / "CONTROL_CENTER.md").read_text(encoding="utf-8")
    assert "CONTROL_CENTER_MAP.md" in legacy
    assert "Superseded" in legacy


# ---------------------------------------------------------------------------
# Negative-control tests
# ---------------------------------------------------------------------------

def test_validators_catch_planted_drift():
    assert validate_skill_text("demo", "# no frontmatter")
    assert validate_skill_text("demo", "---\nname: wrong\ndescription: x\n---\n" + "a" * 100)
    assert validate_skill_text(
        "demo",
        "---\nname: demo\ndescription: x\n---\n" + "a" * 100 + " register in `docs/HL_EDGE.md` and bump `apex/trials.py`",
    )
    assert validate_control_center_map(
        "uses apex/app/version.py and /api/nonexistent_fake_route and #/home",
        server_routes={"/api/ping", "/api/log"},
        owner_only_routes={"/api/log"},
        workspace_hrefs={"#/home", "#/admin"},
    )
