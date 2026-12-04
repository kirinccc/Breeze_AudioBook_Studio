export interface AudioPlayCallbacks {
  onPlay?: () => void;
  onPause?: () => void;
  onEnded?: () => void;
  onTimeUpdate?: (currentTime: number, duration: number) => void;
  onError?: (reason: string) => void;
}

interface ActivePlayback {
  ownerId: string;
  url: string;
  audio: HTMLAudioElement;
  callbacks: AudioPlayCallbacks;
  detach: () => void;
}

interface WebAudioWindow extends Window {
  AudioContext?: typeof AudioContext;
  webkitAudioContext?: typeof AudioContext;
}

const PEAK_CACHE_LIMIT = 128;
const DEFAULT_PEAK_BARS = 48;
const DECODE_CONCURRENCY = 2;
const peakCache = new Map<string, number[]>();
const inFlightPeaks = new Map<string, Promise<number[]>>();

let sharedDecodeContext: AudioContext | null = null;
let activeDecodes = 0;
const decodeWaiters: (() => void)[] = [];

let active: ActivePlayback | null = null;

function normalizeRate(rate: number | undefined): number {
  return typeof rate === "number" && Number.isFinite(rate) && rate > 0
    ? rate
    : 1;
}

function errorText(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** Drop the current element and optionally notify its owner that it paused. */
function releaseActive(notifyPause: boolean): void {
  const current = active;
  if (!current) {
    return;
  }
  active = null;
  const wasPlaying = !current.audio.paused;
  current.detach();
  try {
    current.audio.pause();
  } catch {
    // A detached element can already be unusable.
  }
  try {
    current.audio.removeAttribute("src");
    current.audio.load();
  } catch {
    // Releasing the media source is best effort.
  }
  if (notifyPause && wasPlaying) {
    current.callbacks.onPause?.();
  }
}

function buildPlayback(
  ownerId: string,
  url: string,
  rate: number,
  callbacks: AudioPlayCallbacks,
): ActivePlayback {
  const audio = document.createElement("audio");
  audio.preload = "auto";
  audio.src = url;
  audio.playbackRate = rate;

  const record: ActivePlayback = {
    ownerId,
    url,
    audio,
    callbacks,
    detach: () => undefined,
  };

  const onPlay = (): void => {
    if (active === record) {
      record.callbacks.onPlay?.();
    }
  };
  const onPause = (): void => {
    if (active === record) {
      record.callbacks.onPause?.();
    }
  };
  const onEnded = (): void => {
    if (active === record) {
      record.callbacks.onEnded?.();
    }
  };
  const onTimeUpdate = (): void => {
    if (active !== record) {
      return;
    }
    const duration = Number.isFinite(audio.duration) ? audio.duration : 0;
    record.callbacks.onTimeUpdate?.(audio.currentTime, duration);
  };
  const onError = (): void => {
    if (active === record) {
      record.callbacks.onError?.(audio.error?.message || "音频播放失败");
    }
  };

  const listeners: [string, () => void][] = [
    ["play", onPlay],
    ["pause", onPause],
    ["ended", onEnded],
    ["timeupdate", onTimeUpdate],
    ["error", onError],
  ];
  for (const [event, listener] of listeners) {
    audio.addEventListener(event, listener);
  }

  record.detach = () => {
    for (const [event, listener] of listeners) {
      audio.removeEventListener(event, listener);
    }
  };

  return record;
}

function startPlayback(record: ActivePlayback): Promise<void> {
  try {
    const result = record.audio.play() as Promise<void> | undefined;
    if (!result || typeof result.then !== "function") {
      return Promise.resolve();
    }
    return result.then(
      () => undefined,
      (error: unknown) => {
        if (active === record) {
          record.callbacks.onError?.(errorText(error));
        }
      },
    );
  } catch (error) {
    record.callbacks.onError?.(errorText(error));
    return Promise.resolve();
  }
}

/**
 * Play one URL globally, stopping whichever owner was active before it.
 * Repeating a call for the same owner and URL resumes from its current time.
 */
export function playExclusive(
  ownerId: string,
  url: string,
  rate = 1,
  cb: AudioPlayCallbacks = {},
): Promise<void> {
  if (typeof document === "undefined") {
    cb.onError?.("当前环境不支持音频播放");
    return Promise.resolve();
  }
  if (!url) {
    cb.onError?.("音频地址为空");
    return Promise.resolve();
  }

  const normalizedRate = normalizeRate(rate);
  const current = active;
  if (current && current.ownerId === ownerId && current.url === url) {
    current.callbacks = cb;
    current.audio.playbackRate = normalizedRate;
    if (current.audio.ended) {
      current.audio.currentTime = 0;
    }
    if (!current.audio.paused) {
      return Promise.resolve();
    }
    return startPlayback(current);
  }

  releaseActive(true);
  const record = buildPlayback(ownerId, url, normalizedRate, cb);
  active = record;
  return startPlayback(record);
}

export function pauseOwner(ownerId: string): void {
  if (!active || active.ownerId !== ownerId) {
    return;
  }
  try {
    active.audio.pause();
  } catch {
    // Pausing an unloaded element is harmless.
  }
}

export function seekOwner(ownerId: string, seconds: number): void {
  if (!active || active.ownerId !== ownerId) {
    return;
  }
  const audio = active.audio;
  const safeSeconds =
    Number.isFinite(seconds) && seconds > 0 ? seconds : 0;
  const duration = Number.isFinite(audio.duration) ? audio.duration : 0;
  try {
    audio.currentTime =
      duration > 0 ? Math.min(duration, safeSeconds) : safeSeconds;
  } catch {
    // Seeking before metadata is available can fail; ignore it.
  }
}

export function setOwnerRate(ownerId: string, rate: number): void {
  if (!active || active.ownerId !== ownerId) {
    return;
  }
  if (!Number.isFinite(rate) || rate <= 0) {
    return;
  }
  active.audio.playbackRate = rate;
}

export function stopAll(): void {
  releaseActive(true);
}

export function getActiveOwner(): string | null {
  return active?.ownerId ?? null;
}

function clampPeak(value: number): number {
  if (!Number.isFinite(value)) {
    return 0.08;
  }
  return Math.min(1, Math.max(0.08, value));
}

/** Smooth, deterministic fallback used when decoding is unavailable. */
function fallbackPeaks(bars: number): number[] {
  return Array.from({ length: bars }, (_, index) =>
    clampPeak(
      0.46 +
        Math.sin(index * 0.55 + 0.8) * 0.22 +
        Math.sin(index * 0.21 + 2.1) * 0.1,
    ),
  );
}

function readCachedPeaks(cacheKey: string): number[] | null {
  const cached = peakCache.get(cacheKey);
  if (!cached) {
    return null;
  }
  peakCache.delete(cacheKey);
  peakCache.set(cacheKey, cached);
  return cached.slice();
}

function writeCachedPeaks(cacheKey: string, peaks: number[]): number[] {
  peakCache.delete(cacheKey);
  peakCache.set(cacheKey, peaks);
  while (peakCache.size > PEAK_CACHE_LIMIT) {
    const oldest = peakCache.keys().next().value;
    if (oldest === undefined) {
      break;
    }
    peakCache.delete(oldest);
  }
  return peaks.slice();
}

function computePeaks(audioBuffer: AudioBuffer, bars: number): number[] {
  const channelCount = Math.max(1, audioBuffer.numberOfChannels);
  const length = audioBuffer.length;
  const channels: Float32Array[] = [];
  for (let channel = 0; channel < channelCount; channel += 1) {
    channels.push(audioBuffer.getChannelData(channel));
  }

  const values: number[] = [];
  let loudest = 0;
  for (let bar = 0; bar < bars; bar += 1) {
    const start = Math.floor((bar * length) / bars);
    const end = Math.max(start + 1, Math.floor(((bar + 1) * length) / bars));
    let squareSum = 0;
    let sampleCount = 0;
    for (let index = start; index < end && index < length; index += 1) {
      let sample = 0;
      for (const data of channels) {
        sample += data[index] ?? 0;
      }
      sample /= channelCount;
      squareSum += sample * sample;
      sampleCount += 1;
    }
    const rms = sampleCount > 0 ? Math.sqrt(squareSum / sampleCount) : 0;
    values.push(rms);
    if (rms > loudest) {
      loudest = rms;
    }
  }

  if (loudest <= 0) {
    return values.map(() => 0.08);
  }
  return values.map((value) => clampPeak(value / loudest));
}

function acquireDecodeSlot(): Promise<void> {
  if (activeDecodes < DECODE_CONCURRENCY) {
    activeDecodes += 1;
    return Promise.resolve();
  }
  return new Promise<void>((resolve) => {
    decodeWaiters.push(resolve);
  });
}

function releaseDecodeSlot(): void {
  const next = decodeWaiters.shift();
  if (next) {
    // Hand the released slot straight to the next waiter.
    next();
    return;
  }
  activeDecodes = Math.max(0, activeDecodes - 1);
}

async function decodePeaks(audioUrl: string, bars: number): Promise<number[]> {
  await acquireDecodeSlot();
  try {
    const response = await fetch(audioUrl);
    if (!response.ok) {
      throw new Error(`HTTP ${response.status}`);
    }
    const buffer = await response.arrayBuffer();

    const audioWindow = window as WebAudioWindow;
    const ContextCtor =
      audioWindow.AudioContext || audioWindow.webkitAudioContext;
    if (!ContextCtor) {
      throw new Error("当前环境不支持 Web Audio");
    }

    // One context is reused for every decode; only a context that the platform
    // closed behind our back is recreated. It is never closed by us.
    if (!sharedDecodeContext || sharedDecodeContext.state === "closed") {
      sharedDecodeContext = new ContextCtor();
    }
    const audioBuffer = await sharedDecodeContext.decodeAudioData(buffer);
    return computePeaks(audioBuffer, bars);
  } finally {
    releaseDecodeSlot();
  }
}

/**
 * Decode an audio URL into `bars` normalised peaks, cached in a 128 entry LRU.
 * Unsupported environments and decode failures fall back to a smooth shape.
 * Fallback peaks are never cached: they would otherwise mask a transient
 * failure for the lifetime of the cache entry.
 */
export async function extractWaveformPeaks(
  cacheKey: string,
  audioUrl: string,
  bars = DEFAULT_PEAK_BARS,
): Promise<number[]> {
  const barCount = Number.isFinite(bars)
    ? Math.min(512, Math.max(1, Math.floor(bars)))
    : DEFAULT_PEAK_BARS;

  const cached = readCachedPeaks(cacheKey);
  if (cached) {
    return cached;
  }

  if (
    !audioUrl ||
    typeof fetch !== "function" ||
    typeof window === "undefined"
  ) {
    return fallbackPeaks(barCount);
  }

  let pending = inFlightPeaks.get(cacheKey);
  if (!pending) {
    pending = (async (): Promise<number[]> => {
      try {
        return await decodePeaks(audioUrl, barCount);
      } finally {
        inFlightPeaks.delete(cacheKey);
      }
    })();
    inFlightPeaks.set(cacheKey, pending);
  }

  try {
    const peaks = await pending;
    if (peaks.length === barCount) {
      return writeCachedPeaks(cacheKey, peaks);
    }
  } catch {
    // Decode failures fall through to the deterministic fallback below.
  }
  return fallbackPeaks(barCount);
}
