/**
 * Typed API client for the InkPaper Studio bridge service.
 *
 * Every request made through this module can carry the loopback-only
 * ``X-Desktop-Secret`` header that the pywebview shell injects, and binary
 * audio is fetched here (as a Blob URL) instead of being pointed at directly
 * by ``<audio src>`` so studio-token protected endpoints never answer 401.
 */

// ---------------------------------------------------------------------------
// Domain types
// ---------------------------------------------------------------------------

export interface EngineStatus {
  state: string;
  managed: boolean;
  parallel_slots: number;
  needs_restart_for_voices: boolean;
  pid: number | null;
  uptime_sec: number;
  last_error: string;
  breeze_server_url?: string;
  auto_start_engine?: boolean;
}

export interface BookSummary {
  bookHash: string;
  bookUrl: string;
  bookTitle: string;
  total: number;
  ready: number;
  pending: number;
  failed: number;
  warnCount: number;
  updatedAt: number;
  diskBytes?: number;
}

export interface ChapterStatus {
  contentDigest: string;
  chapterIndex: number;
  chapterUrl: string;
  chapterTitle: string;
  status: string;
  progress: number;
  totalSegments: number;
  completedSegments: number;
  packVersion: number;
  warnCount: number;
  errorMessage: string;
  updatedAt: number;
}

export interface ManifestSegment {
  segmentId: string;
  paragraphIndex: number;
  segmentIndex: number;
  isLastInParagraph: boolean;
  charOffsetInParagraph: number;
  charLength: number;
  text: string;
  ttsText: string;
  isDialogue: boolean;
  speaker: string;
  voiceId: string;
  voiceName: string;
  emotion: string;
  vocalTag: string;
  seed: number;
  audioFile: string;
  durationMs: number;
  pauseAfterMs: number;
  qualityFlag: string;
  qualityNote: string;
  cfgScale?: number | null;
}

export interface ChapterManifest {
  schemaVersion: number;
  packVersion: number;
  bookUrl: string;
  bookHash: string;
  chapterUrl: string;
  chapterIndex: number;
  chapterTitle: string;
  contentDigest: string;
  includesTitle: boolean;
  offsetEncoding: string;
  audioCodec: string;
  sampleRate: number;
  ttsProvider: string;
  directorMode: string;
  warnCount: number;
  segments: ManifestSegment[];
}

export interface CastEntry {
  name: string;
  gender: string;
  ageGroup: string;
  persona: string;
  voice_id: string;
  voiceName: string;
  lockedByUser: boolean;
  lineCount: number;
  lastSeenChapterIndex: number;
  aliases: string[];
  genderConfidence: string;
  genderVotes: Record<string, number>;
  personaTags: string[];
  timbreTags?: string[];
  castStabilized: boolean;
}

export interface CastSampleLineItem {
  segmentId: string;
  text: string;
  emotion: string;
}

export interface CastVoiceRecommendation {
  voice_id: string;
  name: string;
  score: number;
  reasons: string[];
  occupiedBy: string[];
  installed?: boolean;
  sampleUrl?: string;
  packName?: string;
  timbreTags?: string[];
  personaTags?: string[];
  genres?: string[];
  gender?: string;
  age?: string;
}

export interface CastRecommendationsResponse {
  bookHash: string;
  character: {
    name: string;
    gender: string;
    ageGroup: string;
    persona: string;
    personaTags: string[];
    timbreTags: string[];
    voice_id: string;
    voiceName: string;
    lockedByUser: boolean;
    isEphemeral: boolean;
    isNarrator: boolean;
  };
  sampleLines: CastSampleLineItem[];
  chapterUsedVoices: Record<string, string[]>;
  recommendations: CastVoiceRecommendation[];
}

export interface PersonaDesignBrief {
  suggestedName: string;
  voiceDescription: string;
  sampleText: string;
  gender: string;
  age: string;
  timbreTags: string[];
  personaTags: string[];
  genres: string[];
  rationale: string;
  usedLlm: boolean;
}

export interface DesignByPersonaRequest {
  contentDigest?: string;
  voiceDescription?: string;
  sampleText?: string;
  gender?: string;
  age?: string;
  count?: number;
  cfgScale?: number;
  suggestedName?: string;
  timbreTags?: string[];
  personaTags?: string[];
  genres?: string[];
}

export interface PersonaVoiceCandidate {
  previewId: string;
  seed: number;
  durationMs: number;
  cps: number;
  audioUrl: string;
}

export interface DesignByPersonaResponse {
  characterName: string;
  brief: PersonaDesignBrief;
  candidates: PersonaVoiceCandidate[];
}

export interface NarratorBinding {
  voice_id: string;
  voiceName: string;
  lockedByUser: boolean;
}

export interface BookCastPayload {
  bookHash: string;
  bookUrl: string;
  cast: CastEntry[];
  pronunciationMap: Record<string, string>;
  narrator?: NarratorBinding | null;
}

export interface VoiceProfile {
  voice_id: string;
  name: string;
  description: string;
  voice_type: string;
  preview_url: string | null;
  gender: string;
  age: string;
  tags: string[];
  is_narrator: boolean;
  language?: string;
  category?: string;
  source?: string;
  favorite?: boolean;
  default_cfg?: number | null;
  sample_text?: string;
  has_sample?: boolean;
  timbre_tags?: string[];
  persona_tags?: string[];
  genres?: string[];
  base_cps?: number | null;
  pack_name?: string;
  archived?: boolean;
  registry_version?: string;
  registry_source?: string;
  breeze_sha256?: string;
  origin_type?: string;
}

export interface VoiceFacetItem {
  value: string;
  count: number;
}

export interface VoiceCatalogFacetsResponse {
  gender: VoiceFacetItem[];
  age: VoiceFacetItem[];
  genres: VoiceFacetItem[];
  timbre_tags: VoiceFacetItem[];
  persona_tags: VoiceFacetItem[];
  pack_name: VoiceFacetItem[];
}

export interface RegistryVoiceItem {
  voice_id: string;
  name: string;
  description: string;
  version?: string;
  registry_version?: string;
  gender?: string;
  age?: string;
  category?: string;
  language?: string;
  is_narrator?: boolean;
  tags?: string[];
  timbre_tags?: string[];
  persona_tags?: string[];
  genres?: string[];
  pack_name?: string;
  pack_ids?: string[];
  origin_type?: string;
  sample_text?: string;
  base_cps?: number | null;
  breeze_url?: string;
  breeze_sha256?: string;
  breeze_size_bytes?: number | null;
  sample_url?: string;
  sample_sha256?: string;
  registry_id?: string;
  registry_source?: string;
  source_url?: string;
  engine_compat?: string;
  compatible?: boolean;
  status?: string;
  conflict_custom?: boolean;
}

