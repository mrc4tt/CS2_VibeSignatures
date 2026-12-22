#!/usr/bin/env python3
"""Ensure every symbol from the local plugin gamedata seeds is analyzable in an
analysis config.

Reads every entry from the seed files below (weaponpaints, matchzy, bot-controller,
bot-hider) and injects into the server module of the given config:

  - a find-task (skills:)        name: find-<symbol>, expected_output <symbol>.{platform}.yaml
  - a symbol entry (symbols:)    category derived from the gamedata entry:
                                     signatures       -> func
                                     offsets + m_*    -> structmember (struct: + member:)
                                     offsets + method -> vfunc
  - an alias for ::-style keys so gamedata key names resolve to symbol names
  - a SKILL.md under .claude/skills/find-<symbol>/ when one does not already exist

Idempotent per symbol: already-present symbols are skipped, so newly added gamedata
entries are picked up on the next run without duplicating existing ones.

Usage:
  uv run ensure_local_gamedata_symbols.py -config configs/14178b.yaml
  uv run ensure_local_gamedata_symbols.py            # newest configs/<GAMEVER>.yaml
"""

import argparse
import glob
import json
import os
import re
import sys

from gamedata_utils import generator_key_overrides

SEEDS = [
    "gamedata-generators/weaponpaints/gamedata/weaponpaints.json",
    "gamedata-generators/matchzy/gamedata/matchzy.json",
    "gamedata-generators/bot-controller/gamedata/bot-controller.json",
    "gamedata-generators/bot-hider/gamedata/bot-hider.json",
]

SKILLS_DIR = ".claude/skills"

# BotProfile er en non-polymorphic POD (ingen vtable) - offset-entries er structmembers.
# Member-navne fra Bot-Improver referencegamedata (IDA-verificeret 14178b: POD, win==linux).
BUYSTATE_MEMBERS = {
    "DoneBuying": "m_doneBuying",
    "InitialDelay": "m_isInitialDelay",
}
BOTPROFILE_MEMBERS = {
    "Aggression": "m_aggression",
    "Skill": "m_skill",
    "Teamwork": "m_teamwork",
    "WeaponPref": "m_weaponPreference",
    "WeaponPrefCount": "m_weaponPreferenceCount",
    "Cost": "m_cost",
    "Difficulty": "m_difficultyFlags",
    "ReactionTime": "m_reactionTime",
    "AttackDelay": "m_attackDelay",
    "LookAngleMaxAccelAttacking": "m_lookAngleMaxAccelAttacking",
    "LookAngleStiffnessAttacking": "m_lookAngleStiffnessAttacking",
    "LookAngleDampingAttacking": "m_lookAngleDampingAttacking",
}

# Symbols this fork carries that upstream does not. sync_upstream.sh resolves
# config conflicts in upstream's favour, so an upstream merge silently DROPS them
# from the newest config - it did exactly that to all six CustomHud entries on
# 14181, whose artifacts then packed as "undeclared symbol YAML" and shipped
# nowhere. Re-injected on every run, like the seed symbols.
FORK_OWNED_SYMBOLS = [
    # (symbol_name, category, lib, alias)
    ("CCSCustomHudLayout_SetDialogVariableString", "func", None, None),
    ("CCSCustomHudLayout_SetDialogVariableStringForPlayer", "func", None, None),
    ("CCSCustomHudLayout_SetHasClass", "func", None, None),
    ("CCSCustomHudLayout_SetHasClassForPlayer", "func", None, None),
    ("CCSCustomHudLayout_SetInputCaptureEnabled", "func", None, None),
    ("CCSPointScript_OnCustomHudClicked", "func", None, None),
    # ModSharp-only overload of EmitSoundFilter (const char* soundname variant) - see
    # gamedata-generators/modsharp-public/gamedata.py KEY_SYMBOL_OVERRIDES and abi_guard.py.
    ("CBaseEntity_EmitSoundFilter_SoundName", "func", None, None),
    # CS2Fixes' gamedata asks for this under the alias; upstream declares neither
    ("CTakeDamageInfo_ctor", "func", None, "CTakeDamageInfo"),
    # CounterStrikeSharp ships this signature and the cs2-signatures tracker had no
    # reference for it: the artifacts existed only on 14178b and no task declared
    # them, so gamesymbol_snapshot dropped them as undeclared. Relocated to 14181
    # (linux 0x1904cd0, windows 0x180d452d0, both a unique wildcarded match).
    ("CCSNavArea_IsValidNavMesh", "func", None, None),
    # CS2Fixes ships signatures for these three and the analysis had no record under
    # any name - verified by resolving its own patterns in libserver.so/server.dll and
    # finding no artifact at the resulting addresses. All three are server functions
    # with a clean head and a unique match on both platforms.
    ("SetBeamOrigin", "func", None, None),
    ("SetBeamEndPos", "func", None, None),
    ("IsCommandWhitelisted", "func", None, None),
    # CS2Fixes lists this in both Signatures and Patches: the anchor is the `75 ??`
    # (jnz) it rewrites to EB to force the branch, so it is a patch site rather than a
    # function head - hence category patch with patch_bytes, not func.
    ("SetSchemaHammerUniqueId", "patch", None, None),
    # MatchZy's spectator coach: the jump in the voice/team-chat permission core that
    # limits a coach to warmup/timeouts/halftime (CS:GO's sv_coach_comm_unrestricted
    # bypass is gone in CS2). Made unconditional at runtime by the plugin; the record
    # keeps the site tracked. Anchor and evidence in the preprocessor's docstring.
    ("CCSGameRules_CanPlayerHear_CoachCommGate", "patch", None, None),
    # CounterStrikeSharp's key is offsets-only, so it carries no signatures.library,
    # and the config declared the artifact through per-platform declaration tasks
    # without ever adding a symbols: entry - so build_function_library_map had no
    # library for it and the generator skipped it as "unknown library". The slots
    # sat frozen in the template instead (linux 0 / windows 2, which the artifacts
    # do confirm). Declared here so they are regenerated and RTTI-checked instead.
    ("CEntityResourceManifest_AddResource", "vfunc", "engine", None),
    # The function StripperCS2 hooks to rewrite a map's entity lump, in a module
    # upstream does not analyse at all - see FORK_OWNED_MODULES, which creates the
    # module block this entry needs before inject() can place it.
    ("CWorldRendererMgr_CreateWorld_Internal", "func", "worldrenderer", "CWorldRendererMgr::CreateWorld_Internal"),
    # CounterStrikeSharp hooks CHLTVServerAsync_FlushPendingFrames (core.json
    # CstvStopRecordFixEnabled): tv_stoprecord calls it with final = 0 and, with
    # tv_delay above 0, the expanded delay frames then stay allocated (about 2 GB at
    # tv_delay 105). It has no string, so it is reached in two steps from
    # CHLTVDemoRecorder::WriteFrame, which prints its own name. The class names are the
    # binary's (RTTI); the two CHLTVServerAsync method names are descriptive, the
    # engine ships none. The config tasks carry expected_input for the chain; anchors
    # and the measurements behind the identification are in the preprocessors.
    ("CHLTVDemoRecorder_WriteFrame", "func", "engine", "CHLTVDemoRecorder::WriteFrame"),
    ("CHLTVServerAsync_WritePendingFrame", "func", "engine", None),
    ("CHLTVServerAsync_FlushPendingFrames", "func", "engine", None),
    # HvH.gg TeleportFix hooks this as "RunCommand" (this = movement services, arg 2 =
    # CUserCmd*) to sanitise view angles. Its own signatures stopped matching on 14182
    # (linux) and are gone on windows too. The name is the function's own profiling
    # scope, "UpdateInputState" with ../../game/shared/player_movementservices.cpp; it
    # is the base the CCSPlayer_MovementServices override calls first (linux slot 24,
    # windows 23). Not PlayerRunCommand (slot 26/25), which modsharp calls RunCommand.
    ("CPlayer_MovementServices_UpdateInputState", "func", None, "RunCommand"),
    # CleanerCS2 hooks tier0's internal logging funnel to drop console lines that
    # match a regex. Every path ends here - Msg/Warning/ConMsg/DevMsg format first and
    # call it directly, LoggingSystem_Log and the exported LoggingSystem_LogDirect call
    # it too - so the export alone would miss most output. The plugin's key is
    # "LogDirect"; the module is fork-owned, see FORK_OWNED_MODULES.
    ("CLoggingSystem_LogDirect", "func", "tier0", "LogDirect"),
    # Virtual of CPlayer_ObserverServices (14192: linux slot 35, windows 34); the key
    # is the plugin's own spelling. No string to anchor on, so the preprocessor
    # relocates under FUNC_VTABLE_RELATIONS; the first baseline came from the plugin's
    # signatures via emit_artifact.py, see the preprocessor's docstring.
    (
        "CPlayer_ObserverServices_IsValidObserverTarget",
        "vfunc",
        None,
        "CPlayer_ObserverServices::IsValidObserverTarget",
    ),
    # MultiAddonManager's three signatures (src/multiaddonmanager.cpp), published by the
    # multiaddonmanager generator. Both engine ones print a string of their own and
    # are string-anchored; ReplyConnection names itself "CNetworkGameServerBase::
    # ReplyConnection" in its profiling scope, the key keeps the plugins' spelling.
    # 14192 baseline: linux 0x38d360 / 0x515a10, windows 0x18021e480 / 0x1800a5930.
    ("CHostStateMgr_StartNewRequest", "func", "engine", "CHostStateMgr::StartNewRequest"),
    ("CNetworkGameServerBase_ReplyConnection", "func", "engine", "CNetworkGameServer::ReplyConnection"),
    # Takes no arguments and returns the first mounted addon's workshop id
    # (IVApplication vfunc 312, then V_atoui64). No string of its own: it is the first
    # call in the function printing "Saving existing workshop save file from %s\n".
    # 14192 baseline: linux 0xb88db0, windows 0x18026e4a0.
    ("ScriptGetAddon", "func", "server", None),
    # cs2-menus (configs/signatures.ini, cs2-menus generator). It hooks the say and
    # say_team ConCommand handlers as UTIL_Say / UTIL_SayTeam - string-anchored on the
    # registration's help text; 14183 linux 0x1870910 / 0x1870840. OnTakeDamagePre is
    # CCSPlayer_DamageReactServices' TakeDamage (14183 linux 0x157f5a0), no string of
    # its own and no baseline artifact yet - see its preprocessor's docstring.
    ("Say_CommandHandler", "func", "server", None),
    ("SayTeam_CommandHandler", "func", "server", None),
    ("CCSPlayer_DamageReactServices_TakeDamage", "func", "server", None),
    # Engine and network interface records, read by the hl2sdk ABI check (cpp tests).
    # Each identified on 14192 on both platforms by its body.
    # CServerSideClientBase slots (SDK serversideclientbase.h order; linux has two
    # dtor slots, windows one): Reconnect prints "Forcing client reconnect", SetRate
    # "setting rate to %d", ShouldSendMessages names itself, SetUpdateRate writes the
    # snapshot interval, FreeBaselines frees "BaseLine", MarkToKick/UnmarkToKick set and
    # clear one byte. Slot 58/56 re-reads "rate" from userinfo: the SDK's
    # UpdateRateFromUserInfo.
    ("CServerSideClientBase_Reconnect", "vfunc", "engine", None),
    ("CServerSideClientBase_SetRate", "vfunc", "engine", None),
    ("CServerSideClientBase_SetUpdateRate", "vfunc", "engine", None),
    ("CServerSideClientBase_GetRate", "vfunc", "engine", None),
    ("CServerSideClientBase_ShouldSendMessages", "vfunc", "engine", None),
    ("CServerSideClientBase_UpdateSendState", "vfunc", "engine", None),
    ("CServerSideClientBase_UpdateUserSettings", "vfunc", "engine", None),
    ("CServerSideClientBase_UpdateRateFromUserInfo", "vfunc", "engine", None),
    ("CServerSideClientBase_FreeBaselines", "vfunc", "engine", None),
    ("CServerSideClientBase_MarkToKick", "vfunc", "engine", None),
    ("CServerSideClientBase_UnmarkToKick", "vfunc", "engine", None),
    ("CServerSideClient_SendNetMessage", "vfunc", "engine", None),
    # No function to signature: linux's override is `return 1` and windows folds the slot
    # into a `mov al,1; ret` shared by dozens. The slot is read where the handler for
    # CCLCMsg_RespondCvarValue (message 25) is bound - a member pointer 0x141 on linux
    # (Itanium offset + 1), the only `jmp [rax+0x130]` vcall thunk in engine2.dll.
    ("CServerSideClient_ProcessRespondCvarValue", "vfunc", "engine", None),
    # CServerSideClientBase's FilterMessage as reached through its
    # INetworkMessageProcessingPreFilter subobject (this-48 copy, RebroadcastSourceId
    # check): linux 0x5430d0, windows 0x1800c4210.
    ("INetworkMessageProcessingPreFilter_FilterMessage", "func", "engine", None),
    # Interface slots filed under the implementing class. SetClientListening writes the
    # VoiceStreams bit vector (SetClientProximity, one later, writes VoiceProximity);
    # PostEventAbstract is the client-array overload (count + uint64*), linux 15 /
    # windows 16 since MSVC reverses overloads; DispatchConCommand takes the uint16
    # command handle (0xFFFF = invalid).
    ("CEngineServer_SetClientListening", "vfunc", "engine", None),
    ("CGameEventSystem_PostEventAbstract", "vfunc", "engine", None),
    ("CCvar_DispatchConCommand", "vfunc", "tier0", None),
    # CNetChan's INetChannelInfo / INetChannel slots (SDK inetchannel(info).h order,
    # anchored in the binary by GetLateFrameJitterThreshold at 24 returning what slot
    # 59/58 stores, CNetChan::SendNetMessage/Transmit/CanPacket/SetTimeout strings, and
    # the suppress byte CanPacket tests, which SuppressTransmit stores). INetChannel
    # slots are one higher on linux (two dtor slots).
    # INetworkSystem::GetPublicAdr (SDK inetworksystem.h order, slot 32 on both platforms,
    # PollSocket at 20 + 12). Returns &this->m_PublicAdr (this+0x3c), filling it on first
    # use from SteamGameServer()->GetPublicIP() (vcall +0x108, SetType(NA_IP=3), SetIP):
    # linux 0x2d28a0, windows 0x1800fb200 on 14196. Slot 33 next to it is GetLocalAdr,
    # `lea rax,[this+0x30]; ret`. Read by the INetworkSystem cpp tests (CNetworkSystem_*).
    ("CNetworkSystem_GetPublicAdr", "vfunc", "networksystem", "INetworkSystem_GetPublicAdr"),
    ("CNetChan_GetName", "vfunc", "networksystem", None),
    ("CNetChan_GetAddress", "vfunc", "networksystem", None),
    ("CNetChan_GetRemoteAddress", "vfunc", "networksystem", None),
    ("CNetChan_GetTime", "vfunc", "networksystem", None),
    ("CNetChan_GetTimeConnected", "vfunc", "networksystem", None),
    ("CNetChan_GetDataRate", "vfunc", "networksystem", None),
    ("CNetChan_IsLocalHost", "vfunc", "networksystem", None),
    ("CNetChan_IsLoopback", "vfunc", "networksystem", None),
    ("CNetChan_IsTimingOut", "vfunc", "networksystem", None),
    ("CNetChan_IsPlayback", "vfunc", "networksystem", None),
    ("CNetChan_GetAvgLatency", "vfunc", "networksystem", None),
    ("CNetChan_GetEngineLatency", "vfunc", "networksystem", None),
    ("CNetChan_GetAvgLoss", "vfunc", "networksystem", None),
    ("CNetChan_GetAvgChoke", "vfunc", "networksystem", None),
    ("CNetChan_GetAvgData", "vfunc", "networksystem", None),
    ("CNetChan_GetAvgPackets", "vfunc", "networksystem", None),
    ("CNetChan_GetTotalData", "vfunc", "networksystem", None),
    ("CNetChan_GetTotalPackets", "vfunc", "networksystem", None),
    ("CNetChan_GetSequenceNr", "vfunc", "networksystem", None),
    ("CNetChan_GetTimeSinceLastReceived", "vfunc", "networksystem", None),
    ("CNetChan_GetRemoteFramerate", "vfunc", "networksystem", None),
    ("CNetChan_GetTimeoutSeconds", "vfunc", "networksystem", None),
    ("CNetChan_GetTimeUntilTimeout", "vfunc", "networksystem", None),
    ("CNetChan_SetInterpolationAmount", "vfunc", "networksystem", None),
    ("CNetChan_SetNumPredictionErrors", "vfunc", "networksystem", None),
    ("CNetChan_SetShowNetMessages", "vfunc", "networksystem", None),
    ("CNetChan_CanPacket", "vfunc", "networksystem", None),
    ("CNetChan_IsOverflowed", "vfunc", "networksystem", None),
    ("CNetChan_HasPendingReliableData", "vfunc", "networksystem", None),
    ("CNetChan_SetMinDataRate", "vfunc", "networksystem", None),
    ("CNetChan_SetMaxDataRate", "vfunc", "networksystem", None),
    ("CNetChan_SetTimeout", "vfunc", "networksystem", None),
    ("CNetChan_IsTimedOut", "vfunc", "networksystem", None),
    ("CNetChan_SuppressTransmit", "vfunc", "networksystem", None),
    ("CNetChan_IsSuppressingTransmit", "vfunc", "networksystem", None),
    # FireEvent prints "Game Event Fired: %s"; CNavPhysicsInterface's TraceShape
    # forwards to TraceShape(g_GameTraceManager, ...).
    ("CGameEventManager_FireEvent", "vfunc", "server", None),
    ("CNavPhysicsInterface_TraceShape", "vfunc", "server", None),
    # Movement functions: cs2kz's signatures, where they still resolve, land on the
    # same heads; each pair carries the same strings and float constants on
    # both platforms (CategorizePosition 140, CheckFalling 580/350/250, AirMove "PreSource1AirMove", PlayerMove "Can't move", TryPlayerMove
    # 1/32 and the overbounce); CheckJumpButtonLegacy calls the "player_jump" function
    # upstream files as CCSPlayer_MovementServices_CheckJumpButton (OnJumpLegacy there),
    # SetupMove calls CPlayer_MovementServices_ForceButtons. Relocation preprocessors,
    # 14192 baseline.
    ("CCSPlayer_MovementServices_AirAccelerate", "func", "server", None),
    ("CCSPlayer_MovementServices_AirMove", "func", "server", None),
    ("CCSPlayer_MovementServices_CanUnduck", "func", "server", None),
    ("CCSPlayer_MovementServices_CategorizePosition", "func", "server", None),
    ("CCSPlayer_MovementServices_CheckFalling", "func", "server", None),
    ("CCSPlayer_MovementServices_CheckJumpButtonLegacy", "func", "server", None),
    ("CCSPlayer_MovementServices_CheckJumpButtonModern", "func", "server", None),
    ("CCSPlayer_MovementServices_CheckParameters", "func", "server", None),
    ("CCSPlayer_MovementServices_CheckWater", "func", "server", None),
    ("CCSPlayer_MovementServices_Duck", "func", "server", None),
    ("CCSPlayer_MovementServices_Friction", "func", "server", None),
    ("CCSPlayer_MovementServices_LadderMove", "func", "server", None),
    ("CCSPlayer_MovementServices_MoveInit", "func", "server", None),
    ("CCSPlayer_MovementServices_OnJumpModern", "func", "server", None),
    ("CCSPlayer_MovementServices_PlayerMove", "func", "server", None),
    ("CCSPlayer_MovementServices_SetupMove", "func", "server", None),
    ("CCSPlayer_MovementServices_TryPlayerMove", "func", "server", None),
    ("CCSPlayerPawn_CanMove", "func", "server", None),
    # CounterStrikeSharp's CNavPhysicsInterface_vtable / CTraceFilterLOS_vtable keys: a
    # signature on the constructor's `lea reg, [vtable]`, displacement at +3. A gv record
    # per class (gv_va = the vtable), checked against the RTTI-resolved <class>_vtable
    # artifact and regenerated from it every build (preprocess_vtable_ref_gv_skill).
    # The generator's KEY_SYMBOL_OVERRIDES routes the keys here; the <class>_vtable
    # records themselves stay vtable-shaped. 14196: linux 0x26de3e0 / 0x2657748,
    # windows 0x181a175b0 / 0x181945fb0.
    ("CNavPhysicsInterface_vtable_ref", "gv", "server", None),
    ("CTraceFilterLOS_vtable_ref", "gv", "server", None),
    # MatchZy: KickBotFromTeam(int team) -> bool, a free function only
    # CCSBotManager::MaintainBotQuota calls. It kicks the first FL_FAKECLIENT controller
    # on the team through IVEngineServer2::KickClient(slot, nullptr, 39), and the quota
    # calls it with team 0 first - which removes SourceTV (team 0, fake client, no pawn).
    # MatchZy hooks it and skips team 0. Anchored on that KickBotFromTeam(0) call in
    # MaintainBotQuota (see the preprocessor's docstring). 14196: linux 0xc09c40,
    # windows 0x1802e7800.
    ("KickBotFromTeam", "func", "server", None),
]

