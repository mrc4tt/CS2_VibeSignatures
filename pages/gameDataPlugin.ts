import { createPrivateKey, sign } from 'node:crypto'
import { readFile, readdir } from 'node:fs/promises'
import { basename, dirname, extname, join, relative, sep } from 'node:path'
import type { Plugin } from 'vite'
import { disabledPlugins } from './disabledPlugins'
import { validateGameDataIndex, validateGameDataMetadata } from './src/features/gamedata/schema'
import type {
  GameDataFileDescriptor,
  GameDataIndex,
  GameDataIndexVersion,
  GameDataLanguage,
} from './src/features/gamedata/types'
import {
  compareGameVersions,
  GAME_VERSION_PATTERN,
  sendBytes,
  sendJson,
  sha256Bytes,
} from './staticAssetPluginUtils'

const METADATA_SUFFIX = '.metadata.json'
const PAYLOAD_SUFFIXES = new Set(['.json', '.jsonc', '.txt'])

interface EncodedAsset {
  bytes: Uint8Array
  sha256: string
  size: number
  url: string
}

interface LoadedGameData {
  index: GameDataIndex
  assets: Map<string, EncodedAsset>
  sourceFiles: string[]
  /** Per game version: the binary sets its files are vouched for (see BinarySet). */
  binaries: Map<string, BinarySet[]>
}

/**
 * The binaries a build's gamedata is known to hold on: per platform, sha256 by
 * the file's path in the install (game/csgo/bin/linuxsteamrt64/libserver.so),
 * which is how a server finds its own copy to hash. A game version names a PatchVersion, and Valve ships binaries again
 * under the same one, so the version alone does not say which binaries a server
 * runs. Two sources:
 *
 *   analysed  binary_locks/<version>.json: what the analysis ran on
 *   rebuild   binary_rebuilds/<version>.json: a later rebuild of the same
 *             version that rebuild_check.py verified every published file against
 *
 * CounterStrikeSharp compares its own files with these and holds back an update
 * whose manifest lists sets but none that matches.
 */
export interface BinarySet {
  source: 'analysed' | 'rebuild'
  linux?: Record<string, string>
  windows?: Record<string, string>
}

const SHA256_HEX = /^[0-9a-f]{64}$/
const BINARY_PATH = /^game\/[A-Za-z0-9_.\-/]+$/

function binarySet(source: BinarySet['source'], binaries: unknown, origin: string): BinarySet | undefined {
  if (typeof binaries !== 'object' || binaries === null || Array.isArray(binaries)) throw new Error(`${origin}: binaries is not an object`)
  const set: BinarySet = { source }
  for (const [module, platforms] of Object.entries(binaries as Record<string, unknown>).sort(([a], [b]) => a.localeCompare(b))) {
    if (typeof platforms !== 'object' || platforms === null) throw new Error(`${origin}: ${module} is not an object`)
    for (const platform of ['linux', 'windows'] as const) {
      const entry = (platforms as Record<string, unknown>)[platform]
      if (entry === undefined) continue
      const { sha256, path } = (entry ?? {}) as { sha256?: unknown; path?: unknown }
      if (typeof sha256 !== 'string' || !SHA256_HEX.test(sha256)) throw new Error(`${origin}: ${module}.${platform} has no sha256`)
      if (typeof path !== 'string' || !BINARY_PATH.test(path) || path.includes('..')) {
        throw new Error(`${origin}: ${module}.${platform} has no path under game/`)
      }
      ;(set[platform] ??= {})[path] = sha256
    }
  }
  return set.linux || set.windows ? set : undefined
}

async function readJsonIfPresent(path: string): Promise<unknown | undefined> {
  let text: string
  try {
    text = await readFile(path, 'utf8')
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === 'ENOENT') return undefined
    throw error
  }
  return JSON.parse(text)
}

/** The binary sets of one game version, analysed first; empty when it has no lock. */
export async function loadBinarySets(locksDirectory: string, rebuildsDirectory: string, gameVersion: string): Promise<BinarySet[]> {
  const sets: BinarySet[] = []
  const lockPath = join(locksDirectory, `${gameVersion}.json`)
  const lock = await readJsonIfPresent(lockPath) as { binaries?: unknown } | undefined
  if (lock === undefined) return sets
  const analysed = binarySet('analysed', lock.binaries, lockPath)
  if (analysed) sets.push(analysed)
  const rebuildsPath = join(rebuildsDirectory, `${gameVersion}.json`)
  const rebuilds = await readJsonIfPresent(rebuildsPath) as { rebuilds?: unknown } | undefined
  if (rebuilds !== undefined) {
    if (!Array.isArray(rebuilds.rebuilds)) throw new Error(`${rebuildsPath}: rebuilds is not a list`)
    for (const [index, rebuild] of rebuilds.rebuilds.entries()) {
      const set = binarySet('rebuild', (rebuild as { binaries?: unknown } | null)?.binaries, `${rebuildsPath}[${index}]`)
      if (set) sets.push(set)
    }
  }
  return sets
}

