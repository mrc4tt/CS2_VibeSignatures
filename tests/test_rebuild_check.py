import hashlib

import rebuild_check as R

LISTING = """Content Manifest for Depot 2347773

Manifest ID / date     : 3928186611856118819 / 12/07/2026 21:57:17
Total number of files  : 81

          Size Chunks File SHA                                 Flags Name
        155548      1 17bbe7faccf14a0b22497a6d34df9776c6567d61     0 game/bin/linuxsteamrt64/cs2
      11044736     11 b331c20afbb1c85b801cbbeda6b03a57e1afb907     0 game/bin/linuxsteamrt64/libengine2.so
      41630264     40 ae225a64650bd2f328311e11bf961b8a0aaa44fa     0 game/csgo/bin/linuxsteamrt64/libserver.so
"""


def test_parse_manifest_reads_id_and_file_hashes():
    manifest_id, files = R.parse_manifest(LISTING)
    assert manifest_id == "3928186611856118819"
    assert files["game/csgo/bin/linuxsteamrt64/libserver.so"] == "ae225a64650bd2f328311e11bf961b8a0aaa44fa"
    assert len(files) == 3


def binary(tmp_path, module, name, content):
    folder = tmp_path / "bin" / "14201" / module
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(content)
    return hashlib.sha1(content).hexdigest()


def test_changed_binaries_names_only_what_differs(tmp_path):
    same = binary(tmp_path, "engine", "libengine2.so", b"engine")
    binary(tmp_path, "server", "libserver.so", b"analysed server")
    binary(tmp_path, "server", "server.dll", b"windows server")
    # IDA's files sit next to the binary and are not binaries.
    (tmp_path / "bin" / "14201" / "server" / "libserver.so.i64").write_bytes(b"db")
    (tmp_path / "bin" / "14201" / "server" / "CCSBot_Idle.linux.yaml").write_text("x")
    binaries = R.analysed_binaries(str(tmp_path / "bin"), "14201")
    assert [name for _, name, _ in binaries] == ["libengine2.so", "libserver.so", "server.dll"]

    manifests = {
        "2347773": ("1", {"game/bin/linuxsteamrt64/libengine2.so": same,
                          "game/csgo/bin/linuxsteamrt64/libserver.so": "0" * 40,
                          # another game's copy with the same name must not be the one fetched
                          "game/aaa/bin/linuxsteamrt64/libserver.so": "1" * 40}),
        # the windows depot was not asked for: its binary is left alone
    }
    assert R.changed_binaries(binaries, manifests) == [
        ("server", "libserver.so", "linux", "2347773", "game/csgo/bin/linuxsteamrt64/libserver.so")]


def test_changed_binaries_is_empty_when_the_depot_has_the_analysed_files(tmp_path):
    sha = binary(tmp_path, "server", "server.dll", b"windows server")
    manifests = {"2347771": ("2", {"game/csgo/bin/win64/server.dll": sha})}
    assert R.changed_binaries(R.analysed_binaries(str(tmp_path / "bin"), "14201"), manifests) == []


def test_judge_entry_ignores_addresses_of_the_analysed_binary():
    # The pattern still resolves once; only the stored address moved with the rebuild.
    moved = {"name": "CHostStateMgr::StartNewRequest", "kind": "signature",
             "platforms": {"linux": {"status": "ok", "func": "mismatch", "sig": "mismatch",
                                     "verification": "contradicted"}}}
    slot = {"name": "CEntityResourceManifest_AddResource", "kind": "offset",
            "platforms": {"linux": {"status": "match", "value": 0, "rtti": "mismatch"}}}
    assert R.judge_entry(moved) == []
    assert R.judge_entry(slot) == []


def test_judge_entry_reports_a_dead_signature_and_a_moved_struct_offset():
    dead = {"name": "Host_Say", "kind": "signature",
            "platforms": {"linux": {"status": "broken"}, "windows": {"status": "ambiguous"},
                          "other": {"status": "not-shipped"}}}
    assert R.judge_entry(dead) == [("linux", "signature broken"), ("windows", "signature ambiguous")]
    offset = {"name": "CNetworkGameServer::ClientList", "kind": "offset",
              "platforms": {"linux": {"status": "match", "value": 616, "insn": "mismatch"},
                            "windows": {"status": "match", "value": 616, "insn": "ok"}}}
    assert R.judge_entry(offset) == [("linux", "offset 616: instruction mismatch")]


def test_record_rebuild_writes_the_full_set_once(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "binary_locks").mkdir()
    (tmp_path / "binary_locks" / "14201.json").write_text(
        '{"binaries": {"tier0": {"linux": {"sha256": "x", "path": "game/bin/linuxsteamrt64/libtier0.so"}}}}')
    new_root = tmp_path / "rebuilt"
    for module, name, content in (("server", "libserver.so", b"new server"), ("server", "server.dll", b"new dll"),
                                  ("tier0", "libtier0.so", b"same tier0")):
        (new_root / module).mkdir(parents=True, exist_ok=True)
        (new_root / module / name).write_bytes(content)
    (new_root / "server" / "libserver.so.i64").write_bytes(b"not a binary")
    manifests = {"2347773": ("111", {}), "2347771": ("222", {})}
    changed = [("server", "libserver.so", "linux", "2347773", "game/csgo/bin/linuxsteamrt64/libserver.so"),
               ("server", "server.dll", "windows", "2347771", "game/csgo/bin/win64/server.dll")]

    assert not R.is_recorded("14201", manifests)
    assert R.record_rebuild("14201", manifests, str(new_root), changed) is True
    assert R.is_recorded("14201", manifests)
    # A second verification of the same rebuild adds nothing.
    assert R.record_rebuild("14201", manifests, str(new_root), changed) is False

    assert (tmp_path / "binary_rebuilds" / "14201.json").is_file()
    data = R.load_rebuilds("14201")
    assert data["game_version"] == "14201" and len(data["rebuilds"]) == 1
    entry = data["rebuilds"][0]
    assert entry["manifests"] == {"2347771": "222", "2347773": "111"}
    assert entry["rebuilt"] == ["libserver.so", "server.dll"]
    assert entry["binaries"] == {
        "server": {"linux": {"sha256": hashlib.sha256(b"new server").hexdigest(),
                             "path": "game/csgo/bin/linuxsteamrt64/libserver.so"},
                   "windows": {"sha256": hashlib.sha256(b"new dll").hexdigest(),
                               "path": "game/csgo/bin/win64/server.dll"}},
        # not rebuilt: hashed all the same, its path taken from the analysed lock
        "tier0": {"linux": {"sha256": hashlib.sha256(b"same tier0").hexdigest(),
                            "path": "game/bin/linuxsteamrt64/libtier0.so"}},
    }
    # Another rebuild of the same version is a second entry.
    assert R.record_rebuild("14201", {"2347773": ("333", {})}, str(new_root), changed[:1]) is True
    assert len(R.load_rebuilds("14201")["rebuilds"]) == 2
