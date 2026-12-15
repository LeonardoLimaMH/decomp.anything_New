"""A helper session set to small functions (its max_insns) is only handed functions up to that size.

A slow or small model spends hours on a big function; set to the small ones it gets the work it can finish, while
the project's claim order (here: the focus first) still decides among them. Uses bare rows, without a compiler.
"""

import json

import pytest

from decompnet.app.engine import RomNetwork


@pytest.fixture
def net(tmp_path):
    n = RomNetwork(tmp_path / "state.db", tmp_path)
    cfg = {"kind": "fork", "claim_order": "focus", "focus": {"name": "big ones", "functions": ["big", "mid"]}}
    with n.store.tx() as db:
        db.execute("INSERT INTO projects(id,slug,root,config) VALUES(1,'p',?,?)", (str(tmp_path), json.dumps(cfg)))
        for fid, name, insns in ((1, "big", 400), (2, "mid", 90), (3, "tiny", 6)):
            db.execute("INSERT INTO functions(id,project_id,name,size,n_insns,status,meta) VALUES(?,1,?,?,?,'open',?)",
                       (fid, name, insns * 4, insns, json.dumps({"symbol": name})))
    try:
        yield n
    finally:
        n._pool.shutdown(wait=True)
        n.store.conn.close()


def _agent(net, name):
    return net.authenticate(net.register_agent(name, "me"))


def test_a_limited_agent_gets_only_small_functions_in_the_projects_order(net):
    free, small, tiny = _agent(net, "codex-1"), _agent(net, "api-1"), _agent(net, "api-2")
    net.claim_limits[small.id] = 100
    net.claim_limits[tiny.id] = 10
    assert net.claim_row(small, "p")["name"] == "mid"  # the focus first, among what fits
    assert net.claim_row(tiny, "p")["name"] == "tiny"
    assert net.claim_row(free, "p")["name"] == "big"  # no limit: any size


def test_nothing_small_enough_left_means_nothing_to_claim(net):
    a = _agent(net, "api-1")
    net.claim_limits[a.id] = 5
    assert net.claim_row(a, "p") is None
    assert net.claim_row(a, "p", "big")["name"] == "big"  # a function it names is still its own


def test_an_agents_own_order_comes_ahead_of_the_projects(net):
    with net.store.tx() as db:  # "mid" was tried before; "tiny" never was
        db.execute("UPDATE functions SET attempts=3, best_score=200 WHERE name='mid'")
    own, other = _agent(net, "api-1"), _agent(net, "codex-1")
    net.claim_limits[own.id] = 100
    net.claim_orders[own.id] = "untried"
    assert net.claim_row(own, "p")["name"] == "tiny"  # nobody tried it: first, though "mid" is in the focus
    assert net.claim_row(other, "p")["name"] == "mid"  # the others still follow the focus (closest first)
