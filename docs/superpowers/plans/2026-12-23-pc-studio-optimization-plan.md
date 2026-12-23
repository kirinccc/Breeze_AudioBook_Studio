# InkPaper Studio（PC 有声书合成端）全面优化 AI 可执行实施计划书

> **For agentic workers:** REQUIRED SUB-SKILL: Use `superpowers:subagent-driven-development` (recommended) or `superpowers:executing-plans` to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 系统性根治 InkPaper Studio PC 合成端全部 8 项 P0 阻断缺陷、31 项 P1 高危链路/状态缺陷、前端设计令牌与暗色视觉割裂，并完成巨型 SFC 拆分、前端 `Vitest` 自动化测试基线与 Windows 随包内置 FFmpeg（方案 A）冷启动加固。

**Architecture:** 先用跨模块底座改造打通状态与并发边界——前端在 `appStore` 建立单调 Revision 同步机制与判别式 `DesktopBridge` 契约，后端建立章级 `asyncio.Lock`、完整槽位临界区、受控引擎边界（`managed`/`external`/`remote`）与 FFmpeg 随包内置探测；随后沿八大端到端业务链路依次打通精修台、卡司换声、音色工坊/克隆、导入导出与设置页；最后统一设计系统 2.0、无障碍/大列表性能，并拆解 4 个巨型 Vue 单文件与补建前端测试门禁。

**Tech Stack:** Vue 3.5 (`<script setup lang="ts">`)、TypeScript 5.7、Tailwind CSS 3.4、Vite 6、Lucide Vue、Vitest + `@vue/test-utils` + `happy-dom`；Python 3.11+（当前 `.venv` 为 3.14）、FastAPI、Pydantic v2、SQLite WAL、httpx、PyInstaller、pywebview、FFmpeg。

**Spec & Baseline:**
- 体检报告与技术规格：对话产物 `pc_studio_audit_and_optimization_plan.md` & `pc_studio_optimization_implementation_spec.md`
- Git 基线提交：`main` @ `c54158f`（已同步至 `origin/main`）
- 执行策略：**Batch A（Task 1–11：Wave 1 + Wave 2）连续打通** → 全量回归验收 → **Batch B（Task 12–16：Wave 3 + Wave 4）视觉/性能/架构与测试基线**

---

## Global Constraints

- **Windows 命令防挂死红线（`AGENTS.md`）**：在 Windows 运行 `pytest` 或 `packaging\build_win.ps1` 必须使用**沙箱外模式**并显式设置 `NotificationTimeoutSeconds`（单测 60–90s，打包 180s），严禁先在沙箱内试跑导致 `asyncio` `socketpair` 挂死。
- **Android 双向兼容红线**：保持 Sync Protocol v1 全部路由（`GET /health`、`POST /api/studio/jobs`、`GET /api/studio/packs/{book_hash}/{content_digest}.zip`、`GET /api/studio/silence/{duration_ms}.opus`、`GET/PUT /api/studio/books/{book_hash}/cast`）、`book_{hash}.json` 字段默认值兼容、`splitter.py`/`director.py` UTF-16 高亮偏移契约不变。
- **推理与显存红线**：RTX 4060 Laptop 8 GB VRAM 下，无情绪且无气口标签句保持 `cfg_scale = 1.0`；`faster_whisper` 锁定 `device="cpu", compute_type="int8"` 且默认 `asr_check_mode: "off"`。
- **FFmpeg 打包决策（方案 A 已拍板）**：Windows 打包版随包内置唯一一份 `ffmpeg.exe` 至 `_internal/bin/ffmpeg.exe`；`resolve_ffmpeg_bin()` 优先按 `config.ffmpeg_bin` → `_MEIPASS/bin/ffmpeg.exe` / `<exe_dir>/bin/ffmpeg.exe` / `<exe_dir>/ffmpeg.exe` / `<workspace>/bin/ffmpeg.exe` → `PATH` → `imageio_ffmpeg` 顺序探测。
- **密钥与日志红线**：严禁修改、打印或提交 `config.yaml` 中的真实密钥；任何配置热更新不得清空 `BreezeServerSupervisor._extra_secrets` 中的 `desktop_secret`。
- **代码风格与验证红线**：每完成一个 Task 必须运行对应后端 `pytest` 子集和/或 `npm --prefix frontend run typecheck` + `npm --prefix frontend run build`（Task 16 后加跑 `npm --prefix frontend run test` 与 `lint:tokens`），绿灯后再原子提交。

## Review Focus

以下 7 类真实使用中最易漏测的高危场景，已显式锚定至对应 Task 的测试步骤：
1. **归档旧音色后老书续合**（Task 3）：已锁定 `voc_*` 的角色与旁白在 `voc_*` 归档后合成新章，不得被 `director._resolve_all` / `_resolve_narrator` 拆锁重配。
2. **复用外部 `breeze-server` 时触发音色变更与重启**（Task 6）：`state == "external"` 时点击停止/重启/等本句完成，不得报假成功、不得永久卡死在“已预约”。
3. **暂停队列后立即删除活跃章节/整本书**（Task 11）：Worker 挂起在暂停态且 `active_slots == 0` 时删除活跃章，必须干净中止并删除，不得 409 死锁。
4. **单句精修与停顿/Take 切换并发冲突 + `AudioBar` 波形保留**（Task 8 & Task 11）：保存停顿或重生成单句后，`AudioBar` 当前句波形不得变空白，且并发两句精修不得互相覆盖 `manifest.json`。
5. **精修台与卡司页跨 `<KeepAlive>` 编辑同本书**（Task 6 & Task 9）：精修页改角后切到卡司页不得用旧快照静默覆盖；未保存草稿遇外部变更必须提示冲突。
6. **多音字词典清空与中文输入法 IME 回车上屏**（Task 3 & Task 13）：删除最后一条多音字后刷新仍为空；`StudioSelect` 搜索框用拼音按 Enter 上屏不得误选第一项。
7. **长书导出中途取消与失败回滚**（Task 11）：导出已存在同名 `.m4b` 并在 FFmpeg 运行中途取消或报错时，进程在 1s 内终止且不得删除/破坏原有完好成品文件。

---

## Batch A：Wave 1 + Wave 2（连续打通：P0 止血 + 八大核心链路闭环）

---

### Task 1: 在线音色试听鉴权修复 & 音色库性别筛选修复（P0-1, P0-2）

**Files:**
- Modify: `frontend/src/api/client.ts:1870-1915`
- Modify: `frontend/src/views/VoiceWorkshopView.vue:415-490, 1580-1635`
- Modify: `frontend/src/components/studio/CastVoiceDrawer.vue:765-855`
- Test: `tests/test_voice_registry.py`（确认 `/api/desktop/registry/voices/{id}/sample` 鉴权头行为）

**Interfaces:**
- Consumes: `apiFetchBlobUrl(url: string, options?: RequestInit): Promise<string>` in `frontend/src/api/client.ts:1227`
- Produces: `api.desktop.fetchRegistryVoiceSampleBlobUrl(voiceId: string): Promise<string>` in `frontend/src/api/client.ts`

- [ ] **Step 1: 在 `frontend/src/api/client.ts` 新增带鉴权的在线样音 Blob 获取方法**

在 `api.desktop` 紧邻 `registryVoiceSampleUrl` 处新增：
```ts
fetchRegistryVoiceSampleBlobUrl(voiceId: string): Promise<string> {
  return apiFetchBlobUrl(this.registryVoiceSampleUrl(voiceId));
},
```
将 `registryVoiceSampleUrl` 注释标明仅供内部拼接路径，禁止直接赋值给 `<audio src>` 或裸 `fetch`。

- [ ] **Step 2: 修复 `VoiceWorkshopView.vue` 的在线试听与性别筛选大小写**

1. `VoiceWorkshopView.vue:418-423`（`filteredVoices`）与 `478-483`（`filteredRegistryVoices`）：
   将 `normalizeKey(voice.gender) !== genderFilter.value` 和 `normalizeKey(voice.gender) !== registryGender.value` 均改为：
   `normalizeKey(voice.gender) !== normalizeKey(genderFilter.value)` 与 `normalizeKey(voice.gender) !== normalizeKey(registryGender.value)`。
2. `VoiceWorkshopView.vue:1580-1625`（`toggleRegistrySample`）：
   - 改为 `const url = await api.desktop.fetchRegistryVoiceSampleBlobUrl(voiceId);`
   - 在 `await` 之后检查 `if (disposed || !isViewActive) { URL.revokeObjectURL(url); return; }`，仅成功后才赋值 `state.url = url`。
   - 增加 `catch (error)` 分支：`state.url = ""; state.peaks = []; pushToast(\`在线试听失败：${failureText(error)}\`, "err");`。
   - 在 `revokeSample` 处增加 `if (state.url.startsWith("blob:")) URL.revokeObjectURL(state.url);`。

- [ ] **Step 3: 修复 `CastVoiceDrawer.vue` 的在线试听（单条 & 批量推荐）**

1. `CastVoiceDrawer.vue:778-785`（`auditionVoice`）：
   当 `online === true` 时改为复用 `auditionUrls`（或新建 `registrySampleUrls`）缓存并调用 `await api.desktop.fetchRegistryVoiceSampleBlobUrl(voiceId)`；若请求返回时 `disposed || token !== playToken`，立即 `URL.revokeObjectURL(url)` 防止泄漏。
2. `CastVoiceDrawer.vue:825-845`（`auditionTopRecommendations`）：
   对 `onlineIds` 并发调用 `api.desktop.fetchRegistryVoiceSampleBlobUrl(voiceId)`（`Promise.allSettled`），仅将成功获得的 `blob:` URL 写入 `batchUrls`，失败项记录并在最后合并提示，清理 `batchUrls` 前统一 `revokeUrl`。

- [ ] **Step 4: 类型检查与构建验证**

Run: `npm --prefix frontend run typecheck && npm --prefix frontend run build`
Expected: `vue-tsc --noEmit` 退出码 0，`vite build` 成功产出 `frontend/dist`。

- [ ] **Step 5: Commit**

```bash
git add frontend/src/api/client.ts frontend/src/views/VoiceWorkshopView.vue frontend/src/components/studio/CastVoiceDrawer.vue
git commit -m "fix(voices): 修复在线广场与换声抽屉试听 403 及性别筛选大小写失效"
```

---

### Task 2: 声纹克隆桌面文件选择器、重启验证闭环、二次裁剪坐标与麦克风释放（P0-3, P0-4）

**Files:**
- Modify: `desktop/bridge.py:64-95`
- Modify: `frontend/src/components/studio/VoiceClonePanel.vue:120-160, 275-475, 545-735, 920-1231`
- Test: `tests/test_desktop_batch1.py`（新增 `bridge.pick_file` 过滤串格式校验与异常日志测试）

**Interfaces:**
- Consumes: `appStore.engineStatus`, `refreshEngineStatus()` in `frontend/src/stores/appStore.ts`; `api.desktop.gracefulRestartEngine()` in `frontend/src/api/client.ts`
- Produces: 修复后的 `VoiceClonePanel.vue`（保存后触发 `refreshEngineStatus()`，重启待生效态一键重启并试读）

- [ ] **Step 1: 写失败测试覆盖 `DesktopBridge.pick_file` 过滤器合法性**

