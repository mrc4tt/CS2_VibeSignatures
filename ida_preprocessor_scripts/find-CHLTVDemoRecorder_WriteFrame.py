#!/usr/bin/env python3
"""Preprocess script for find-CHLTVDemoRecorder_WriteFrame skill.

String-anchored: the function prints its own name in three error paths. The anchor is
the VoiceData one, because the bare scope name "CHLTVDemoRecorder::WriteFrame" is also
a prefix of CHLTVDemoRecorder::WriteFrameImmediate's strings and the matcher is a
substring match.

Read by find-CHLTVServerAsync_WritePendingFrame, which is how
CHLTVServerAsync_FlushPendingFrames (CounterStrikeSharp's key) is reached: that
function carries no string of its own.

14202: linux 0x5af560, windows 0x1801271b0.
"""

from ida_analyze_util import preprocess_common_skill

TARGET_FUNCTION_NAMES = [
    "CHLTVDemoRecorder_WriteFrame",
]

FUNC_XREFS = [
    {
        "func_name": "CHLTVDemoRecorder_WriteFrame",
        "xref_strings": [
            "CHLTVDemoRecorder::WriteFrame: Failed to serialize CSVCMsg_VoiceData_t",
        ],
        "xref_gvs": [],
        "xref_signatures": [],
        "xref_funcs": [],
        "exclude_funcs": [],
        "exclude_strings": [],
        "exclude_gvs": [],
        "exclude_signatures": [],
    },
]

GENERATE_YAML_DESIRED_FIELDS = [
    # (symbol_name, generate_yaml_fields)
    (
        "CHLTVDemoRecorder_WriteFrame",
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
    """Find CHLTVDemoRecorder::WriteFrame by its own error string."""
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