export interface RegistryPackItem {
  pack_id: string;
  name: string;
  description: string;
  count: number;
  registry_id?: string;
  registry_source?: string;
  source_url?: string;
  engine_compat?: string;
  compatible?: boolean;
}

export interface RegistrySourceError {
  url: string;
  error: string;
}

export interface RegistryVoicesResponse {
  voices: RegistryVoiceItem[];
  packs: RegistryPackItem[];
  facets: VoiceCatalogFacetsResponse;
  update_count: number;
  installed_count: number;
  total_count: number;
  compatible: boolean;
  engine_compat: string;
  source_errors: RegistrySourceError[];
  can_auto_restart: boolean;
  updated_at: string;
}

export interface RegistryInstallPayload {
  voiceIds?: string[];
  packId?: string;
  syncAll?: boolean;
  updatesOnly?: boolean;
  autoRestart?: boolean;
}

export interface ArchiveBatchPayload {
  voiceIds?: string[];
  archiveDefaultPresets?: boolean;
  archived: boolean;
}

export interface ArchiveBatchResponse {
  updated: string[];
  count: number;
  archived: boolean;
}

export interface DefaultVoicePreset {
  voiceId: string;
  name: string;
  gender: string;
  age: string;
  description: string;
  seed: number;
  sampleText: string;
  tags: string[];
  isNarrator: boolean;
  ready: boolean;
  existingVoiceId: string;
}

export interface DesktopTask {
  task_id: string;
  kind: string;
  status: string;
  created_at: number;
  updated_at: number;
  started_at: number | null;
  finished_at: number | null;
  progress: number;
  current: number;
  total: number;
  message: string;
  exclusive_inference: boolean;
  error: string | null;
  result: unknown;
}

export interface DesktopConfigValues {
  host?: string;
  port?: number;
  breeze_server_url?: string;
  studio_token_masked?: string;
  has_studio_token?: boolean;
  voices_dir?: string;
  voice_registry_urls?: string[];
  auto_download_registry_voices?: boolean;
  auto_restart_engine_on_voice_install?: boolean;
  registry_cache_ttl_sec?: number;
  registry_fallback_min_local_score?: number;
  registry_fallback_score_margin?: number;
  seed_wavs_dir?: string;
  ffmpeg_bin?: string;
  opus_bitrate?: string;
  mp3_bitrate?: string;
  default_dialogue_cfg?: number;
  default_design_cfg?: number;
  data_dir?: string;
  export_dir?: string;
  llm_base_url?: string;
  llm_api_key_masked?: string;
  has_llm_api_key?: boolean;
  llm_model?: string;
  llm_timeout_sec?: number;
  llm_max_retries?: number;
  max_segment_chars?: number;
  chapter_title_announce?: boolean;
  max_quality_retries?: number;
  tts_parallel_slots?: number;
  narration_cfg_gating?: boolean;
  filter_neutral_emotions?: boolean;
  opus_compression_level?: number;
  director_prefetch_chapters?: number;
  segment_flush_interval?: number;
  output_tempo?: number;
  pause_scale?: number;
  mild_dialogue_cfg?: number;
  enable_mild_emotions?: boolean;
  casting_funnel_threshold?: number;
  asr_check_mode?: string;
  asr_check_enabled?: boolean;
  asr_check_model?: string;
  asr_check_max_cer?: number;
  asr_check_device?: string;
  asr_check_compute_type?: string;
  tts_provider?: string;
  compat_tts_base_url?: string;
  compat_tts_api_key_masked?: string;
  has_compat_tts_api_key?: boolean;
  compat_tts_model?: string;
  compat_tts_format?: string;
  breeze_server_bin?: string;
  breeze_model_path?: string;
  breeze_ws_port?: number;
  auto_start_engine?: boolean;
  minimize_to_tray?: boolean;
  theme?: string;
  [key: string]: unknown;
}

export interface DesktopConfigResponse {
  config: DesktopConfigValues;
  configPath: string;
  workspaceDir: string;
  resolvedDataDir?: string;
  resolvedExportDir?: string;
}

export interface PairInfo {
  lanIps: string[];
  selectedIp: string;
  port: number;
  studioUrl: string;
  hasToken: boolean;
  token: string;
  qrSvg: string;
}

export interface MetricsActiveChapter {
  bookHash: string;
  contentDigest: string;
  chapterTitle: string;
  chapterIndex: number;
  status: string;
  completedSegments: number;
  totalSegments: number;
  startedAt: number;
}

export interface MetricsResponse {
  paused: boolean;
  user_paused?: boolean;
  system_held?: boolean;
  active_slots: number;
  max_slots: number;
  chars_per_sec: number;
  speed_x: number;
  rtf: number;
  eta_sec: number | null;
  active_chapter: MetricsActiveChapter | null;
  queue: Record<string, number>;
  active_tasks: number;
}

export interface LogEntry {
  seq: number;
  ts: number;
  level: string;
  message: string;
}

export interface ParsedLocalChapter {
  chapterIndex: number;
  chapterUrl: string;
  chapterTitle: string;
  paragraphs: string[];
  charCount: number;
  contentDigest: string;
  includesTitle: boolean;
  existingStatus?: string | null;
}

export interface ParsedLocalBook {
  bookTitle: string;
  bookUrl: string;
  bookHash: string;
  format: string;
  encoding: string;
  totalChapters: number;
  chapters: ParsedLocalChapter[];
}

export interface CastAuditItem {
  file: string;
  changes: string[];
}

export interface CastAuditResult {
  totalFiles: number;
  issuesCount?: number;
  changesCount?: number;
  cleaned?: boolean;
  items: CastAuditItem[];
}

// ---------------------------------------------------------------------------
// Request payloads
// ---------------------------------------------------------------------------

export interface ChapterSubmission {
  chapterUrl?: string;
  chapterIndex?: number;
  chapterTitle?: string;
  paragraphs?: string[];
  contentDigest?: string;
  includesTitle?: boolean | null;
}

export interface StudioJobSubmitRequest {
  bookUrl: string;
  bookTitle?: string;
  bookHash?: string;
  jobId?: string;
  chapters: ChapterSubmission[];
  stylePreset?: string;
  dramaMode?: string;
  narratorVoiceId?: string;
  narratorVoiceName?: string;
  pronunciationMap?: Record<string, string>;
  defaultVoices?: Record<string, string>;
  cast?: CastEntry[];
}