在 `tests/test_desktop_batch1.py` 新增：
```python
def test_desktop_bridge_pick_file_passes_pywebview_filter_format(caplog):
    # 验证传入标准 "音视频文件 (*.wav;*.mp3)" 正确转发，
    # 且 create_file_dialog 抛异常时记录 warning 日志而非静默吞错
```

- [ ] **Step 2: 跑单测验证现状失败**

Run: `.venv\Scripts\python.exe -m pytest tests/test_desktop_batch1.py -k "pick_file" -v`
Expected: FAIL（`bridge.py` 未记录 warning 日志）。

- [ ] **Step 3: 修复 `desktop/bridge.py` 异常日志与 `VoiceClonePanel.vue` 全部克隆链路缺陷**

1. `desktop/bridge.py:72-92`：在 `pick_file` / `pick_directory` 的 `except Exception:` 中添加 `logger.warning("create_file_dialog failed", exc_info=True)`。
2. `VoiceClonePanel.vue:345-366`（`chooseLocalFile`）：
   将过滤器改为 `["音视频文件 (*.wav;*.mp3;*.m4a;*.flac;*.ogg;*.opus;*.aac;*.wma;*.amr;*.mp4;*.mov;*.mkv;*.webm;*.avi)", "所有文件 (*.*)"]`。
   并在新选文件前先暂存 `nextSource`，待 `runInspect` 失败时清理旧 `report`/`preview`，避免旧报告配新源。
3. `VoiceClonePanel.vue:280-284, 365-384, 976-995`（二次裁剪坐标与滑块钳位）：
   - 仅当加载新文件/新录音时重置 `startSec = 0; endSec = result.originalDurationSec`；
   - 执行 `applyCrop` 返回 `result` 后，保持 `startSec`/`endSec` 为当前已提交区间（不重置为 `0..trimmedDurationSec`）；
   - 监听 `startSec` / `endSec` 互相钳位，保证 `endSec - startSec >= 0.5`。
4. `VoiceClonePanel.vue:400-470, 719-726`（`onDeactivated` 麦克风释放与防后台上传）：
   - 维护 `isViewActive`（`onActivated`/`onDeactivated`）；
   - `getUserMedia` 返回后若 `disposed || !isViewActive`，立刻 `stream.getTracks().forEach(t => t.stop())` 返回；
   - `onDeactivated` 停止录音时置 `discardNextRecording = true`，`finishRecording` 遇 `disposed || !isViewActive || discardNextRecording` 直接丢弃不上传。
5. `VoiceClonePanel.vue:595-715, 1145-1226`（克隆后验证闭环 & `bad` 拦截 & 波形拖拽 & 诊断码翻译）：
   - `submitClone` 遇 `report.verdict === "bad"` 弹出 `<ConfirmModal danger />` 二次确认；
   - `submitClone` 成功后调用 `await refreshEngineStatus()`，若 `result.needs_engine_restart` 则置 `appStore.needsEngineRestart = true`；
   - `runVerify` 前检查 `Boolean(appStore.engineStatus?.needs_restart_for_voices) || appStore.needsEngineRestart`：
     - 若引擎为托管态（`appStore.engineStatus?.managed`）：按钮文案显示「重启引擎并试读验证」，点击先调 `api.desktop.gracefulRestartEngine()` 并轮询至 `state === "ready"` 后再调用 `playgroundSynthesize`；
     - 若引擎为外部/远端态：禁用直读按钮并给出内联提示「请先手动重启外部引擎，再点击试读验证」。
   - 初始化 `previewDuration = report.trimmedDurationSec`，`seekPreview` / `seekVerify` 在未播放时先拉起播放再 `seekOwner`；
   - 新增 `CLONE_ISSUE_LABELS: Record<string, string>` 将 `duration_below_3s`、`duration_below_5s`、`duration_above_20s`、`severe_clipping`、`mild_clipping`、`loudness_too_low`、`silence_ratio_high` 全部翻译为清晰中文建议，并将 `GOOD/WARN/BAD` 展示为 `优秀/建议优化/不建议克隆`。

- [ ] **Step 4: 验证测试与前端构建**

Run:
`.venv\Scripts\python.exe -m pytest tests/test_desktop_batch1.py -k "pick_file" -v`
`npm --prefix frontend run typecheck`
Expected: 全部 PASS，0 TS 错误。

- [ ] **Step 5: Commit**

```bash
git add desktop/bridge.py frontend/src/components/studio/VoiceClonePanel.vue tests/test_desktop_batch1.py
git commit -m "fix(clone): 修复桌面文件过滤器、克隆后重启试读闭环、二次裁剪坐标与录音资源释放"
```

---

### Task 3: 归档/远端锁定卡司保护 + 手动解锁与清空多音字词典（P0-5, P0-7）

**Files:**
- Modify: `app/pipeline/director.py:2145-2210, 2466-2515, 3006-3170`
- Modify: `app/pipeline/worker.py:1260-1435`
- Modify: `app/store/cast_store.py:215-290, 405-480`
- Modify: `app/main.py:1020-1055`
- Test: `tests/test_narrator_and_cast_lock.py`

**Interfaces:**
- Produces:
  - `ChapterDirector.direct_chapter(..., preserved_voices: Sequence[dict[str, Any]] = ())`
  - `CastStore.merge_cast(..., allow_unlock: bool = False)`
  - `PUT /api/studio/books/{book_hash}/cast` 支持 `pronunciationMap: {}` 清空落盘与 `lockedByUser: false` 手动解锁

- [ ] **Step 1: 在 `tests/test_narrator_and_cast_lock.py` 补充 4 个失败回归测试**

```python
def test_archived_voice_preserves_locked_cast_and_narrator_without_recasting(): ...
def test_archived_voice_is_never_auto_assigned_to_new_character(): ...
def test_put_book_cast_clears_last_pronunciation_entry(): ...
def test_put_book_cast_allows_explicit_unlock_while_director_merge_protects_lock(): ...
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv\Scripts\python.exe -m pytest tests/test_narrator_and_cast_lock.py -v`
Expected: 4 个新用例 FAIL。

- [ ] **Step 3: 实现 `director.py` / `worker.py` / `cast_store.py` / `main.py`**

1. `app/pipeline/director.py`：
   - `direct_chapter` 新增可选参数 `preserved_voices: Sequence[dict[str, Any]] = ()`（解析为 `preserved_infos: list[_VoiceInfo]`）。
   - `_resolve_narrator(..., preserved_voices: Sequence[_VoiceInfo] = ())`：当 `requested` 非空时依次查找 `_voice_by_id(voices, requested)` → `_voice_by_id(preserved_voices, requested)` → `_voice_by_id(remote_voices, requested)`，命中即保留该旁白声纹。
   - `_resolve_all(..., preserved_voices: Sequence[_VoiceInfo] = ())`：检验已锁定 `entry.lockedByUser` 时，只要 `entry.voice_id` 命中 `voices`、`preserved_voices` 或 `remote_voices` 之一，均保持锁定与原 `voice_id` 不拆锁；而自动 `_pick_voice` 仍只从 `voices`（非归档）与 `remote_voices` 中挑选。
2. `app/pipeline/worker.py:1265-1430`：
   - 将 `archived_local_voices = [v for v in all_local_voices if bool(v.get("archived"))]` 作为 `preserved_voices=archived_local_voices` 传入 `director.direct_chapter(...)`。
3. `app/store/cast_store.py:222-270`：
   - `_merge_pair` 和 `merge_cast` 新增 `allow_unlock: bool = False`（默认 `False` 兼容导演与 Android 自动同步）；当 `allow_unlock=True` 且 `current.lockedByUser and not incoming.lockedByUser` 时允许解锁并采用 `incoming.voice_id`/`voiceName`。
4. `app/main.py:1025-1045`（`put_book_cast`）：
   - `cast_store.merge_cast(book_hash, payload.cast, valid_voice_ids=valid_ids, allow_unlock=True)`；
   - 将 `if payload.pronunciationMap:` 改为 `if "pronunciationMap" in payload.model_fields_set:`。

- [ ] **Step 4: 运行测试验证全部通过**

Run: `.venv\Scripts\python.exe -m pytest tests/test_narrator_and_cast_lock.py tests/test_director_casting.py tests/test_sync_protocol_v1.py -v`
Expected: 全绿 PASS。

- [ ] **Step 5: Commit**

```bash
git add app/pipeline/director.py app/pipeline/worker.py app/store/cast_store.py app/main.py tests/test_narrator_and_cast_lock.py
git commit -m "fix(cast): 保护已归档与远端锁定卡司并支持手动解锁及清空多音字词典"
```

---

### Task 4: 主题保存修复、`desktop_secret` 日志脱敏保活 & Windows 随包内置 FFmpeg（方案 A）（P0-6, P0-8）

**Files:**
- Modify: `app/config.py:445-465`
- Modify: `desktop/supervisor.py:424-436`
- Modify: `app/desktop_api.py:1200-1265`
- Modify: `app/pipeline/audio_post.py:34-65`
- Modify: `packaging/inkstudio.spec:105-191`
- Modify: `packaging/build_win.ps1:90-146`
- Modify: `frontend/src/api/client.ts`（`DesktopConfigResponse` 新增 `ffmpegAvailable?: boolean; resolvedFfmpegBin?: string`）
- Modify: `frontend/src/views/SettingsView.vue`（展示当前探测到的 FFmpeg 路径）
- Test: `tests/test_desktop_batch1.py`, `tests/test_desktop_batch2.py`

**Interfaces:**
- Produces:
  - `app/config.py`: `_coerce("theme", ...)` 返回 `"light" | "dark" | "system"`
  - `BreezeServerSupervisor.update_config(config, extra_secrets: Sequence[str] | None = None)`
  - `resolve_ffmpeg_bin(configured: str = "", *, search_dirs: Sequence[Path] | None = None) -> str`
  - `GET /api/desktop/config` 新增 `ffmpegAvailable: bool`, `resolvedFfmpegBin: str`
  - PyInstaller 打包产出 `dist/InkPaperStudio/_internal/bin/ffmpeg.exe`

- [ ] **Step 1: 补充 4 个后端失败测试**

在 `tests/test_desktop_batch1.py` / `tests/test_desktop_batch2.py` 添加：
```python
def test_config_theme_accepts_light_dark_and_maps_legacy(): ...
def test_supervisor_update_config_preserves_desktop_secret_redaction(): ...
def test_resolve_ffmpeg_bin_probes_bundled_bin_dir_before_path(tmp_path, monkeypatch): ...
def test_get_desktop_config_reports_ffmpeg_availability(): ...
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv\Scripts\python.exe -m pytest tests/test_desktop_batch1.py tests/test_desktop_batch2.py -k "theme or redaction or ffmpeg" -v`
Expected: 新用例 FAIL。

- [ ] **Step 3: 实现后端配置、脱敏保活与 FFmpeg 方案 A 探测/打包**

1. `app/config.py:455-458`：
   ```python
   if key == "theme":
       theme = str(value or "").strip().lower()
       legacy = {"paper": "light", "ink-night": "dark"}
       theme = legacy.get(theme, theme)
       return theme if theme in {"light", "dark", "system"} else "system"
   ```
