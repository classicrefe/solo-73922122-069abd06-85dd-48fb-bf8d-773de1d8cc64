"""Regression tests for snapshot-consistent sheet issuing.

Covers the fixes for:

* a foot deleted after a sheet was issued — its line keeps the original foot
  number on every query, restored from the sheet's foot snapshot;
* a foot deleted while a sheet is being solved — the solve still runs on the
  original state and the whole sheet (including the deleted foot) is stored;
* a height correction / stock adjustment landing mid-solve — the sheet is
  built entirely from one committed snapshot, never mixing pre-correction
  heights with post-adjustment stock;
* a write failure — nothing partial is ever queryable.
"""

from __future__ import annotations

import importlib
import sys

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db_path = tmp_path / "test.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_path}")
    for name in ["app.db", "app.models", "app.solver", "app.main"]:
        sys.modules.pop(name, None)
    main = importlib.import_module("app.main")
    with TestClient(main.app) as c:
        yield c, main


def mk_shim(c, label, thickness, pieces):
    r = c.post(
        "/shim-types",
        json={"label": label, "thickness_dmm": thickness, "total_pieces": pieces},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def mk_foot(c, label, height):
    r = c.post("/feet", json={"label": label, "unshimmed_height_dmm": height})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _stand(client):
    c, _ = client
    s10 = mk_shim(c, "10mm", 10, 8)
    s20 = mk_shim(c, "20mm", 20, 8)
    fa = mk_foot(c, "A", 1000)
    fb = mk_foot(c, "B", 990)
    fc = mk_foot(c, "C", 1000)
    c.post(f"/feet/{fa}/tightening", json={"tightened": True, "actual_stack": [s10, s20]})
    return s10, s20, fa, fb, fc


def test_deleted_foot_number_restored_from_snapshot(client):
    c, _ = client
    _, _, fa, fb, fc = _stand(client)

    sheet = c.post("/sheets").json()
    line_a = next(l for l in sheet["lines"] if l["foot_label"] == "A")
    assert line_a["foot_id"] == fa

    assert c.delete(f"/feet/{fa}").status_code == 200
    remaining = c.get("/feet").json()
    assert [f["id"] for f in remaining] == [fb, fc]

    again = c.get(f"/sheets/{sheet['id']}").json()
    line_a2 = next(l for l in again["lines"] if l["foot_label"] == "A")
    # The line's live foreign key is SET NULL, but the query must still show
    # the numbering the sheet was opened with.
    assert line_a2["foot_id"] == fa
    state_a = next(s for s in again["foot_states"] if s["label"] == "A")
    assert state_a["foot_id"] == fa
    assert state_a["actual_stack"] == [1, 2]
    # Nothing else on the stored sheet changes.
    assert again["lines"] == sheet["lines"]
    assert again["shim_types"] == sheet["shim_types"]


def test_foot_deleted_mid_solve_sheet_still_complete(client, monkeypatch):
    c, main = client
    _, _, fa, fb, fc = _stand(client)
    original_solve = main.solver.solve

    def solve_with_deletion(feet, shims):
        # The deletion commits while the solver is conceptually running.
        assert c.delete(f"/feet/{fb}").status_code == 200
        return original_solve(feet, shims)

    monkeypatch.setattr(main.solver, "solve", solve_with_deletion)
    r = c.post("/sheets")
    assert r.status_code == 201, r.text
    body = r.json()

    # Solved on the original three-foot state: target 1030, zero rework.
    assert body["feasible"] is True
    assert body["target_height_dmm"] == 1030
    assert body["rework_count"] == 0
    assert len(body["lines"]) == 3
    assert {l["foot_label"] for l in body["lines"]} == {"A", "B", "C"}

    # B is gone from the live stand, yet its line keeps the original number.
    assert [f["id"] for f in c.get("/feet").json()] == [fa, fc]
    by_label = {l["foot_label"]: l for l in body["lines"]}
    assert by_label["B"]["foot_id"] == fb
    assert by_label["B"]["stack"] == [2, 2]
    assert by_label["A"]["foot_id"] == fa
    assert by_label["C"]["foot_id"] == fc

    # The stored sheet is fully retrievable, again with the number restored.
    again = c.get(f"/sheets/{body['id']}").json()
    again_by_label = {l["foot_label"]: l for l in again["lines"]}
    assert again_by_label["B"]["foot_id"] == fb
    assert sorted(s["foot_id"] for s in again["foot_states"]) == [fa, fb, fc]


def test_height_correction_mid_solve_does_not_mix_states(client, monkeypatch):
    c, main = client
    _, _, fa, fb, fc = _stand(client)
    original_solve = main.solver.solve

    def solve_with_correction(feet, shims):
        r = c.post(
            f"/feet/{fc}/height-correction",
            json={"unshimmed_height_dmm": 1050},
        )
        assert r.status_code == 200
        return original_solve(feet, shims)

    monkeypatch.setattr(main.solver, "solve", solve_with_correction)
    body = c.post("/sheets").json()

    # The sheet is computed from the pre-correction snapshot.
    assert body["target_height_dmm"] == 1030
    state_c = next(s for s in body["foot_states"] if s["label"] == "C")
    assert state_c["unshimmed_height_dmm"] == 1000
    line_c = next(l for l in body["lines"] if l["foot_label"] == "C")
    assert line_c["required_add_dmm"] == 30
    # The live correction itself was not blocked or rolled back.
    assert c.get(f"/feet/{fc}").json()["unshimmed_height_dmm"] == 1050


def test_stock_adjustment_mid_solve_uses_committed_catalogue(client, monkeypatch):
    c, main = client
    s10, _, fa, fb, fc = _stand(client)
    original_solve = main.solver.solve

    def solve_with_stock_cut(feet, shims):
        # Drain the 10-mm stock while solving; the sheet must keep the
        # catalogue snapshot taken at issue time.
        r = c.patch(f"/shim-types/{s10}", json={"total_pieces": 0})
        assert r.status_code == 200
        return original_solve(feet, shims)

    monkeypatch.setattr(main.solver, "solve", solve_with_stock_cut)
    body = c.post("/sheets").json()

    catalogue = {t["id"]: t for t in body["shim_types"]}
    assert catalogue[s10]["total_pieces"] == 8
    assert body["feasible"] is True
    # The original plan uses 10-mm pieces, which the post-edit stock would
    # have forbidden; the snapshot plan is stored intact regardless.
    assert sum(1 for l in body["lines"] if s10 in l["stack"]) >= 1
    live_catalogue = {t["id"]: t for t in c.get("/shim-types").json()}
    assert live_catalogue[s10]["total_pieces"] == 0

    # A later sheet sees the new, corrected catalogue.
    next_sheet = c.post("/sheets").json()
    next_catalogue = {t["id"]: t for t in next_sheet["shim_types"]}
    assert next_catalogue[s10]["total_pieces"] == 0


def test_write_failure_leaves_no_partial_sheet(client, monkeypatch):
    c, main = client
    _stand(client)

    def boom(_db, _payload, _feet):
        # Simulate a persist failure: nothing must be queryable afterwards.
        raise main.HTTPException(status_code=503, detail="配垫单写入失败，请重试；本次单据未保存")

    monkeypatch.setattr(main, "_persist_payload", boom)
    r = c.post("/sheets")
    assert r.status_code == 503
    assert c.get("/sheets").json() == []


def test_no_solution_sheet_also_survives_mid_solve_deletion(client, monkeypatch):
    c, main = client
    # Only one 10-mm piece for three feet: infeasible due to stock.
    s10 = mk_shim(c, "10mm", 10, 1)
    fa = mk_foot(c, "A", 1000)
    mk_foot(c, "B", 1010)
    fc = mk_foot(c, "C", 1020)
    c.post(f"/feet/{fa}/tightening", json={"tightened": True, "actual_stack": [s10]})
    original_solve = main.solver.solve

    def solve_with_deletion(feet, shims):
        assert c.delete(f"/feet/{fc}").status_code == 200
        return original_solve(feet, shims)

    monkeypatch.setattr(main.solver, "solve", solve_with_deletion)
    r = c.post("/sheets")
    assert r.status_code == 201, r.text
    body = r.json()

    # Original rule preserved: no solution still keeps the sheet and reason.
    assert body["feasible"] is False
    assert "总片数不足" in body["reason"]
    assert len(body["lines"]) == 3
    line_c = next(l for l in body["lines"] if l["foot_label"] == "C")
    assert line_c["foot_id"] == fc
    again = c.get(f"/sheets/{body['id']}").json()
    assert again["feasible"] is False
    assert next(l for l in again["lines"] if l["foot_label"] == "C")["foot_id"] == fc