export interface SegmentRegenRequest {
  speaker?: string;
  voiceId?: string;
  emotion?: string;
  vocalTag?: string;
  ttsText?: string;
  seed?: number;
  cfgScale?: number | null;
  pauseAfterMs?: number | null;
}

export interface CastAliasMergeRequest {
  primaryName: string;
  aliasName: string;
}

export interface VoiceBakeRequest {
  voice_id?: string;
  name: string;
  description: string;
  sample_text: string;
  gender?: string;
  age?: string;
  cfg_scale?: number;
  seed?: number;
  save?: boolean;
  tags?: string[];
  is_narrator?: boolean;
}

export interface VoiceDesignRequest {
  voice_description: string;
  text?: string;
  guidance_scale?: number;
  seed?: number | null;
}

export interface VoiceSaveRequest {
  name: string;
  description?: string;
}

export interface VoiceSettings {
  speed?: number;
  guidance_scale?: number | null;
}

export interface TtsStreamRequest {
  text: string;
  model_id?: string;
  language_code?: string;
  instructions?: string;
  voice_settings?: VoiceSettings | null;
  seed?: number | null;
}

export interface ExportBookRequest {
  format?: "mp3" | "m4b";
  contentDigests?: string[];
  outputDir?: string;
  bitrate?: string;
  title?: string;
  author?: string;
  coverPath?: string;
  chapterGapMs?: number;
}

export interface BatchRegenRequest {
  segmentIds: string[];
  speaker?: string;
  voiceId?: string;
  emotion?: string;
  cfgScale?: number | null;
  pauseAfterMs?: number | null;
}

export interface CastRegenAllRequest {
  voiceId?: string;
  contentDigests?: string[];
  scope?: "chapter" | "book";
  contentDigest?: string;
  lockCast?: boolean;
}

export interface CastLockRequest {
  locked: boolean;
  voiceId?: string;
  voiceName?: string;
  contentDigest?: string;
}

export interface CastLockResponse {
  status: string;
  character: {
    name: string;
    voice_id: string;
    voiceName: string;
    lockedByUser: boolean;
    isNarrator: boolean;
    isEphemeral: boolean;
  };
}

export interface BakeDefaultVoicesRequest {
  voiceIds?: string[];
  force?: boolean;
  overrides?: Record<
    string,
    {
      seed?: number;
      description?: string;
      sampleText?: string;
      cfgScale?: number;
    }
  >;
}

export interface CloneVoiceRequest {
  name: string;
  refText: string;
  voiceId?: string;
  description?: string;
  gender?: string;
  age?: string;
  tags?: string[];
  isNarrator?: boolean;
  wavPath?: string;
  language?: string;
  category?: string;
  defaultCfg?: number | null;
  inspectId?: string;
  startSec?: number;
  endSec?: number;
}

export interface PatchVoiceRequest {
  name?: string;
  description?: string;
  gender?: string;
  age?: string;
  language?: string;
  category?: string;
  tags?: string[];
  is_narrator?: boolean;
  favorite?: boolean;
  default_cfg?: number | null;
  sample_text?: string;
  timbre_tags?: string[];
  persona_tags?: string[];
  genres?: string[];
  base_cps?: number | null;
  pack_name?: string;
}

export interface SavePreviewVoiceRequest {
  previewId: string;
  name: string;
  description?: string;
  gender?: string;
  age?: string;
  language?: string;
  category?: string;
  tags?: string[];
  isNarrator?: boolean;
  defaultCfg?: number | null;
}

export interface AuditionBatchRequest {
  voiceIds: string[];
  text: string;
  instruction?: string;
  cfgScale?: number | null;
  seed?: number | null;
  applyTempo?: boolean;
}

export interface ImportEnqueueRequest {
  bookUrl: string;
  bookTitle?: string;
  bookHash?: string;
  chapters: ChapterSubmission[];
  skipReady?: boolean;
}

export interface ParseLocalBookRequest {
  filePath: string;
  chapterRegex?: string;
}

export interface LlmTestRequest {
  llm_base_url?: string;
  llm_model?: string;
  llm_api_key?: string;
  llm_timeout_sec?: number;
}

// ---------------------------------------------------------------------------
// Response types
// ---------------------------------------------------------------------------

export interface BookChaptersResponse {
  bookHash: string;
  bookUrl: string;
  total: number;
  ready: number;
  chapters: ChapterStatus[];
}

export interface QueueState {
  paused: boolean;
}

export interface RetryChapterResponse {
  bookHash: string;
  contentDigest: string;
  requeued: boolean;
  status: string;
}

export interface SegmentRegenResponse {
  bookHash: string;
  contentDigest: string;
  packVersion: number;
  warnCount: number;
  segment: ManifestSegment;
  segmentAudioUrl: string;
}

export interface UpdateSegmentTimingResponse {
  bookHash: string;
  contentDigest: string;
  packVersion: number;
  warnCount: number;
  segment: ManifestSegment;
  segmentAudioUrl: string;
}

export interface SegmentTakeItem {
  takeId: string;
  audioFile: string;
  durationMs: number;
  qualityFlag: string;
  qualityNote: string;
  seed: number;
  cfgScale: number | null;
  pauseAfterMs: number;
  createdAt: number;
}

export interface SegmentTakesResponse {
  segmentId: string;
  activeTakeId: string;
  takes: SegmentTakeItem[];
}

export interface JobSubmitResponse {
  jobId: string;
  bookHash: string;
  bookUrl: string;
  enqueued: number;
  total: number;
  status: string;
}

export interface VoiceBakeResult {
  voice_id: string;
  name: string;
  description: string;
  saved: boolean;
  preview_id: string;
  sample_rate: number;
  audio_base64: string;
}

export interface VoicesResponse {
  voices: VoiceProfile[];
}

export interface VoicePreviewResult {
  url: string;
  generatedId: string;
}

export interface VoiceSaveResult {
  voice_id: string;
  name: string;
  description: string;
}

export interface LogsResponse {
  entries: LogEntry[];
  next_seq: number;
}

export interface ClearLogsResult {
  cleared: boolean;
  channel: string;
}

export interface TasksResponse {
  tasks: DesktopTask[];
}

export interface SaveConfigResponse {
  saved: boolean;
  needs_engine_restart: boolean;
  needs_app_restart: boolean;
  config: DesktopConfigValues;
}

export interface LlmTestResult {
  ok: boolean;
  latencyMs: number;
  model: string;
  error?: string;
}

export interface ImportEnqueueResult {
  jobId: string;
  bookHash: string;
  bookUrl: string;
  enqueued: number;
  skippedReady: number;
  total: number;
}

export interface DeleteBookResult {
  deleted: boolean;
  bookHash: string;
  freedBytes: number;
}