2. `desktop/supervisor.py:424-436`：
   ```python
   def update_config(
       self,
       config: StudioConfig,
       extra_secrets: Sequence[str] | None = None,
   ) -> None:
       with self._lock:
           self.config = config
           if extra_secrets is not None:
               self._extra_secrets = tuple(extra_secrets)
           if self.state == "stopped" and self.is_remote_mode():
               self.state = "remote"
           elif self.state == "remote" and not self.is_remote_mode():
               self.state = "stopped"
   ```
3. `app/pipeline/audio_post.py:34-65`（`resolve_ffmpeg_bin`）：
   查找顺序：
   1) 显式 `configured`（文件或 `shutil.which`）；
   2) 冻结态与目录邻近候选：
      - `Path(getattr(sys, "_MEIPASS", "")) / "bin" / "ffmpeg.exe"`（仅 `getattr(sys, "frozen", False)` 时）
      - `Path(sys.executable).resolve().parent / "bin" / "ffmpeg.exe"` 与 `/ "ffmpeg.exe"`
      - `search_dirs`（可测试注入，默认含当前工作区 `bin/ffmpeg.exe`）；
   3) `shutil.which("ffmpeg")`；
   4) `imageio_ffmpeg.get_ffmpeg_exe()`。
4. `app/desktop_api.py`（`_config_response`）：通过 `resolve_ffmpeg_bin(config.ffmpeg_bin)` 计算 `ffmpegAvailable` 与 `resolvedFfmpegBin`（异常返回 `False, ""`），并在 `frontend/src/api/client.ts` 与 `SettingsView.vue` 中展示。
5. `packaging/inkstudio.spec`（方案 A 随包内置唯一 `ffmpeg.exe`）：
   - 在 `Analysis` 前用 `imageio_ffmpeg.get_ffmpeg_exe()`（或 `shutil.which("ffmpeg")`）解析 FFmpeg 源路径，复制到 `REPO_ROOT / "build" / "bundled_bin" / "ffmpeg.exe"`，加入 `binaries.append((str(bundled_ffmpeg), "bin"))`；若解析不到直接 `raise SystemExit("FFmpeg binary not found for bundling")`；
   - `_is_heavy_asset` 继续过滤 `imageio_ffmpeg/binaries` 避免在 `_internal` 里重复塞入第二份 FFmpeg，但**放行**我们主动打包的 `bin/ffmpeg.exe`（仅排除非 `bin/ffmpeg.exe` 的多余拷贝）；继续严格排除 `breeze-server.exe`、`.gguf`、`config.yaml`、`studio.db`、`/data/`、`/voices/`、`/seed_wavs/`。
6. `packaging/build_win.ps1`：
   - 将 `(Join-Path $BundleDir "_internal\bin\ffmpeg.exe")` 加入 `$RequiredOutputs`；
   - 从 `$ForbiddenFiles` 移除 `($name -like "*ffmpeg*.exe")`（仅禁止意外多份副本，确保 `Get-ChildItem ... -Filter "*ffmpeg*.exe"` 计数严格为 1 且路径为 `_internal\bin\ffmpeg.exe`）。

- [ ] **Step 4: 验证单测与 `vue-tsc`**

Run:
`.venv\Scripts\python.exe -m pytest tests/test_desktop_batch1.py tests/test_desktop_batch2.py -v`
`npm --prefix frontend run typecheck`
Expected: 全部 PASS。

- [ ] **Step 5: Commit**

```bash
git add app/config.py desktop/supervisor.py app/desktop_api.py app/pipeline/audio_post.py packaging/inkstudio.spec packaging/build_win.ps1 frontend/src/api/client.ts frontend/src/views/SettingsView.vue tests/test_desktop_batch1.py tests/test_desktop_batch2.py
git commit -m "fix(config,packaging): 修复主题持久化、密钥脱敏保活并实施 Windows 随包内置 FFmpeg 方案 A"
```

---

### Task 5: 修复 22 处无效 Tailwind 类、3 处暗色反白遮罩、`darkMode` 配置与危险操作二次确认

**Files:**
- Modify: `frontend/tailwind.config.ts`
- Modify: `frontend/src/styles/ink-tokens.css`
- Modify: `frontend/src/stores/appStore.ts:150-170`（同步 `<meta name="theme-color">`）
- Modify: `frontend/index.html:6`
- Modify: `frontend/src/components/studio/VoiceClonePanel.vue`（10 处 `bg-ink-surface-subtle`）
- Modify: `frontend/src/components/studio/CastVoiceDrawer.vue`（2 处 `bg-ink-surface-subtle`、`dark:text-amber-400`、`border-studio-accent/40`、替换 `window.confirm` 为 `ConfirmModal`）
- Modify: `frontend/src/components/studio/VoiceDesignPanel.vue`（2 处 `bg-ink-surface-subtle`）
- Modify: `frontend/src/components/studio/PersonaVoiceDesignPanel.vue`（1 处 `bg-ink-surface-subtle`）
- Modify: `frontend/src/views/VoiceWorkshopView.vue`（2 处 `bg-ink-surface-subtle`）
- Modify: `frontend/src/views/LibraryQueueView.vue`（1 处 `bg-ink-surface-subtle`、反白遮罩、删除包/重试已完成章接 `ConfirmModal`、删除整本确认按钮改危险红）
- Modify: `frontend/src/views/PlaygroundView.vue`（`bg-ink-surface-subtle` + `border-ink-text-tertiary`）
- Modify: `frontend/src/views/ProofingView.vue`（`text-ink-accent` + `text-ink-text-secondary`）
- Modify: `frontend/src/views/CastDictView.vue`（反白遮罩、`border-[var(--studio-accent)]/30`、旁白 `<SpeakerBadge is-narrator />`、整书重算与别名合并接 `ConfirmModal`）
- Modify: `frontend/src/components/studio/ShortcutsModal.vue`（反白遮罩）
- Modify: `frontend/src/components/ConfirmModal.vue`（动态唯一 `id` 防多实例冲突）、`FirstRunWizard.vue`、`PairModal.vue`、`LocalImportDrawer.vue`（统一 `--studio-backdrop`）

**Interfaces:**
- Produces: `--studio-backdrop`（浅色 `rgba(15, 23, 42, 0.36)` / 深色 `rgba(0, 0, 0, 0.62)`）与 `darkMode: ["selector", '[data-theme="dark"]']`

- [ ] **Step 1: 修复设计令牌、Tailwind 配置与 theme-color**

1. `frontend/tailwind.config.ts` 顶层增加 `darkMode: ["selector", '[data-theme="dark"]']`。
2. `frontend/src/styles/ink-tokens.css`：
   - 浅色令牌新增 `--studio-backdrop: rgba(15, 23, 42, 0.36);`；深色令牌新增 `--studio-backdrop: rgba(0, 0, 0, 0.62);`。
   - 新增 `.ink-btn-solid:disabled { opacity: 0.48; cursor: not-allowed; }`（放在 `.ink-btn-solid:hover` 之后）。
   - 文件末尾新增全局 `@media (prefers-reduced-motion: reduce) { *, *::before, *::after { animation-duration: 0.01ms !important; transition-duration: 0.01ms !important; scroll-behavior: auto !important; } }`。
3. `frontend/index.html:6` 改 `<meta name="theme-color" content="#F5F6F8" />`；`appStore.ts:resolvedTheme()` 同步更新该 meta 标签（浅色 `#F5F6F8` / 深色 `#121316`）。

- [ ] **Step 2: 批量修正 22 处无效 Tailwind 类与 3 处暗色反白遮罩**

- 全局将 19 处 `bg-ink-surface-subtle` → `bg-ink-subtle`，`border-ink-text-tertiary` → `border-ink-tertiary`，`text-ink-accent` → `text-studio-accent`，`text-ink-text-secondary` → `text-ink-secondary`。
- 将 `ShortcutsModal.vue`、`CastDictView.vue`、`LibraryQueueView.vue`、`FirstRunWizard.vue`、`PairModal.vue`、`LocalImportDrawer.vue`、`CastVoiceDrawer.vue`、`ConfirmModal.vue`、`VoiceWorkshopView.vue` 全部遮罩统一改为 `background: var(--studio-backdrop)`（或 `bg-[var(--studio-backdrop)]`）。
- 修复 `CastVoiceDrawer.vue:2115` 改用语义 `text-ink-warn border border-ink-warn/0` + `color-mix(in srgb, var(--ink-semantic-warn) 14%, transparent)`；修复 `CastVoiceDrawer.vue:1463` 与 `CastDictView.vue:887` 的 `/alpha` 边框为 `color-mix(in srgb, var(--studio-accent) 35%, transparent)`。
- 修复 `CastDictView.vue:885` `<SpeakerBadge speaker="旁白" is-narrator />`。

- [ ] **Step 3: 危险操作统一接入 `<ConfirmModal danger />` 并修复多实例 ID**

1. `ConfirmModal.vue` 用 `useId()`（Vue 3.5 原生 API）生成 `titleId` 与 `messageId`。
2. `LibraryQueueView.vue`：`deletePack` 与对 `status === "ready"` 章节的 `retryChapter` 均通过 `ConfirmModal` 二次确认；`confirmDeleteBook` 按钮改用危险红 `border-transparent bg-ink-err text-white`；禁用处于 `pending | directing | synthesizing` 章节的“重试”按钮。
3. `CastVoiceDrawer.vue:1035` 移除 `window.confirm(...)`，改为本组件内受控 `<ConfirmModal>`。
4. `CastDictView.vue`：`regenCast`（整书重算旁白/角色）与 `submitMerge`（别名合并）均经 `<ConfirmModal>` 确认，别名合并阻止 `source === target`。

- [ ] **Step 4: 静态扫描 0 失效类名 + 类型检查 + 构建**

Run:
```powershell
npm --prefix frontend run typecheck && npm --prefix frontend run build
```
并用 PowerShell 扫描验证无未定义 `ink-*`/`studio-*` 类名（输出必须为空）。

- [ ] **Step 5: Commit**

```bash
git add frontend/
git commit -m "fix(ui): 修复 22 处无效 Tailwind 类、暗色反白遮罩、darkMode 配置并补齐危险操作确认框"
```

---

### Task 6: 引擎受控边界、音色目录停机降级/墓碑防复活 & `appStore` 跨页 Revision 同步

**Files:**
- Modify: `app/desktop_api.py:1125-1180, 2890-2915, 4145-4175`
- Modify: `app/engine_reload.py:90-158`
- Modify: `app/main.py:225-250, 575-600`
- Modify: `app/store/voice_store.py:550-600`
- Modify: `frontend/src/stores/appStore.ts`
- Modify: `frontend/src/App.vue`
- Test: `tests/test_desktop_batch1.py`, `tests/test_voice_library_v2.py`

**Interfaces:**
- Produces (Backend):
  - `POST /api/desktop/engine/{action}` 在 `not managed` 时返回 `409`（`detail: "外部复用引擎无法由本程序启停，请手动重启 breeze-server"` 或 `"远端模式无需本地启停"`）
  - `POST /api/desktop/engine/graceful-restart` 在 `not can_auto_restart()` 时返回 `{"scheduled": false, "restarted": false, "reason": "unmanaged_engine" | "remote_mode"}` 且不创建后台任务
  - `GET /v1/voices` 引擎停机 1.5s 超时降级本地目录；内存 `deleted_voice_ids` 墓碑集合在引擎重启清空