function posixRelative(root: string, path: string): string {
  return relative(root, path).split(sep).join('/')
}

async function walkFiles(root: string): Promise<string[]> {
  const result: string[] = []
  async function visit(directory: string): Promise<void> {
    const entries = await readdir(directory, { withFileTypes: true })
    for (const entry of entries.sort((left, right) => left.name.localeCompare(right.name))) {
      const path = join(directory, entry.name)
      if (entry.isSymbolicLink()) throw new Error(`${path}: symbolic links are not allowed in gamedata assets`)
      if (entry.isDirectory()) await visit(path)
      else if (entry.isFile()) result.push(path)
      else throw new Error(`${path}: unsupported filesystem entry`)
    }
  }
  await visit(root)
  return result
}

function decodeUtf8(bytes: Uint8Array, source: string): string {
  try {
    return new TextDecoder('utf-8', { fatal: true }).decode(bytes)
  } catch (error) {
    throw new Error(`${source}: payload is not valid UTF-8`, { cause: error })
  }
}

function detectLanguage(fileName: string, text: string): GameDataLanguage {
  if (fileName.endsWith('.json')) return 'json'
  if (fileName.endsWith('.jsonc')) return 'jsonc'
  return text.trimStart().startsWith('"') || text.trimStart().startsWith('{') ? 'vdf' : 'flat'
}

function encodeAsset(bytes: Uint8Array, url: string): EncodedAsset {
  return { bytes, sha256: sha256Bytes(bytes), size: bytes.byteLength, url }
}

function addAsset(assets: Map<string, EncodedAsset>, asset: EncodedAsset): void {
  const existing = assets.get(asset.url)
  if (existing && !Buffer.from(existing.bytes).equals(Buffer.from(asset.bytes))) {
    throw new Error(`${asset.url}: content-address collision`)
  }
  assets.set(asset.url, existing ?? asset)
}

function payloadUrl(bytes: Uint8Array, suffix: string): string {
  return `payloads/${sha256Bytes(bytes)}${suffix}`
}

function metadataUrl(bytes: Uint8Array): string {
  return `metadata/${sha256Bytes(bytes)}.json`
}

