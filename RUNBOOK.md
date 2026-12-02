# CS2_VibeSignatures — GAMEVER-RUNBOOK (v4, autopilot)

Pipeline-ejer: 9950X-serveren (IDA, depot-binærer, disk). Lokal PC: IDA-GUI-jagt + review.
Alt nedenfor = på serveren medmindre andet nævnes.

**Normaltilstand: du gør intet.** `cs2vibe-autopilot.timer` spørger Steam hvert 15. min. En ny
build køres helt igennem — analyse, verifikation, gamedata, commit, push, site-data, deploy til
plugins — og Discord får `started` + `deployed`/`held`/`failed`. Manuelle trin herunder er kun til
når en besked siger `failed` eller `held`, eller når du vil tilføje symboler.

## 1 — HVAD AUTOPILOT GØR (i rækkefølge)

| # | Trin | Ved fejl |
|---|------|----------|
| 0 | preflight: disk ≥40G, DepotDownloader, agent-CLI; tracked ændringer committes + pushes | stop |
| 1 | `add_gamever.sh` → download.yaml | stop |
| 2 | `ensure_local_gamedata_symbols.py` + `ensure_seed_preprocessors.py` | stop |
| 3 | `CS2VIBE_RUN_PHASES=prepare ./run_linux.sh` (uv sync, config, depot, binærer, baseline — én gang for begge platforme), så **windows-analysen starter i baggrunden** (`CS2VIBE_RUN_PHASES=analyse ./run_windows.sh`, linjer med `[windows]`-præfiks) og linux kører `analyse publish` ved siden af (`AUTOPILOT_PARALLEL_PLATFORMS=1`, default; 0 = i serie som før) | resume op til 2× hver |
| 3a | inde i analysen: et modul med ≥150 opgaver uden artefakt (server, engine) deles over `CS2VIBE_SHARDS` (4) kopier af sin IDB (`[shard k]`-præfiks), kun gratis preprocess; resten tages bagefter af den normale kørsel på primær-IDB'en (hunter, agenter, deferral) | en shard der fejler koster kun hastighed: sweep'en tager dens opgaver |
| 3L | **linux først** (`AUTOPILOT_LINUX_FIRST=1`, default): trin 4–13 for linux alene (`-platform linux` på audits, pack, generering, verify, auto-repair og gate), oven på forrige builds gamedata-filer så windows beholder de værdier der allerede er deployet. Commit `feat(<VER>): linux analysed by autopilot`, push, deploy, Discord `linux-deployed`/`linux-held` | kører i en subshell: fejl giver `linux-failed` og kæden fortsætter — windows-releasen bærer så begge platforme som før |
| 3W | vent på windows-analysen, så `CS2VIBE_RUN_PHASES=publish ./run_windows.sh` — først efter linux-releasen, som pakker og committer kun `*.linux.yaml` | resume op til 2× |
| 4 | `write_binary_lock.py -check` når låsen findes (bin/ skal være de låste filer), så `abi_guard.py --fix` (ABI-identitet, før pack — regel 21), så `audit_xref_identity.py` (hver funktion skal stadig rumme sit ankers streng/mønster) og `audit_identity_drift.py` (hver funktion mod forrige gamever: strengene skal følge med) | stop |
| 5 | snapshot `pack` + `check-contract` | stop |
| 6 | `update_gamedata.py` — 0 warnings krævet | stop |
| 7 | `validate_artifacts.py`, `audit_duplicate_va.py` | stop |
| 8 | `verify_plugin_gamedata.py` på hver shipped fil (deaktiverede plugins springes over) — `unhealthy: 0` krævet | stop |
| 9 | `detect_aliases`, `missing_report` (info) | — |
| 10 | `publish_site_data.py` (history + diagnostics), `write_binary_lock.py` | stop |
| 11 | `schema_dump.py impact` (info, linje i beskeden) | — |
| 11b | `source2_dump.py run` (info, linjer i beskeden): DumpSource2 på buildets linux-binærer (depot 2347773, ~350 MB i `source2_depot/`) → `source2dumps/<VER>/` (convars, commands, interfaces, logging channels, network), diff mod forrige dump: omdøbte/fjernede convars og kommandoer. `AUTOPILOT_SOURCE2=0` slår det fra; værktøjet bygges med `tools/build_dumpsource2.sh` (kræver `libva2` + `libvdpau1`) | — (aldrig fatal) |
| 12 | commit `feat(<VER>): analysed by autopilot`; derefter `publish_site_data.py -history-only` + commit `chore(<VER>): record publish date` (publishedAt kræver at commit'en findes); `-check`; push | stop |
| 12b | `systemctl try-restart cs2vibe-verify.service`, så scanneren har en varm pool for den nye build (ellers ~13 s første scanning); `AUTOPILOT_VERIFY_RESTART=0` slår det fra | — (aldrig fatal) |
| 13 | deploy efter `AUTOPILOT_DEPLOY` (`verified` her): `update_css_gamedata.sh` → `deploy_local_plugins.sh` (commit + push i plugin-repos) → `check_deploy_drift.py` | stop |

Trin 4–13 kører derefter for begge platforme med fuld regenerering fra templates — slutresultatet er
det samme som uden linux-først. En build med linux-commit men ingen `feat(<VER>): analysed by
autopilot` er ikke færdig: næste tick genoptager ved `run_windows.sh` (og prøver linux-deployet
igen hvis det fejlede), også selvom `deployments/<VER>.json` findes fra linux-releasen.

Mellem builds (tick uden ny build): `template_refresh.py` (højst hver 6. time) og
`upstream_watch.py -notify -every 1` (højst hver time): åbne PR'er i roflmuffin/CounterStrikeSharp
der ændrer gamedata.json scannes i nyeste build; `WRONG`/`broken`/`new` går til admin-kanalen én
gang pr. PR-head. Kun læsning - intet postes upstream. `AUTOPILOT_UPSTREAM_WATCH=0` slår det fra.
Samme tick, højst hver 6. time: `upstream_artifact_check.py -notify -every 6` sammenligner vores
artifacts med HLND2T/CS2_VibeSignatures' for samme build (adresse, slot, offset pr. fælles record).
En forskel = en af siderne har navngivet det forkerte; den går til admin-kanalen én gang. Afgør i
binæren på begge platforme, ret vores (task eller `emit_artifact.py`) eller skriv symbolet i
`upstream_artifact_accept.yaml` med beviset. Blokerer aldrig. `AUTOPILOT_UPSTREAM_ARTIFACTS=0` slår det fra.

Før pack stopper gaten "table diff" (`audit_vtable_diff.py -check`) et build, hvor en virtuals index modsiger et bevist slot i de to builds' vtables (læst fra RTTI, uden IDA). Run-scripts kører samme værktøj før analysen: loggen viser hvilke klasser fik, mistede eller flyttede slots, og hvilke records er `GONE` / `MOVES`. Se én klasse: `uv run audit_vtable_diff.py -gamever <VER> -class <Klasse>`.

Før pack stopper gaten "twin swap" (`audit_twin_identity.py`) et build, hvor en record er gledet over
på sin tvillingefunktion (samme instruktioner, andre operander). Er det den FORRIGE build der var
forkert, og denne der er rettet: tilføj recorden til `ACCEPTED` i scriptet for det gamever-par.

Gaten "identity evidence" (`audit_identity_evidence.py -shipped`) stopper et build, hvor en plugin
leverer en function-record uden identitetsbevis (anker-streng, eget navn i streng/registrering,
vtable-slot, abi_guard, linux og windows enige, eller skriftlig bekræftelse). Verificér recorden i
binæren og skriv den under `confirmed:` i `identity_confirmed.yaml` med beviset - aldrig under
`unproven:`, som er tom og skal forblive tom.

Sitet (sig.miksen.me) bygges af `deploy-pages.yml` fra push'et; `check-datasets`-jobbet fejler hvis
history.json er stale.

## 2 — BETJENING

```bash
systemctl list-timers cs2vibe-autopilot.timer     # næste kig
journalctl -u cs2vibe-autopilot -f                # hvad laver den
sudo systemctl start cs2vibe-autopilot.service    # kig nu
sudo systemctl stop cs2vibe-autopilot.timer       # nødbremse
./autopilot.sh -n                                 # dry run
./autopilot.sh <VER>                              # tving én build
rm -f .autopilot/attempts-<VER>                   # nulstil efter 2 fejlede forsøg
rm -f .autopilot/finish-attempts-<VER>            # nulstil efter 6 fejlede push/deploy-genoptag
```

Logs: `.autopilot/{gamedata,verify,gate,impact,source2,missing}-<VER>.*` (linux-releasen: `-<VER>-linux.*`). En `failed`-besked indeholder
allerede de 2–3 kommandoer der skal køres (`hint_for()` i autopilot.sh) — start der.

Indstillinger i `.env` (se `systemd/README.md`): `AUTOPILOT_DEPLOY`, `AUTOPILOT_NOTIFY_URL`,
`AUTOPILOT_MIN_FREE_GB`, `AUTOPILOT_MAX_ATTEMPTS`, `AUTOPILOT_IMPACT_PLUGINS`, `AUTOPILOT_PUBLISH`,
`AUTOPILOT_LINUX_FIRST` (0 = vent på windows før noget releases).

## 3 — EFTER EN BUILD (tjek, 1 min)

```bash
git log --oneline -3                              # feat(<VER>) + chore(<VER>) pushet
uv run publish_site_data.py -check                # exit 0
uv run check_deploy_drift.py -gamever <VER>       # exit 0
cat manual_todo/<VER>/*.txt 2>/dev/null           # hvad hverken hunter eller agent fandt
```
`manual_todo/` er det eneste reelle restarbejde: Ctrl-Alt-D/Ctrl-Alt-R på PC'en, eller
`review_issue.py publish -gamever <VER> -platform <p>` → `/confirm`-kommentarer →
`review_issue.py apply -gamever <VER> -commit`.

## 4 — MANUELT (kun når autopilot er stoppet)

Samme rækkefølge som tabellen. Hvert trin kan genoptages:

```bash
./run_linux.sh <VER>; ./run_windows.sh <VER>      # resume, starter ikke forfra
uv run abi_guard.py -gamever <VER> --fix
uv run audit_xref_identity.py -gamever <VER>
uv run audit_identity_drift.py -gamever <VER>
uv run gamesymbol_snapshot.py pack -gamever <VER> -snapshot gamesymbols/<VER>.yaml
uv run gamesymbol_snapshot.py check-contract -gamever <VER> -snapshot gamesymbols/<VER>.yaml
uv run update_gamedata.py -gamever <VER> -snapshot gamesymbols/<VER>.yaml -outputdir gamedata/<VER>
uv run validate_artifacts.py -gamever <VER>
uv run audit_duplicate_va.py -gamever <VER>
uv run publish_site_data.py -gamever <VER>
uv run write_binary_lock.py -gamever <VER>          # -check når låsen allerede findes; aldrig -force over en lås
git add configs/<VER>.yaml bin_artifacts/<VER> gamesymbols/<VER>.yaml gamedata/<VER> \
    gamedata/history.json diagnostics/<VER>.json binary_locks/<VER>.json download.yaml
git commit -m "feat(<VER>): ..." && uv run publish_site_data.py -history-only
git commit -m "chore(<VER>): record publish date in site history" gamedata/history.json
git push
./update_css_gamedata.sh <VER> && ./deploy_local_plugins.sh <VER>   # denne rækkefølge
uv run check_deploy_drift.py -gamever <VER>
```
Fuldt batteri (inkl. 5b verify-loop og testsuite): CLAUDE.md → VERIFICATION BATTERY.

Enkelt-task headless:
```bash
uv run ida_analyze_bin.py -gamever <VER> -platform linux -oldgamever <FORRIGE> -skill find-X
```

## 5 — TILFØJ NYE SYMBOLER

Først CLAUDE.md → "WHEN TO CREATE A NEW PREPROCESSOR": findes symbolet allerede (søg
`expected_output`), er det et alias, mangler der bare et felt? Kun ellers en ny `find-<task>.py`.

### A. Nyt symbol til CounterStrikeSharp
Fil: `gamedata-generators/CounterStrikeSharp/templates/gamedata.json` — tilføj nøglen med
community-sig (verificér mod binæren først, regel 6). Commit + push; næste build tager den.
Med det samme: kør trin 4 fra `update_gamedata.py` og frem.

### B. Nyt symbol til weaponpaints / matchzy / bot-*
Fil: `gamedata-generators/<plugin>/gamedata/<plugin>.json`. Samme flow som A.

### C. Nyt plugin
1. `gamedata-generators/<navn>/` med generator (kopiér weaponpaints'), `MODULE_ENABLED = True`
2. Deploy-linje i både `deploy_local_plugins.sh` og `DEPLOY_TARGETS` (`tests/test_deploy_targets.py` håndhæver)
3. Commit + push — næste build analyserer og shipper automatisk

### D. Alias / rename
`ALIAS_OVERRIDES` i `ensure_local_gamedata_symbols.py` (ellers tabt ved næste upstream-merge), så
`uv run ensure_local_gamedata_symbols.py` og regenerér.

## FEJLSKEMA

| Symptom | Fix |
|---------|-----|
| `failed: checking ABI identity` | `uv run abi_guard.py -gamever <VER>`; BAD-linjen navngiver symbolet. En forældet guard (`good_sig has 0 hits`) stopper ikke længere kæden, når artefaktets egen sig er unik og hovedet ikke er kendt-dårligt - den står som `WARN`; opdatér guard-tabellen i abi_guard.py når det passer |
| `Autoanalysis was cancelled before completion` (windows DLL uden `.i64`) | Fejl i Hex-Rays' `ida_nexus`; `cs2vibe_ida_mcp.py` afslutter selv med `auto_wait()` (log: `finishing it with auto_wait()`). Ses fejlen stadig efter en opgradering af ida-mcp, er workaround'en brudt |
| `indeterminate unpacked state ... without .id0` | ida_analyze_bin fjerner selv de rester før første forsøg; ses den igen, `rm bin/<VER>/<modul>/<binær>.{id1,id2,nam,til}` |
| `Hunter: baseline facts failed: no warm IDB` | baseline_facts.py analyserer nu selv forrige builds binær først; manuelt: `uv run warmup_idb.py <PREV> --python $PWD/.venv/bin/python` |
| `audit_artifact_contract`: `dropped since the previous gamever: <felt>` | Ret aldrig i hånden: slet artefaktet i `bin/` og `bin_artifacts/` (intet må køre), kør igen - dens egen task genskaber det gratis. Agenter kan ikke længere ændre deres inputs (`Restored input the agent modified`) |
| `site datasets stale` / CI `check-datasets` rød | `uv run publish_site_data.py` + commit `gamedata/history.json` |
| snapshot config digest mismatch | re-pack — ufarligt |
| `unhealthy: N` i verify | `grep -B20 "^unhealthy: [1-9]" .autopilot/verify-<VER>.log` |
| deploy drift | `uv run check_deploy_drift.py -gamever <VER>` navngiver nøglerne |
| IDB lock / idalib start-fejl | run-scripts rydder kun ejerløse `.id0/.id1/.id2/.nam/.til` selv; re-run. Aldrig blind `pkill` af MCP-serveren (`cs2vibe_ida_mcp.py` / `idalib-mcp`) - det dræber editor-sessionen på 13337 |
| duplicate symbol in module | kirurgisk, kun den navngivne — ALDRIG `fix_duplicate_symbols.py -all` |
| unable to locate function address | mangler artefakt — `manual_todo/` / jagt — eller platform-eksklusiv |
| add/add conflict på artefakter | `sync_upstream.sh` håndterer det (ADDITIVE_PATHS = vores) |

## HUSKEREGLER

- bin/ er untracked: efter `git pull` på en anden maskine `cp -ru bin_artifacts/<VER>/. bin/<VER>/`
- KØR ALDRIG to hele `run_linux.sh` og `run_windows.sh` samtidig i hånden — autopilots faseopdelte kørsel (regel 10 i CLAUDE.md) er den eneste sikre måde
- Ændr aldrig et artefakt i hånden — feltet hører i taskens `GENERATE_YAML_DESIRED_FIELDS` (regel 18)
- Lokale config-ændringer skal også i en tabel i `ensure_local_gamedata_symbols.py`, ellers tabes de ved merge
- `.claude/skills` er beskyttet (pre-commit guard: `FORCE_SKILL_DELETE=1` for bevidst sletning)

## IDA PLUGIN HOTKEYS (lokal PC)

| Hotkey | Værktøj |
|--------|---------|
| Ctrl-Alt-H | auto-hunt (reloc, vtable, seed-sig, sibling, string-anchor) |
| Ctrl-Alt-J | jag navngivne symboler |
| Ctrl-Alt-E | emit artifact for adressen under cursoren |
| Ctrl-Alt-D | sig maker batch, forudfyldt fra `manual_todo/` |
| Ctrl-Alt-R | review-vindue over `manual_todo/` |
| Ctrl-Alt-V | vtable finder |
| Ctrl-Alt-O | struct member emitter |

## AGENT SETUP

- Server: `CS2VIBE_AGENT=opencode,codex,claude` (første tilgængelige), `CS2VIBE_SKILL_TIMEOUT=2400`
- Lokal PC: `CS2VIBE_AGENT=claude`
- LLM_DECOMPILE: `CS2VIBE_LLM_*` i `.env` — z.ai via OpenAI-kompatibel `chat.completions`;
  `CS2VIBE_LLM_FAKE_AS` skal være tom, `CS2VIBE_LLM_EFFORT=low` kræves af glm-5.3-flash
- `CS2VIBE_AGENT=none`: kun gratis arbejde, resten til `manual_todo/`