- Produces (Frontend `appStore.ts`):
  - `appStore.allVoices: VoiceProfile[]`（含归档，`page_size: 500`），`appStore.voices` 仅含 `!archived`
  - `appStore.voicesRevision`, `appStore.castRevisions`, `appStore.booksRevision`, `appStore.configRevision`
  - `bumpVoicesRevision()`, `bumpCastRevision(bookHash)`, `bumpBooksRevision()`, `bumpConfigRevision()`
  - `refreshBooks(force, { throwOnError?: boolean })`, `refreshMetrics({ throwOnError?: boolean })`

- [ ] **Step 1: 写 4 个后端失败测试**

```python
def test_engine_stop_and_restart_reject_external_and_remote_engines(): ...
def test_graceful_restart_does_not_schedule_when_unmanaged(): ...
def test_v1_voices_falls_back_to_local_catalog_when_engine_unreachable(): ...
def test_deleted_voice_does_not_resurrect_before_engine_restart(): ...
```

- [ ] **Step 2: 跑单测确认失败**

Run: `.venv\Scripts\python.exe -m pytest tests/test_desktop_batch1.py tests/test_voice_library_v2.py -k "external or unmanaged or unreachable or resurrect" -v`
Expected: FAIL。

- [ ] **Step 3: 实现后端受控边界、超时降级、墓碑机制与 `lifespan` 清理**

1. `app/desktop_api.py:1125-1178`：
   - `engine_action('stop'|'restart')` 先查 `supervisor.status()`：若 `state in {"external", "remote"}` 返回 `409 HTTPException`；若为托管态 `restart`/`stop`，经 `engine_reloader` 锁协调执行并清空 `state.deleted_voice_ids`。
   - `graceful_restart_engine` 在创建 `_restart_when_idle` 任务**之前**检查 `reloader.can_auto_restart()`，不可自动重启直接返回 `{"scheduled": False, "restarted": False, "reason": ...}`。
2. `app/main.py:227-247`：`lifespan` 退出阶段若 `state.graceful_restart_task` 未完成，调用 `.cancel()` 并 `await` 吞掉 `CancelledError`。
3. `app/main.py:577-598`（`GET /v1/voices`）与 `app/desktop_api.py:2898`（`voice_facets`）：对 `provider.list_voices()` 加 `asyncio.wait_for(..., timeout=1.5)`，超时或连接异常时回退 `server_voices = []` 并由 `voice_store.merge_with_server_voices([], ...)` 返回本地目录；同时过滤 `state.deleted_voice_ids`。
4. `app/desktop_api.py:4151-4166`（`delete_voice`）：记录 `state.deleted_voice_ids.add(voice_id)`，并遍历 `pack_store.list_books()` 调用 `pack_store.invalidate_pending_plans(book_hash)`。

- [ ] **Step 4: 升级 `appStore.ts` 与 `App.vue` 顶栏/重启联动**

1. `appStore.ts`：
   - 新增 `allVoices` 及 4 个 Revision 计数器与 `bump*` 函数；`refreshVoices` 统一拉 `page_size: 500, include_archived: true` 并同步填充 `allVoices`、`voices`、`voiceNameById`；
   - `refreshBooks` / `refreshMetrics` 增加可选 `{ throwOnError?: boolean }`（后台轮询默认 `false`，用户显式点击刷新传 `true`）；
   - `initDesktopSecret` 后若延迟触发 `pywebviewready` 且 `appStore.configData === null`，自动补跑 `refreshConfig()` 并重新判定 `showFirstRunWizard`。
2. `App.vue`：
   - 根据 `managed = Boolean(appStore.engineStatus?.managed)` 与 `engineState` 控制顶栏启停按钮：
     - `external` 状态隐藏停止/重启按钮，在需要重启横幅中显示「外部引擎待手动重启」+「刷新状态」按钮；
     - `remote` 状态不显示本地引擎启停按钮与重启横幅；
   - `runEngineAction('restart')` 和 `runGracefulRestart()` 重启成功后调用 `await refreshVoices(true); bumpVoicesRevision();`；
   - 处理 `gracefulRestartEngine` 返回 `{ scheduled: false, restarted: false, reason }` 的明确中文提示；
   - `engineState === 'error'` 时在顶栏居中显示可点击错误胶囊（展示截断错误 + 点击打开 `LogDrawer` 的 `engine` 频道）；移除侧栏底部与顶栏重复的 `queueSummary`。

- [ ] **Step 5: 验证后端测试与前端构建**

Run:
`.venv\Scripts\python.exe -m pytest tests/test_desktop_batch1.py tests/test_voice_library_v2.py -v`
`npm --prefix frontend run typecheck`
Expected: 全绿 PASS。

- [ ] **Step 6: Commit**

```bash
git add app/desktop_api.py app/engine_reload.py app/main.py app/store/voice_store.py frontend/src/stores/appStore.ts frontend/src/App.vue tests/test_desktop_batch1.py tests/test_voice_library_v2.py
git commit -m "fix(engine,store): 隔离外部引擎启停边界、补齐停机音色降级墓碑与 appStore 跨页修订同步"
```

---

### Task 7: 判别式 `DesktopBridge` 契约、`LocalImportDrawer` 与 `FirstRunWizard` 加固

**Files:**
- Modify: `frontend/src/api/client.ts:1255-1310`
- Modify: `frontend/src/components/LocalImportDrawer.vue`
- Modify: `frontend/src/components/FirstRunWizard.vue`
- Modify: `frontend/src/views/LibraryQueueView.vue:585-670`

**Interfaces:**
- Produces: `bridge.pickFileResult(title?, fileTypes?): Promise<NativePickResult>`, `bridge.pickDirectoryResult(title?): Promise<NativePickResult>`

- [ ] **Step 1: 在 `client.ts` 实现 `pickFileResult` / `pickDirectoryResult`**

- `!bridge.isAvailable()` 返回 `{ status: "unavailable" }`；
- `callBridge` 抛错返回 `{ status: "error", message }`；
- 返回空值/null 返回 `{ status: "cancelled" }`；
- 返回非空路径返回 `{ status: "ok", path }`。

- [ ] **Step 2: 修复 `LocalImportDrawer.vue` 4 大 UX 缺陷**

1. `chooseFile()` 改用 `bridge.pickFileResult(...)`：仅 `status === "unavailable"` 时触发 `fileInput.value?.click()`，`cancelled` 直接返回不再弹第二层框。
2. `parseSelection()` 失败时**保留 `parsed`（如果之前已有结果）与正则输入框**，改为在正则输入区下方显示 `parseError`，用户可直接改正则再点“重新解析”；只有首次解析无结果时才处于空态。
3. 关闭抽屉不再无条件 `resetDrawer()`（新增显式“清空/换书”按钮，仅在 `enqueue()` 成功后清空），避免误触遮罩丢失已选几百章。
4. 章节列表新增关键词过滤输入、整行 `<label>` 点击勾选、Shift+Click 范围连选，并同步 `bumpBooksRevision()`。

- [ ] **Step 3: 修复 `FirstRunWizard.vue` 与 `LibraryQueueView.vue` 浏览器模式降级**

1. `FirstRunWizard.vue`：
   - 必填校验：`breezeServerBin` 与 `breezeModelPath` 为空时内联报错不提交；
   - 提交按钮文案随 `autoStartEngine` 切换为「保存并启动引擎」/「保存配置」；
   - 启动引擎后调用 `await refreshEngineStatus()` + `bumpConfigRevision()`；
   - 文件/目录选择按钮调用 `pickFileResult`/`pickDirectoryResult`，遇 `unavailable` 弹 Toast 引导直接粘贴绝对路径。
2. `LibraryQueueView.vue`：`pickCoverImage` 遇 `unavailable` 提示“请在桌面端使用文件选择或手动粘贴图片路径”；导出完成条在“打开所在文件夹”旁补充“复制路径”按钮。

- [ ] **Step 4: 类型检查与构建验证**

Run: `npm --prefix frontend run typecheck && npm --prefix frontend run build`
Expected: PASS。

- [ ] **Step 5: Commit**

```bash
git add frontend/src/api/client.ts frontend/src/components/LocalImportDrawer.vue frontend/src/components/FirstRunWizard.vue frontend/src/views/LibraryQueueView.vue
git commit -m "fix(import,wizard): 引入判别式桥接结果、消除双文件框与正则失败清空缺陷"
```

---

### Task 8: `AudioBar` 增量缓存波形修复 & `ProofingView` 精修高频闭环（快捷键、批量精修、停顿基线、覆写清除）

**Files:**
- Modify: `frontend/src/components/AudioBar.vue`
- Modify: `frontend/src/views/ProofingView.vue`
- Modify: `frontend/src/components/studio/ShortcutsModal.vue`
- Modify: `app/schemas.py`（`SegmentRegenRequest` 新增 `resetCfg: bool = False`）
- Modify: `app/pipeline/worker.py:1732-1840`
- Modify: `app/main.py:974-1010`
- Test: `tests/test_segment_takes.py`, `tests/test_parallel_batch_regen.py`

**Interfaces:**
- Consumes: `appStore.castRevisions`, `appStore.voicesRevision`, `appStore.tasks`
- Produces:
  - `AudioBar` exposed: `invalidateSegment(segmentId: string, options?: { reloadWaveform?: boolean })`, `updateTimingOnly()`
  - `POST /api/studio/packs/{book_hash}/{content_digest}/segments/{segment_id}/regen` 支持 `resetCfg: true` 清除单句手动 `cfgScale` 回退自动路由

- [ ] **Step 1: 写后端失败测试覆盖 `resetCfg` 与清音色覆写**

在 `tests/test_segment_takes.py` 添加：
```python
def test_regenerate_segment_reset_cfg_clears_manual_override(): ...
```

- [ ] **Step 2: 跑单测确认失败**

Run: `.venv\Scripts\python.exe -m pytest tests/test_segment_takes.py -k "reset_cfg" -v`
Expected: FAIL。

- [ ] **Step 3: 实现后端 `resetCfg` 与 `AudioBar.vue` 精准失效机制**

1. `app/schemas.py` `SegmentRegenRequest` 新增 `resetCfg: bool = False`；`app/main.py:974-1010` 透传 `reset_cfg=payload.resetCfg`；`app/pipeline/worker.py:1808` 当 `reset_cfg=True` 时设 `data["cfgScale"] = None`。
2. `AudioBar.vue`：
   - `watch(() => [props.bookHash, props.contentDigest])` 才调用全量 `resetPlayback()`，**移除 `props.packVersion` 触发整章清空**；
   - `cacheKey(segmentId)` 改为结合每句版本号（`segmentVersionMap` 或 `segment.durationMs` + `invalidateSegment` 局部递增 `segRev`），`invalidateSegment(segmentId)` 仅撤销该句 Blob URL；若正好是当前活跃句，立即重新 `refreshWaveform(currentSegment.value)`，绝不留空白波形；
   - `RATES` 扩充为 `[0.75, 1.0, 1.25, 1.5, 2.0]`，倍速图标从 `Volume2` 换为 `Gauge`；
   - 说话人圆点接入 `getSpeakerColor(speakerLabel)`（旁白中性色），`WaveformCanvas` `active-color` 统一为 `var(--studio-accent)`。