export async function loadGameDataAssets(gamedataDirectory: string): Promise<LoadedGameData> {
  // Plugins this fork stopped generating are not published, so a directory left
  // behind by an earlier build does not keep appearing on the site.
  const skipped = await disabledPlugins(join(dirname(gamedataDirectory), 'gamedata-generators'))
  const rootEntries = await readdir(gamedataDirectory, { withFileTypes: true })
  const versionDirectories = rootEntries
    .filter((entry) => entry.isDirectory() && GAME_VERSION_PATTERN.test(entry.name))
    .map((entry) => ({ gameVersion: entry.name, path: join(gamedataDirectory, entry.name) }))
    .sort((left, right) => compareGameVersions(left.gameVersion, right.gameVersion))
  if (versionDirectories.length === 0) throw new Error(`${gamedataDirectory}: no versioned gamedata directories found`)

  const assets = new Map<string, EncodedAsset>()
  const sourceFiles: string[] = []
  const versions: GameDataIndexVersion[] = []
  const binaries = new Map<string, BinarySet[]>()
  const locksDirectory = join(dirname(gamedataDirectory), 'binary_locks')
  const rebuildsDirectory = join(dirname(gamedataDirectory), 'binary_rebuilds')
  for (const version of versionDirectories) {
    const sets = await loadBinarySets(locksDirectory, rebuildsDirectory, version.gameVersion)
    if (sets.length > 0) binaries.set(version.gameVersion, sets)
    const files = (await walkFiles(version.path))
      .filter((path) => !skipped.has(posixRelative(version.path, path).split('/')[0]!))
    sourceFiles.push(...files)
    const relativeFiles = new Map(files.map((path) => [posixRelative(version.path, path), path]))
    const payloadPaths = [...relativeFiles.keys()].filter((path) => !path.endsWith(METADATA_SUFFIX))
    const metadataPaths = [...relativeFiles.keys()].filter((path) => path.endsWith(METADATA_SUFFIX))
    for (const path of metadataPaths) {
      if (!relativeFiles.has(path.slice(0, -METADATA_SUFFIX.length))) {
        throw new Error(`${version.gameVersion}/${path}: orphan metadata companion`)
      }
    }

    const descriptors: GameDataFileDescriptor[] = []
    for (const id of payloadPaths.sort((left, right) => left.localeCompare(right))) {
      const sourcePath = relativeFiles.get(id)!
      const suffix = extname(id).toLowerCase()
      if (!PAYLOAD_SUFFIXES.has(suffix)) throw new Error(`${version.gameVersion}/${id}: unsupported gamedata suffix`)
      const bytes = await readFile(sourcePath)
      if (bytes.byteLength === 0) throw new Error(`${version.gameVersion}/${id}: empty gamedata payload`)
      const text = decodeUtf8(bytes, sourcePath)
      const content = encodeAsset(bytes, payloadUrl(bytes, suffix))
      addAsset(assets, content)

      const parts = id.split('/')
      const descriptor: GameDataFileDescriptor = {
        id,
        plugin: parts[0]!,
        fileName: basename(id),
        language: detectLanguage(id, text),
        content: { url: content.url, sha256: content.sha256, size: content.size },
      }
      const companionId = `${id}${METADATA_SUFFIX}`
      const companionPath = relativeFiles.get(companionId)
      if (companionPath) {
        const metadataBytes = await readFile(companionPath)
        const metadataText = decodeUtf8(metadataBytes, companionPath)
        let metadata: unknown
        try {
          metadata = JSON.parse(metadataText)
        } catch (error) {
          throw new Error(`${companionPath}: invalid metadata JSON`, { cause: error })
        }
        validateGameDataMetadata(metadata, {
          gameVersion: version.gameVersion,
          fileId: id,
          lineCount: text.split('\n').length,
          source: companionPath,
        })
        const metadataAsset = encodeAsset(metadataBytes, metadataUrl(metadataBytes))
        addAsset(assets, metadataAsset)
        descriptor.metadata = {
          url: metadataAsset.url,
          sha256: metadataAsset.sha256,
          size: metadataAsset.size,
          schemaVersion: metadata.schema_version,
          summary: metadata.summary,
        }
      }
      descriptors.push(descriptor)
    }
    versions.push({
      gameVersion: version.gameVersion,
      fileCount: descriptors.length,
      metadataFileCount: descriptors.filter((file) => file.metadata !== undefined).length,
      files: descriptors,
    })
  }

  const index: GameDataIndex = { schemaVersion: 1, versions }
  validateGameDataIndex(index)
  return { index, assets, sourceFiles, binaries }
}

/**
 * Stable URLs for the newest build, so a consumer can poll one fixed address
 * instead of reading index.json and following a content hash:
 *
 *   latest/<plugin>/<file basename>   byte-identical copy of gamedata/<newest>/<plugin>/.../<file>
 *   latest/manifest.json              which build that is, and each file's sha256 + size
 *
 * CounterStrikeSharp's native gamedata updater ETag-polls
 * latest/CounterStrikeSharp/gamedata.json. "Newest" is index.versions[0], the
 * same compareGameVersions order the site uses everywhere (14178b sorts above
 * 14178, 14180 above 14178b), and only the plugins present in that build are
 * published: a plugin the newest build no longer carries does not keep serving
 * a stale file here. Disabled plugins never reach the index, so they never
 * reach latest/ either. *.metadata.json sidecars are site annotations, not
 * plugin gamedata, and are left out of the flat directory.
 */
export const LATEST_DIRECTORY = 'latest'

export interface LatestGameDataFile {
  /** Path under latest/, always <plugin>/<basename>. */
  url: string
  plugin: string
  fileName: string
  /** Source path relative to gamedata/, e.g. 14185/CounterStrikeSharp/config/.../gamedata.json. */
  source: string
  sha256: string
  size: number
}

export interface LatestGameDataManifest {
  schemaVersion: 1
  gameVersion: string
  /** Left out for a build without a binary lock; a consumer then has nothing to compare. */
  binaries?: BinarySet[]
  files: LatestGameDataFile[]
}

type PublishableGameData = Pick<LoadedGameData, 'index' | 'assets'> & Partial<Pick<LoadedGameData, 'binaries'>>

