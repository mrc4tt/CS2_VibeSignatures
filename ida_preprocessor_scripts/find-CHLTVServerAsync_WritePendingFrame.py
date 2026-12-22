#!/usr/bin/env python3
"""Preprocess script for find-CHLTVServerAsync_WritePendingFrame skill.

The class is the binary's (RTTI CHLTVServerAsync, hltvserver_async.cpp). The METHOD
name is descriptive: the engine ships no name for it. What it does: hands one frame to
CHLTVDemoRecorder::WriteFrame and CHLTVBroadcast::WriteFrame, then, only when its third
argument is non-zero, releases the frame list up to that frame's tick.

Anchor: CHLTVDemoRecorder::WriteFrame has exactly two callers on both platforms, this
function and the per-tick update, and only the update carries the profiling scope
"UpdateTick_Impl". It exists only as the step to CHLTVServerAsync_FlushPendingFrames.

14202: linux 0x5ce230, windows 0x180130d60.
"""

from ida_analyze_util import preprocess_common_skill

TARGET_FUNCTION_NAMES = [
    "CHLTVServerAsync_WritePendingFrame",
]

FUNC_XREFS = [
    {
        "func_name": "CHLTVServerAsync_WritePendingFrame",
        "xref_strings": [],
        "xref_gvs": [],
        "xref_signatures": [],
        "xref_funcs": [
            "CHLTVDemoRecorder_WriteFrame",
        ],
        "exclude_funcs": [],
        "exclude_strings": [
            "UpdateTick_Impl",
        ],
        "exclude_gvs": [],
        "exclude_signatures": [],
    },
]

GENERATE_YAML_DESIRED_FIELDS = [
    # (symbol_name, generate_yaml_fields)
    (
        "CHLTVServerAsync_WritePendingFrame",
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
    """Find the caller of CHLTVDemoRecorder::WriteFrame that is not UpdateTick_Impl."""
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