export interface DeletePackResult {
  deleted: boolean;
  bookHash: string;
  contentDigest: string;
  freedBytes: number;
}

export interface DefaultVoicesResponse {
  total: number;
  readyCount: number;
  voices: DefaultVoicePreset[];
}

export interface CloneVoiceResult {
  saved: boolean;
  voice_id: string;
  name: string;
  needs_engine_restart: boolean;
  voice?: VoiceProfile;
}

export interface CloneInspectResponse {
  inspectId: string;
  originalDurationSec: number;
  trimmedDurationSec: number;
  sampleRate: number;
  channels: number;
  rmsDb: number;
  peakDb: number;
  clippingRatio: number;
  silenceRatio: number;
  verdict: "good" | "warn" | "bad";
  issues: string[];
  audioUrl: string;
}

export interface CloneTranscribeResponse {
  text: string;
  model: string;
}

export interface PlaygroundSynthesizeRequest {
  voiceId: string;
  text: string;
  instruction?: string;
  cfgScale?: number | null;
  seed?: number | null;
  format?: "opus" | "mp3" | "wav";
  applyTempo?: boolean;
}

export interface PlaygroundSynthesizeResponse {
  audioBase64: string;
  mimeType: string;
  durationMs: number;
  seed: number;
  cfgScale: number;
}

export interface PlaygroundDialogueLine {
  voiceId: string;
  speaker?: string;
  text: string;
  instruction?: string;
  cfgScale?: number | null;
  seed?: number | null;
  pauseAfterMs?: number;
}

export interface PlaygroundDialogueLineTiming {
  index: number;
  startMs: number;
  durationMs: number;
  pauseAfterMs: number;
}

export interface PlaygroundDialogueResponse {
  audioBase64: string;
  mimeType: string;
  totalDurationMs: number;
  lineTimings: PlaygroundDialogueLineTiming[];
}

export interface PatchVoiceResult {
  updated: boolean;
  voice: VoiceProfile;
}

export interface SavePreviewVoiceResult {
  saved: boolean;
  voice_id: string;
  name: string;
  needs_engine_restart: boolean;
  voice: VoiceProfile;
}

export interface AuditionBatchItem {
  voiceId: string;
  durationMs: number;
  audioBase64: string;
  mimeType: string;
}

export interface AuditionBatchResponse {
  items: AuditionBatchItem[];
}

export interface DeleteVoiceResult {
  deleted: boolean;
  voice_id: string;
  needs_engine_restart: boolean;
}

// ---------------------------------------------------------------------------
// pywebview bridge typings
// ---------------------------------------------------------------------------

export interface DesktopBridgeApi {
  get_desktop_secret(): Promise<string> | string;
  pick_file(
    title?: string,
    fileTypes?: string[],
  ): Promise<string | null> | string | null;
  pick_directory(title?: string): Promise<string | null> | string | null;
  open_in_explorer(path: string): Promise<boolean> | boolean;
  get_autostart(): Promise<boolean> | boolean;
  set_autostart(enabled: boolean): Promise<boolean> | boolean;
}

interface PywebviewWindow {
  api?: DesktopBridgeApi;
}

declare global {
  interface Window {
    pywebview?: PywebviewWindow;
  }
}

// ---------------------------------------------------------------------------
// Core request helpers
// ---------------------------------------------------------------------------

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

export const DESKTOP_SECRET_HEADER = "X-Desktop-Secret";
const DEV_SECRET_STORAGE_KEY = "__dev_desktop_secret";
const PYWEBVIEW_READY_TIMEOUT_MS = 1500;

let cachedDesktopSecret = "";
let desktopSecretPromise: Promise<string> | null = null;

// ``pywebviewready`` may fire after the first init timed out; re-read the
// bridge secret once it does so later requests carry a valid header.
if (typeof window !== "undefined") {
  window.addEventListener(
    "pywebviewready",
    () => {
      void readBridgeDesktopSecret().then((secret) => {
        if (secret) {
          cachedDesktopSecret = secret;
        }
      });
    },
    { once: true },
  );
}

/** The desktop secret currently cached in memory (empty outside pywebview). */
export function getDesktopSecret(): string {
  return cachedDesktopSecret;
}

function desktopSecretApi(): DesktopBridgeApi | undefined {
  const api = window.pywebview?.api;
  return api && typeof api.get_desktop_secret === "function" ? api : undefined;
}

function readDevDesktopSecret(): string {
  try {
    return (sessionStorage.getItem(DEV_SECRET_STORAGE_KEY) ?? "").trim();
  } catch {
    return "";
  }
}

function waitForPywebviewReady(timeoutMs: number): Promise<void> {
  return new Promise((resolve) => {
    let settled = false;
    const finish = (): void => {
      if (settled) {
        return;
      }
      settled = true;
      window.removeEventListener("pywebviewready", finish);
      window.clearTimeout(timer);
      resolve();
    };
    const timer = window.setTimeout(finish, timeoutMs);
    window.addEventListener("pywebviewready", finish, { once: true });
  });
}

async function readBridgeDesktopSecret(): Promise<string> {
  const api = desktopSecretApi();
  if (!api) {
    return "";
  }
  try {
    const value = await api.get_desktop_secret();
    return typeof value === "string" ? value.trim() : "";
  } catch {
    return "";
  }
}

async function resolveDesktopSecret(): Promise<string> {
  let secret = await readBridgeDesktopSecret();
  if (!secret && !desktopSecretApi()) {
    await waitForPywebviewReady(PYWEBVIEW_READY_TIMEOUT_MS);
    secret = await readBridgeDesktopSecret();
  }
  if (!secret) {
    secret = readDevDesktopSecret();
  }
  if (secret) {
    cachedDesktopSecret = secret;
  }
  return cachedDesktopSecret;
}

/**
 * Resolve and cache the desktop shared secret.
 *
 * Inside pywebview the JS bridge answers immediately. In a plain browser the
 * call waits at most 1500 ms for ``pywebviewready`` and then falls back to
 * ``sessionStorage.__dev_desktop_secret`` so `npm run dev` keeps working.
 */
export function initDesktopSecret(): Promise<string> {
  if (!desktopSecretPromise) {
    desktopSecretPromise = resolveDesktopSecret();
  }
  return desktopSecretPromise;
}

type QueryValue = string | number | boolean | null | undefined;

function queryString(params: Record<string, QueryValue>): string {
  const search = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null || value === "") {
      continue;
    }
    search.set(key, String(value));
  }
  const text = search.toString();
  return text ? `?${text}` : "";
}

const enc = encodeURIComponent;