# Order edges for fork-owned tasks: optional_input lines the run sorts tasks on
# (inject() puts a new task at the head of the module, before what it reads).
FORK_OWNED_TASK_INPUTS = {
    # (module, task): inputs
    ("server", "find-CNavPhysicsInterface_vtable_ref"): ["CNavPhysicsInterface_vtable.{platform}.yaml"],
    ("server", "find-CTraceFilterLOS_vtable_ref"): ["CTraceFilterLOS_vtable.{platform}.yaml"],
    ("server", "find-KickBotFromTeam"): ["CCSBotManager_MaintainBotQuota.{platform}.yaml"],
}

# Fork-owned struct members: FORK_OWNED_SYMBOLS has no struct/member slot.
FORK_OWNED_STRUCTMEMBERS = [
    # (symbol_name, struct, member, lib, alias)
    # The server's addon string (CUtlString) that ReplyConnection sends as
    # "[addons:'%s']"; MultiAddonManager swaps it per client. 0x178 on both platforms
    # on 14192, read in ReplyConnection: linux 0x515b92, windows 0x1800a5aeb.
    ("CNetworkGameServer_ServerAddons", "CNetworkGameServer", "ServerAddons", "engine", None),
    # CServerSideClientBase members, each anchored on an instruction of a
    # function identified above or by its own string (m_fAuthenticatedTime and
    # m_bFullyAuthenticated in the Steam auth-ticket handlers, m_nAddr where
    # netadr_t::IsLocalhost reads it, m_Trace in the message-trace printf). Offsets agree
    # with the SDK's on both platforms on 14192.
    ("CServerSideClientBase_m_AuthTicketSteamID", "CServerSideClientBase", "m_AuthTicketSteamID", "engine", None),
    ("CServerSideClientBase_m_BaselinesSent", "CServerSideClientBase", "m_BaselinesSent", "engine", None),
    ("CServerSideClientBase_m_bConVarsChanged", "CServerSideClientBase", "m_bConVarsChanged", "engine", None),
    ("CServerSideClientBase_m_bFullyAuthenticated", "CServerSideClientBase", "m_bFullyAuthenticated", "engine", None),
    ("CServerSideClientBase_m_bLowViolence", "CServerSideClientBase", "m_bLowViolence", "engine", None),
    ("CServerSideClientBase_m_bMarkedToKick", "CServerSideClientBase", "m_bMarkedToKick", "engine", None),
    ("CServerSideClientBase_m_bReceivedPacket", "CServerSideClientBase", "m_bReceivedPacket", "engine", None),
    ("CServerSideClientBase_m_bSendingSnapshot", "CServerSideClientBase", "m_bSendingSnapshot", "engine", None),
    ("CServerSideClientBase_m_ConVars", "CServerSideClientBase", "m_ConVars", "engine", None),
    ("CServerSideClientBase_m_fAuthenticatedTime", "CServerSideClientBase", "m_fAuthenticatedTime", "engine", None),
    ("CServerSideClientBase_m_fNextMessageTime", "CServerSideClientBase", "m_fNextMessageTime", "engine", None),
    ("CServerSideClientBase_m_fSnapshotInterval", "CServerSideClientBase", "m_fSnapshotInterval", "engine", None),
    ("CServerSideClientBase_m_lastExecutedCommand", "CServerSideClientBase", "m_lastExecutedCommand", "engine", None),
    ("CServerSideClientBase_m_nAddr", "CServerSideClientBase", "m_nAddr", "engine", None),
    ("CServerSideClientBase_m_nAsyncDisconnectFlags", "CServerSideClientBase", "m_nAsyncDisconnectFlags", "engine", None),
    ("CServerSideClientBase_m_nBaselineUpdateTick", "CServerSideClientBase", "m_nBaselineUpdateTick", "engine", None),
    ("CServerSideClientBase_m_nBaselineUsed", "CServerSideClientBase", "m_nBaselineUsed", "engine", None),
    ("CServerSideClientBase_m_pBaseline", "CServerSideClientBase", "m_pBaseline", "engine", None),
    ("CServerSideClientBase_m_nDeltaTick", "CServerSideClientBase", "m_nDeltaTick", "engine", None),
    ("CServerSideClientBase_m_nForceWaitForTick", "CServerSideClientBase", "m_nForceWaitForTick", "engine", None),
    ("CServerSideClientBase_m_nFriendsID", "CServerSideClientBase", "m_nFriendsID", "engine", None),
    ("CServerSideClientBase_m_nLoadingProgress", "CServerSideClientBase", "m_nLoadingProgress", "engine", None),
    ("CServerSideClientBase_m_nSendtableCRC", "CServerSideClientBase", "m_nSendtableCRC", "engine", None),
    ("CServerSideClientBase_m_nSignonTick", "CServerSideClientBase", "m_nSignonTick", "engine", None),
    ("CServerSideClientBase_m_nStringTableAckTick", "CServerSideClientBase", "m_nStringTableAckTick", "engine", None),
    ("CServerSideClientBase_m_spamCommandsCount", "CServerSideClientBase", "m_spamCommandsCount", "engine", None),
    ("CServerSideClientBase_m_Trace", "CServerSideClientBase", "m_Trace", "engine", None),
    ("CServerSideClientBase_m_uChallengeNumber", "CServerSideClientBase", "m_uChallengeNumber", "engine", None),
    ("CServerSideClientBase_m_vecLoadedSpawnGroups", "CServerSideClientBase", "m_vecLoadedSpawnGroups", "engine", None),
]