- [ ] **Step 4: 修复 `ProofingView.vue` 全部核心闭环**

1. **快捷键状态机（L1022–1071）**：
   - `ArrowUp` / `ArrowDown` 改为基于 `visibleSegments` 计算上一条/下一条，调用 `selectAndPlayIndex(nextRealIndex)`（经过 `guardDraftSwitch`），同步更新 `selectedIndex` 与 `AudioBar` 的 `currentIndex`；
   - `R` 当 `selectedSegment === null` 时回退到 `currentIndex` 对应分句；
   - `Escape` 当无活跃 modal/popover 且检视器打开时，经 `guardDraftSwitch` 关闭检视器；
   - `Space` 补齐 `!interactiveEl` 守卫；`↑/↓` 补齐 `[role="separator"]` 守卫；
   - `N` 在无告警或只有当前句告警时给出清晰 Toast；
   - `ttsTextarea` 监听 `@keydown.ctrl.enter.prevent` / `@keydown.meta.enter.prevent` 快速触发重生成；同步更新 `ShortcutsModal.vue`。
2. **批量精修闭环（L880–918）**：
   - 维护 `activeBatchTaskId`，通过 `watch(() => appStore.tasks)` 展示内联批量进度条 + “取消任务”按钮；任务 `completed` 后自动 `await loadManifest()` 并对已更新分句调用 `audioBarRef.value?.invalidateSegment(id)`；失败时展示具体错误。
3. **保存停顿基线与覆写判定（L247, L534, L830–878, L945–950）**：
   - `saveTiming()` 成功后同步更新 `draftBaseline.value.pauseAfterMs = updated.pauseAfterMs`（且不触发 `AudioBar` 清波形）；
   - `selectedSegmentEffectiveVoice.isOverride` 改为判断 `Boolean(draft.voiceId) && draft.voiceId !== roleDefaultVoiceId`；
   - 用户选择“沿用默认”提交重生成时，显式传入 `voiceId: roleDefaultVoiceId`；用户把手动 CFG 切回“自动”时传入 `resetCfg: true`。
4. **其余细节**：
   - `onActivated` 对比 `appStore.castRevisions[bookHash]` 与 `appStore.voicesRevision`，变化时自动刷新卡司与音色；
   - `onBookSelect` / `onChapterSelect` / `onCastApplied` / `rollbackTake` 均走 `guardDraftSwitch`；
   - `ensureTakeUrl` 加 `takeSession` 防切章泄漏 Blob URL；禁用当前已激活 Take 的“回滚激活”按钮，提示改用 `Take ${idx + 1}`；
   - 批量栏显示实时 `stats.warns`；“高级参数”折叠头展示 Take 数量徽标（如 `历史版本 (3)`）；消除重复未保存提示条（`v-else-if="hasDraftChanges"`）；`inspectorPane.maxSize` 扣除左侧栏宽，解除 `<1024px` 隐藏 `ResizeHandle`。

- [ ] **Step 5: 验证后端测试与前端构建**

Run:
`.venv\Scripts\python.exe -m pytest tests/test_segment_takes.py tests/test_parallel_batch_regen.py -v`
`npm --prefix frontend run typecheck && npm --prefix frontend run build`
Expected: 全绿 PASS。

- [ ] **Step 6: Commit**

```bash
git add app/schemas.py app/pipeline/worker.py app/main.py frontend/src/components/AudioBar.vue frontend/src/views/ProofingView.vue frontend/src/components/studio/ShortcutsModal.vue tests/test_segment_takes.py
git commit -m "fix(proofing,audiobar): 打通精修台键盘流、批量精修自动刷新、AudioBar 增量波形与覆写清除"
```

---

### Task 9: `CastVoiceDrawer` 任务归属隔离 & 人设 `contentDigest`、`CastDictView` 旁白显示与双向打通

**Files:**
- Modify: `app/desktop_api.py:3870-3995`
- Modify: `frontend/src/components/studio/PersonaVoiceDesignPanel.vue`
- Modify: `frontend/src/components/studio/CastVoiceDrawer.vue`
- Modify: `frontend/src/views/CastDictView.vue`
- Test: `tests/test_persona_voice_design.py`, `tests/test_v3_cast_swap_api.py`

**Interfaces:**
- Consumes: `bumpCastRevision(bookHash)`, `bumpVoicesRevision()`, `refreshEngineStatus()`
- Produces:
  - `POST /api/desktop/books/{book_hash}/cast/{character_name}/analyze-persona` & `/design-by-persona` 读取并传递 `contentDigest`
  - `POST /api/desktop/voices/save-preview` 接受可选 `timbreTags` / `personaTags` / `genres`
  - `CastVoiceDrawer` 支持 `"onlyCast"`（仅保存卡司不重算），并在 `CastDictView` 中可一键唤起

- [ ] **Step 1: 写后端失败测试覆盖 `contentDigest` 透传与人设标签保存**

在 `tests/test_persona_voice_design.py` 添加：
```python
def test_analyze_and_design_persona_honors_content_digest(): ...
def test_save_preview_persists_timbre_persona_and_genre_tags(): ...
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv\Scripts\python.exe -m pytest tests/test_persona_voice_design.py -k "content_digest or persists_timbre" -v`
Expected: FAIL。

- [ ] **Step 3: 实现后端 `contentDigest` 与标签保存**

1. `app/desktop_api.py:3951-3991`（`analyze_persona` 与 `design_by_persona`）：解析请求体 JSON（允许空 body），校验并提取可选 `contentDigest`（经 `pack_store.validate_content_digest`），传给 `_cast_line_candidates(..., content_digest=content_digest)`。
2. `app/desktop_api.py:3870-3935`（`save_preview`）：接收并落盘可选 `timbreTags`、`personaTags`、`genres`。

- [ ] **Step 4: 修复 `PersonaVoiceDesignPanel`、`CastVoiceDrawer` 与 `CastDictView`**

1. `PersonaVoiceDesignPanel.vue`：
   - 保存时把 `brief.timbreTags`/`personaTags`/`genres` 一并提交，向父组件 emit `{ voice, needsEngineRestart: Boolean(result.needs_engine_restart) }`，保存后禁用同一候选重复固化，调用 `refreshEngineStatus()` + `bumpVoicesRevision()`。
2. `CastVoiceDrawer.vue`：
   - 接收 `needsEngineRestart` 并在抽屉顶部/底部展示内联「立即重启引擎 / 等待本句完成」提示条（托管模式可直接在抽屉内触发重启，无需关抽屉）；
   - 提交任务时用局部变量冻结 `{ taskId, bookHash, characterName, contentDigest, segmentId, voiceId, isOnline }`：进度条仅在 `props.bookHash === activeTask.bookHash && props.characterName === activeTask.characterName` 时展示；新增“取消任务”按钮；任务完成始终按冻结的 `activeTask.characterName` 触发回调与 `bumpCastRevision(activeTask.bookHash)`；
   - `applyCast` 仅对本地音色立即同步更新锁，在线音色待任务 `completed` 后重新拉取角色状态；
   - `applySegment` 检查 `installRegistryVoices` 完成结果 `result.failed` 与 `result.restart?.restarted`，失败或需手动重启时中止调用 `regenerateSegment` 并清晰提示；
   - 补齐“仅保存卡司（不重算已生成章节）”按钮；清理 `batchUrls` 前逐个 `revokeUrl`；推荐卡 `<article>` 改为 `@keydown.enter.self.prevent` / `@keydown.space.self.prevent` + `role="radio"` / `aria-checked`。
3. `CastDictView.vue`：
   - 始终渲染旁白配置行（移出 `v-if="!cast.length"` 的 `v-else` 分支）；
   - `onActivated` 检查 `appStore.castRevisions[bookHash]` 与 `appStore.voicesRevision`：无脏草稿自动 `loadCast()`，有脏草稿显示冲突提示条（绝不静默覆盖）；
   - `regenCast` 显式传 `lockCast: entry.lockedByUser`（不再悄悄锁死未锁角色）；
   - `loadCast` 加单调 `castLoadToken` 防快速切书竞态；
   - 多音字行分配稳定客户端 `_uid` 作为 `:key` 与试听 key，删除正在播放的行前先暂停，校验重复词条与空替换词；
   - 角色/旁白操作区增加「智能换声」按钮直接拉起 `<CastVoiceDrawer>`；
   - 切换书籍、重置未锁、清理审计前均检查 `hasUnsavedChanges` 并弹确认框；保存/合并/重置成功后调用 `bumpCastRevision(bookHash)`。

- [ ] **Step 5: 验证后端测试与前端构建**

Run:
`.venv\Scripts\python.exe -m pytest tests/test_persona_voice_design.py tests/test_v3_cast_swap_api.py -v`
`npm --prefix frontend run typecheck && npm --prefix frontend run build`
Expected: 全绿 PASS。

- [ ] **Step 6: Commit**

```bash
git add app/desktop_api.py frontend/src/components/studio/PersonaVoiceDesignPanel.vue frontend/src/components/studio/CastVoiceDrawer.vue frontend/src/views/CastDictView.vue tests/test_persona_voice_design.py
git commit -m "fix(cast,persona): 隔离换声抽屉任务归属、贯通人设 contentDigest 与卡司页旁白/双向同步"
```

---

### Task 10: 音色工坊/注册表保护、音色包导入修复、`VoicePicker` 与 `PlaygroundView` 缺陷修复

**Files:**
- Modify: `app/store/registry_store.py:615-645, 760-845`
- Modify: `app/pipeline/voice_pack_importer.py:135-155, 215-240, 405-530`
- Modify: `app/desktop_api.py:372-430, 2145-2170, 4240-4375`
- Modify: `frontend/src/views/VoiceWorkshopView.vue`
- Modify: `frontend/src/components/studio/VoicePicker.vue`
- Modify: `frontend/src/views/PlaygroundView.vue`
- Test: `tests/test_voice_registry.py`, `tests/test_voice_library_v2.py`

**Interfaces:**
- Produces:
  - `_voice_profile()` 完整返回 `archived`, `registry_version`, `registry_source`, `breeze_sha256`, `origin_type`, `preview_url`
  - `registry_store` 保护所有非注册表/非预设本地来源（`custom`/`cloned`/`designed`/`pack`/孤儿 `.breeze`），并在更新时保留 `archived`/`favorite`/`default_cfg`
  - `import_voice_pack` 不再在引擎重启前强行合成新 `.breeze` 样音

- [ ] **Step 1: 补充 4 个后端失败测试**

在 `tests/test_voice_registry.py` 与 `tests/test_voice_library_v2.py` 添加：
```python
def test_registry_install_protects_cloned_designed_pack_and_orphan_voices(): ...
def test_registry_update_preserves_archived_favorite_and_default_cfg(): ...
def test_import_voice_pack_breeze_without_sample_saves_metadata_without_pre_restart_synth(): ...
def test_voice_profile_response_includes_registry_and_archived_fields(): ...
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv\Scripts\python.exe -m pytest tests/test_voice_registry.py tests/test_voice_library_v2.py -k "protects_cloned or preserves_archived or without_pre_restart or includes_registry" -v`
Expected: FAIL。

- [ ] **Step 3: 实现后端注册表保护、音色包导入与 `_voice_profile` 补齐**

