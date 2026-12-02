"""audit_vtable_diff: slot alignment between two builds' tables, and how far each answer goes."""

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import audit_vtable_diff as D


def body(name, size=20):
    """A slot with its own exact and shape fingerprint."""
    return (f"e{name}", f"s{name}", size)


def stub():
    return ("estub", "sstub", 2)


def table(names):
    return [stub() if n == "." else body(n) for n in names]


def test_identical_tables_are_proven_in_place():
    a = table("abcdef")
    al = D.Alignment(a, list(a))
    assert not al.structural()
    assert al.predict(3) == (3, "proven")


def test_inserted_slot_shifts_everything_behind_it():
    al = D.Alignment(table("abcdef"), table("abcXdef"))
    assert al.inserted == [3] and al.removed == []
    assert al.proven_inserted(3)
    assert al.predict(2) == (2, "proven")
    assert al.predict(3) == (4, "proven")
    assert al.predict(5) == (6, "proven")
    assert al.summary() == "inserted 3; shifted 3..5 +1"


def test_removed_slot_is_gone_not_renamed():
    # the 14197 case: relocation kept a removed virtual's name on the slot's new tenant
    al = D.Alignment(table("abcdef"), table("abdef"))
    assert al.removed == [2]
    assert al.predict(2) == (None, "proven")
    assert al.predict(3) == (2, "proven")


def test_removed_and_inserted_with_the_length_kept():
    # the table's length says nothing here; only the fingerprints do
    al = D.Alignment(table("abcdef"), table("abdeXf"))
    assert al.removed == [2] and al.inserted == [4]
    assert al.predict(3) == (2, "proven")
    assert al.predict(5) == (5, "proven")


def test_look_alike_stubs_never_prove_which_one_left():
    al = D.Alignment(table("a...b"), table("a..b"))
    assert len(al.removed) == 1
    assert not al.proven_removed(al.removed[0])
    assert "?" in al.summary()
    assert al.predict(4) == (3, "proven")           # b is its own anchor
    assert al.predict(2)[1] != "proven"


def test_changed_body_between_anchors_keeps_its_slot():
    a = table("abcde")
    b = table("abcde")
    b[2] = ("eNEW", "sc", 20)                        # same shape, other constants
    al = D.Alignment(a, b)
    assert not al.structural()
    assert al.predict(2) == (2, "proven")
    b[2] = ("eNEW", "sNEW", 20)                      # rewritten outright
    assert D.Alignment(a, b).predict(2) == (2, "likely")


def test_layout_change_leaves_shapes_to_align_by():
    a = table("abcdef")
    b = [("x" + e, s, n) for e, s, n in table("abXcdef")]     # every displacement moved
    al = D.Alignment(a, b)
    assert al.anchors == []
    assert al.inserted == [2]
    new, confidence = al.predict(4)
    assert new == 5 and confidence == "likely"


def test_pe_table_end_is_not_proof():
    a, b = table("abc"), table("abcXY")
    assert D.Alignment(a, b, end_reliable=True).proven_inserted(3)
    assert not D.Alignment(a, b, end_reliable=False).proven_inserted(3)


def test_moved_virtual_is_reported_as_moved():
    al = D.Alignment(table("abcdef"), table("acdebf"))
    assert al.moved == {1: 4}
    assert al.summary().startswith("moved 1 -> 4")
    assert al.predict(1) == (4, "likely")


def test_rewritten_run_is_unresolved():
    a = table("a") + [("e1", "s1", 9), ("e2", "s2", 9), ("e3", "s3", 9)] + table("b")
    b = table("a") + [("e7", "s7", 9), ("e8", "s8", 9)] + table("b")
    al = D.Alignment(a, b)
    assert al.rewritten == [(1, 4, 1, 3)]
    assert al.predict(2) == (None, "unresolved")
    assert al.predict(4) == (3, "proven")


def test_class_names():
    assert D.pretty_itanium("13CEngineServer") == "CEngineServer"
    assert D.pretty_itanium("N5GCSDK18CProtoBufNetPacketE") == "GCSDK::CProtoBufNetPacket"
    assert D.pretty_itanium("15CTier2AppSystemI14ISource2ServerLx0EE") == "15CTier2AppSystemI14ISource2ServerLx0EE"
    assert D.pretty_msvc(".?AVCEngineServer@@") == "CEngineServer"
    assert D.pretty_msvc(".?AVCProtoBufNetPacket@GCSDK@@") == "GCSDK::CProtoBufNetPacket"
    assert D.pretty_msvc(".?AV?$CNetMessagePB@$03VCNETMsg_Tick@@@@") == ".?AV?$CNetMessagePB@$03VCNETMsg_Tick@@@@"


def facts(names, base=0x1000):
    slots = table(names)
    return {"version": D.FACTS_VERSION, "tables": [{
        "class": "CThing", "raw": "6CThing", "offset": 0, "ordinal": 0, "va": 0x9000,
        "slots": [list(s) for s in slots], "targets": [base + 16 * i for i in range(len(slots))],
        "end_reliable": True}]}


def test_audit_records_names_the_gone_and_the_contradicted():
    old, new = facts("abcdef"), facts("abdef")
    old_records = {"CThing_C": ("CThing", 2, None), "CThing_E": ("CThing", 4, None), "CThing_A": ("CThing", 0, None)}
    findings, checked = D.audit_records(old, new, old_records, {})
    assert checked == 3
    assert {(f["symbol"], f["verdict"], f["new"]) for f in findings} == {
        ("CThing_C", "GONE", None), ("CThing_E", "MOVES", 3)}
    # the run kept the old index on E: the table proves 3
    findings, _ = D.audit_records(old, new, old_records, {"CThing_E": ("CThing", 4, None)})
    assert [(f["symbol"], f["verdict"]) for f in findings if f["verdict"] == "CONTRADICTED"] == [
        ("CThing_E", "CONTRADICTED")]
    findings, _ = D.audit_records(old, new, old_records, {"CThing_E": ("CThing", 3, None), "CThing_A": ("CThing", 0, None)})
    assert [f["symbol"] for f in findings] == ["CThing_C"]


def test_relocation_table_verdict_reads_cached_facts_only(tmp_path):
    for gamever, names in (("100", "abcdef"), ("101", "abdef")):
        os.makedirs(tmp_path / gamever)
        (tmp_path / gamever / "server.linux.json").write_text(json.dumps(facts(names)))
    ask = lambda old, new: D.relocation_table_verdict(
        "linux", "CThing", old, new, None, "server", "100", "101", factsdir=str(tmp_path))
    assert ask(4, 3) == "ok"
    assert ask(4, 4) == "shifted"
    assert ask(2, 2) == "shifted"                    # the slot is gone
    assert D.relocation_table_verdict("linux", "CThing", 4, 3, None, "engine", "100", "101",
                                      factsdir=str(tmp_path)) is None
    assert D.relocation_table_verdict("linux", "COther", 4, 3, None, "server", "100", "101",
                                      factsdir=str(tmp_path)) is None
