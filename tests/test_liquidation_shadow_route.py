from types import SimpleNamespace

from apex.app import server as app
from tests.test_app import TOKEN, _req, root, server  # noqa: F401

PATH = "/api/live/liquidation_shadow"


def test_liquidation_shadow_route_is_owner_read_only(server, root, monkeypatch):
    role = app._link_role
    monkeypatch.setattr(app, "_link_role", lambda token, owner: "viewer" if token == "viewer" else role(token, owner))
    reads = []

    def snapshot(path):
        reads.append(path)
        return {"v": 1, "scans": []}

    monkeypatch.setattr(app, "import_module", lambda name, package: SimpleNamespace(snapshot=snapshot))
    assert _req(server, PATH)[0] == 401
    assert _req(server, PATH, headers={"X-APEX-Token": "viewer"})[0] == 403
    owner = {"X-APEX-Token": TOKEN}
    assert _req(server, PATH, headers={**owner, "X-APEX-View-As": "viewer"})[0] == 403
    assert _req(server, PATH, method="POST", body={}, headers={**owner, "Content-Type": "application/json"})[0] == 404
    assert reads == []
    for _ in range(2):
        code, body, headers = _req(server, PATH + "?root=ignored", headers=owner)
        assert (code, body, headers["Cache-Control"]) == (200, b'{"v": 1, "scans": []}', "no-store")
    assert reads == [root, root]


def test_missing_lane_a_provider_is_404(server, monkeypatch):
    def unavailable(name, package):
        raise ModuleNotFoundError(name="apex.app.liquidation_shadow_data")

    monkeypatch.setattr(app, "import_module", unavailable)
    assert _req(server, PATH, headers={"X-APEX-Token": TOKEN})[0] == 404
