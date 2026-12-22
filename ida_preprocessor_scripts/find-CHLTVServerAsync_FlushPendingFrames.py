#!/usr/bin/env python3
"""Preprocess script for find-CHLTVServerAsync_FlushPendingFrames skill.

CounterStrikeSharp hooks this (core.json CstvStopRecordFixEnabled). The class is the
binary's (RTTI CHLTVServerAsync); the METHOD name is descriptive, the engine ships none.

(this, bool final, a3): writes every frame not yet written, then every frame still in
the tv_delay queue, expanding each one first. tv_stoprecord calls it with final = 0 and
the expanded frames then stay in the frame list until they age out of the delay window
(about 2 GB at tv_delay 105); CHLTVServer::Shutdown calls it with final = 1, which
releases each frame once written.

Anchor: the only caller of CHLTVServerAsync_WritePendingFrame (two call sites in it), on
both platforms. Second signal (rule 12), measured on 14202 linux with a debugger on a
live server: one tv_stoprecord at tv_delay 105 entered it once with final = 0 and a
delay queue of 6720, and returned with the queue at 0 after 6720 expansions and 6720
CHLTVDemoRecorder::WriteFrame calls.

14202: linux 0x5ce3d0, windows 0x180130b00.
"""

from ida_analyze_util import preprocess_common_skill

TARGET_FUNCTION_NAMES = [
    "CHLTVServerAsync_FlushPendingFrames",
]

FUNC_XREFS = [
    {
        "func_name": "CHLTVServerAsync_FlushPendingFrames",
        "xref_strings": [],
        "xref_gvs": [],
        "xref_signatures": [],
        "xref_funcs": [
            "CHLTVServerAsync_WritePendingFrame",
        ],
        "exclude_funcs": [],
        "exclude_strings": [],
        "exclude_gvs": [],
        "exclude_signatures": [],
    },
]

GENERATE_YAML_DESIRED_FIELDS = [
    # (symbol_name, generate_yaml_fields)
    (
        "CHLTVServerAsync_FlushPendingFrames",
        [
            "func_name",
            "func_sig",
            "func_va",
            "func_rva",
            "func_size",
        ],
    ),
]


async def preprocess_skill(
    session,
    skill_name,
    expected_outputs,
    old_yaml_map,
    new_binary_dir,
    platform,
    image_base,
    debug=False,
):
    """Find the only caller of CHLTVServerAsync_WritePendingFrame."""
    _ = skill_name
    return await preprocess_common_skill(
        session=session,
        expected_outputs=expected_outputs,
        old_yaml_map=old_yaml_map,
        new_binary_dir=new_binary_dir,
        platform=platform,
        image_base=image_base,
        func_names=TARGET_FUNCTION_NAMES,
        func_xrefs=FUNC_XREFS,
        generate_yaml_desired_fields=GENERATE_YAML_DESIRED_FIELDS,
        debug=debug,
    )