# Fork-owned find-tasks for symbols upstream DOES declare. inject() skips a
# symbol that is already present, so a task upstream never had (or deliberately
# commented out) is not restored by FORK_OWNED_SYMBOLS - and without a task the
# artifact is never declared, so gamesymbol_snapshot drops it as "undeclared".
#
# Each entry names the task that must FOLLOW it. Position matters: task order
# drives expected_input dependency resolution, and inserting at the head of the
# skills list made pack fail with "Missing required symbol YAML" for an
# unrelated symbol. Anchoring reproduces the layout that is known to pack.
FORK_OWNED_TASKS = [
    # (symbol_name, module, insert_before_task)
    ("CCSPlayer_MovementServices_FullWalkMove", "server", "find-CCSPlayer_MovementServices_FullWalkMove_SpeedClamp"),
    ("CCSPlayer_MovementServices_FullWalkMove_SpeedClamp", "server", "find-CCSPlayer_MovementServices_CheckJumpButton"),
    ("CTakeDamageInfo_ctor", "server", "find-CTakeDamageInfo_GetWeaponName"),
]

# Fork-owned category decisions. Upstream declares some offset-entries as vfunc
# even though the class is a non-polymorphic POD, and sync_upstream.sh resolves
# config conflicts in upstream's favour - so these get re-asserted after every
# merge instead of being skipped as "already present".
CATEGORY_DECISIONS = {
    # Every CCSBot_Profile artifact on both platforms is structmember-shaped
    # (CCSBot::m_profile, offset 0x8, size 8; windows write is "mov [rdi+8], rax").
    # As vfunc, generation takes the vfunc path for a structmember payload.
    "CCSBot_Profile": ("structmember", "CCSBot", "m_profile"),
    # Upstream files it as a plain func, so the record had a signature but no slot.
    # It is a CCSPlayerInventory virtual (CPlayerInventory's slot, overridden).
    "CCSPlayerInventory_GetItemInLoadout": ("vfunc", None, None),
    # Declared func when it was added, while its task writes the slot (vtable_name,
    # vfunc_index/offset): the finalizer rejected every fresh artifact as "func artifact
    # has unknown fields", which only showed once a run produced it from scratch.
    "CPlayer_ObserverServices_IsValidObserverTarget": ("vfunc", None, None),
}

# Renamed engine symbols: old gamedata keys map to the canonical analyzed symbol via
# config aliases instead of separate analysis tasks.
# Shared downstream key renames: a key here becomes an alias for EVERY plugin. A key only
# one plugin reads belongs in that generator's KEY_SYMBOL_OVERRIDES instead
# (gamedata-generators/<plugin>/gamedata.py), so it cannot reach another plugin's file.
ALIAS_OVERRIDES = {
    # bot-hider bruger GameResourceServiceServer; upstream analyserer klassen som
    # CGameResourceService (engine-modulet, linux 0x50 / windows 0x58).
    "GameResourceServiceServer::m_pEntitySystem": "CGameResourceService_m_pEntitySystem",
    "CCSPlayerController_HandleCommandJoinTeam": "CBasePlayerController_HandleCommand_JoinTeam",
    "CCSPlayerController_HandleCommand_JoinTeam": "CBasePlayerController_HandleCommand_JoinTeam",
    # ShowHudHint was refactored into CEnvHudHint_API::ShowHudHint in 14168; the old
    # key survives as an alias instead of a second declaration (the config validator
    # rejects two symbols sourcing one artifact).
    "ShowHudHint": "CEnvHudHint_API_ShowHudHint",
    # CounterStrikeSharp ships this offset under the short name its schema code uses
    # (schema.cpp:167 reads GetOffset("SetStateChanged")), while the analysis files the
    # virtual as CEntityInstance_NetworkStateChanged. Same values - windows 28 from
    # vfunc_offset 0xe0, linux 29 from 0xe8 - so the alias only moves the key from the
    # frozen template into pipeline control.
    "SetStateChanged": "CEntityInstance_NetworkStateChanged",
    # CS2Fixes ships an Offsets entry under the bare method name; the analysis files
    # the virtual as CBaseEntity_Teleport (whose only alias was CBaseEntity::Teleport,
    # which does not fold to "Teleport").
    "Teleport": "CBaseEntity_Teleport",
    # CS2Fixes calls it SnapViewAngles on CBasePlayerPawn. Its signature resolves to
    # 0x1837d60 / 0x180cab920, which is the same function this repo files as
    # CCSPlayerPawn_SetEyeAngles - verified by address, not by name.
    "CBasePlayerPawn_SnapViewAngles": "CCSPlayerPawn_SetEyeAngles",
}


# Downstream keys a declared symbol must STOP claiming. ALIAS_OVERRIDES points a
# key at the right symbol; this points a key away from the wrong one (rule 15:
# when two things claim one key, decide, and write the decision down).
FORK_OWNED_ALIAS_REMOVALS = {
    # (no entries: the one case this was written for turned out to need the
    # declaration retired, because the generator folds names rather than reading
    # aliases. Kept as the lever for the next key two symbols fight over.)
}