type BuiltGameData = { manifest: LatestGameDataManifest; files: Map<string, Uint8Array> }

export function buildLatestGameData(loaded: PublishableGameData): BuiltGameData {
  const newest = loaded.index.versions[0]
  if (!newest) throw new Error('gamedata index has no versions to publish as latest')
  return buildVersionGameData(loaded, newest, LATEST_DIRECTORY)
}

/**
 * Per-build copies of latest/, for a server that has not taken the newest game
 * update yet (latest/manifest.json then names a build it is not running, and the
 * updater would otherwise skip):
 *
 *   builds/<build>/manifest.json(.sig)   same schema and signing as latest/
 *   builds/<build>/<plugin>/<basename>   that build's files
 *
 * <build> is the game version without its rebuild suffix, which is what a server
 * derives from steam.inf; when a build was re-run (14178 and 14178b) the newest
 * rebuild is the one published, the same rule latest/ follows.
 */
export const BUILDS_DIRECTORY = 'builds'

export function buildKey(gameVersion: string): string {
  return gameVersion.replace(/[a-z]+$/, '')
}

export function buildPerBuildGameData(loaded: PublishableGameData): Map<string, BuiltGameData> {
  const out = new Map<string, BuiltGameData>()
  // index.versions is newest first, so the first version seen for a key is its newest rebuild.
  for (const version of loaded.index.versions) {
    const key = buildKey(version.gameVersion)
    if (!out.has(key)) out.set(key, buildVersionGameData(loaded, version, `${BUILDS_DIRECTORY}/${key}`))
  }
  return out
}

function buildVersionGameData(
  loaded: PublishableGameData,
  newest: LoadedGameData['index']['versions'][number],
  directory: string,
): BuiltGameData {
  const files = new Map<string, Uint8Array>()
  const entries: LatestGameDataFile[] = []
  for (const descriptor of newest.files) {
    const url = `${descriptor.plugin}/${descriptor.fileName}`
    if (files.has(url)) {
      throw new Error(`${newest.gameVersion}/${descriptor.id}: basename collides with another ${descriptor.plugin} file in ${directory}/`)
    }
    const asset = loaded.assets.get(descriptor.content.url)
    if (!asset) throw new Error(`${newest.gameVersion}/${descriptor.id}: payload missing from asset map`)
    files.set(url, asset.bytes)
    entries.push({
      url,
      plugin: descriptor.plugin,
      fileName: descriptor.fileName,
      source: `${newest.gameVersion}/${descriptor.id}`,
      sha256: asset.sha256,
      size: asset.size,
    })
  }
  entries.sort((left, right) => left.url.localeCompare(right.url))
  // binaries goes before files, so the short part a person reads first says which binaries these are for.
  const binaries = loaded.binaries?.get(newest.gameVersion)
  const manifest: LatestGameDataManifest = binaries?.length
    ? { schemaVersion: 1, gameVersion: newest.gameVersion, binaries, files: entries }
    : { schemaVersion: 1, gameVersion: newest.gameVersion, files: entries }
  return { manifest, files }
}

/**
 * latest/manifest.json.sig: base64 Ed25519 signature over the exact bytes of
 * latest/manifest.json. CounterStrikeSharp's updater only applies a file whose
 * sha256 is in a manifest that verifies against the public key it is built with
 * (GAMEDATA_SIGNING_PUBLIC_KEY in verifyGameDataAssets.mjs), so whoever can
 * change what sig.miksen.me serves still cannot make servers load signatures
 * this repo did not publish.
 *
 * The private key is the PEM in $GAMEDATA_SIGNING_KEY (the deploy workflow's
 * secret). Without it no .sig is emitted, which is fine for local builds; the
 * deploy sets GAMEDATA_SIGNATURE_REQUIRED=1 so a missing secret fails the build
 * instead of publishing an unsigned site that every server would refuse.
 */
export const MANIFEST_SIGNATURE_FILE = 'manifest.json.sig'

export function signManifest(manifestBytes: Uint8Array, privateKeyPem: string): string {
  const key = createPrivateKey(privateKeyPem)
  if (key.asymmetricKeyType !== 'ed25519') throw new Error(`GAMEDATA_SIGNING_KEY is a ${key.asymmetricKeyType} key, expected ed25519`)
  return `${sign(null, manifestBytes, key).toString('base64')}\n`
}