1. `app/desktop_api.py:387-425`：
   - `_voice_profile()` 补齐 `preview_url`、`archived`、`registry_version`、`registry_source`、`breeze_sha256`、`origin_type`；
   - `_voice_available_locally()` 移除 `_find_preset(target) is not None` 误判（仅真实存在本地目录/文件或服务端已加载才返回 `True`）；
   - `cast_regen_all`（L2152）检查 `reload_res.get("restarted") and not reload_res.get("missing_voice_ids")`；无 `engine_reloader` 时显式调用 `supervisor.mark_voices_changed()`；
   - `playground_synthesize` 随机合成时后端生成真实随机正整数 `seed` 并传给 Provider 返回；`playground_dialogue` 对齐 `applyTempo` 传递 `tempo`。
2. `app/store/registry_store.py:617-642, 766-836`：
   - 保护来源集合改为 `existing_source not in {"registry", "preset"}`（含 `custom`/`cloned`/`designed`/`pack`）及孤儿 `.breeze`；
   - 更新已有注册表音色时继承原有的 `archived`、`favorite`、`default_cfg`；磁盘写与 `fsync` 移入 `asyncio.to_thread`。
3. `app/pipeline/voice_pack_importer.py`：
   - `breeze_file` 缺失 `sample_file` 时不再阻塞调 `synthesize_pcm`，先落盘 `save_voice_metadata` 并标 `needs_engine_restart = True`（如样本合成失败仅降级跳过样音，不删元数据、不留无主 `.breeze`）；
   - `ref_audio` 保留 `provider.register_voice` 返回的 `upstream_id`；
   - 修复 `_wav_duration_sec` 为 `frames / rate`；zip 解压增加累计解压体积上限（如 512MB）并将 zip/FFmpeg/文件复制下沉至 `asyncio.to_thread`。

- [ ] **Step 4: 修复 `VoiceWorkshopView`、`VoicePicker` 与 `PlaygroundView`**

1. `VoiceWorkshopView.vue`：
   - `includeArchived` 改为直接从 `appStore.allVoices` 过滤（不再单独请求 `page_size: 200` 破坏全局同步）；
   - 卡片操作区新增单条「归档」按钮；
   - 禁用 `!preset.ready` 预设卡的“试听”按钮；动态显示 `${defaultVoices.length}` 与 `${registrySyncCount}` 替代硬编码“36 / 200+”；`submitBake` 补齐立即终态检查；
   - `resampleEditVoice` 等待请求完成后再弹成功提示并刷新 `editDrawer.baseCps`，脏 `sampleText` 提示先保存；
   - `seekSample` / `seekRegistrySample` / `seekAudition` 暂停态点击波形先播放并应用 `pendingSeekSec`；
   - `onActivated` 按 `appStore.voicesRevision` 自动同步；编辑抽屉联动 `category === "narrator"` 与 `isNarrator`；所有音色增删改后调用 `bumpVoicesRevision()` 与 `refreshEngineStatus()`。
2. `VoicePicker.vue`：
   - 增加筛选“重置”按钮、中性 `U` 筛选胶囊、搜索涵盖 `voice_id`、试听失败弹 Toast；
   - 当 `modelValue` 存在但不在活跃列表时，触发器不套用 placeholder 样式，而是显示「已归档/未加载」徽标并在下拉顶部置顶展示当前绑定项。
3. `PlaygroundView.vue`：
   - `onBeforeUnmount` 仅调 `audioHub.pauseOwner(SOLO_OWNER); audioHub.pauseOwner(DIALOGUE_OWNER);`（禁止 `stopAll()`）；
   - `addDialogueLine`/`removeDialogueLine`/`moveDialogueLine`/`resetDialogueLines` 将 `dialogueStale = true`，禁用旧时间轴跳行并展示“台词已变动，请重新拼接”提示；
   - `seekSolo` / `seekDialogue` 暂停或切换 owner 后点击波形记录 `pendingSeekSec` 并拉起播放定位；
   - `onActivated` 按 `appStore.voicesRevision` 刷新音色并校验 `solo.voiceId` / `dialogueLines` 是否已被删除；
   - `trimHistory` 与重新拼接前先暂停对应 owner 再 `URL.revokeObjectURL`；历史卡片新增“复用参数”“单条删除”“清空历史”，输入区支持 `Ctrl+Enter` 快捷合成。

- [ ] **Step 5: 验证后端测试与前端构建**

Run:
`.venv\Scripts\python.exe -m pytest tests/test_voice_registry.py tests/test_voice_library_v2.py tests/test_studio_phase2.py -v`
`npm --prefix frontend run typecheck && npm --prefix frontend run build`
Expected: 全绿 PASS。

- [ ] **Step 6: Commit**

```bash
git add app/store/registry_store.py app/pipeline/voice_pack_importer.py app/desktop_api.py frontend/src/views/VoiceWorkshopView.vue frontend/src/components/studio/VoicePicker.vue frontend/src/views/PlaygroundView.vue tests/test_voice_registry.py tests/test_voice_library_v2.py
git commit -m "fix(voices,playground): 保护本地自制音色、修复音色包导入与 Picker/Playground 音频交互"
```

---

### Task 11: 后台合成并发锁、暂停-删除解锁、EPUB/TXT 导入、可中断原子导出、异步 I/O 与设置页/书架完整闭环

**Files:**
- Modify: `app/pipeline/worker.py`
- Modify: `app/store/pack_store.py`
- Modify: `app/store/cast_store.py:560-630`
- Modify: `app/task_manager.py:85-230`
- Modify: `app/engine_reload.py:120-145`
- Modify: `app/pipeline/importer.py`
- Modify: `app/pipeline/exporter.py`
- Modify: `app/pipeline/persona_designer.py`
- Modify: `app/store/voice_store.py:695-760`
- Modify: `app/desktop_api.py`（`import_enqueue`/`parse_local`/`delete_book`/`delete_pack`/`test_llm`/`put_config`/去重键）
- Modify: `app/main.py`（`submit_studio_job`/`list_books`/`pause`/`resume`）
- Modify: `frontend/src/views/LibraryQueueView.vue`
- Modify: `frontend/src/views/SettingsView.vue`
- Modify: `frontend/src/api/client.ts`（`AbortSignal`/超时与非 JSON 错误文本保留）
- Test: `tests/test_stage1.py`, `tests/test_stage2.py`, `tests/test_desktop_batch2.py`, `tests/test_studio_synthesis_fixes.py`

**Interfaces:**
- Produces:
  - `StudioWorker._chapter_lock(book_hash, content_digest)`（单句重算/停顿/Take 切换/整章写回互斥）
  - `StudioWorker.abort_paused_chapter(book_hash, content_digest=None)`（支撑暂停后直接删包/删书不报 409）
  - `POST /api/studio/queue/pause|resume` 返回 `{ paused, user_paused, system_held }`
  - `export_book_audio` 改为 `subprocess.Popen` + `-progress pipe:1` 实时进度 + 200ms 响应取消 + `.tmp` 原子替换 + WebP/BMP 封面转 `mjpeg`
  - `VoiceStore.prune_stale_temp_files(max_age_sec=86400)` 清理 `insp_*.wav` 与 `preview_*`

- [ ] **Step 1: 写 7 个核心后端失败测试**

```python
def test_delete_pack_succeeds_after_queue_paused(): ...
def test_concurrent_single_segment_regens_do_not_clobber_manifest(): ...
def test_epub_import_excludes_head_title_and_keeps_blockquote_and_li(): ...
def test_export_book_audio_cancels_ffmpeg_and_preserves_existing_file(): ...
def test_delete_book_with_delete_cast_removes_narrator_and_pronunciation(): ...
def test_merge_alias_preserves_alias_lock_and_voice_when_primary_unlocked(): ...
def test_task_manager_timeout_does_not_launch_exclusive_task_and_dedupe_distinguishes_targets(): ...
```

- [ ] **Step 2: 运行测试确认失败**

Run: `.venv\Scripts\python.exe -m pytest tests/test_desktop_batch2.py tests/test_studio_synthesis_fixes.py -k "delete_pack_succeeds or clobber_manifest or head_title or cancels_ffmpeg or removes_narrator or preserves_alias or dedupe_distinguishes" -v`
Expected: FAIL。

- [ ] **Step 3: 实现 Worker / PackStore / TaskManager / CastStore 并发与调度修复**

1. `app/pipeline/worker.py`：
   - 增加 `_chapter_locks`；`regenerate_segment`/`update_segment_timing`/`activate_segment_take` 校验章节不在活跃状态，合成走 `_SlotBudget`，合成后在锁内重读最新文件合并写回；
   - `_synthesize_segment` 重试前检查 `_stopping` 与 `await _wait_until_unpaused()`，且槽位/活跃 I/O 计数覆盖编码落盘；
   - `process_chapter` 在 `_ensure_chapter_voices_ready()` 前检查 `_wait_until_unpaused()`，支持被 `abort_paused_chapter()` 唤醒提前退出；
   - `synth_start` 挪到获得槽位之后，修复 `eta_sec` 在 `total == 0` 返回 `None` 及日志 RTF 公式倒置；
   - `_ensure_chapter_voices_ready` 同时覆盖“本地 `.breeze` 未被引擎加载”与“离线/无注册表时缺失音色回退 `_apply_voice_fallbacks`”。
2. `app/store/pack_store.py`：
   - `invalidate_pending_plans` 扩展至 `status IN ('pending', 'failed')`；`requeue_chapter` 拒绝活跃状态并清除过期 `plan.json`；
   - `get_next_pending_chapter` 改为按书序优先完成当前书再切下一本；
   - `upsert_job_and_chapters` 用 SQL `COUNT(*)` 更新 `books.total_chapters`；放宽 `SEGMENT_ID_RE` 至 `^seg_[0-9]{1,6}$`；
   - `delete_pack` / `delete_book` 在调用前若 `worker.is_paused and worker.active_slots == 0`，先 `abort_paused_chapter` 并跳过活跃拦截；`delete_book(deleteCast=True)` 同步删除 `narrator_*.json` 与 `pronunciation_*.json`。
3. `app/task_manager.py` & `app/engine_reload.py`：
   - `wait_slots_idle` 超时返回 `False` 时抛 `RuntimeError("等待当前合成槽位空闲超时，请稍后重试")` 并释放 `system_hold`；
   - `desktop_api.py` 细化 `dedupe_key`（纳入目标 `voiceIds` / `packPath` / `segmentIds` 摘要），冲突时返回 409 而非静默吞请求。
4. `app/store/cast_store.py:608-620`：`merge_alias` 当主角色未锁/缺音色/缺性别/缺人设时继承被合并别名的有效字段。

- [ ] **Step 4: 实现 Importer / Exporter / Persona / 异步 I/O 与磁盘清理**

1. `app/pipeline/importer.py`：
   - `_HtmlBlockExtractor` 跳过 `<head>` 内文进 `blocks`（`<title>` 仅记入 `headings`），扩充 `_BLOCK_TAGS` 含 `blockquote`, `li`, `h4`, `h5`, `h6`, `pre`, `dt`, `dd`, `figcaption`，容错未闭合标签并在 `close()` 刷出缓冲，跳过 `linear="no"`，自动探测 HTML 编码；
   - TXT 检测 UTF-16 BOM，`DEFAULT_CHAPTER_REGEX` 要求章回/序章类前缀后接空白、标点或行尾，对无章节标题超长 TXT 按 5,000 字自动分段避免突破分句上限；
   - 修复 `app/main.py:880` 为 `if chapter.chapterIndex is not None`。
