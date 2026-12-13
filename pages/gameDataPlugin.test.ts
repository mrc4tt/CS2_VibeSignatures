import { createHash, generateKeyPairSync } from 'node:crypto'
import { mkdtemp, mkdir, readFile, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { afterEach, describe, expect, it } from 'vitest'
import { buildKey, buildLatestGameData, buildPerBuildGameData, loadGameDataAssets, manifestSignature } from './gameDataPlugin'

const temporaryRoots: string[] = []

async function temporaryRoot(): Promise<string> {
  const root = await mkdtemp(join(tmpdir(), 'gamedata-plugin-'))
  temporaryRoots.push(root)
  return root
}

async function writePayload(root: string, version: string, file: string, text: string): Promise<void> {
  const path = join(root, version, ...file.split('/'))
  await mkdir(dirname(path), { recursive: true })
  await writeFile(path, text, 'utf8')
}

async function writeMetadata(root: string, version: string, file: string, line: number): Promise<void> {
  const metadata = {
    schema_version: 2,
    gamever: version,
    file,
    summary: { total: 1, covered: 1, updated: 1 },
    entries: [{
      name: 'Sym',
      covered: true,
      covered_lines: [line],
      updated: true,
      changes: [{ path: ['Sym', 'windows'], before: 'OLD', after: 'NEW', line }],
    }],
  }
  await writeFile(join(root, version, ...`${file}.metadata.json`.split('/')), `${JSON.stringify(metadata)}\n`, 'utf8')
}

afterEach(async () => {
  await Promise.all(temporaryRoots.splice(0).map((root) => rm(root, { recursive: true, force: true })))
})

describe('gameDataPlugin asset loading', () => {
  it('sorts versions, detects languages, binds metadata, and deduplicates payload bytes', async () => {
    const root = await temporaryRoot()
    const jsonc = '{\n  "Sym": {"windows": "NEW"}\n}\n'
    await writePayload(root, '14175', 'Plugin/data.jsonc', jsonc)
    await writePayload(root, '14176', 'Plugin/data.jsonc', jsonc)
    await writeMetadata(root, '14176', 'Plugin/data.jsonc', 2)
    await writePayload(root, '14176', 'Vdf/core.games.txt', '"Games"\n{\n}\n')
    await writePayload(root, '14176', 'Flat/settings.txt', 'value=1\n')

    const loaded = await loadGameDataAssets(root)

    expect(loaded.index.versions.map((version) => version.gameVersion)).toEqual(['14176', '14175'])
    const latest = loaded.index.versions[0]
    expect(latest.metadataFileCount).toBe(1)
    expect(latest.files.map((file) => [file.plugin, file.fileName, file.language])).toEqual([
      ['Flat', 'settings.txt', 'flat'],
      ['Plugin', 'data.jsonc', 'jsonc'],
      ['Vdf', 'core.games.txt', 'vdf'],
    ])
    expect(latest.files.find((file) => file.id === 'Plugin/data.jsonc')?.metadata).toEqual(expect.objectContaining({
      schemaVersion: 2,
      summary: { total: 1, covered: 1, updated: 1 },
    }))
    const olderUrl = loaded.index.versions[1].files[0].content.url
    const latestUrl = latest.files.find((file) => file.id === 'Plugin/data.jsonc')?.content.url
    expect(latestUrl).toBe(olderUrl)
    expect(loaded.assets.has(olderUrl)).toBe(true)
  })

  it('leaves out plugins whose generator is switched off', async () => {
    const base = await temporaryRoot()
    const gamedata = join(base, 'gamedata')
    const generators = join(base, 'gamedata-generators')
    await mkdir(join(gamedata, '14181', 'Kept'), { recursive: true })
    await writeFile(join(gamedata, '14181', 'Kept', 'data.json'), '{\n  "Sym": 1\n}\n', 'utf8')
    await mkdir(join(gamedata, '14181', 'Dropped'), { recursive: true })
    await writeFile(join(gamedata, '14181', 'Dropped', 'data.json'), '{\n  "Sym": 2\n}\n', 'utf8')
    for (const [name, enabled] of [['Kept', 'True'], ['Dropped', 'False']] as const) {
      await mkdir(join(generators, name), { recursive: true })
      await writeFile(join(generators, name, 'gamedata.py'), `MODULE_ENABLED = ${enabled}\n`, 'utf8')
    }

    const loaded = await loadGameDataAssets(gamedata)

    expect(loaded.index.versions[0].files.map((file) => file.plugin)).toEqual(['Kept'])
    expect(loaded.sourceFiles.some((path) => path.includes('Dropped'))).toBe(false)
  })

  it('rejects orphan companions and metadata whose identity does not match the payload', async () => {
    const root = await temporaryRoot()
    await writePayload(root, '14176', 'Plugin/orphan.json.metadata.json', '{}\n')
    await expect(loadGameDataAssets(root)).rejects.toThrow(/orphan metadata companion/)

    await rm(root, { recursive: true, force: true })
    const second = await temporaryRoot()
    await writePayload(second, '14176', 'Plugin/data.jsonc', '{\n  "Sym": "NEW"\n}\n')
    await writeMetadata(second, '14176', 'Plugin/data.jsonc', 2)
    const path = join(second, '14176', 'Plugin', 'data.jsonc.metadata.json')
    const mismatched = JSON.parse(await readFile(path, 'utf8'))
    mismatched.file = 'Plugin/other.jsonc'
    await writeFile(path, JSON.stringify(mismatched), 'utf8')

    await expect(loadGameDataAssets(second)).rejects.toThrow(/invalid metadata identity/)
  })

  it('publishes the newest build under stable latest/<plugin>/<basename> URLs', async () => {
    const root = await temporaryRoot()
    const older = '{\n  "Sym": "OLD"\n}\n'
    const newer = '{\n  "Sym": "NEW"\n}\n'
    // 14180 must beat 14178b, and 14178b must beat 14178: numeric, then suffix.
    await writePayload(root, '14178', 'CounterStrikeSharp/config/addons/counterstrikesharp/gamedata/gamedata.json', older)
    await writePayload(root, '14178b', 'CounterStrikeSharp/config/addons/counterstrikesharp/gamedata/gamedata.json', older)
    await writePayload(root, '14178b', 'Gone/gamedata/gone.json', older)
    await writePayload(root, '14180', 'CounterStrikeSharp/config/addons/counterstrikesharp/gamedata/gamedata.json', newer)
    await writeMetadata(root, '14180', 'CounterStrikeSharp/config/addons/counterstrikesharp/gamedata/gamedata.json', 2)
    await writePayload(root, '14180', 'Vdf/gamedata/vdf.games.txt', '"Games"\n{\n}\n')

    const latest = buildLatestGameData(await loadGameDataAssets(root))

    expect(latest.manifest.gameVersion).toBe('14180')
    expect([...latest.files.keys()].sort()).toEqual(['CounterStrikeSharp/gamedata.json', 'Vdf/vdf.games.txt'])
    expect(Buffer.from(latest.files.get('CounterStrikeSharp/gamedata.json')!).toString('utf8')).toBe(newer)
    const entry = latest.manifest.files.find((file) => file.url === 'CounterStrikeSharp/gamedata.json')
    expect(entry).toEqual({
      url: 'CounterStrikeSharp/gamedata.json',
      plugin: 'CounterStrikeSharp',
      fileName: 'gamedata.json',
      source: '14180/CounterStrikeSharp/config/addons/counterstrikesharp/gamedata/gamedata.json',
      sha256: createHash('sha256').update(newer).digest('hex'),
      size: Buffer.byteLength(newer),
    })
  })

  it('publishes every build under builds/<build>/, the newest rebuild for a re-run build', async () => {
    const root = await temporaryRoot()
    const first = '{\n  "Sym": "A"\n}\n'
    const rebuilt = '{\n  "Sym": "B"\n}\n'
    const newest = '{\n  "Sym": "C"\n}\n'
    const path = 'CounterStrikeSharp/config/addons/counterstrikesharp/gamedata/gamedata.json'
    await writePayload(root, '14178', path, first)
    await writePayload(root, '14178b', path, rebuilt)
    await writePayload(root, '14180', path, newest)

    const builds = buildPerBuildGameData(await loadGameDataAssets(root))

    expect([...builds.keys()]).toEqual(['14180', '14178'])
    const old = builds.get('14178')!
    expect(old.manifest.gameVersion).toBe('14178b')
    expect(Buffer.from(old.files.get('CounterStrikeSharp/gamedata.json')!).toString('utf8')).toBe(rebuilt)
    expect(old.manifest.files[0]?.source).toBe(`14178b/${path}`)
    expect(buildKey('14178b')).toBe('14178')
    expect(buildKey('14196')).toBe('14196')
  })

  it('lists the binaries a build is vouched for: the analysed set, then verified rebuilds', async () => {
    const root = await temporaryRoot()
    const gamedata = join(root, 'gamedata')
    const locks = join(root, 'binary_locks')
    await mkdir(locks, { recursive: true })
    const path = 'CounterStrikeSharp/config/addons/counterstrikesharp/gamedata/gamedata.json'
    await writePayload(gamedata, '14178', path, '{}\n')
    await writePayload(gamedata, '14178b', path, '{ }\n')
    await writePayload(gamedata, '14180', path, '{  }\n')
    const sha = (letter: string) => letter.repeat(64)
    // 14178 has a lock too, but builds/14178/ serves 14178b's files and so 14178b's binaries only.
    const so = 'game/csgo/bin/linuxsteamrt64/libserver.so'
    const dll = 'game/csgo/bin/win64/server.dll'
    const engine = 'game/bin/linuxsteamrt64/libengine2.so'
    await writeFile(join(locks, '14178.json'), JSON.stringify({ binaries: { server: { linux: { sha256: sha('0'), path: so } } } }))
    await writeFile(join(locks, '14178b.json'), JSON.stringify({
      binaries: {
        server: { linux: { sha256: sha('a'), path: so }, windows: { sha256: sha('b'), path: dll } },
        engine: { linux: { sha256: sha('c'), path: engine } },
      },
    }))
    await mkdir(join(root, 'binary_rebuilds'), { recursive: true })
    await writeFile(join(root, 'binary_rebuilds', '14178b.json'), JSON.stringify({
      rebuilds: [{ binaries: { server: { linux: { sha256: sha('d'), path: so } }, engine: { linux: { sha256: sha('c'), path: engine } } } }],
    }))

    const loaded = await loadGameDataAssets(gamedata)
    const builds = buildPerBuildGameData(loaded)

    expect(builds.get('14178')!.manifest.binaries).toEqual([
      { source: 'analysed', linux: { [engine]: sha('c'), [so]: sha('a') }, windows: { [dll]: sha('b') } },
      { source: 'rebuild', linux: { [engine]: sha('c'), [so]: sha('d') } },
    ])
    // No lock for 14180: the field is absent, not an empty list.
    expect('binaries' in buildLatestGameData(loaded).manifest).toBe(false)
    expect(Object.keys(builds.get('14178')!.manifest)).toEqual(['schemaVersion', 'gameVersion', 'binaries', 'files'])

    await writeFile(join(locks, '14180.json'), JSON.stringify({ binaries: { server: { linux: { sha256: 'nope', path: so } } } }))
    await expect(loadGameDataAssets(gamedata)).rejects.toThrow(/server\.linux has no sha256/)
    await writeFile(join(locks, '14180.json'), JSON.stringify({ binaries: { server: { linux: { sha256: sha('e'), path: '../libserver.so' } } } }))
    await expect(loadGameDataAssets(gamedata)).rejects.toThrow(/has no path under game/)
  })

  it('refuses to flatten two files of one plugin onto the same latest URL', async () => {
    const root = await temporaryRoot()
    await writePayload(root, '14180', 'Plugin/a/data.json', '{}\n')
    await writePayload(root, '14180', 'Plugin/b/data.json', '{"x":1}\n')

    expect(() => buildLatestGameData({ index: { schemaVersion: 1, versions: [] }, assets: new Map() })).toThrow(/no versions/)
    await expect(loadGameDataAssets(root).then(buildLatestGameData)).rejects.toThrow(/basename collides/)
  })

  it('signs latest/manifest.json only with a key, and refuses to go unsigned when required', () => {
    const bytes = new TextEncoder().encode('{}\n')
    expect(manifestSignature(bytes, {})).toBeUndefined()
    expect(() => manifestSignature(bytes, { GAMEDATA_SIGNATURE_REQUIRED: '1' })).toThrow(/refusing to publish an unsigned/)
    const pem = generateKeyPairSync('ed25519').privateKey.export({ format: 'pem', type: 'pkcs8' }).toString()
    expect(Buffer.from(manifestSignature(bytes, { GAMEDATA_SIGNING_KEY: pem })!.trim(), 'base64')).toHaveLength(64)
    const rsa = generateKeyPairSync('rsa', { modulusLength: 1024 }).privateKey.export({ format: 'pem', type: 'pkcs8' }).toString()
    expect(() => manifestSignature(bytes, { GAMEDATA_SIGNING_KEY: rsa })).toThrow(/expected ed25519/)
  })
})