# Fork-owned OBSOLETE tasks: declarations for artifacts that turned out to be wrong.
FORK_OWNED_OBSOLETE_TASKS = [
    # Fork-owned records whose only reader (one plugin's file) was removed on 2026-11-17;
    # no other generator, task input or cpp test names them.
    ("find-CSoundSystem_TakeGuid", "server", "its one reader was removed on 2026-11-17"),
    ("find-CCSGameRules_GetViewVectors", "server", "its one reader was removed on 2026-11-17"),
    ("find-CSource2GameClients_ClientVoice", "server", "its one reader was removed on 2026-11-17"),
    ("find-CCSPlayer_MovementServices_GroundAccelerate", "server", "its one reader was removed on 2026-11-17"),
    ("find-CCSCustomHudLayout_RemoveDialogVariableStringForPlayer", "server", "its one reader was removed on 2026-11-17"),
    ("find-CFlashbangProjectile_Create", "server", "its one reader was removed on 2026-11-17"),
    # Retired with the client module (FORK_OWNED_MODULE_REMOVALS): each of these reads a
    # client artifact, directly or through another one here. None is a plugin key; three
    # (CEngineServiceMgr_GetActiveLoopClientServerMode / GetEventDispatcher /
    # GetEngineWindow, slots 30/28/18) were read only by the IEngineServiceMgr cpp test,
    # and two of them are 8-byte getters that cannot be signatured, so the client slot
    # was their only anchor.
    ("find-CEngineClient_ExecuteClientCmd", "engine", "reads client"),
    ("find-INetworkGameClient_SendStringCmd", "engine", "reads client"),
    ("find-CEngineClient_IsPlayingDemo", "engine", "reads client"),
    ("find-CNetworkClientService_SendNetMessage", "engine", "reads client"),
    ("find-CEngineServiceMgr_GetActiveLoopClientServerMode", "engine", "reads client"),
    ("find-CLoopTypeBase_GetClientServerMode", "engine", "reads client"),
    ("find-CEngineServiceMgr_GetEventDispatcher", "engine", "reads client"),
    ("find-CPanoramaEngineHandler_OnClientPreOutput", "engine", "reads client"),
    ("find-IEngineServiceMgr_GetEngineWindow", "engine", "reads client"),
    ("find-CEngineServiceMgr_GetEngineWindow", "engine", "reads client"),
    ("find-CSpawnGroupMgrGameSystem_DoesGameSystemReallocate", "server", "reads client"),
    # The GiveNamedItem2 records were withdrawn: 0x1566a70 is the function the
    # binary itself names CCSPlayer_ItemServices_GiveNamedItem, which this repo
    # already analyses, while the records filed under GiveNamedItem2 pointed at
    # sub_1566A80 - an adjacent unnamed overload forwarding to the same
    # implementation with a different default-argument set. Keeping a record whose
    # NAME is the plugin key but whose ADDRESS is a sibling overload is the
    # ClientPrint trap; the plugin key is aliased to the named symbol instead.
    ("find-GiveNamedItem2", "server", "name belongs to CCSPlayer_ItemServices_GiveNamedItem"),
    # Retired with the declaration above: the task existed only to feed a key that
    # wants a field offset, and its artifact would now pack as undeclared.
    ("find-vtidx_DropWeapon", "server", "declaration retired, see FORK_OWNED_REMOVALS"),
    # An invented name for the shared body that CBaseTrigger::EndTouch's vtable
    # wrapper tail-jumps to. Withdrawn: upstream does not track it, no generator
    # consumes it, the tracker's flat alias map cannot use it without blinding the
    # windows verdict, and the body is reached from at least two wrappers - so
    # naming it after CBaseTrigger was not even accurate.
    ("find-CBaseTrigger_EndTouchInternal-linux", "server", "invented name, no consumer"),
    # A single {platform} declaration task was wrong for this table: these are bare
    # declaration tasks and the name must say which platform the artifact was made
    # for, so the two per-platform entries replace it.
    ("find-CEntityResourceManifest_AddResource", "engine", "replaced by the -linux and -windows declaration tasks"),
    # Valve removed both virtuals from INetworkMessages in 14197 (the net message
    # handle became a plain NetMessageInfo_t record, IProtobufBinding is gone): the
    # vtable is 35 slots + dtor on both platforms and their anchor strings no longer
    # exist. Slot 8, which relocation and an agent filed as AllocateAndCopy..., is now
    # GetNetMessageInfo. No plugin key reads either symbol; the INetworkMessages cpp
    # test follows the hl2sdk header, which dropped them too (mrc4tt/hl2sdk 6c3f0eb6).
    ("find-CNetworkMessages_AllocateAndCopyConstructNetMessageAbstract", "networksystem", "removed from INetworkMessages in 14197"),
    ("find-CNetworkMessages_DeallocateNetMessageAbstract", "networksystem", "removed from INetworkMessages in 14197"),
    # (task_name, module, why)
    # CNetChan has no RTTI in engine2 on either platform, so the single match a
    # 7-byte signature found there was a false positive.
    ("find-CNetChan_ProcessMessages", "engine", "artifact was a false positive"),
]
# Fork-owned platform pins. A symbol that exists on only one platform still gets
# looked up on both, so the absent side logs missing_yaml forever. Pinning is
# upstream's own lever (_target_platforms reads symbol["platform"]).
FORK_OWNED_PLATFORM_PINS = [
    # (symbol_name, module, platform, why)
    # GCC inlines ParseNetadrList into ConnectSocketToAddressList on linux: the
    # linux function at 0x4ac3e0 carries ParseNetadrList's own string literals
    # (' ', 'loopback', ':%d', '%d') inside a body that is otherwise a
    # line-for-line match for windows ConnectSocketToAddressList (same netadr_t
    # clear + CUtlString::Purge prologue, same (a1+9, count) resize helper, same
    # a1[23] = 0xC7EFFFFFE0000000, same netsystem vtable +120/+368/+144, same
    # convar ratio into +43). Confirmed by IDA decompiles of both.
    ("ParseNetadrList", "engine", "windows", "inlined into ConnectSocketToAddressList on linux"),
    # Upstream's label is wrong, so there is no linux call site to find. A headless
    # IDA pass read the registration line straight out of the interface-connect
    # function:
    #     (**v136)(v136, "LegacyGameUI001", qword_180613CA8);
    # and 0x180613ca8 is exactly the receiver of the windows artifact's own call
    # site (0x1800696bd). It is not g_pNetworkSystem (0x180689e80), which dispatches
    # on 34 distinct slots in engine2.dll and 27 in libengine2.so without ever
    # touching 0xb8.
    #
    # The slot map confirms ILegacyGameUI rather than INetworkSystem: 11 from
    # ActivateGameUI(), 13/14 from GameUIService and PanoramaUIStartup, 17 from
    # CEngineGameUI::OnLevelLoadingStarted, 18 from level-loading-finished and
    # Engine2/DisableLoadingPlaque, 21 from "*** Map Load Complete", and 23 from a
    # client disconnect handler ("CL: Disconnected - Client delta ticks out of
    # order!"). So slot 23 is a disconnect notification on the legacy game-UI
    # interface, not RemoveNetChannel.
    #
    # windows-only in every gamever that has it (14172 onward); upstream added the
    # pin itself from 14180, so this only backports it to 14178b
    ("SendViolationReport", "client", "windows", "no linux artifact in any gamever"),
    # m_entityNames is a CUtlOrderedMap whose comparator (CDefLess, empty) is the first
    # member, so the tree behind it starts 8 bytes in. Windows passes the map itself
    # (`lea rcx,[r14+0xaf0]`, 14201 0x181371367); GCC inlines everything that takes the
    # map and only ever addresses the tree: `lea rdi,[r12+0xaf8]`, words at 0xaf8/0xafa,
    # the memory pointer at 0xb00 - the same inner offsets windows reads. No linux
    # instruction in the entity system holds 0xaf0, so the linux record was the tree's
    # 0xaf8 from 14190 on, and cpp_tests/abi_baseline.txt carried the mismatch with the
    # header (compiler 0xaf0) as accepted. Found by upstream_artifact_check.py on 14201.
    # The task carries `platform: windows` in the config for the same reason.
    ("CEntitySystem_m_entityNames", "server", "windows", "linux only addresses the map's inner tree (+8), never the member start"),
]
# Fork-owned symbol REMOVALS. Upstream declares these, but the binary evidence says
# they cannot be produced, so every run logged a missing_yaml warning and nothing
# ever shipped. sync_upstream.sh resolves config conflicts in upstream's favour, so
# a plain deletion comes back on the next merge.
FORK_OWNED_REMOVALS = [
    # (symbol_name, module, why)
    ("CSoundSystem_TakeGuid", "server", "its one reader was removed on 2026-11-17"),
    ("CCSGameRules_GetViewVectors", "server", "its one reader was removed on 2026-11-17"),
    ("CSource2GameClients_ClientVoice", "server", "its one reader was removed on 2026-11-17"),
    ("CCSPlayer_MovementServices_GroundAccelerate", "server", "its one reader was removed on 2026-11-17"),
    ("CCSCustomHudLayout_RemoveDialogVariableStringForPlayer", "server", "its one reader was removed on 2026-11-17"),
    ("CFlashbangProjectile_Create", "server", "its one reader was removed on 2026-11-17"),
    # Declarations of the engine tasks retired with the client module (see
    # FORK_OWNED_OBSOLETE_TASKS).
    ("CEngineClient_ExecuteClientCmd", "engine", "retired with the client module"),
    ("INetworkGameClient_SendStringCmd", "engine", "retired with the client module"),
    ("CEngineClient_IsPlayingDemo", "engine", "retired with the client module"),
    ("CNetworkClientService_SendNetMessage", "engine", "retired with the client module"),
    ("CEngineServiceMgr_GetActiveLoopClientServerMode", "engine", "retired with the client module"),
    ("CLoopTypeBase_GetClientServerMode", "engine", "retired with the client module"),
    ("CEngineServiceMgr_GetEventDispatcher", "engine", "retired with the client module"),
    ("CPanoramaEngineHandler_OnClientPreOutput", "engine", "retired with the client module"),
    ("IEngineServiceMgr_GetEngineWindow", "engine", "retired with the client module"),
    ("CEngineServiceMgr_GetEngineWindow", "engine", "retired with the client module"),
    # The think-function pointer lives at +0x28 in a schema struct that is filled at
    # RUNTIME: there is no .rela.dyn entry and no raw qword anywhere in either binary
    # pointing at the think function, so neither IDA nor a headless pass can read it.
    # No artifact in 14 gamevers and no generator references the key.
    ("g_CCSPlayerController_PlayerForceTeamThink", "server", "runtime-filled pointer"),
    ("g_CCSPlayerController_ResetForceTeamThink", "server", "runtime-filled pointer"),
    ("g_CCSPlayerController_ResourceDataThink", "server", "runtime-filled pointer"),
    ("g_CCSPlayerController_InventoryUpdateThink", "server", "runtime-filled pointer"),
    # Seeded as a vfunc from bot-controller's "offsets" entry whose comment says
    # m_pawn and whose value is the same on both platforms (56) - which rules out a
    # vtable slot, since MSVC shifts them (rule 5). When analysis finally resolved a
    # slot in 14181 the generator, which matches a key to a symbol by folded name,
    # handed 21 to bot-controller and bot-improver for a key they read as a field
    # Same function as CCSPlayer_WeaponServices_DropWeapon - identical func_va on
    # both platforms - so it is a second record for one address, and the generator
    # resolves a key by folded name, meaning whichever record is declared claims
    # bot-controller's vtidx::DropWeapon. The canonical symbol carries the
    # RTTI-confirmed index (linux 29 / windows 28) and now carries the key as an
    # alias, so this record has nothing left to do.
    ("vtidx_DropWeapon", "server", "duplicate of CCSPlayer_WeaponServices_DropWeapon"),
    # Refactored into CEnvHudHint_API::ShowHudHint in 14168 (upstream's own comment
    # on the commented-out find-ShowHudHint task). Kept as a downstream alias on the
    # canonical symbol via ALIAS_OVERRIDES, so the old gamedata key still resolves.
    ("ShowHudHint", "server", "refactored into CEnvHudHint_API_ShowHudHint"),
    # A patch symbol ships nothing without patch_bytes (_load_standard_platform
    # skips the payload), and no gamever in ten has ever had them - the skill says
    # so outright: "No patch_bytes field is generated because this skill
    # identifies the callee call site; the downstream consumer decides how that
    # call instruction is patched." No generator consumes it either.
    #
    # A headless IDA pass settled what the patch would even be for. The site gates
    # this, in C_ServerVoiceHandler::OnServerVoiceData:
    #     if (IsPlayingDemo()) {
    #         if (slot == -1) goto play;
    #         if (!bittest(mask, slot)) return;   // drop this slot's voice
    #     }
    # and the mask is two convars stitched into 64 bits - tv_listen_voice_indices
    # (low) and tv_listen_voice_indices_h (high), confirmed by their registration
    # sites and by the debug string "Voice slot %llu bc: %s heard: %s bitSet: %s".
    # So the behaviour is already runtime-configurable: setting those convars does
    # what neutralising the call would, without patching bytes. The patch has no
    # reason to exist, which is why the declaration is retired here. The find-task
    # and the artifact stay, so the call-site locator survives in the snapshot.
    ("OnServerVoiceData_IsPlayingDemo_Callee", "client", "gate is convar-driven (tv_listen_voice_indices)"),
    # 14178b declares it in both engine and server; the artifact only ever lives in
    # engine, and upstream dropped the server copy from 14180 onward
    ("CServerSideClient_SetName", "server", "stray duplicate; the artifact lives in engine"),
    # Declared by upstream in every config back to 14167, but nothing hunts them and
    # nothing consumes them: no find-task in any module, no reference YAML, no artifact
    # in any gamever, and upstream's own generated gamedata ships none of the three
    # (checked against upstream/main). The only code hit is a synthetic fixture in
    # tests/test_update_gamedata.py, which builds its own config and is unaffected.
    # Retired so missing_report reaches 0 and a future real gap is visible instead of
    # buried under permanent noise.
    ("CNetworkMessages_GetNetworkGroupCount", "networksystem", "never hunted, never shipped"),
    ("CNetworkMessages_GetNetworkGroupName", "networksystem", "never hunted, never shipped"),
    ("CNetworkMessages_GetNetworkGroupColor", "networksystem", "never hunted, never shipped"),
    (
        "GiveNamedItem2",
        "server",
        "address is a sibling overload; the name belongs to CCSPlayer_ItemServices_GiveNamedItem",
    ),
    # Two symbols claimed the single downstream "ClientPrint" key: this one by its own
    # name, and ClientPrintToController through alias: [ClientPrint]. Emission order
    # decided the winner, which is rule 15. A headless IDA pass over libserver.so
    # identified all three candidates in the family (the binary carries real symbol
    # names here, so this is not inference):
    #
    #   0x17c7b30  UTIL_ClientPrintFilter(filter, dest, msg, p1..p4)   size 0xd02
    #   0x17c8840  ClientPrint(pawn, dest, msg, p1..p4)                size 0xf2
    #   0x17c8940  sub_17C8940(controller, dest, msg, p1..p4)          size 0x95
    #
    # ClientPrint reads the handle at pawn+3728, resolves the controller through the
    # entity table, builds a single-recipient filter and forwards to
    # UTIL_ClientPrintFilter. sub_17C8940 skips the pawn step: it passes its pointer
    # straight to the same helper (sub_17BF520), so it takes the CONTROLLER - which is
    # what our ClientPrintToController label already said, and what a managed plugin
    # holds (CCSPlayerController.Handle). A filter, the third variant, cannot be built
    # from managed code at all, so upstream CSS's historical template value pointing
    # there was never usable.
    #
    # So the value already shipping (the controller variant) is the right one for the
    # key, and retiring THIS declaration makes the winner deterministic without
    # changing a byte downstream. The find-task and both artifacts stay as locators.
    #
    # Note for the cs2-signatures tracker: it maps a gamedata key to the snapshot
    # symbol of the same name, so it compares the shipped controller sig against this
    # pawn variant and reports "outdated vs reference". The fix belongs on that side,
    # as one entry in its data/symbol_aliases.json:
    #     "ClientPrint": "ClientPrintToController"
    ("ClientPrint", "server", "key belongs to ClientPrintToController (controller variant; 0x17c8840 takes the pawn)"),
    # Declarations of the two INetworkMessages virtuals Valve removed in 14197 (see
    # FORK_OWNED_OBSOLETE_TASKS).
    ("CNetworkMessages_AllocateAndCopyConstructNetMessageAbstract", "networksystem", "removed from INetworkMessages in 14197"),
    ("CNetworkMessages_DeallocateNetMessageAbstract", "networksystem", "removed from INetworkMessages in 14197"),
    # find-CDemoRecorder_ParseMessage-decompiles read this slot off a vcall in
    # ParseMessage. In 14197 the net message handle is the NetMessageInfo_t itself,
    # GetNetMessageInfo (slot 8 on both platforms) just returns its argument, and
    # ParseMessage no longer calls it: the vcall the LLM picked, [rax+0x20] linux /
    # [rax+0x18] windows, is CNetMessage::GetNetMessage (linux has two dtor slots),
    # which filed slot 4/3 under this name. The task's output line was dropped from
    # configs/14197.yaml by hand (it carries forward); no plugin key reads it, only
    # the INetworkMessages cpp test, which now simply has no record for that slot.
    ("INetworkMessages_GetNetMessageInfo", "engine", "no call site left in 14197; old anchor names CNetMessage::GetNetMessage"),
    # Upstream labels engine vfunc slot 0xb8 on the receiver at 0x180613ca8
    # INetworkSystem::RemoveNetChannel. A headless IDA pass read the registration
    # verbatim - (**v136)(v136, "LegacyGameUI001", qword_180613CA8) - and the slot map
    # around it (11 ActivateGameUI, 17 OnLevelLoadingStarted, 18 DisableLoadingPlaque,
    # 21 Map Load Complete, 23 client disconnect) is ILegacyGameUI, not INetworkSystem.
    # The label is therefore wrong, there is no linux counterpart to hunt, and no
    # generator consumes a RemoveNetChannel key at all. The real data already exists as
    # CNetworkSystem_RemoveNetChannel (+ _ByAddress) in networksystem on both platforms.
    # Retired instead of relabelled: upstream's windows artifact stays untouched as a
    # locator, and this stops the linux half being reported as missing forever.
    # Replaces the earlier platform: windows pin, which only hid half the problem.
    (
        "INetworkSystem_RemoveNetChannel",
        "engine",
        "mislabelled ILegacyGameUI slot; real data is CNetworkSystem_RemoveNetChannel",
    ),
]

# Fork-owned symbol MOVES between module blocks. Upstream declares the symbol under a
# module whose binary does not contain the class at all, so the artifact can never be
# found there and the symbol ships nothing.
FORK_OWNED_MOVES = [
    # (symbol_name, from_module, to_module, anchor_in_target, why)
    # CNetChan has zero RTTI strings in engine2 on either platform; it lives only in
    # networksystem, where find-tasks already produce both artifacts. Slot indices also
    # differ per platform there (linux 73/72, windows 72/71), so the engine declaration
    # could not even be filled by copying.
    (
        "CNetChan_ProcessMessages",
        "engine",
        "networksystem",
        "CNetChan_ParseMessagesDemoInternal",
        "class absent from engine2",
    ),
    (
        "CNetChan_ParseMessagesDemo",
        "engine",
        "networksystem",
        "CNetChan_ParseMessagesDemoInternal",
        "class absent from engine2",
    ),
    # Upstream declares it under server, but CFlattenedSerializers lives in
    # networksystem: that is where the find-task, both -decompiles reference YAMLs
    # (references/networksystem/) and the artifacts on both platforms actually are,
    # in all three gamevers. The server declaration can never resolve, which is why
    # missing_report listed it. Upstream's ida_analyze_util docstring still uses
    # "../server/CFlattenedSerializers_CreateFieldChangedEventQueue" as its example
    # of the cross-module base_vfunc_name syntax - that example is where the stale
    # module came from, and no preprocessor uses that path.
    (
        "CFlattenedSerializers_CreateFieldChangedEventQueue",
        "server",
        "networksystem",
        "CFlattenedSerializers_vtable",
        "class lives in networksystem",
    ),
]