2. `app/pipeline/exporter.py`：
   - 改用 `subprocess.Popen(..., stdout=PIPE, stderr=PIPE)` 加 `-nostdin -progress pipe:1`，每 200ms 轮询 `cancelled()` 与 `out_time_us` 实时汇报进度；取消时 `terminate()` → 等待 2s → `kill()`；
   - 输出先写同目录 `.exporting.tmp.<ext>`，exit 0 后 `os.replace` 原子落盘，失败/取消仅删 `.tmp` 不动旧成品；
   - 非 `.jpg`/`.jpeg`/`.png` 封面转码 `mjpeg`；MP3 始终写 `title` 标签；M4B 按实测 `ogg_opus_duration_ms` 累加静音时长。
3. `app/desktop_api.py` / `app/main.py` / `app/store/voice_store.py` / `app/pipeline/persona_designer.py`：
   - 将 `parse_local`、`import_enqueue` 批量落盘、`list_books` 的 `book_disk_bytes`、`delete_book`/`delete_pack`、`audit_casts`/`clean_casts`、大文件读取移入 `asyncio.to_thread` 并加合理上传大小限制；
   - `VoiceStore.prune_stale_temp_files(86400)` 在启动与创建预览/体检文件时清理超 24h 临时文件，克隆成功后即删对应 `insp_*.wav`；
   - `persona_designer` 允许本地免 Key LLM 并记录降级 warning（400 自动去 `response_format` 重试）；
   - `put_config` 同步热更新 `registry_store.cache_ttl_sec` 与 `provider` 默认 CFG；`queue/pause|resume` 返回 `user_paused`/`system_held`。

- [ ] **Step 5: 补齐 `LibraryQueueView`、`SettingsView` 与 `client.ts` 前端闭环**

1. `frontend/src/api/client.ts`：`apiJson` 支持可选 `timeoutMs` / `signal`，`toApiError` 先读 `response.text()` 再尝试 JSON 解析，避免丢弃 5xx 纯文本报错。
2. `LibraryQueueView.vue`：
   - 失败章节下方展开/悬浮展示 `chapter.errorMessage`；折叠态书卡显示 `失败 N` 徽标与当前活跃书脉冲点；
   - 导出状态条从 `appStore.tasks` 水合并置于书卡顶层（折叠/刷新不消失），无已完成章或正在导出时禁用导出按钮；
   - `busyAction` 改 `Set<string>`；`openExportDialog` 加请求 token；`toggleQueue` 结合 `user_paused`/`system_held` 准确 Toast；`refreshAll` 传 `{ throwOnError: true }` 真实报错；展开章节增加状态筛选与「批量重试失败章」；`openCastPicker` 改用 `resolveVoiceDisplayName`；`onDeactivated` 关闭全部弹窗；`onCastApplied` 修正误导文案并自动展开对应书。
3. `SettingsView.vue`：
   - `onActivated` 消费 `appStore.configRevision`（非脏自动刷新，脏则提示冲突）；增加「放弃更改」按钮、`Ctrl+S` 快捷键与 `beforeunload` 离开守卫；
   - Studio Token 补“显隐眼睛”和“一键复制”按钮，清除按钮仅在 `hasStudioToken` 时支持“清除/撤销清除”；
   - `testLlmConnection` 支持 `clearLlmKey`（同步后端 `test_llm` 处理 `clear_llm_api_key`）并做中文非空校验；
   - `openai-compat` 模式下用 `<template v-if="!isCompat">` 隐藏 6 个本地引擎字段；
   - 补齐 URL 协议/端口/兼容引擎必填内联校验；修正 Token 为“即时生效”、自启为“下次启动生效”；把 `enable_mild_emotions` 挪到 `mild_dialogue_cfg` 上方并联动 `:disabled`；暴露 `asr_check_model`/`asr_check_max_cer`（当 `asr_check_mode !== 'off'`）及头部“打开配置目录/重新加载”。

- [ ] **Step 6: Batch A 全量回归验证（里程碑验收点）**

Run（Windows 沙箱外 + `NotificationTimeoutSeconds: 90`）：
```powershell
.venv\Scripts\python.exe -m pytest tests -q
npm --prefix frontend run typecheck && npm --prefix frontend run build
```
Expected: 全部 330+ 后端单测 100% PASS，前端 typecheck & build 0 错。

- [ ] **Step 7: Commit**

```bash
git add app/ frontend/src/api/client.ts frontend/src/views/LibraryQueueView.vue frontend/src/views/SettingsView.vue tests/
git commit -m "fix(pipeline,library,settings): 补齐并发锁、暂停删除解锁、可取消导出、EPUB解析与设置书架闭环"
```

---

## Batch B：Wave 3 + Wave 4（视觉体系统一、无障碍、性能优化、架构拆分与测试基线）

---

### Task 12: 设计系统 2.0（对比度合规、暗色 `speakerColor`、字号阶梯、1100px 窄屏适配）

**Files:**
- Modify: `frontend/src/styles/ink-tokens.css`
- Modify: `frontend/src/utils/speakerColor.ts`
- Modify: `frontend/src/components/studio/SpeakerBadge.vue`
- Modify: `frontend/src/views/CastDictView.vue`（消除 `min-w-[1040px]` 横向裁切）
- Modify: `frontend/src/views/LibraryQueueView.vue`（消除 `min-w-[720px]` 裁切，进度条统一 `h-1.5 bg-studio-accent`）
- Modify: `frontend/src/views/ProofingView.vue`（统一蓝强调色与勾选框风格）
- Modify: `frontend/src/views/PlaygroundView.vue`（窄栏 260px 导出格式卡片不撑破对齐）

**Interfaces:**
- Produces: `speakerColor.ts` 输出 CSS 变量名或支持浅/深色自动切换的 `--speaker-hue-*` 样式，保证双主题 ≥4.5:1 WCAG AA 对比度

- [ ] **Step 1: 校准 `ink-tokens.css` 对比度与 `speakerColor.ts` 双主题调色板**

- 浅色 `--ink-text-tertiary: #64748B`（白底 4.6:1），暗色 `--ink-text-tertiary: #94A3B8`（深底 5.5:1）；
- 在 `ink-tokens.css` 定义 8 组 `--speaker-0..7-text/bg/border/dot`（浅色深字、深色采用 `#60A5FA`/`#22D3EE`/`#4ADE80`/`#FBBF24`/`#FB7185`/`#818CF8`/`#CBD5E1`/`#A3E635` 亮字），`speakerColor.ts` 改为返回对应 CSS 变量引用；
- 统一全站勾选框 `accent-[var(--studio-accent)]`、焦点环 `0 0 0 3px var(--studio-ring)`、内层圆角 `rounded-xl`。

- [ ] **Step 2: 提升微小字号与 1100px 窗口窄屏适配**

- 批量将关键正文/元信息/按钮的 `text-[10px]` / `text-[11px]` 提升至 `text-xs`（`12px`），仅纯数字小角标保留 `11px`；
- 调整 `CastDictView` 表格列宽至 `min-w-[820px]` 并将右侧操作列 `sticky right-0 bg-ink-surface`；调整 `LibraryQueueView` 章节表紧凑列宽使 `1100px` 下零横向滚动；修复 `PlaygroundView` `260px` 右栏下 3 列格式卡片高度齐平。

- [ ] **Step 3: 验证构建**

Run: `npm --prefix frontend run typecheck && npm --prefix frontend run build`
Expected: PASS。

- [ ] **Step 4: Commit**

```bash
git add frontend/src/
git commit -m "style(ui): 升级设计令牌 2.0 对比度与暗色角色调色板并适配 1100px 窄屏布局"
```

---

### Task 13: 控件统一、无障碍焦点陷阱、IME 修复、持久错误 Toast、`LogDrawer` & `TaskPopover` 增强

**Files:**
- Create: `frontend/src/composables/useFocusTrap.ts`
- Modify: `frontend/src/components/ConfirmModal.vue`, `FirstRunWizard.vue`, `PairModal.vue`, `LocalImportDrawer.vue`, `ShortcutsModal.vue`, `CastVoiceDrawer.vue`, `CastDictView.vue`, `LibraryQueueView.vue`
- Modify: `frontend/src/components/studio/StudioSelect.vue`（`useId()` 唯一 optionId + `event.isComposing` 守卫 + `id` 透传到 trigger button）
- Modify: `frontend/src/components/studio/VoicePicker.vue`（键盘 `↑/↓/Enter` 导航、打开期间锁定方向、共享 LRU 样音缓存）
- Modify: `frontend/src/composables/useFloatingPopover.ts`（`lockDirection` 选项、矮窗口高度夹紧不遮盖 `AudioBar`）
- Modify: `frontend/src/components/studio/WaveformCanvas.vue`（`interactive` 时提供 `role="slider"`、`tabindex="0"`、`ArrowLeft/Right` 步进 5%）
- Modify: `frontend/src/components/studio/PersonaVoiceDesignPanel.vue`（原生 `<select>` → `StudioSelect`）
- Modify: `frontend/src/views/SettingsView.vue`（原生 `<input type="range">` → `StudioSlider`、补齐 25 处 `<label for>`、顶部区块快捷锚点）
- Modify: `frontend/src/stores/appStore.ts` & `frontend/src/App.vue`（错误 Toast 持久驻留 + 复制/查看日志按钮 + 悬停暂停 + 最多 4 条）
- Modify: `frontend/src/components/LogDrawer.vue` & `desktop/supervisor.py:153-163`（手动上滚暂停自动滚动、级别过滤、独立频道请求状态、`since > self._seq` 重启自恢复）
- Modify: `frontend/src/components/TaskPopover.vue` & `app/desktop_api.py`（补齐 6 种 `KIND_LABELS` + `POST /api/desktop/tasks/clear` 清空已完成）

**Interfaces:**
- Produces:
  - `useFocusTrap(containerRef, openSource)`（打开自动聚焦首个可交互元素、Tab/Shift+Tab 循环、关闭还原焦点至 opener）
  - `POST /api/desktop/tasks/clear`（仅清除 `completed`/`failed`/`cancelled` 历史任务）

- [ ] **Step 1: 后端 `LogRingBuffer` 重启复位测试 + `tasks/clear` 测试**

在 `tests/test_desktop_batch1.py` 新增：
```python
def test_log_ring_buffer_resets_when_since_exceeds_current_seq(): ...
def test_clear_terminal_tasks_keeps_running_and_queued(): ...
```
运行确认 FAIL → 在 `desktop/supervisor.py` 与 `app/task_manager.py`/`app/desktop_api.py` 实现 → 复跑确认 PASS。

- [ ] **Step 2: 实现 `useFocusTrap.ts` 并全站接入 `<Teleport to="body">` 弹窗**

所有模态框与抽屉统一 Teleport 到 `body` 并绑定 `useFocusTrap`，确保无背景 Tab 逃逸且关闭还原焦点。

- [ ] **Step 3: 升级表单/浮层/波形/Toast/日志/任务组件**

