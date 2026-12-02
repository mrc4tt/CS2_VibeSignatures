"""hunter_backtest: the tallies, and the strong-family rule the measurement changed."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import hunt_core
import hunter_backtest as B


def row(truth, votes, full, blind):
    return {"symbol": f"S{truth}", "truth": truth, "votes": votes,
            "full": {"va": full, "how": "reloc", "score": 1.0},
            "blind": {"va": blind, "how": "strings 3/3 + neighbour", "score": 1.0}}


def test_summarise_counts_votes_and_decisions():
    doc = {"rows": [
        row(10, {"s_reloc": [[10, "reloc"]], "s_neighbour": [[10, "neighbour"], [11, "neighbour"]]}, 10, 10),
        row(20, {"s_reloc": [[21, "reloc"]], "s_neighbour": []}, 21, None),
    ]}
    s = B.summarise(doc)
    assert s["strategies"]["s_reloc"] == [2, 1, 0, 1]           # voted, right alone, among, wrong
    assert s["strategies"]["s_neighbour"] == [1, 0, 1, 0]
    assert dict(s["full"]) == {"right": 1, "wrong": 1}
    assert dict(s["blind"]) == {"right": 1, "undecided": 1}
    assert [w["symbol"] for w in s["wrong"]] == ["S20"]
    assert s["blind_how"] == {"neighbour + strings": [1, 0]}


def test_callee_heads_is_not_strong_evidence():
    # 14201: right 17-37 % of the time alone; every family left here measured 98 % and up
    strong = hunt_core.Hunter._strong_families(["callee-heads 3/4", "consts 5", "neighbour score 0.9"])
    assert strong == {"consts"}