# Whole analysis modules this fork adds. Every other table here patches a module
# upstream already has; this one creates the module itself, because inject() resolves
# a symbol's module with `next(... if name == module)` and raises StopIteration when
# the module is absent - so a fork-owned symbol in a module upstream does not analyse
# cannot be declared at all.
#
# worldrenderer carries CWorldRendererMgr::CreateWorld_Internal, the function
# StripperCS2 hooks to rewrite a map's entity lump. It is not in any of upstream's
# nine modules, and neither the depot copy nor the run scripts need teaching: both are
# config-driven (copy_depot_bin.py reads path_windows/path_linux, run_linux.sh iterates
# bin/<VER>/*/). The two hand-maintained module->filename maps do
# (auto_hunt_headless.py, also imported by validate_artifacts.py, and
# verify_plugin_gamedata.py).
FORK_OWNED_MODULE_REMOVALS = [
    # (module, why) - whole upstream modules this fork stopped analysing. Every artifact
    # they produce on 14192 is read by nothing (no enabled plugin key, no task input, no
    # cpp test), yet each build downloads, locks and IDA-analyses both binaries for them.
    # Re-adding one is deleting its line here and restoring the block from upstream.
    ("vphysics2", "only CVPhys2World_vtable, read by nothing"),
    ("scenesystem", "SC_DumpWorld chain, read only inside its own module"),
    ("matchmaking", "only GameTypes_vtable, read by nothing"),
    # client.dll / libclient.so are the second-heaviest IDA databases (1.3 GB together)
    # and, on 14192, fed one plugin key (ILoopMode_LoopInit, which server carries too).
    # 363 of its 626 artifacts were read by nothing, the rest by client's own tasks and
    # by cpp tests that compare the same classes in server and engine.
    ("client", "one plugin key, which server also produces"),
    # Fork-owned from 2026-10-24 to 2026-11-17: it existed only to check one slot
    # (CSoundSystem_TakeGuid), whose single reader was removed.
    ("soundsystem", "only CSoundSystem_TakeGuid's slot, read by nothing"),
]


FORK_OWNED_MODULES = [
    # (module, path_windows, path_linux, symbols)
    #   symbols: (symbol_name, category, alias[, task_name]) - a real hunting task named
    #   find-<symbol> (or task_name) is generated for each, matching its preprocessor's
    #   filename. task_name is for a symbol another module already declares under
    #   find-<symbol>: preprocessors are one flat directory, so the name must differ.
    (
        "worldrenderer",
        "game/bin/win64/worldrenderer.dll",
        "game/bin/linuxsteamrt64/libworldrenderer.so",
        [("CWorldRendererMgr_CreateWorld_Internal", "func", "CWorldRendererMgr::CreateWorld_Internal")],
    ),
    # tier0 carries CLoggingSystem::LogDirect, the unexported function every console
    # line passes through and the one CleanerCS2 hooks. Upstream analyses no tier0.
    (
        "tier0",
        "game/bin/win64/tier0.dll",
        "game/bin/linuxsteamrt64/libtier0.so",
        [("CLoggingSystem_LogDirect", "func", "LogDirect")],
    ),
    # schemasystem and filesystem_stdio carry only the vtable of the class behind
    # ISchemaSystem / IFileSystem, for the hl2sdk fork's ABI check (sdk_abi_check.sh):
    # the cpp_tests compare the SDK header's slot count with it.
    (
        "schemasystem",
        "game/bin/win64/schemasystem.dll",
        "game/bin/linuxsteamrt64/libschemasystem.so",
        [("CSchemaSystem_vtable", "vtable", None)],
    ),
    (
        "filesystem_stdio",
        "game/bin/win64/filesystem_stdio.dll",
        "game/bin/linuxsteamrt64/libfilesystem_stdio.so",
        [("CFileSystem_Stdio_vtable", "vtable", None)],
    ),
]


# Vtables of interface implementations in modules that already exist (upstream's or
# the fork's), for the hl2sdk fork's ABI check: CCvar implements ICvar, CGameEventSystem
# IGameEventSystem. FORK_OWNED_MODULES only builds a module that is missing, so these
# are re-inserted into the module block on every run. optional_output, not
# expected_output: a vtable the SDK check wants must never stop a gamedata release.
FORK_OWNED_VTABLES = [
    # (class, module)
    ("CCvar", "tier0"),
    ("CGameEventSystem", "engine"),
    # read by find-CTraceFilterLOS_vtable_ref (CounterStrikeSharp's CTraceFilterLOS_vtable)
    ("CTraceFilterLOS", "server"),
]


def enforce_fork_owned_task_inputs(text):
    """Give each FORK_OWNED_TASK_INPUTS task its optional_input lines, where missing."""
    added = 0
    lines = text.split("\n")
    for (module, task), inputs in FORK_OWNED_TASK_INPUTS.items():
        block = next(((s, e) for s, e, name in _module_blocks(lines) if name == module), None)
        if block is None:
            continue
        start, end = block
        at = next((i for i in range(start, end) if lines[i] == f"      - name: {task}"), None)
        if at is None:
            continue
        stop = next((i for i in range(at + 1, end) if lines[i].startswith("      - name: ") or not lines[i].startswith("        ")), end)
        body = lines[at + 1:stop]
        missing = [i for i in inputs if f"          - {i}" not in body]
        if not missing:
            continue
        if "        optional_input:" in body:
            k = at + 1 + body.index("        optional_input:") + 1
            lines[k:k] = [f"          - {i}" for i in missing]
        else:
            lines[stop:stop] = ["        optional_input:"] + [f"          - {i}" for i in missing]
        added += len(missing)
    return "\n".join(lines), added


def enforce_fork_owned_vtables(text):
    """Declare a find-<class>_vtable task and a <class>_vtable symbol where missing."""
    added = 0
    lines = text.split("\n")
    for cls, module in FORK_OWNED_VTABLES:
        symbol = f"{cls}_vtable"
        # the first block of that name: engine appears again later as a staging block
        block = next(((s, e) for s, e, name in _module_blocks(lines) if name == module), None)
        if block is None:
            continue
        start, end = block
        inserts = []
        if not any(lines[i] == f"      - name: find-{symbol}" for i in range(start, end)):
            inserts.append((
                "    skills:",
                [f"      - name: find-{symbol}", "        optional_output:", f"          - {symbol}.{{platform}}.yaml"],
            ))
        if not any(lines[i] == f"      - name: {symbol}" for i in range(start, end)):
            inserts.append(("    symbols:", [f"      - name: {symbol}", "        category: vtable"]))
        # bottom-up, so the earlier anchor's index stays valid
        for anchor, new in sorted(
            inserts, key=lambda a: -next((i for i in range(start, end) if lines[i] == a[0]), -1)
        ):
            at = next((i for i in range(start, end) if lines[i] == anchor), None)
            if at is None:
                continue
            lines[at + 1 : at + 1] = new
            added += 1
    return "\n".join(lines), added


def enforce_fork_owned_module_removals(text):
    """Drop the module blocks FORK_OWNED_MODULE_REMOVALS retires.

    A block ends at the next module or at the first top-level key after it, so the
    last module never takes cpp_tests: with it."""
    lines = text.split("\n")
    removed = 0
    retired = {module for module, _why in FORK_OWNED_MODULE_REMOVALS}
    for start, end, name in reversed(_module_blocks(lines)):
        if name not in retired:
            continue
        for i in range(start + 1, end):
            if lines[i] and not lines[i][0].isspace() and not lines[i].startswith("#"):
                end = i
                break
        del lines[start:end]
        removed += 1
    return "\n".join(lines), removed


def enforce_fork_owned_modules(text):
    """Create the module blocks in FORK_OWNED_MODULES that the config lacks.

    Appended at the END of `modules:`, i.e. immediately before the next top-level
    key, so the insert does not depend on upstream's module ORDER - which changes
    between gamevers and carries staging meaning this fork has no say over. A new
    module is independent of every stage, so last is as correct as anywhere.

    The block ships its find-tasks and its symbol entry with it rather than an empty
    `skills:`/`symbols:` pair: a module whose keys are empty parses as null, and
    inject() would only fill it on a run where the symbol is still missing.
    """
    added = 0
    for module, path_windows, path_linux, symbols in FORK_OWNED_MODULES:
        if re.search(rf"^  - name: {re.escape(module)}\b", text, re.M):
            text, n = _complete_fork_owned_module(text, module, symbols)
            added += n
            continue
        tasks, entries = [], []
        for symbol_name, category, alias, *task_name in symbols:
            task = task_name[0] if task_name else f"find-{symbol_name}"
            # No platform: key and a {platform} output path - the shape upstream uses
            # for a task that runs on both platforms, which this one does: its anchor
            # is a string literal present in both binaries. optional_output, not
            # expected_output, because the older gamevers have no artifact for a
            # symbol this fork added and expected_output makes the path REQUIRED, at
            # which point pack dies with "Missing required symbol YAML" (rule 11).
            tasks.append(
                f"      - name: {task}\n"
                "        optional_output:\n"
                f"          - {symbol_name}.{{platform}}.yaml\n"
            )
            entries.append(symbol_entry_block(symbol_name, category, None, None, alias))
        block = (
            f"  - name: {module}\n"
            f"    path_windows: {path_windows}\n"
            f"    path_linux: {path_linux}\n"
            "    skills:\n" + "".join(tasks) + "    symbols:\n" + "".join(entries)
        )
        # First top-level key after `modules:` - `cpp_tests:` on every config so far.
        following = re.search(r"^(?!modules:)[A-Za-z_][\w]*:", text[len("modules:") :], re.M)
        at = len("modules:") + following.start() if following else len(text)
        text = text[:at] + block + text[at:]
        added += 1
    return text, added


FORK_CPP_TESTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cpp_tests", "fork_tests.yaml")


def enforce_fork_cpp_tests(text, fork_tests_path=FORK_CPP_TESTS):
    """Replace the config's cpp_tests: block with cpp_tests/fork_tests.yaml.

    sdk_abi_check.sh runs fork_tests.yaml, while run_cpp_tests.py -configyaml and the
    payer rule (ida_analyze_bin.cpp_test_class_prefixes) read the config's block. A
    config scaffolded from the previous one kept a 16-test copy that had fallen behind
    the 50 the check runs, so one list is the source and the config carries a copy."""
    if not os.path.isfile(fork_tests_path):
        return text, 0
    with open(fork_tests_path, "r", encoding="utf-8") as f:
        fork = f.read()
    start = re.search(r"^cpp_tests:", fork, re.M)
    if not start:
        return text, 0
    block = fork[start.start() :].rstrip("\n") + "\n"
    current = re.search(r"^cpp_tests:", text, re.M)
    if current:
        following = re.search(r"^[A-Za-z_][\w]*:", text[current.end() :], re.M)
        end = current.end() + following.start() if following else len(text)
        if text[current.start() : end] == block:
            return text, 0
        return text[: current.start()] + block + text[end:], 1
    return text.rstrip("\n") + "\n" + block, 1


def _complete_fork_owned_module(text, module, symbols):
    """Add the tasks and symbols of an existing fork-owned module block that it lacks.

    A config scaffolded before an entry joined the module's list keeps the old block,
    since the block is only built when the module is missing."""
    added = 0
    lines = text.split("\n")
    for symbol_name, category, alias, *task_name in symbols:
        task = task_name[0] if task_name else f"find-{symbol_name}"
        start, end = next((s, e) for s, e, name in _module_blocks(lines) if name == module)
        block = lines[start:end]
        if f"      - name: {symbol_name}" not in block and "    symbols:" in block:
            at = start + block.index("    symbols:") + 1
            lines[at:at] = symbol_entry_block(symbol_name, category, None, None, alias).rstrip("\n").split("\n")
            added += 1
        start, end = next((s, e) for s, e, name in _module_blocks(lines) if name == module)
        block = lines[start:end]
        if f"      - name: {task}" not in block and "    skills:" in block:
            at = start + block.index("    skills:") + 1
            lines[at:at] = [f"      - name: {task}", "        optional_output:", f"          - {symbol_name}.{{platform}}.yaml"]
            added += 1
    return "\n".join(lines), added