按文件列表逐一完成：
- `CastVoiceDrawer` 与 `PersonaVoiceDesignPanel` 彻底消灭原生 `<select>`；`SettingsView` 彻底消灭原生 `<input type="range">` 并补 `<label for>` 与区块锚点；
- `StudioSelect` 加入 `if (event.isComposing || event.keyCode === 229) return;` 守卫与 `useId()`；
- `useFloatingPopover` 支持 `lockDirectionWhileOpen: true` 与视口安全夹紧；
- `VoicePicker` 接入键盘 `ArrowDown`/`ArrowUp`/`Enter` 选曲与模块级共享 LRU `sampleBlobCache`（上限 48 条，可按 `voiceId` 失效）；
- `App.vue` 错误 Toast 不自动消失，提供「复制」「打开日志」按钮，非错误 Toast 鼠标悬停暂停倒计时；
- `LogDrawer` 监听 `@scroll` 在离底 `>24px` 时自动暂停 `autoScroll` 并显示「回到底部」胶囊，增加 `ALL / WARN / ERROR` 过滤，每频道独立 `inFlight` 与 `clearGeneration`；
- `TaskPopover` 补齐 `import_voice_pack: "导入音色包"`、`registry_install: "安装在线音色"` 与「清空已完成」按钮。

- [ ] **Step 4: 验证全量测试与前端构建**

Run:
`.venv\Scripts\python.exe -m pytest tests/test_desktop_batch1.py -v`
`npm --prefix frontend run typecheck && npm --prefix frontend run build`
Expected: 全绿 PASS。

- [ ] **Step 5: Commit**

```bash
git add desktop/supervisor.py app/task_manager.py app/desktop_api.py frontend/src/ tests/test_desktop_batch1.py
git commit -m "feat(a11y,ux): 统一控件与焦点陷阱、修复 IME 与 VoicePicker 键盘导航并增强 Toast/日志/任务栏"
```

---

### Task 14: 术语去极客化、音色工坊降噪与大列表分页/防抖优化

**Files:**
- Modify: `frontend/src/utils/voiceLabels.ts`（统一术语映射表）
- Modify: `frontend/src/views/VoiceWorkshopView.vue`（折叠高级筛选、合并卡片标签至 2 行、降级“标准预设矩阵”至二级维护入口、48 条分页/加载更多 + 150ms 搜索防抖）
- Modify: `frontend/src/views/SettingsView.vue`（通俗化 V3/ASR/漏斗选角文案）
- Modify: `frontend/src/components/studio/VoiceDesignPanel.vue` & `VoiceClonePanel.vue`（去除 `"男声 M"`/`"青年 youth"` 英文后缀，统一中文文案 + 生成多候选进度 `第 i / N 条`）
- Modify: `frontend/src/components/LocalImportDrawer.vue`（千章列表分批渲染/虚拟窗口，避免一次性挂载 2,000+ DOM 节点）

- [ ] **Step 1: 统一用户可见中文术语与交互降噪**

- `VoiceWorkshopView` 默认折叠题材/质感/人设多维筛选芯片到「高级筛选（已选 N）」折叠栏，首屏立刻呈现音色卡片；每卡精简为「基础属性行 + 特征标签行」最多 2 行；将旧版“标准预设矩阵”改为顶栏右侧「旧版预设维护」按钮拉起模态框，主导航精简为 4 个清晰 Tab（`本地音色` / `在线广场` / `音色设计` / `声纹克隆`）；
- 为 `VoiceWorkshopView` 列表与 `VoicePicker` 搜索增加 150ms 防抖与按需切片渲染（默认渲染 48 项 + 滚动触底自动加载下一批，避免 500 张卡 + 500 个 Canvas Observer 卡顿）。

- [ ] **Step 2: 验证构建**

Run: `npm --prefix frontend run typecheck && npm --prefix frontend run build`
Expected: PASS。

- [ ] **Step 3: Commit**

```bash
git add frontend/src/
git commit -m "feat(ux,perf): 去极客化文案、音色工坊交互降噪与大列表防抖分批渲染"
```

---

### Task 15: 巨型 SFC 模块化拆分、异步路由拆包与历史遗留清理

**Files:**
- Create: `frontend/src/components/voices/`（`VoiceCatalogTab.vue`, `VoiceMarketplaceTab.vue`, `VoicePresetsModal.vue`, `VoiceAbTray.vue`, `VoiceEditDrawer.vue`, `VoiceRebakeModal.vue`）
- Create: `frontend/src/components/proofing/`（`ProofingHeader.vue`, `ProofingSegmentList.vue`, `ProofingBatchBar.vue`, `ProofingInspector.vue`, `useProofingShortcuts.ts`）
- Create: `frontend/src/components/settings/`（`SettingsEngineSection.vue`, `SettingsDirectorSection.vue`, `SettingsAudioSection.vue`, `SettingsSystemSection.vue`）
- Modify: `frontend/src/views/VoiceWorkshopView.vue`, `ProofingView.vue`, `SettingsView.vue`, `CastVoiceDrawer.vue`（拆出 `useCastVoiceAudition.ts` 与推荐/库列表子组件）
- Modify: `frontend/src/App.vue`（5 个非首屏视图改 `defineAsyncComponent` 按需加载）
- Modify: `frontend/src/api/client.ts`（删除重复死导出 `updateBookCast`）
- Modify: `app/main.py:450-465`（缺失 `frontend/dist` 时默认返回清晰构建提示而非静默托管旧版 `app/web/index.html`，保留 `BREEZE_LEGACY_WEBUI=1` 逃生开关）

- [ ] **Step 1: 按职责边界拆分 4 大巨型文件（单文件目标 `<600` 行）**

保持全部 Props/Emits/功能行为 100% 等价，仅做职责内聚拆分；每个子目录自成闭环。

- [ ] **Step 2: 启用视图级 `defineAsyncComponent` 拆分 558 KB 单体包**

在 `App.vue` 将 `LibraryQueueView`、`ProofingView`、`VoiceWorkshopView`、`CastDictView`、`SettingsView` 改为异步组件导入，保留 `KeepAlive`。

- [ ] **Step 3: 构建并验证分包产物与类型零错**

Run: `npm --prefix frontend run typecheck && npm --prefix frontend run build`
Expected: 0 类型错误；`frontend/dist/assets/` 产出多个按路由拆分的 JS chunk，主入口 chunk 体积显著小于原 558 KB。

- [ ] **Step 4: Commit**

```bash
git add frontend/src/ app/main.py
git commit -m "refactor(frontend): 拆分四大巨型 Vue 视图、启用异步路由分包并清理历史旧页回退"
```

---

### Task 16: 前端 `Vitest` 自动化测试基线、Tailwind 令牌门禁与桌面打包冷启动加固

**Files:**
- Modify: `frontend/package.json`（新增 `vitest`, `@vue/test-utils`, `happy-dom` 及 scripts: `test`, `lint:tokens`）
- Create: `frontend/vitest.config.ts`
- Create: `frontend/scripts/check-tailwind-tokens.mjs`
- Create: `frontend/src/__tests__/`：
  - `voiceWorkshopFilter.spec.ts`（性别大小写筛选 + 在线试听带 Secret Blob URL）
  - `audioBar.spec.ts`（单句失效保波形 vs 切章重置）
  - `proofingShortcuts.spec.ts`（`↑/↓` 同步、`R`、`Esc`、草稿守卫）
  - `studioSelectIme.spec.ts`（中文 IME `isComposing` 不误选）
  - `appStoreRevisions.spec.ts`（跨页 Revision 同步与冲突保护）
- Modify: `app/main.py:1255-1274`（移除导入期 `app = create_app()` 副作用，改由显式 factory / `__main__` 创建，保证 `SingleInstanceGuard` 先于数据库打开）
- Modify: `packaging/inkstudio.spec:165-191`（关闭 `upx=False`）
- Modify: `desktop/launcher.py:420-480`（端口冲突/uvicorn 退出早检测并弹原生 Win32 `MessageBoxW` 错误框；首次最小化到托盘显示一次性提示）
- Modify: `packaging/build_win.ps1`（预检 `npm` 与 `frontend/node_modules`，执行 `lint:tokens` + `vitest`）
- Test: `tests/test_desktop_batch1.py`（验证导入 `app.main` 不产生隐式数据库副作用）

- [ ] **Step 1: 搭建前端 `Vitest` 与静态 Tailwind 令牌校验门禁**

1. 安装开发依赖：`npm --prefix frontend install -D vitest @vue/test-utils happy-dom`。
2. 编写 `frontend/scripts/check-tailwind-tokens.mjs`：解析 `frontend/tailwind.config.ts` 的 `theme.extend.colors`/`boxShadow` 与 `ink-tokens.css` 的 `@layer components` 类名，扫描 `frontend/src/**/*.{vue,ts}` 所有 `ink-*`/`studio-*` 工具类，发现任何未定义令牌即打印文件路径与行号并 `process.exit(1)`。
3. 在 `frontend/package.json` 中配置：
   - `"test": "vitest run"`
   - `"lint:tokens": "node scripts/check-tailwind-tokens.mjs"`
   - `"build": "npm run lint:tokens && vue-tsc --noEmit && vite build"`

- [ ] **Step 2: 编写并跑通 5 组核心前端回归测试**

覆盖上述 5 个核心回归文件，断言具体行为。
Run: `npm --prefix frontend run test && npm --prefix frontend run lint:tokens`
Expected: 全部测试 PASS，0 未定义令牌。

- [ ] **Step 3: 桌面冷启动与打包加固**

1. `app/main.py:1259`：将导入期立即执行的 `app = create_app()` 改为 PEP 562 模块级延迟加载 `__getattr__(name)`（仅在访问 `app.main.app` 时按需缓存创建 `create_app()`），既保证 `uvicorn app.main:app` 100% 向后兼容，又确保 `desktop/launcher.py` 导入 `create_app` 时不会先于 `SingleInstanceGuard` 打开 SQLite 数据库或分配 HTTP 客户端；
2. `packaging/inkstudio.spec`：将两处 `upx=True` 改为 `upx=False`；
3. `desktop/launcher.py`：`wait_ready` 中检测 `_server._thread.is_alive()`，若端口占用或崩溃立即调 Win32 `MessageBoxW` 提示用户排查端口，避免静默白屏；
4. `packaging/build_win.ps1`：Step 1 前检查 `npm` 与 `frontend/node_modules`，并执行 `npm --prefix frontend run test`。

- [ ] **Step 4: 全栈终极验收**

Run（Windows 沙箱外 + `NotificationTimeoutSeconds: 180`）：
```powershell
Set-Location 'd:\Android_Project\Breeze_AudioBook_Atudio'
.venv\Scripts\python.exe -m pytest tests -q
npm --prefix frontend run lint:tokens
npm --prefix frontend run test
npm --prefix frontend run build
# 如需同时验证打包产物（含 _internal\bin\ffmpeg.exe）：
# powershell -ExecutionPolicy Bypass -File packaging\build_win.ps1 -SkipTests
```
Expected: 后端 pytest 100% PASS，前端 `lint:tokens` / `vitest` / `vue-tsc` / `vite build` 全部 0 错。

- [ ] **Step 5: Commit**

```bash
git add frontend/ app/main.py desktop/launcher.py packaging/ README.md tests/
git commit -m "test,chore(studio): 补建前端 Vitest 基线与 Tailwind 令牌门禁并加固桌面冷启动打包"
```
