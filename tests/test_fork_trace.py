"""A runtime trace reaches an imported fork's functions by name.

A fork's functions carry no vram (its build owns the addresses, and overlays can share them), so the coverage file
names the functions. Uses a bare project row and function rows, without a compiler.
"""

import json

import pytest

from decompnet.app.engine import RomNetwork


@pytest.fixture
def fork(tmp_path):
    net = RomNetwork(tmp_path / "state.db", tmp_path)
    with net.store.tx() as db:
        db.execute("INSERT INTO projects(id,slug,root,config) VALUES(1,'fork',?,?)",
                   (str(tmp_path), json.dumps({"kind": "fork"})))
        for fid, name in ((1, "func_80042984"), (2, "func_800CE9E4"), (3, "func_80010000")):
            db.execute("INSERT INTO functions(id,project_id,name,size,n_insns,status,meta) "
                       "VALUES(?,1,?,16,4,'open',?)", (fid, name, json.dumps({"symbol": name})))
    try:
        yield net
    finally:
        net._pool.shutdown(wait=True)
        net.store.conn.close()


def test_trace_by_name_reaches_fork_functions_without_an_address(fork, tmp_path):
    trace = tmp_path / "coverage.json"
    trace.write_text(json.dumps({"func_80042984": 40, "func_800CE9E4": 2, "func_80099999": 5}))
    result = fork.import_trace("fork", str(trace), log=lambda *_: None)
    assert (result["hits"], result["functions"], result["unmatched"]) == (42, 2, 1)
    assert {r["name"]: r["hits"] for r in fork.hot_functions("fork")} == {"func_80042984": 40, "func_800CE9E4": 2}
    again = fork.import_trace("fork", str(trace), log=lambda *_: None)
    assert again["hits"] == 42 and fork.hot_functions("fork")[0]["hits"] == 80