# Fork-owned bare optional_output tasks. These declare artifacts recovered headlessly
# for a platform/module upstream never analysed; without a declaring task
# gamesymbol_snapshot drops the artifact as "undeclared" and the warning returns.
# optional_output (not expected_output) is the correct lever: expected_output makes the
# path REQUIRED and pack then fails with "Missing required symbol YAML".
FORK_OWNED_OPTIONAL_TASKS = [
    # (task_name, module, artifact_path[, expected_input paths])
    # One entry per platform, not one {platform} entry: every task in this table is a
    # bare DECLARATION task - no preprocessor, no platform: key - existing only so
    # gamesymbol_snapshot does not drop the artifact as undeclared. The name says
    # which platform the artifact was actually produced for, and the path is that
    # platform's literal filename. (Upstream's real hunting tasks are the other
    # shape: a platform: key on the task plus X.{platform}.yaml in the output, where
    # {platform} is expanded to the platform being analysed.)
    #
    # CEntityResourceManifest::AddResource is an OFFSETS entry in CounterStrikeSharp
    # (linux 0, windows 2) that CSS core reads through GetOffset. Both halves are now
    # verified against their own platform's own vtable, as rule 13 requires.
    #
    # linux:   Itanium RTTI -> one 12-slot vtable at 0x9a4000.
    # windows: MSVC RTTI -> .?AVCEntityResourceManifest@@ at 0x180629b18, its
    #          TypeDescriptor at -0x10, one CompleteObjectLocator at 0x1805a9dd0,
    #          vftable at 0x1805708a8 - also 12 slots, so there is no dtor-pair shift
    #          for this class.
    #
    # Slots 0-2 are the three default-argument overloads of AddResource on both
    # platforms, all reaching one implementation (linux tail-jumps to 0x3ce5c0,
    # windows calls 0x1801ada00). The pairing is fixed by the defaulting ladder, not
    # by the usual MSVC shift: the maximally-defaulted overload - the one taking only
    # the resource name - is linux slot 0 (xor r8d/r9d/ecx/edx) and windows slot 2
    # (xor r9d, [rsp+0x20]=0, xor r8d). GCC and MSVC emit the overloads in opposite
    # order, which is exactly why the indices are 0 and 2.
    ("find-CEntityResourceManifest_AddResource-linux", "engine", "CEntityResourceManifest_AddResource.linux.yaml"),
    ("find-CEntityResourceManifest_AddResource-windows", "engine", "CEntityResourceManifest_AddResource.windows.yaml"),
    ("find-INetworkSystem_CloseSocket-linux", "engine", "INetworkSystem_CloseSocket.linux.yaml"),
    (
        "find-INetworkSystem_EnableLoopbackBetweenSockets-linux",
        "engine",
        "INetworkSystem_EnableLoopbackBetweenSockets.linux.yaml",
    ),
    ("find-INetworkSystem_ConnectSocket-linux", "engine", "INetworkSystem_ConnectSocket.linux.yaml"),
    ("find-INetworkSystem_PollSocket-linux", "engine", "INetworkSystem_PollSocket.linux.yaml"),
    ("find-ConnectSocketToAddressList-linux", "engine", "ConnectSocketToAddressList.linux.yaml"),
    (
        "find-CGameSystemReallocatingFactory_CSource2EntitySystem_CreateGameSystem-server",
        "server",
        "CGameSystemReallocatingFactory_CSource2EntitySystem_CreateGameSystem.{platform}.yaml",
    ),
    # The vtable is an (optional) INPUT: the task ran before find-..._vtable-server had
    # written it, so the hunter could not find the slot (a template class is not found by
    # its _-spelled name through RTTI), an agent was started, and 14191 failed twice on the
    # artifact it wrote. Declared, the run orders the vtable task first.
    (
        "find-CGameSystemReallocatingFactory_CSpawnGroupMgrGameSystem_DestroyGameSystem-linux",
        "server",
        "CGameSystemReallocatingFactory_CSpawnGroupMgrGameSystem_DestroyGameSystem.linux.yaml",
        ["CGameSystemReallocatingFactory_CSpawnGroupMgrGameSystem_vtable.{platform}.yaml"],
    ),
    (
        "find-CGameSystemReallocatingFactory_CSpawnGroupMgrGameSystem_vtable-server",
        "server",
        "CGameSystemReallocatingFactory_CSpawnGroupMgrGameSystem_vtable.{platform}.yaml",
    ),
    ("find-CEnvHudHint_API_ShowHudHint-binding", "server", "CEnvHudHint_API_ShowHudHint.{platform}.yaml"),
    (
        "find-CCSPlayer_MovementServices_WaterMove-verified",
        "server",
        "CCSPlayer_MovementServices_WaterMove.{platform}.yaml",
    ),
    # upstream declares the symbol but ships no task for it, so the artifact was
    # dropped as undeclared on every gamever that has one
    (
        "find-CCSPlayerController_HandleCommand_JoinTeam-local",
        "server",
        "CCSPlayerController_HandleCommand_JoinTeam.{platform}.yaml",
    ),
    # cross-module relocations: the symbol is declared for this module too, but only
    # the other module was ever analysed, so the artifact had no declaring task here
    ("find-g_pGameEntitySystem", "client", "g_pGameEntitySystem.{platform}.yaml"),
    ("find-g_pGameResourceService", "client", "g_pGameResourceService.{platform}.yaml"),
    (
        "find-IGameResourceService_SetEntityResourceManifestHandler",
        "client",
        "IGameResourceService_SetEntityResourceManifestHandler.{platform}.yaml",
    ),
    ("find-IGameSystemFactory_SetGlobalPtr", "server", "IGameSystemFactory_SetGlobalPtr.{platform}.yaml"),
    ("find-IGameSystem_SetGameSystemGlobalPtrs", "server", "IGameSystem_SetGameSystemGlobalPtrs.{platform}.yaml"),
    ("find-IGameSystem_vdtor", "server", "IGameSystem_vdtor.{platform}.yaml"),
    ("find-CNetworkGameServerBase_IsBackgroundMap", "server", "CNetworkGameServerBase_IsBackgroundMap.{platform}.yaml"),
    ("find-CEntityInstance_PreDataUpdate", "server", "CEntityInstance_PreDataUpdate.{platform}.yaml"),
    (
        "find-CGameSystemReallocatingFactory_CSpawnGroupMgrGameSystem_DestroyGameSystem",
        "server",
        "CGameSystemReallocatingFactory_CSpawnGroupMgrGameSystem_DestroyGameSystem.windows.yaml",
        ["CGameSystemReallocatingFactory_CSpawnGroupMgrGameSystem_vtable.{platform}.yaml"],
    ),
]


def _module_blocks(lines):
    """(start, end, name) for every top-level module block.

    A later stage of a module carries a comment on its name line
    (`  - name: engine  # Execute skills for engine2.dll again after client.dll`);
    the name is what precedes it, so the stage block matches its module."""
    starts = [
        (i, l[len("  - name: ") :].split("#", 1)[0].strip())
        for i, l in enumerate(lines)
        if l.startswith("  - name: ") and l.count(":") == 1
    ]
    return [(st, starts[k + 1][0] if k + 1 < len(starts) else len(lines), name) for k, (st, name) in enumerate(starts)]


def _symbol_block(lines, start, end, symbol):
    """(from, to) line range of a symbol entry and its attributes, or None."""
    try:
        at = next(i for i in range(start, end) if lines[i] == f"      - name: {symbol}")
    except StopIteration:
        return None
    to = at + 1
    while to < end and lines[to].startswith("        "):
        to += 1
    return at, to


def enforce_fork_owned_obsolete_tasks(text):
    """Drop task declarations whose artifact was withdrawn."""
    dropped = 0
    lines = text.split("\n")
    for task, module, _why in FORK_OWNED_OBSOLETE_TASKS:
        for start, end, name in _module_blocks(lines):
            if name != module:
                continue
            try:
                at = next(i for i in range(start, end) if lines[i] == f"      - name: {task}")
            except StopIteration:
                continue
            to = at + 1
            while to < end and lines[to].startswith("        "):
                to += 1
            del lines[at:to]
            dropped += 1
            break
    return "\n".join(lines), dropped


def enforce_fork_owned_platform_pins(text):
    """Re-assert single-platform pins on symbols the other platform cannot have."""
    pinned = 0
    lines = text.split("\n")
    for symbol, module, platform, _why in FORK_OWNED_PLATFORM_PINS:
        for start, end, name in _module_blocks(lines):
            if name != module:
                continue
            span = _symbol_block(lines, start, end, symbol)
            if span is None:
                continue
            at, to = span
            if any(l.strip() == f"platform: {platform}" for l in lines[at:to]):
                break
            # replace a wrong pin, otherwise insert right after the category line
            wrong = next((i for i in range(at, to) if lines[i].strip().startswith("platform:")), None)
            if wrong is not None:
                lines[wrong] = f"        platform: {platform}"
            else:
                cat = next((i for i in range(at, to) if lines[i].strip().startswith("category:")), at)
                lines[cat + 1 : cat + 1] = [f"        platform: {platform}"]
            pinned += 1
            break
    return "\n".join(lines), pinned


def enforce_fork_owned_removals(text):
    """Drop declarations the binary evidence says can never be produced."""
    removed = 0
    lines = text.split("\n")
    for symbol, module, _why in FORK_OWNED_REMOVALS:
        for start, end, name in _module_blocks(lines):
            if name != module:
                continue
            span = _symbol_block(lines, start, end, symbol)
            if span is None:
                continue
            del lines[span[0] : span[1]]
            removed += 1
            break
    return "\n".join(lines), removed


def enforce_fork_owned_alias_removals(text):
    """Stop a symbol claiming a downstream key that means something else."""
    removed = 0
    lines = text.split("\n")
    for symbol, aliases in FORK_OWNED_ALIAS_REMOVALS.items():
        wanted = {f"- {alias}" for alias in aliases}
        for start, end, _name in _module_blocks(lines):
            span = _symbol_block(lines, start, end, symbol)
            if span is None:
                continue
            block = [l for l in lines[span[0] : span[1]] if l.strip() not in wanted]
            dropped = (span[1] - span[0]) - len(block)
            if not dropped:
                break
            # An "alias:" key with nothing under it is not valid for load_config,
            # so it goes when its last entry does.
            cleaned = [
                l
                for i, l in enumerate(block)
                if l.strip() != "alias:" or (i + 1 < len(block) and block[i + 1].strip().startswith("- "))
            ]
            lines[span[0] : span[1]] = cleaned
            removed += dropped
            break
    return "\n".join(lines), removed


def enforce_fork_owned_moves(text):
    """Move a declaration to the module whose binary actually holds the class."""
    moved = 0
    for symbol, src, dst, anchor, _why in FORK_OWNED_MOVES:
        lines = text.split("\n")
        blocks = _module_blocks(lines)
        # already in the target?
        if any(name == dst and _symbol_block(lines, st, en, symbol) for st, en, name in blocks):
            continue
        span = src_span = None
        for st, en, name in blocks:
            if name == src:
                span = _symbol_block(lines, st, en, symbol)
                if span:
                    src_span = span
                    break
        if not src_span:
            continue
        block = lines[src_span[0] : src_span[1]]
        del lines[src_span[0] : src_span[1]]
        blocks = _module_blocks(lines)
        target = None
        for st, en, name in blocks:
            if name != dst:
                continue
            a = _symbol_block(lines, st, en, anchor)
            if a:
                target = a[1]
                break
        if target is None:
            continue  # anchor gone - leave the config untouched rather than guess
        lines[target:target] = block
        text = "\n".join(lines)
        moved += 1
    return text, moved


def enforce_fork_owned_optional_tasks(text):
    """Re-insert the bare optional_output tasks that declare recovered artifacts."""
    added = 0
    lines = text.split("\n")
    for entry in FORK_OWNED_OPTIONAL_TASKS:
        task, module, path = entry[:3]
        inputs = list(entry[3]) if len(entry) > 3 else []
        block = [f"      - name: {task}", "        optional_output:", f"          - {path}"]
        if inputs:
            # optional_input, not expected_input: an ORDER edge (the run sorts tasks
            # topologically on it) without making the input required - config
            # validation only accepts a required input from an expected_output, and the
            # vtable task's output is optional
            block += ["        optional_input:"] + [f"          - {i}" for i in inputs]
        for start, end, name in _module_blocks(lines):
            if name != module:
                continue
            # scope the presence check to THIS module: the same task name also exists
            # in another module with expected_output, and a global check skipped three
            # server tasks that upstream declares only for client.
            try:
                have = next(i for i in range(start, end) if lines[i] == f"      - name: {task}")
            except StopIteration:
                have = None
            if have is not None:
                # present, but possibly narrower than we need (upstream ships
                # g_pGameEntitySystem.windows.yaml; the linux artifact now exists too)
                to = have + 1
                while to < end and lines[to].startswith("        "):
                    to += 1
                if not any(l.strip() == "optional_output:" for l in lines[have:to]):
                    break  # a real find-task with expected_output - leave it alone
                if any(l.strip() == f"- {path}" for l in lines[have:to]) and \
                        all(any(l.strip() == f"- {i}" for l in lines[have:to]) for i in inputs):
                    break
                lines[have:to] = block
                added += 1
                break
            try:
                at = next(i for i in range(start, end) if lines[i] == "    skills:")
            except StopIteration:
                continue
            lines[at + 1 : at + 1] = block
            added += 1
            break
    return "\n".join(lines), added