function buildHeaders(options: RequestInit): Headers {
  const headers = new Headers(options.headers);
  if (cachedDesktopSecret) {
    headers.set(DESKTOP_SECRET_HEADER, cachedDesktopSecret);
  }
  if (typeof options.body === "string" && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  return headers;
}

async function toApiError(response: Response): Promise<ApiError> {
  let message = `HTTP ${response.status}${
    response.statusText ? ` ${response.statusText}` : ""
  }`;
  try {
    const payload: unknown = await response.json();
    if (payload && typeof payload === "object" && "detail" in payload) {
      const detail = (payload as { detail?: unknown }).detail;
      if (typeof detail === "string" && detail.trim()) {
        message = detail.trim();
      } else if (detail !== undefined) {
        message = JSON.stringify(detail);
      }
    }
  } catch {
    // Non-JSON error bodies keep the HTTP status message.
  }
  return new ApiError(response.status, message);
}

async function requestWithSecret(
  url: string,
  options: RequestInit = {},
): Promise<Response> {
  if (!cachedDesktopSecret) {
    await initDesktopSecret();
  }
  const response = await fetch(url, {
    ...options,
    headers: buildHeaders(options),
  });
  if (!response.ok) {
    throw await toApiError(response);
  }
  return response;
}

/**
 * JSON request helper. Attaches the cached desktop secret, serialises string
 * bodies as JSON and turns FastAPI ``{"detail": ...}`` errors into ApiError.
 */
export async function apiJson<T>(
  url: string,
  options: RequestInit = {},
): Promise<T> {
  const response = await requestWithSecret(url, options);
  if (response.status === 204) {
    return undefined as T;
  }
  const text = await response.text();
  if (!text) {
    return undefined as T;
  }
  try {
    return JSON.parse(text) as T;
  } catch {
    throw new ApiError(response.status, `Invalid JSON response from ${url}`);
  }
}

/**
 * Fetch binary audio with the desktop secret and hand back a Blob object URL.
 *
 * Callers pass a cache-busted path (for example a segment path plus
 * ``?v=<packVersion>``); ``<audio>`` then reads the local Blob URL and never
 * issues an unauthenticated request of its own.
 */
export async function apiFetchBlobUrl(
  url: string,
  options: RequestInit = {},
): Promise<string> {
  const response = await requestWithSecret(url, options);
  const blob = await response.blob();
  return URL.createObjectURL(blob);
}

// ---------------------------------------------------------------------------
// pywebview bridge wrapper
// ---------------------------------------------------------------------------

type BridgeReturn<T> = Promise<T> | T;

async function callBridge<T>(
  method: keyof DesktopBridgeApi,
  ...args: unknown[]
): Promise<T | null> {
  const api = window.pywebview?.api;
  if (!api) {
    return null;
  }
  const fn = api[method] as unknown as
    | ((...values: unknown[]) => BridgeReturn<T>)
    | undefined;
  if (typeof fn !== "function") {
    return null;
  }
  try {
    return await fn(...args);
  } catch {
    return null;
  }
}

/** Safe wrappers around the pywebview bridge; never throw outside pywebview. */
export const bridge = {
  isAvailable(): boolean {
    return Boolean(window.pywebview?.api);
  },

  async getDesktopSecret(): Promise<string | null> {
    return callBridge<string>("get_desktop_secret");
  },

  async pickFile(
    title?: string,
    fileTypes?: string[],
  ): Promise<string | null> {
    const args =
      title === undefined
        ? []
        : fileTypes === undefined
          ? [title]
          : [title, fileTypes];
    return (await callBridge<string>("pick_file", ...args)) ?? null;
  },

  async pickDirectory(title?: string): Promise<string | null> {
    const args = title === undefined ? [] : [title];
    return (await callBridge<string>("pick_directory", ...args)) ?? null;
  },

  async openInExplorer(path: string): Promise<boolean> {
    return (await callBridge<boolean>("open_in_explorer", path)) ?? false;
  },

  async getAutostart(): Promise<boolean> {
    return (await callBridge<boolean>("get_autostart")) ?? false;
  },

  async setAutostart(enabled: boolean): Promise<boolean> {
    return (await callBridge<boolean>("set_autostart", enabled)) ?? false;
  },
};

// ---------------------------------------------------------------------------
// Typed API surface
// ---------------------------------------------------------------------------

export const api = {
  // -- PC-internal studio dashboard / queue / pack management -----------
  studio: {
    listBooks(): Promise<{ books: BookSummary[] }> {
      return apiJson<{ books: BookSummary[] }>("/api/studio/books");
    },

    pauseQueue(): Promise<QueueState> {
      return apiJson<QueueState>("/api/studio/queue/pause", {
        method: "POST",
      });
    },

    resumeQueue(): Promise<QueueState> {
      return apiJson<QueueState>("/api/studio/queue/resume", {
        method: "POST",
      });
    },

    retryChapter(
      bookHash: string,
      contentDigest: string,
    ): Promise<RetryChapterResponse> {
      return apiJson<RetryChapterResponse>(
        `/api/studio/books/${enc(bookHash)}/chapters/${enc(contentDigest)}/retry`,
        { method: "POST" },
      );
    },

    regenerateSegment(
      bookHash: string,
      contentDigest: string,
      segmentId: string,
      payload: SegmentRegenRequest,
    ): Promise<SegmentRegenResponse> {
      return apiJson<SegmentRegenResponse>(
        `/api/studio/packs/${enc(bookHash)}/${enc(
          contentDigest,
        )}/segments/${enc(segmentId)}/regen`,
        { method: "POST", body: JSON.stringify(payload) },
      );
    },

    getBookCast(bookHash: string): Promise<BookCastPayload> {
      return apiJson<BookCastPayload>(
        `/api/studio/books/${enc(bookHash)}/cast`,
      );
    },

    saveBookCast(
      bookHash: string,
      payload: BookCastPayload,
    ): Promise<BookCastPayload> {
      return apiJson<BookCastPayload>(
        `/api/studio/books/${enc(bookHash)}/cast`,
        { method: "PUT", body: JSON.stringify(payload) },
      );
    },

    updateBookCast(
      bookHash: string,
      payload: BookCastPayload,
    ): Promise<BookCastPayload> {
      return apiJson<BookCastPayload>(
        `/api/studio/books/${enc(bookHash)}/cast`,
        { method: "PUT", body: JSON.stringify(payload) },
      );
    },

    mergeCastAlias(
      bookHash: string,
      primaryName: string,
      aliasName: string,
    ): Promise<BookCastPayload> {
      const payload: CastAliasMergeRequest = { primaryName, aliasName };
      return apiJson<BookCastPayload>(
        `/api/studio/books/${enc(bookHash)}/cast/merge-alias`,
        { method: "POST", body: JSON.stringify(payload) },
      );
    },

    resetUnlockedCast(bookHash: string): Promise<BookCastPayload> {
      return apiJson<BookCastPayload>(
        `/api/studio/books/${enc(bookHash)}/cast/reset-unlocked`,
        { method: "POST" },
      );
    },

    getBookChapters(bookHash: string): Promise<BookChaptersResponse> {
      return apiJson<BookChaptersResponse>(
        `/api/studio/books/${enc(bookHash)}/chapters`,
      );
    },

    getManifest(
      bookHash: string,
      contentDigest: string,
    ): Promise<ChapterManifest> {
      return apiJson<ChapterManifest>(
        `/api/studio/packs/${enc(bookHash)}/${enc(contentDigest)}/manifest`,
      );
    },

    submitJob(payload: StudioJobSubmitRequest): Promise<JobSubmitResponse> {
      return apiJson<JobSubmitResponse>("/api/studio/jobs", {
        method: "POST",
        body: JSON.stringify(payload),
      });
    },

    bakeVoice(payload: VoiceBakeRequest): Promise<VoiceBakeResult> {
      return apiJson<VoiceBakeResult>("/api/studio/voices/bake", {
        method: "POST",
        body: JSON.stringify(payload),
      });
    },

    segmentUrl(
      bookHash: string,
      contentDigest: string,
      segmentId: string,
      packVersion?: number,
    ): string {
      const base = `/api/studio/packs/${enc(bookHash)}/${enc(
        contentDigest,
      )}/segments/${enc(segmentId)}.opus`;
      return `${base}${queryString({ v: packVersion })}`;
    },

    packZipUrl(
      bookHash: string,
      contentDigest: string,
      packVersion?: number,
    ): string {
      const base = `/api/studio/packs/${enc(bookHash)}/${enc(
        contentDigest,
      )}.zip`;
      return `${base}${queryString({ v: packVersion })}`;
    },

    silenceUrl(durationMs: number): string {
      return `/api/studio/silence/${enc(String(durationMs))}.opus`;
    },
  },

  // -- Public Sync Protocol v1 + deprecated realtime previews -----------
  v1: {
    listVoices(params?: {
      search?: string;
      voice_type?: string;
      page_size?: number;
      include_archived?: boolean;
    }): Promise<VoicesResponse> {
      return apiJson<VoicesResponse>(
        `/v1/voices${queryString({
          search: params?.search,
          voice_type: params?.voice_type,
          page_size: params?.page_size,
          include_archived: params?.include_archived,
        })}`,
      );
    },

    synthesizeStream(
      voiceId: string,
      payload: TtsStreamRequest,
      outputFormat?: string,
    ): Promise<string> {
      return apiFetchBlobUrl(
        `/v1/text-to-speech/${enc(voiceId)}/stream${queryString({
          output_format: outputFormat,
        })}`,
        { method: "POST", body: JSON.stringify(payload) },
      );
    },

    async designPreview(
      payload: VoiceDesignRequest,
    ): Promise<VoicePreviewResult> {
      const response = await requestWithSecret(
        "/v1/voice-previews/design/stream",
        { method: "POST", body: JSON.stringify(payload) },
      );
      const blob = await response.blob();
      return {
        url: URL.createObjectURL(blob),
        generatedId:
          response.headers.get("x-generated-voice-id") ??
          response.headers.get("generated-voice-id") ??
          "",
      };
    },

    savePreview(
      generatedId: string,
      payload: VoiceSaveRequest,
    ): Promise<VoiceSaveResult> {
      return apiJson<VoiceSaveResult>(
        `/v1/voice-previews/${enc(generatedId)}/save`,
        { method: "POST", body: JSON.stringify(payload) },
      );
    },
  },

  // -- Desktop management API (loopback + shared secret only) -----------
  desktop: {
    listTasks(limit = 50): Promise<TasksResponse> {
      return apiJson<TasksResponse>(
        `/api/desktop/tasks${queryString({ limit })}`,
      );
    },

    getTask(taskId: string): Promise<DesktopTask> {
      return apiJson<DesktopTask>(`/api/desktop/tasks/${enc(taskId)}`);
    },

    cancelTask(taskId: string): Promise<DesktopTask> {
      return apiJson<DesktopTask>(
        `/api/desktop/tasks/${enc(taskId)}/cancel`,
        { method: "POST" },
      );
    },

    engineStatus(): Promise<EngineStatus> {
      return apiJson<EngineStatus>("/api/desktop/engine/status");
    },

    engineAction(
      action: "start" | "stop" | "restart",
    ): Promise<EngineStatus> {
      return apiJson<EngineStatus>(`/api/desktop/engine/${enc(action)}`, {
        method: "POST",
      });
    },

    gracefulRestartEngine(): Promise<{
      scheduled: boolean;
      restarted: boolean;
      status: EngineStatus;
    }> {
      return apiJson<{
        scheduled: boolean;
        restarted: boolean;
        status: EngineStatus;
      }>("/api/desktop/engine/graceful-restart", { method: "POST" });
    },

    logs(
      channel = "studio",
      since = 0,
      limit = 500,
    ): Promise<LogsResponse> {
      return apiJson<LogsResponse>(
        `/api/desktop/logs${queryString({ channel, since, limit })}`,
      );
    },

    clearLogs(channel = "studio"): Promise<ClearLogsResult> {
      return apiJson<ClearLogsResult>(
        `/api/desktop/logs/clear${queryString({ channel })}`,
        { method: "POST" },
      );
    },

    metrics(): Promise<MetricsResponse> {
      return apiJson<MetricsResponse>("/api/desktop/metrics");
    },

    getConfig(): Promise<DesktopConfigResponse> {
      return apiJson<DesktopConfigResponse>("/api/desktop/config");
    },

    saveConfig(
      patch: Record<string, unknown>,
    ): Promise<SaveConfigResponse> {
      return apiJson<SaveConfigResponse>("/api/desktop/config", {
        method: "PUT",
        body: JSON.stringify(patch),
      });
    },

    testLlm(payload: LlmTestRequest = {}): Promise<LlmTestResult> {
      return apiJson<LlmTestResult>("/api/desktop/llm/test", {
        method: "POST",
        body: JSON.stringify(payload),
      });
    },

    pairInfo(ip?: string): Promise<PairInfo> {
      return apiJson<PairInfo>(
        `/api/desktop/pair-info${queryString({ ip })}`,
      );
    },

    parseLocalBook(payload: ParseLocalBookRequest): Promise<ParsedLocalBook> {
      return apiJson<ParsedLocalBook>("/api/desktop/books/parse-local", {
        method: "POST",
        body: JSON.stringify(payload),
      });
    },

    parseLocalBookFile(
      file: Blob,
      chapterRegex?: string,
    ): Promise<ParsedLocalBook> {
      const form = new FormData();
      form.append("file", file);
      if (chapterRegex) {
        form.append("chapterRegex", chapterRegex);
      }
      return apiJson<ParsedLocalBook>("/api/desktop/books/parse-local", {
        method: "POST",
        body: form,
      });
    },

    importEnqueue(
      payload: ImportEnqueueRequest,
    ): Promise<ImportEnqueueResult> {
      return apiJson<ImportEnqueueResult>(
        "/api/desktop/books/import-enqueue",
        { method: "POST", body: JSON.stringify(payload) },
      );
    },

    deleteBook(
      bookHash: string,
      deleteCast = false,
    ): Promise<DeleteBookResult> {
      return apiJson<DeleteBookResult>(
        `/api/desktop/books/${enc(bookHash)}${queryString({
          deleteCast: deleteCast || undefined,
        })}`,
        { method: "DELETE" },
      );
    },

    deletePack(
      bookHash: string,
      contentDigest: string,
    ): Promise<DeletePackResult> {
      return apiJson<DeletePackResult>(
        `/api/desktop/packs/${enc(bookHash)}/${enc(contentDigest)}`,
        { method: "DELETE" },
      );
    },

    exportBook(
      bookHash: string,
      payload: ExportBookRequest = {},
    ): Promise<DesktopTask> {
      return apiJson<DesktopTask>(
        `/api/desktop/books/${enc(bookHash)}/export`,
        { method: "POST", body: JSON.stringify(payload) },
      );
    },

    batchRegen(
      bookHash: string,
      contentDigest: string,
      payload: BatchRegenRequest,
    ): Promise<DesktopTask> {
      return apiJson<DesktopTask>(
        `/api/desktop/packs/${enc(bookHash)}/${enc(
          contentDigest,
        )}/batch-regen`,
        { method: "POST", body: JSON.stringify(payload) },
      );
    },

    updateSegmentTiming(
      bookHash: string,
      contentDigest: string,
      segmentId: string,
      pauseAfterMs: number,
    ): Promise<UpdateSegmentTimingResponse> {
      return apiJson<UpdateSegmentTimingResponse>(
        `/api/desktop/packs/${enc(bookHash)}/${enc(
          contentDigest,
        )}/segments/${enc(segmentId)}/timing`,
        {
          method: "PATCH",
          body: JSON.stringify({ pauseAfterMs }),
        },
      );
    },

    listSegmentTakes(
      bookHash: string,
      contentDigest: string,
      segmentId: string,
    ): Promise<SegmentTakesResponse> {
      return apiJson<SegmentTakesResponse>(
        `/api/desktop/packs/${enc(bookHash)}/${enc(
          contentDigest,
        )}/segments/${enc(segmentId)}/takes`,
      );
    },

    fetchSegmentTakeBlobUrl(
      bookHash: string,
      contentDigest: string,
      segmentId: string,
      takeId: string,
    ): Promise<string> {
      return apiFetchBlobUrl(
        `/api/desktop/packs/${enc(bookHash)}/${enc(
          contentDigest,
        )}/segments/${enc(segmentId)}/takes/${encodeURIComponent(
          takeId,
        )}.opus`,
      );
    },

    activateSegmentTake(
      bookHash: string,
      contentDigest: string,
      segmentId: string,
      takeId: string,
    ): Promise<SegmentRegenResponse> {
      return apiJson<SegmentRegenResponse>(
        `/api/desktop/packs/${enc(bookHash)}/${enc(
          contentDigest,
        )}/segments/${enc(segmentId)}/takes/${encodeURIComponent(
          takeId,
        )}/activate`,
        { method: "POST" },
      );
    },

    castSampleLine(
      bookHash: string,
      characterName: string,
    ): Promise<{ line: string; contentDigest: string | null }> {
      return apiJson<{ line: string; contentDigest: string | null }>(
        `/api/desktop/books/${enc(bookHash)}/cast/${enc(
          characterName,
        )}/sample-line`,
      );
    },

    castRecommendations(
      bookHash: string,
      characterName: string,
      params?: {
        contentDigest?: string;
        limit?: number;
        includeRegistry?: boolean;
      },
    ): Promise<CastRecommendationsResponse> {
      const query = queryString({
        content_digest: params?.contentDigest,
        limit: params?.limit,
        include_registry: params?.includeRegistry,
      });
      return apiJson<CastRecommendationsResponse>(
        `/api/desktop/books/${enc(bookHash)}/cast/${enc(
          characterName,
        )}/recommendations${query}`,
      );
    },

    analyzeCastPersona(
      bookHash: string,
      characterName: string,
      contentDigest?: string,
    ): Promise<PersonaDesignBrief> {
      return apiJson<PersonaDesignBrief>(
        `/api/desktop/books/${enc(bookHash)}/cast/${enc(
          characterName,
        )}/analyze-persona`,
        {
          method: "POST",
          body: JSON.stringify(contentDigest ? { contentDigest } : {}),
        },
      );
    },

    designCastByPersona(
      bookHash: string,
      characterName: string,
      payload: DesignByPersonaRequest = {},
    ): Promise<DesignByPersonaResponse> {
      return apiJson<DesignByPersonaResponse>(
        `/api/desktop/books/${enc(bookHash)}/cast/${enc(
          characterName,
        )}/design-by-persona`,
        { method: "POST", body: JSON.stringify(payload) },
      );
    },

    regenCast(
      bookHash: string,
      characterName: string,
      payload: CastRegenAllRequest = {},
    ): Promise<DesktopTask> {
      return apiJson<DesktopTask>(
        `/api/desktop/books/${enc(bookHash)}/cast/${enc(
          characterName,
        )}/regen-all`,
        { method: "POST", body: JSON.stringify(payload) },
      );
    },

    setCastLock(
      bookHash: string,
      characterName: string,
      body: CastLockRequest,
    ): Promise<CastLockResponse> {
      return apiJson<CastLockResponse>(
        `/api/desktop/books/${encodeURIComponent(bookHash)}/cast/${encodeURIComponent(
          characterName,
        )}/lock`,
        { method: "PATCH", body: JSON.stringify(body) },
      );
    },

    auditCasts(): Promise<CastAuditResult> {
      return apiJson<CastAuditResult>("/api/desktop/casts/audit");
    },

    cleanCasts(): Promise<CastAuditResult> {
      return apiJson<CastAuditResult>("/api/desktop/casts/clean", {
        method: "POST",
      });
    },

    defaultVoices(): Promise<DefaultVoicesResponse> {
      return apiJson<DefaultVoicesResponse>("/api/desktop/voices/defaults");
    },

    voiceFacets(
      include_archived = false,
    ): Promise<VoiceCatalogFacetsResponse> {
      return apiJson<VoiceCatalogFacetsResponse>(
        `/api/desktop/voices/facets${queryString({
          include_archived: include_archived || undefined,
        })}`,
      );
    },

    getRegistryVoices(params?: {
      refresh?: boolean;
      pack_id?: string;
      status?: string;
      gender?: string;
      age?: string;
      genre?: string;
      timbre?: string;
      persona?: string;
      search?: string;
    }): Promise<RegistryVoicesResponse> {
      return apiJson<RegistryVoicesResponse>(
        `/api/desktop/registry/voices${queryString({
          refresh: params?.refresh,
          pack_id: params?.pack_id,
          status: params?.status,
          gender: params?.gender,
          age: params?.age,
          genre: params?.genre,
          timbre: params?.timbre,
          persona: params?.persona,
          search: params?.search,
        })}`,
      );
    },

    registryVoiceSampleUrl(voiceId: string): string {
      return `/api/desktop/registry/voices/${encodeURIComponent(
        voiceId,
      )}/sample`;
    },

    installRegistryVoices(
      payload: RegistryInstallPayload,
    ): Promise<DesktopTask> {
      return apiJson<DesktopTask>("/api/desktop/registry/install", {
        method: "POST",
        body: JSON.stringify(payload),
      });
    },

    archiveVoicesBatch(
      payload: ArchiveBatchPayload,
    ): Promise<ArchiveBatchResponse> {
      return apiJson<ArchiveBatchResponse>(
        "/api/desktop/voices/archive-batch",
        { method: "POST", body: JSON.stringify(payload) },
      );
    },

    bakeDefaultVoices(
      payload: BakeDefaultVoicesRequest = {},
    ): Promise<DesktopTask> {
      return apiJson<DesktopTask>("/api/desktop/voices/defaults/bake", {
        method: "POST",
        body: JSON.stringify(payload),
      });
    },

    importVoicePack(payload: {
      file?: Blob;
      packPath?: string;
      force?: boolean;
    }): Promise<DesktopTask> {
      if (payload.file) {
        const form = new FormData();
        form.append("file", payload.file);
        if (payload.force !== undefined) {
          form.append("force", String(payload.force));
        }
        return apiJson<DesktopTask>("/api/desktop/voices/import-pack", {
          method: "POST",
          body: form,
        });
      }
      return apiJson<DesktopTask>("/api/desktop/voices/import-pack", {
        method: "POST",
        body: JSON.stringify({
          packPath: payload.packPath,
          force: payload.force,
        }),
      });
    },

    cloneVoice(
      payload: CloneVoiceRequest | FormData,
    ): Promise<CloneVoiceResult> {
      return apiJson<CloneVoiceResult>("/api/desktop/voices/clone", {
        method: "POST",
        body:
          payload instanceof FormData ? payload : JSON.stringify(payload),
      });
    },

    inspectCloneAudio(
      payload:
        | FormData
        | { filePath: string; startSec?: number; endSec?: number },
    ): Promise<CloneInspectResponse> {
      return apiJson<CloneInspectResponse>(
        "/api/desktop/voices/clone/inspect",
        {
          method: "POST",
          body:
            payload instanceof FormData ? payload : JSON.stringify(payload),
        },
      );
    },

    fetchInspectWavBlobUrl(inspectId: string): Promise<string> {
      return apiFetchBlobUrl(
        "/api/desktop/voices/clone/inspect/" +
          encodeURIComponent(inspectId) +
          ".wav",
      );
    },

    transcribeCloneInspect(
      inspectId: string,
    ): Promise<CloneTranscribeResponse> {
      return apiJson<CloneTranscribeResponse>(
        "/api/desktop/voices/clone/transcribe",
        { method: "POST", body: JSON.stringify({ inspectId }) },
      );
    },

    patchVoice(
      voiceId: string,
      payload: PatchVoiceRequest,
    ): Promise<PatchVoiceResult> {
      return apiJson<PatchVoiceResult>(
        `/api/desktop/voices/${enc(voiceId)}`,
        { method: "PATCH", body: JSON.stringify(payload) },
      );
    },

    voiceSampleUrl(voiceId: string, refresh = false): string {
      const base = `/api/desktop/voices/${enc(voiceId)}/sample`;
      return `${base}${refresh ? "?refresh=true" : ""}`;
    },

    fetchVoiceSampleBlobUrl(
      voiceId: string,
      refresh = false,
    ): Promise<string> {
      return apiFetchBlobUrl(api.desktop.voiceSampleUrl(voiceId, refresh));
    },

    savePreviewVoice(
      payload: SavePreviewVoiceRequest,
    ): Promise<SavePreviewVoiceResult> {
      return apiJson<SavePreviewVoiceResult>(
        "/api/desktop/voices/save-preview",
        { method: "POST", body: JSON.stringify(payload) },
      );
    },

    previewAudioUrl(previewId: string): string {
      return `/api/desktop/voices/previews/${encodeURIComponent(
        previewId,
      )}/audio`;
    },

    fetchPreviewAudioBlobUrl(previewId: string): Promise<string> {
      return apiFetchBlobUrl(api.desktop.previewAudioUrl(previewId));
    },

    auditionBatch(
      payload: AuditionBatchRequest,
    ): Promise<AuditionBatchResponse> {
      return apiJson<AuditionBatchResponse>(
        "/api/desktop/voices/audition-batch",
        { method: "POST", body: JSON.stringify(payload) },
      );
    },

    playgroundSynthesize(
      payload: PlaygroundSynthesizeRequest,
    ): Promise<PlaygroundSynthesizeResponse> {
      return apiJson<PlaygroundSynthesizeResponse>(
        "/api/desktop/playground/synthesize",
        { method: "POST", body: JSON.stringify(payload) },
      );
    },

    playgroundDialogue(payload: {
      lines: PlaygroundDialogueLine[];
      format?: "opus" | "mp3" | "wav";
    }): Promise<PlaygroundDialogueResponse> {
      return apiJson<PlaygroundDialogueResponse>(
        "/api/desktop/playground/dialogue",
        { method: "POST", body: JSON.stringify(payload) },
      );
    },

    deleteVoice(voiceId: string): Promise<DeleteVoiceResult> {
      return apiJson<DeleteVoiceResult>(
        `/api/desktop/voices/${enc(voiceId)}`,
        { method: "DELETE" },
      );
    },
  },
};

export default api;
