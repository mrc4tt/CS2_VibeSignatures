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
    old_records = {"CThing_C": ("CThing", 2, None, 0), "CThing_E": ("CThing", 4, None, 0), "CThing_A": ("CThing", 0, None, 0)}
    findings, checked = D.audit_records(old, new, old_records, {})
    assert checked == 3
    assert {(f["symbol"], f["verdict"], f["new"]) for f in findings} == {
        ("CThing_C", "GONE", None), ("CThing_E", "MOVES", 3)}
    # the run kept the old index on E: the table proves 3
    findings, _ = D.audit_records(old, new, old_records, {"CThing_E": ("CThing", 4, None, 0)})
    assert [(f["symbol"], f["verdict"]) for f in findings if f["verdict"] == "CONTRADICTED"] == [
        ("CThing_E", "CONTRADICTED")]
    findings, _ = D.audit_records(old, new, old_records, {"CThing_E": ("CThing", 3, None, 0), "CThing_A": ("CThing", 0, None, 0)})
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


# ---- SDK headers against the tables

def impl_facts(names, cls="CImpl", bases=(("IThing", 0),), pe=False, reliable=True):
    slots = table(names)
    raw = f".?AV{cls}@@" if pe else f"{len(cls)}{cls}"
    return {"version": D.FACTS_VERSION, "bases": {cls: [list(b) for b in bases]}, "tables": [{
        "class": cls, "raw": raw, "offset": 0, "ordinal": 0, "va": 0x9000,
        "slots": [list(s) for s in slots], "targets": [0x1000 + 16 * i for i in range(len(slots))],
        "end_reliable": reliable}]}


def header(count, cls="IThing"):
    return {"test": f"{cls}_Linux", "class": cls, "platform": "linux", "names": [cls], "modules": ["server"],
            "slots": {str(i): f"Method{i}" for i in range(count)}}


def test_header_is_found_through_its_implementer():
    kind, tables = D.tables_for_header(impl_facts("abcdef"), ["IThing"])
    assert kind == "via" and [t["class"] for t in tables] == ["CImpl"]
    assert D.tables_for_header(impl_facts("abcdef", bases=(("IOther", 0),)), ["IThing"])[1] == []
    # a base that sits at another offset shares another table, not this one
    assert D.tables_for_header(impl_facts("abcdef", bases=(("IThing", 8),)), ["IThing"])[1] == []


def test_header_matching_an_unchanged_table_is_ok():
    f = impl_facts("abcdef")
    assert D.sdk_check(header(4), {"server": (f, f)}, {})["verdict"] == "ok"
    assert D.sdk_check(header(4), {}, {})["verdict"] == "no-table"


def test_header_longer_than_its_table_is_broken():
    f = impl_facts("abcd")
    result = D.sdk_check(header(6), {"server": (f, f)}, {})
    assert result["verdict"] == "BROKEN" and "declares 6" in result["notes"][0]
    # an ELF table that lost a zero tail may simply be read short
    f = impl_facts("abcd", reliable=False)
    assert D.sdk_check(header(6), {"server": (f, f)}, {})["verdict"] == "ok"


def test_change_inside_the_header_range_needs_a_record_behind_it():
    old, new = impl_facts("abcdef"), impl_facts("abXcdef")
    blind = D.sdk_check(header(5), {"server": (old, new)}, {})
    assert blind["verdict"] == "UNCHECKED" and "inserted 2 (header: Method2)" in blind["notes"][0]
    records = {"server": {"IThing_D": ("IThing", 4, None, 0)}}
    assert D.sdk_check(header(5), {"server": (old, new)}, records)["verdict"] == "changed"
    # a record in front of the change proves nothing about what is behind it
    records = {"server": {"IThing_A": ("IThing", 0, None, 0)}}
    assert D.sdk_check(header(5), {"server": (old, new)}, records)["verdict"] == "UNCHECKED"


def test_change_behind_the_header_range_is_the_implementers_own():
    old, new = impl_facts("abcdef"), impl_facts("abcdeXf")
    assert D.sdk_check(header(3), {"server": (old, new)}, {})["verdict"] == "ok"


# ---- which table a record counts in

def test_record_class_strips_the_vtable_artifact_suffix():
    assert D.record_class("CSource2Server_vtable") == ("CSource2Server", 0)
    assert D.record_class("CSource2Server_vtable2") == ("CSource2Server", 1)
    assert D.record_class("INetworkMessages") == ("INetworkMessages", 0)


def test_interface_record_is_followed_through_its_implementers():
    old, new = impl_facts("abcdef"), impl_facts("abdef")
    findings, checked = D.audit_records(old, new, {"IThing_E": ("IThing", 4, None, 0)}, {})
    assert checked == 1 and [(f["verdict"], f["new"]) for f in findings] == [("MOVES", 3)]


def test_record_of_a_class_in_another_module_is_followed_there():
    empty = {"version": D.FACTS_VERSION, "tables": [], "bases": {}}
    old, new = facts("abcdef"), facts("abdef")
    assert D.audit_records(empty, empty, {"CThing_C": ("CThing", 2, None, 0)}, {}) == ([], 0)
    findings, checked = D.audit_records(empty, empty, {"CThing_C": ("CThing", 2, None, 0)}, {}, [(old, new)])
    assert checked == 1 and findings[0]["verdict"] == "GONE"


def test_implementers_that_disagree_leave_the_slot_unresolved():
    def two(first, second):
        a, b = impl_facts(first, cls="CImplA"), impl_facts(second, cls="CImplB")
        return {"version": D.FACTS_VERSION, "bases": {**a["bases"], **b["bases"]}, "tables": a["tables"] + b["tables"]}
    findings, _ = D.audit_records(two("abcdef", "ghijkl"), two("abdef", "ghijkl"),
                                  {"IThing_E": ("IThing", 4, None, 0)}, {})
    assert [f["verdict"] for f in findings] == ["UNRESOLVED"]