def newest_config():
    candidates = glob.glob("configs/*.yaml")
    numeric = [c for c in candidates if re.fullmatch(r"configs/\d+[a-z]?\.yaml", c)]
    if not numeric:
        return None

    def sort_key(path):
        # gamever first as a number, then the optional letter suffix - sorting on
        # path length instead makes 14178b (19 chars) outrank 14181 (18 chars)
        m = re.fullmatch(r"configs/(\d+)([a-z]?)\.yaml", path)
        return (int(m.group(1)), m.group(2))

    return max(numeric, key=sort_key)


def load_seed_specs():
    """Derive (symbol_name, category, struct, member, alias, lib) for every seed entry."""
    specs = []
    for seed in SEEDS:
        if not os.path.exists(seed):
            print(f"  warning: seed missing, skipping: {seed}")
            continue
        with open(seed, "r", encoding="utf-8") as f:
            gamedata = json.load(f)
        own_keys = generator_key_overrides(seed.split("/")[1])
        for key, entry in gamedata.items():
            if key in own_keys:
                # routed by that generator's KEY_SYMBOL_OVERRIDES onto an existing record
                continue
            if key in ALIAS_OVERRIDES:
                # alias: kanon-symbolet er allerede i configen (upstream-ejet) -
                # generatoren resolver via aliaset, ingen separat injektion noedvendig
                continue
            symbol_name = ALIAS_OVERRIDES.get(key, key.replace("::", "_"))
            alias = key if key != symbol_name else None
            lib = (entry.get("signatures", {}) or {}).get("library") or entry.get("library")
            if "signatures" in entry:
                specs.append((symbol_name, "func", None, None, alias, lib))
                continue
            cls, _, method = key.partition("::")
            if method.startswith("m_"):
                specs.append((symbol_name, "structmember", cls, method, alias, lib))
            elif symbol_name.startswith("BuyState_") and symbol_name[len("BuyState_") :] in BUYSTATE_MEMBERS:
                # BuyState er en non-polymorphic POD - offset-entries er structmembers
                # (kilde-kommentarer: m_doneBuying / m_isInitialDelay).
                specs.append(
                    (
                        symbol_name,
                        "structmember",
                        "BuyState",
                        BUYSTATE_MEMBERS[symbol_name[len("BuyState_") :]],
                        alias,
                        lib,
                    )
                )
            elif cls in ("CEntityIdentity", "CMoveData") and method:
                # layout-holder-klasser: offset-entries er structmembers (agent-verificeret 14178b)
                specs.append((symbol_name, "structmember", cls, method, alias, lib))
            elif symbol_name.startswith("BotProfile_") and symbol_name[len("BotProfile_") :] in BOTPROFILE_MEMBERS:
                # BotProfile er en non-polymorphic POD - offset-entries er structmembers
                # (IDA-verificeret 14178b: m_attackDelay +0x5C; Bot-Improver reference).
                specs.append(
                    (
                        symbol_name,
                        "structmember",
                        "BotProfile",
                        BOTPROFILE_MEMBERS[symbol_name[len("BotProfile_") :]],
                        alias,
                        lib,
                    )
                )
            elif cls and method and re.fullmatch(r"m_[A-Za-z0-9_]+", (entry.get("comment") or "").strip()):
                # An offsets entry whose comment names an m_* member is a struct
                # field, and the plugins say so twice: in the comment, and by
                # carrying the SAME number on both platforms, which a vtable slot
                # cannot do because MSVC shifts slots (rule 5).
                #
                # This branch used to skip such a key outright, because the
                # generator resolves a key to a symbol by FOLDED NAME rather than
                # by the config alias - CCSPlayer_MovementServices::Pawn and
                # CCSPlayer_MovementServices_Pawn fold to the same string - so a
                # symbol seeded here under the wrong category claims the key
                # whether it is aliased or not. Seeding one as a vfunc is how
                # 14181 came to ship slot 21 against the plugins' own 56.
                #
                # structmember is the truthful category, and the offset is now
                # verified: CCSPlayer_MovementServices' own PlayerRunCommand slot
                # calls an accessor that reads the member directly -
                # linux 0x179b460 "mov rax,[rdi+0x38]" and windows 0x180c36380
                # "mov rax,[rcx+0x38]", each followed by a CHandle load at a
                # DIFFERENT offset per platform (0xE90 vs 0xBB0), which is what a
                # real field on two compilers looks like.
                #
                # This generalises BUYSTATE_MEMBERS and BOTPROFILE_MEMBERS above,
                # which hand-maintain the same mapping for fourteen keys. Measured
                # over all four seed files, exactly one key reaches this branch
                # today; the tables keep the ones they already cover.
                specs.append((symbol_name, "structmember", cls, entry["comment"].strip(), alias, lib))
            else:
                specs.append((symbol_name, "vfunc", None, None, alias, lib))
    return specs


def find_task_block(symbol_name):
    return f"      - name: find-{symbol_name}\n        expected_output:\n          - {symbol_name}.{{platform}}.yaml\n"


def symbol_entry_block(symbol_name, category, struct, member, alias):
    lines = [f"      - name: {symbol_name}", f"        category: {category}"]
    if category == "structmember":
        lines.append(f"        struct: {struct}")
        lines.append(f"        member: {member}")
    if alias:
        lines.append("        alias:")
        lines.append(f"          - {alias}")
    return "".join(line + "\n" for line in lines)


def struct_entry_block(struct):
    return f"      - name: {struct}\n        category: struct\n"


def write_skill(symbol_name, category, struct, alias, member=""):
    display = alias or symbol_name
    if category == "func":
        kind_hint = (
            f"The gamedata consumer stores a BYTE SIGNATURE for this entry - ALWAYS emit the func\n"
            f"schema (func_sig), never vfunc fields. The function may be virtual; locating it via\n"
            f"the owning class vtable (RTTI) is a fine strategy, but once found, read its head bytes\n"
            f"and emit func_sig. Locate via cross-references, distinctive constants/strings, callers\n"
            f"of related symbols, or vtable slots; verify by decompilation before committing."
        )
        output = (
            "Write the YAML file `<symbol>.{platform}.yaml` with EXACTLY these fields:\n"
            "```yaml\n"
            "func_name: <SYMBOL_NAME>\n"
            'func_va: "<hex virtual address>"\n'
            'func_rva: "<hex rva>"\n'
            'func_size: "<hex size>"\n'
            'func_sig: "<byte pattern, ?? wildcards, function head, minimal-unique>"\n'
            "```\n"
            "NEVER include vfunc_index, vfunc_offset, vfunc_sig or vtable_name."
        )
    elif category == "vfunc":
        kind_hint = (
            f"This gamedata entry is stored as an OFFSET. Determine TRUTHFULLY which of the two\n"
            f"it is: (a) a vtable slot of a POLYMORPHIC class (RTTI/vtable present) -> emit the\n"
            f"vfunc schema, or (b) a plain struct member of a NON-POLYMORPHIC class (no RTTI/vtable;\n"
            f"e.g. config-style POD structs like BotProfile) -> emit the structmember schema.\n"
            f"Never guess: if no vtable exists for the class, it is case (b)."
        )
        output = (
            "Write the YAML file `<symbol>.{platform}.yaml` with EXACTLY these fields:\n"
            "```yaml\n"
            "func_name: <SYMBOL_NAME>\n"
            'func_va: "<hex virtual address>"\n'
            'func_rva: "<hex rva>"\n'
            'func_size: "<hex size>"\n'
            "vtable_name: <owning class RTTI name>\n"
            'vfunc_offset: "<hex vtable byte offset>"\n'
            "vfunc_index: <decimal slot index>\n"
            "```\n"
            "NEVER include func_sig."
        )
    else:
        kind_hint = (
            f"This is a STRUCT MEMBER OFFSET (schema netvar), not a function. Resolve the\n"
            f"{struct} class layout via the schema/network system; the member must satisfy\n"
            f"natural alignment. Cross-check with functions that dereference the member.\n"
            f"Do not switch output schema: emit the structmember fields below even if the\n"
            f"class turns out to be polymorphic - a func_*/vfunc_* payload for this symbol\n"
            f"is rejected by canonical_symbol_yaml_bytes."
        )
        output = (
            "Write the YAML file `<symbol>.{platform}.yaml` with EXACTLY these fields:\n"
            "```yaml\n"
            f"struct_name: {struct}\n"
            f"member_name: {member}\n"
            'offset: "<hex byte offset as string>"\n'
            "size: <member size in bytes, decimal>\n"
            'offset_sig: "<short byte pattern of an instruction touching the offset>"\n'
            "```\n"
            "NEVER include func_* or vfunc_* fields."
        )

    skill_dir = os.path.join(SKILLS_DIR, f"find-{symbol_name}")
    skill_path = os.path.join(skill_dir, "SKILL.md")
    if os.path.exists(skill_path):
        return
    os.makedirs(skill_dir, exist_ok=True)
    # continuation lines must stay inside the "description: |" block scalar - at
    # column 0 they terminate it and the frontmatter stops being valid YAML
    kind_hint_indented = kind_hint.replace("\n", "\n  ")
    body = f"""---
name: find-{symbol_name}
description: |
  Locate {display} in CS2 server.dll / libserver.so via IDA Pro MCP and emit a fresh, minimal-unique
  signature or offset for the local gamedata entry "{display}" (symbol {symbol_name}). {kind_hint_indented}
  Trigger: {symbol_name}, {display}
disable-model-invocation: true
---

# Find {symbol_name}

Target: `{display}` ({category}) in the CS2 server module.

> Do NOT anchor on raw byte patterns from older releases - they shift. Use anchors only to *locate*
> the function, then generate a fresh minimal-unique function-head signature with relocated bytes
> wildcarded. Produce ONLY the output file(s) listed in this skill's expected outputs, for the binary
> loaded in THIS session (one platform per run). NEVER open or analyze the other platform's binary.

## Method

{kind_hint}

## Mandatory self-check before emitting

The pipeline re-reads the bytes at your `func_va` and deterministically regenerates `func_sig` from
them - if your `func_sig` does not match those bytes EXACTLY (with `??` matching anything), the run
aborts. Therefore:

1. After picking the function, read the actual bytes at `func_va` via the IDA MCP.
2. Derive `func_sig` FROM those bytes: keep stable opcode bytes literally, wildcard relocated or
   variable operands as `??`.
3. `func_sig` MUST start at `func_va` (the true function head).
4. Only then write the YAML. A mismatch is always a bug in YOUR output, never in the pipeline.

## Output schema (STRICT)

{output}

## Verification

1. Decompile the candidate and confirm the behavior matches the purpose above (not a caller or callee).
2. Confirm uniqueness: the generated pattern must match exactly one location in the loaded binary.
3. If a candidate cannot be confirmed, report the shortlist instead of guessing - a skipped symbol is
   safer than a wrong signature.
"""
    with open(skill_path, "w", encoding="utf-8") as f:
        f.write(body)


LIB_MODULE = {
    "server": "server",
    "engine2": "engine",
    "engine": "engine",
    "client": "client",
    "worldrenderer": "worldrenderer",
    "tier0": "tier0",
    "schemasystem": "schemasystem",
    "filesystem_stdio": "filesystem_stdio",
    "networksystem": "networksystem",
}
ENGINE_CLASSES = (
    "CNetworkGameServerBase",
    "CNetworkGameServer",
    "CServerSideClient",
    "CServerSideClientBase",
    "CGameEntitySystem",
)


def module_for(lib, symbol_name):
    if lib and lib in LIB_MODULE:
        return LIB_MODULE[lib]
    if symbol_name.startswith(ENGINE_CLASSES):
        return "engine"
    return "server"