export function manifestSignature(manifestBytes: Uint8Array, env: NodeJS.ProcessEnv = process.env): string | undefined {
  const pem = env.GAMEDATA_SIGNING_KEY?.trim()
  if (pem) return signManifest(manifestBytes, pem)
  if (env.GAMEDATA_SIGNATURE_REQUIRED === '1') {
    throw new Error('GAMEDATA_SIGNATURE_REQUIRED=1 but GAMEDATA_SIGNING_KEY is empty: refusing to publish an unsigned latest/manifest.json')
  }
  return undefined
}

export function gameDataPlugin(gamedataDirectory: string): Plugin {
  return {
    name: 'gamedata-assets',
    configureServer(server) {
      server.watcher.add(gamedataDirectory)
      server.middlewares.use(async (request, response, next) => {
        const pathname = new URL(request.url ?? '/', 'http://localhost').pathname
        const latestMatch = new RegExp(`/${LATEST_DIRECTORY}/(manifest\\.json|[^/]+/[^/]+)$`).exec(pathname)
        if (latestMatch) {
          try {
            const latest = buildLatestGameData(await loadGameDataAssets(gamedataDirectory))
            if (latestMatch[1] === 'manifest.json') {
              sendJson(response, latest.manifest)
              return
            }
            const bytes = latest.files.get(decodeURIComponent(latestMatch[1]))
            if (!bytes) {
              response.statusCode = 404
              response.end()
              return
            }
            sendBytes(response, bytes, latestMatch[1].endsWith('.json') ? 'application/json; charset=utf-8' : 'text/plain; charset=utf-8')
          } catch (error) {
            next(error instanceof Error ? error : new Error(String(error)))
          }
          return
        }
        if (!pathname.includes('/gamedata/')) {
          next()
          return
        }
        try {
          const loaded = await loadGameDataAssets(gamedataDirectory)
          if (pathname.endsWith('/gamedata/index.json')) {
            sendJson(response, loaded.index)
            return
          }
          const match = /\/gamedata\/(payloads\/[0-9a-f]{64}\.(?:json|jsonc|txt)|metadata\/[0-9a-f]{64}\.json)$/.exec(pathname)
          if (!match) {
            next()
            return
          }
          const asset = loaded.assets.get(match[1])
          if (!asset) {
            response.statusCode = 404
            response.end()
            return
          }
          const contentType = match[1].endsWith('.json') ? 'application/json; charset=utf-8' : 'text/plain; charset=utf-8'
          sendBytes(response, asset.bytes, contentType)
        } catch (error) {
          next(error instanceof Error ? error : new Error(String(error)))
        }
      })
    },
    async buildStart() {
      const loaded = await loadGameDataAssets(gamedataDirectory)
      loaded.sourceFiles.forEach((path) => this.addWatchFile(path))
    },
    async generateBundle() {
      const loaded = await loadGameDataAssets(gamedataDirectory)
      for (const asset of loaded.assets.values()) {
        this.emitFile({ type: 'asset', fileName: `gamedata/${asset.url}`, source: asset.bytes })
      }
      this.emitFile({ type: 'asset', fileName: 'gamedata/index.json', source: JSON.stringify(loaded.index) })
      const latest = buildLatestGameData(loaded)
      for (const [url, bytes] of latest.files) {
        this.emitFile({ type: 'asset', fileName: `${LATEST_DIRECTORY}/${url}`, source: bytes })
      }
      const manifestBytes = new TextEncoder().encode(`${JSON.stringify(latest.manifest, null, 2)}\n`)
      this.emitFile({ type: 'asset', fileName: `${LATEST_DIRECTORY}/manifest.json`, source: manifestBytes })
      const signature = manifestSignature(manifestBytes)
      if (signature) this.emitFile({ type: 'asset', fileName: `${LATEST_DIRECTORY}/${MANIFEST_SIGNATURE_FILE}`, source: signature })
      for (const [key, built] of buildPerBuildGameData(loaded)) {
        const directory = `${BUILDS_DIRECTORY}/${key}`
        for (const [url, bytes] of built.files) this.emitFile({ type: 'asset', fileName: `${directory}/${url}`, source: bytes })
        const bytes = new TextEncoder().encode(`${JSON.stringify(built.manifest, null, 2)}\n`)
        this.emitFile({ type: 'asset', fileName: `${directory}/manifest.json`, source: bytes })
        const buildSignature = manifestSignature(bytes)
        if (buildSignature) this.emitFile({ type: 'asset', fileName: `${directory}/${MANIFEST_SIGNATURE_FILE}`, source: buildSignature })
      }
    },
  }
}