def enforce_category_decisions(text):
    """Re-assert CATEGORY_DECISIONS on symbols already declared in the config.

    inject() skips any symbol whose name is already present, so a symbol declared
    with the wrong category stays wrong - and an upstream merge reintroduces it
    because sync_upstream.sh takes upstream's side on config conflicts.
    """
    changed = 0
    result = text
    for name, (category, struct, member) in CATEGORY_DECISIONS.items():
        pattern = re.compile(
            r"^      - name: " + re.escape(name) + r"\n"
            r"((?:        \S[^\n]*\n|          [^\n]*\n)*)",
            re.M,
        )
        for m in reversed(list(pattern.finditer(result))):
            attrs = m.group(1)
            # keep the alias block (and anything else that is not category/struct/member)
            kept, skipping = [], False
            for line in attrs.splitlines(keepends=True):
                if line.startswith("        "):
                    key = line.strip().split(":", 1)[0]
                    skipping = key in ("category", "struct", "member")
                    if skipping:
                        continue
                elif skipping:
                    continue  # nested list under a dropped key
                kept.append(line)
            rebuilt = f"        category: {category}\n"
            if struct:
                rebuilt += f"        struct: {struct}\n"
            if member:
                rebuilt += f"        member: {member}\n"
            rebuilt += "".join(kept)
            if rebuilt == attrs:
                continue
            result = result[: m.start()] + f"      - name: {name}\n" + rebuilt + result[m.end() :]
            changed += 1
    return result, changed


def enforce_fork_owned_tasks(text):
    """Re-insert fork-owned find-tasks, each anchored before a known task.

    Runs to a fixed point: one entry's anchor can be another entry's task, so a
    single pass in list order silently skips whichever comes first (the
    FullWalkMove task anchors on the SpeedClamp task). Looping until nothing
    changes makes the order of FORK_OWNED_TASKS irrelevant.
    """
    total = 0
    while True:
        text, added = _enforce_fork_owned_tasks_once(text)
        total += added
        if not added:
            return text, total


def _enforce_fork_owned_tasks_once(text):
    added = 0
    lines = text.split("\n")
    module_starts = [
        (i, l[len("  - name: ") :]) for i, l in enumerate(lines) if l.startswith("  - name: ") and l.count(":") == 1
    ]
    for symbol, module, anchor in FORK_OWNED_TASKS:
        task = f"      - name: find-{symbol}"
        if task in lines:
            continue
        # the module block that declares the symbol
        target = None
        for k, (start, name) in enumerate(module_starts):
            if name != module:
                continue
            end = module_starts[k + 1][0] if k + 1 < len(module_starts) else len(lines)
            if f"      - name: {symbol}" in lines[start:end]:
                target = (start, end)
                break
        if target is None:
            continue  # symbol not declared (yet) - inject() may add it below
        start, end = target
        try:
            at = next(i for i in range(start, end) if lines[i] == f"      - name: {anchor}")
        except StopIteration:
            continue  # anchor not present (yet) - a later round may restore it
        # optional_output, not expected_output: expected makes the path REQUIRED and
        # pack then dies with "Missing required symbol YAML" on any gamever where the
        # artifact has not been recovered yet - which is what happened the moment
        # these tasks were re-asserted onto 14180 and 14178b. Optional still declares
        # the artifact, so it is packed wherever it does exist.
        lines[at:at] = [task, "        optional_output:", f"          - {symbol}.{{platform}}.yaml"]
        module_starts = [
            (i, l[len("  - name: ") :]) for i, l in enumerate(lines) if l.startswith("  - name: ") and l.count(":") == 1
        ]
        added += 1
    return "\n".join(lines), added


def enforce_alias_overrides(text):
    """Ensure every ALIAS_OVERRIDES key is an alias on its canonical symbol.

    load_seed_specs() skips these keys on the assumption that the canonical
    symbol already carries the alias, which is how the generator resolves the
    plugin's gamedata key. An upstream merge dropped all four from 14180 and
    14181, so e.g. "CCSPlayer_WeaponServices::GetSlot" resolved to "no matching
    YAML data" and shipped a stale signature even though the artifact was there.
    """
    added = 0
    lines = text.split("\n")
    for key, canon in ALIAS_OVERRIDES.items():
        # locate the canonical symbol entry and the extent of its attributes
        try:
            start = next(i for i, l in enumerate(lines) if l == f"      - name: {canon}")
        except StopIteration:
            continue
        end = start + 1
        while end < len(lines) and (lines[end].startswith("        ") or lines[end].startswith("          ")):
            end += 1
        block = lines[start:end]
        if any(l.strip() == f"- {key}" for l in block):
            continue
        alias_at = next((i for i, l in enumerate(block) if l == "        alias:"), None)
        if alias_at is None:
            block.append("        alias:")
            block.append(f"          - {key}")
        else:
            insert = alias_at + 1
            while insert < len(block) and block[insert].startswith("          - "):
                insert += 1
            block.insert(insert, f"          - {key}")
        lines[start:end] = block
        added += 1
    return "\n".join(lines), added


def repair_missing_structs(text):
    """Ensure every structmember's struct is declared (category: struct) in its module.

    Manual vfunc->structmember reclassifications bypass inject()'s struct tracking;
    update_gamedata refuses configs where a structmember references an undeclared
    struct. This pass self-heals any such state.
    """
    mm = list(re.finditer(r"^  - name: (\w+)", text, re.M))
    result = text
    added = 0
    for i, m in enumerate(mm):
        end = mm[i + 1].start() if i + 1 < len(mm) else len(text)
        block = result[m.start() : end] if i == 0 else None
    # process bottom-up so offsets stay valid
    blocks = []
    for i, m in enumerate(mm):
        end = mm[i + 1].start() if i + 1 < len(mm) else len(result)
        blocks.append((m.group(1), m.start(), end))
    for mod, start, end in reversed(blocks):
        block = result[start:end]
        members = re.findall(
            r"^      - name: (\S+)\n        category: structmember\n        struct: (\S+)", block, re.M
        )
        structs = set(re.findall(r"^      - name: (\S+)\n        category: struct\n", block, re.M))
        missing = sorted({s for _, s in members if s not in structs})
        if not missing:
            continue
        sm = re.search(r"^    symbols:\n", block, re.M)
        if not sm:
            continue
        decls = "".join(f"      - name: {s}\n        category: struct\n" for s in missing)
        block = block[: sm.end()] + decls + block[sm.end() :]
        result = result[:start] + block + result[end:]
        added += len(missing)
    return result, added


def inject(text, config_path, specs):
    """Inject specs into the module matching each symbol's library (server/engine/...)."""
    module_matches = list(re.finditer(r"^  - name: ([\w]+)", text, re.M))
    blocks = []  # (name, block_text, start, end)
    for i, m in enumerate(module_matches):
        end = module_matches[i + 1].start() if i + 1 < len(module_matches) else len(text)
        blocks.append((m.group(1), text[m.start() : end], m.start(), end))

    new_tasks, new_symbols, new_structs, touched = {}, {}, {}, set()
    for symbol_name, category, struct, member, alias, lib in specs:
        module = module_for(lib, symbol_name)
        block_text = next(btext for name, btext, s, e in blocks if name == module)
        if f"- name: {symbol_name}\n" in block_text:
            continue
        new_tasks.setdefault(module, []).append(find_task_block(symbol_name))
        new_symbols.setdefault(module, []).append(symbol_entry_block(symbol_name, category, struct, member, alias))
        if struct and f"- name: {struct}\n" not in block_text:
            new_structs.setdefault(module, []).append(struct)
        write_skill(symbol_name, category, struct, alias, member)
        touched.add(module)

    if not touched:
        print(f"  already present: {config_path}")
        return text

    result = text
    for module in sorted(touched):
        # Locate the block in `result`, not `text`: an earlier module's insertion
        # shifts every block after it, and the stale offsets cut tier0 mid-block.
        current = list(re.finditer(r"^  - name: ([\w]+)", result, re.M))
        k = next(i for i, m in enumerate(current) if m.group(1) == module)
        m_start = current[k].start()
        m_end = current[k + 1].start() if k + 1 < len(current) else len(result)
        block = result[m_start:m_end]
        skills_match = re.search(r"^    skills:\n", block, re.M)
        symbols_match = re.search(r"^    symbols:\n", block, re.M)
        if not skills_match or not symbols_match:
            print(f"  warning: module {module} mangler skills:/symbols: - skipper")
            continue
        # dict.fromkeys: one declaration per struct, not one per member - appending
        # per spec emitted 12 identical BotProfile entries (one for each member),
        # which update_gamedata rejects as "duplicate symbol in module stage N"
        struct_blocks = [struct_entry_block(s) for s in sorted(dict.fromkeys(new_structs.get(module, [])))]
        block = (
            block[: skills_match.end()]
            + "".join(new_tasks[module])
            + block[skills_match.end() : symbols_match.end()]
            + "".join(struct_blocks)
            + "".join(new_symbols[module])
            + block[symbols_match.end() :]
        )
        result = result[:m_start] + block + result[m_end:]
        print(f"  {module}: +{len(new_tasks[module])} task(s), +{len(new_symbols[module])} symbol(s)")

    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-config", help="analysis config path (default: newest configs/<GAMEVER>.yaml)")
    args = parser.parse_args()

    config_path = args.config or newest_config()
    if not config_path or not os.path.exists(config_path):
        print(f"  warning: no analysis config to patch ({config_path}); skipping")
        return

    specs = load_seed_specs()
    specs += [(name, category, None, None, alias, lib) for name, category, lib, alias in FORK_OWNED_SYMBOLS]
    specs += [
        (name, "structmember", struct, member, alias, lib)
        for name, struct, member, lib, alias in FORK_OWNED_STRUCTMEMBERS
    ]

    with open(config_path, "r", encoding="utf-8") as f:
        text = f.read()

    # Before everything else: the other enforcers and inject() all resolve a symbol
    # to a module, and inject() raises StopIteration on a module that is not there.
    patched, new_modules = enforce_fork_owned_modules(text)
    if new_modules:
        print(f"  fork-owned modules: {new_modules} block(s), task(s) or symbol(s) added")
    patched, retired_modules = enforce_fork_owned_module_removals(patched)
    if retired_modules:
        print(f"  retired: {retired_modules} module block(s) nothing reads")

    patched, reclassified = enforce_category_decisions(patched)
    if reclassified:
        print(f"  re-asserted: {reclassified} fork-owned category decision(s)")
    patched, aliased = enforce_alias_overrides(patched)
    if aliased:
        print(f"  re-asserted: {aliased} alias-override mapping(s)")
    patched, unaliased = enforce_fork_owned_alias_removals(patched)
    if unaliased:
        print(f"  re-asserted: {unaliased} downstream key(s) taken off the wrong symbol")
    patched, removed = enforce_fork_owned_removals(patched)
    if removed:
        print(f"  removed: {removed} unproducible upstream declaration(s)")
    patched, moved = enforce_fork_owned_moves(patched)
    if moved:
        print(f"  moved: {moved} declaration(s) to the module holding the class")
    patched, dropped = enforce_fork_owned_obsolete_tasks(patched)
    if dropped:
        print(f"  dropped: {dropped} obsolete task declaration(s)")
    patched, pinned = enforce_fork_owned_platform_pins(patched)
    if pinned:
        print(f"  re-asserted: {pinned} single-platform pin(s)")
    patched, opt_tasked = enforce_fork_owned_optional_tasks(patched)
    if opt_tasked:
        print(f"  re-asserted: {opt_tasked} fork-owned optional_output task(s)")
    patched, vtabled = enforce_fork_owned_vtables(patched)
    if vtabled:
        print(f"  re-asserted: {vtabled} fork-owned vtable declaration(s)")
    patched, repaired = repair_missing_structs(patched)
    if repaired:
        print(f"  repaired: {repaired} missing struct declaration(s)")
    patched = inject(patched, config_path, specs)
    # after inject(), so a symbol it just declared can anchor its own task
    patched, tasked = enforce_fork_owned_tasks(patched)
    if tasked:
        print(f"  re-asserted: {tasked} fork-owned find-task(s)")
    patched, inputs_added = enforce_fork_owned_task_inputs(patched)
    if inputs_added:
        print(f"  re-asserted: {inputs_added} fork-owned task input(s)")
    # Again, because inject() runs after the first pass and adds a find-<symbol>
    # task for every symbol it declares. For a symbol whose declaration this fork
    # has deliberately reshaped - CEntityResourceManifest_AddResource is declared
    # by two per-platform tasks, not one {platform} task - the first pass dropped
    # the generic task and inject() put it straight back. The table means the task
    # must not exist, which one pass before inject cannot guarantee.
    patched, dropped_again = enforce_fork_owned_obsolete_tasks(patched)
    if dropped_again:
        print(f"  dropped after inject: {dropped_again} obsolete task declaration(s)")
        dropped += dropped_again
    patched, cpp_tested = enforce_fork_cpp_tests(patched)
    if cpp_tested:
        print("  re-asserted: cpp_tests block from cpp_tests/fork_tests.yaml")
    if (
        patched == text
        and not repaired
        and not reclassified
        and not aliased
        and not tasked
        and not removed
        and not moved
        and not opt_tasked
        and not pinned
        and not dropped
    ):
        return

    with open(config_path, "w", encoding="utf-8") as f:
        f.write(patched)
    print(f"  updated: {config_path}")


if __name__ == "__main__":
    main()
