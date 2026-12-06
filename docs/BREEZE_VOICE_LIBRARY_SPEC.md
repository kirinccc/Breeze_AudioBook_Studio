# Breeze Audiobook Studio 音色库专项升级规格说明书（200+ 演播级音色 + 在线广场 + 按需拉取）

- **目标仓库**：`kirinccc/breeze_audiobook_studio`
- **前置基线**：已完成 V3 升级（语速校准、分层 CFG、多维标签、角色换声抽屉 `CastVoiceDrawer.vue`、本地音色包导入器 `voice_pack_importer.py`）
- **文档定位**：本文档为可直接交付 AI Coding Agent 分批执行的工程规格书（SPEC）。所有架构边界、接口契约、并发安全规则与验收用例均已对齐当前仓库真实代码。

---

## 核心痛点与升级目标

1. **解决音色听感“怪”且缺“演播感”**：
   - 现有 36 个预设全靠单 Seed Voice Design 盲盒直出，未经多 Seed 筛优，容易发闷、怪腔或同质化；同时明确拒绝“日常路人读课文”式干声，追求**具备声优/播音/商业演播质感**的纯人声声线。
2. **扩充至 200+ 高区分度音色（个人/小范围自用定位）**：
   - **轨道一（30–40 个核心骨架）**：使用 `edge-tts` 精选商业级中文/方言/多语种神经音色（严格使用**中性平稳演播范文**，严禁强情绪文本做参考干声），固化为 `.breeze`；
   - **轨道二（160–170 个特色人设）**：使用 Breeze TTS 2 Voice Design（`cfg_scale = 4.0`）多 Seed 炼丹 + 轻量化声学初筛 + 本地 HTML 盲选网页（支持 `localStorage` 断点续标）人工把关区分度。
3. **免手动导入 + 在线广场 + 本地优先按需拉取**：
   - **在线音色广场**：零下载浏览筛选、通过后端缓存代理安全试听样音，支持单个安装、题材包安装、全量同步、增量检查更新与一键归档旧预设；
   - **导演自动选角（本地优先，缺口才拉在线）**：导演优先从本地未归档音色中选角；仅当本地无合适匹配（同性别池耗尽/同章全部占用，或本地最高分不足且在线候选明显更贴合）时，才选中在线广场音色，并在开章合成前自动批量下载到本地、合并执行单次无感重启后永久留存复用；
   - **用户手动换声（必须包含在线广场音色）**：在 `CastVoiceDrawer` 推荐候选与底部全库浏览器中，**无论本地音色是否充足，均同时展示未安装的在线广场音色**，支持在线预览样音，点击应用后自动下载安装、无感重启并重算。
4. **网络前提**：用户日常开启 VPN / 系统代理，可稳定访问 GitHub Releases / Hugging Face Dataset 静态直链。

---

## 一、不可违背的工程红线

1. **红线 A（旧书回放与 Cast 向后兼容）**：
   - 现有 36 个预设支持「归档/隐藏（`archived: true`）」，归档后不再参与新角色自动选角与默认列表展示，但**不得物理删除其 `.breeze` 文件**。
   - 归档过滤必须下沉至 `VoiceStore.merge_with_server_voices(..., include_archived: bool = False)`，但 **`worker._build_plan()` 构建 `valid_voice_ids` 传给 `cast_store.merge_cast(...)` 时必须使用包含已归档音色的全量本地 ID 集合**，严禁因归档把旧书已绑定的合法音色洗掉。
   - `/api/desktop/voices/{voice_id}/sample` 与单句重算对已归档音色必须保持放行。
2. **红线 B（优雅重启与引擎重载安全边界）**：
   - `breeze-server` 加载新落盘 `.breeze` 声纹需要重启进程。所有自动触发的重启必须经过**统一协调器**，严格满足：
     1. **同时等待批量推理与实时推理空闲**：调用 `worker.acquire_system_hold()`，等待 `worker.wait_slots_idle()` **并且** 等待 `RealtimePriorityGate.wait_for_idle()`（重启期间持有 hold 防止新推理抢入）；
     2. **同步等待引擎真正 Ready（`wait=True`）**：按需拉取/换声重算后调用重启**禁止**沿用 `wait=False` 直接返回就开跑合成，必须等待 `/health` 绿灯且通过 `provider.list_voices()` 确认目标 `voice_id` 已加载完成；
     3. **合并单次重启 & 避开预导演并发期**：单章缺失多个音色时必须先全部下载完再合并执行 **1 次**重启；检测与重启逻辑**必须放在 `StudioWorker.process_chapter()` 加载完 `segments` 之后、进入合成循环之前**，**严禁**放在 `_build_plan()` 中（因为 `_prefetch_loop()` 会在上一章合成期间后台并发调用 `_build_plan()`）；
     4. **非托管模式安全降级**：当 `supervisor is None` 或引擎处于 `external`（复用外部进程）/ `remote` 模式（即无法自动重启加载新 `.breeze`）时，导演自动选角不得选用未安装的在线音色；广场手动下载完成后仅标记 `needs_restart_for_voices` 并提示用户手动重启外部引擎。
3. **红线 C（完整性、原子落盘与冲突保护）**：
   - 所有远程下载的 `.breeze` 与 `.opus` 必须先写入同目录临时文件、校验 `sha256`（索引提供时强校验）与非空字节后原子 `os.replace`；
   - 远程 `voice_id` 必须通过 `VoiceStore.is_safe_voice_id()` 校验，禁止路径穿越；
   - **禁止静默覆盖用户自制音色**：若本地已存在同名 `voice_id` 且 `source == "custom"`，默认跳过并在结果中记录告警；升级既有 `source == "registry"` 音色时，必须保留用户本地已设置的 `favorite`、`default_cfg` 等偏好字段。
4. **红线 D（离线测试无外网依赖）**：
   - 所有 `pytest` 单元测试必须使用 Mock `httpx.AsyncBaseTransport` / Mock 对象模拟 `registry.json` 与 `.breeze` / `.opus` 下载，不得发起任何真实外网请求。
5. **红线 E（模型版本兼容标记）**：
   - `registry.json` 必须声明 `engine_compat`（当前为 `"breeze-tts-2"`）。若远程索引声明的 `engine_compat` 与当前引擎不兼容，客户端必须拒绝静默安装并向前端返回明确的不兼容提示，防止引擎加载崩溃。
6. **红线 F（VPN 代理一致性、防 SSRF 与样音 CORS 代理）**：
   - 区别于访问 `127.0.0.1` 的 `breeze_cpp.py`（`trust_env=False`），`RegistryStore` 的 `httpx.AsyncClient` **必须显式配置 `trust_env=True` 与 `follow_redirects=True`**（确保走系统 VPN 代理并兼容 GitHub Releases / HF 的 302 跳转）；
   - 所有远程 URL 仅允许 `https://`（仅在单测或显式本地开发允许 `http://127.0.0.1` / `http://localhost`，严禁 `file://` 等协议），并对响应体积做硬上限保护（`registry.json` ≤ 10 MB、`.breeze` ≤ 5 MB、`.opus` ≤ 2 MB）；
   - 前端「在线广场」与「换声抽屉」试听未安装音色时，**禁止浏览器直接请求外网 `sample_url`**（避免 GitHub Releases 缺少 CORS 头导致 `audioHub` 波形解码失败及代理不一致），统一走后端缓存代理端点 `GET /api/desktop/registry/voices/{voice_id}/sample`。

---

## 二、200+ 演播级音色的生产策略（轻依赖、双轨精炼）

面向个人/小范围自用定位，保持零重型 ML 依赖（不引入额外声纹嵌入模型），由双轨离线脚本 + 人工盲选 HTML 共同保证听感与区分度：

1. **轨道一：演播级神经语音转制骨架（30–40 个高辨识度核心音色）**
   - 使用可选依赖 `edge-tts`（`[project.optional-dependencies] factory = ["edge-tts>=6.1"]`），精选中文普通话主力演播音色（云希、云扬、云健、云枫、云皓、云夏、云泽、晓晓、晓伊、晓辰、晓涵、晓梦、晓墨、晓秋、晓睿、晓双、晓萱、晓颜、晓悠等）并适当扩展不同底模（`zh-HK`、`zh-TW`、`zh-CN-liaoning`、`zh-CN-shaanxi`、`MultilingualNeural` 中文演播音色）。
   - **严格克制 `pitch` 变调**：优先取每个底模的 `0Hz` 原生音色，仅对极少数辨识度强且不失真的男/女底模做轻微单向偏移（控制在 `[-6Hz, +6Hz]`），避免同一底模复制出多个听感撞脸的音色。
   - **严格使用中性平稳演播范文**：严禁使用暴怒、哭腔、夸张感叹等强情绪文本作为参考干声（否则 `.breeze` 会永久锁死情绪腔调），情绪全部交给推理时的 `instruction + cfg_scale` 驱动。
   - 脚本内置并发限速（默认串行或并发 ≤ 2）与指数退避重试，应对 `edge-tts` 偶发限流/403。
2. **轨道二：多 Seed 声优炼丹 + 轻量化声学初筛 + HTML 盲选（160–170 个特色人设音色）**
   - 覆盖网文高频细化人设矩阵（古风冷峻剑客、温润公子、阴柔谋士、沧桑宗主、嚣张纨绔、清冷师姐、元气少女、妩媚妖女、奶音童声、悬疑说书旁白、都市精英、老辣反派等）。
   - 按 Breeze TTS 2 官方推荐参数 **`cfg_scale = 4.0`**，每个设定生成 **4–6 个不同 Seed**。
   - 仅用 Python 标准库 + `ffmpeg` / `audio_post` 做自动声学初筛：剔除语速异常（`cps < 2.8` 或 `> 6.2`）、静音占比过高（`silence_ratio > 0.45`）、时长异常（`< 4.0s` 或 `> 12.0s`）或明显削波爆音的失败样本，并对保留候选按综合自然度打分排序。
   - 生成本地单页盲选 HTML（`review.html`）：
     - 候选按初筛分从高到低排序；
     - 支持快捷键 `Space` 播/停、`1–6` 选中最佳 Seed、`X` 整组淘汰、`Enter` / `→` 下一组、`←` 上一组；
     - **所有标注结果实时持久化到浏览器 `localStorage`**（刷新或关闭页面后重新打开可断点续标），最终一键导出 `selected_seeds.json` 供 `--bake-selected` 批量固化最终 `.breeze` 与 `.opus`。
3. **上线前冷启动压测门禁**：
   - 在批量发布 200+ 音色前，先使用 200 份测试 `.breeze` 实测 `breeze-server` 冷启动 warmup 时间与内存占用，确认远低于 `supervisor.warmup_timeout_sec`（当前默认 300s）且日常无感重启时间可接受。

---

## 三、分批执行规格（Batch 1 – Batch 4）

---

### Batch 1（P0）：远程音色注册表（RegistryStore）、统一重载协调器与旧音色归档

#### 1.1 目标文件
- `app/config.py`
- `config.example.yaml`
- `app/schemas.py`
- `app/task_manager.py`
- `app/store/voice_store.py`
- `app/store/registry_store.py`（新建）
- `app/engine_reload.py`（新建，或放在 `app/desktop_api.py` 同级并注入 `app.state`）
- `app/main.py`
- `app/desktop_api.py`
- `tests/test_voice_registry.py`（新建）

#### 1.2 配置与 Schema 扩展
1. **`StudioConfig`（`app/config.py` & `config.example.yaml`）**：
   ```python
   # -- Voice Registry (online catalog & auto-sync) --------------------
   voice_registry_urls: list[str] = field(default_factory=list)   # 在线 registry.json 订阅地址列表（靠前优先）
   auto_download_registry_voices: bool = True                     # 本地缺口时是否允许导演自动拉取在线音色
   auto_restart_engine_on_voice_install: bool = True              # 批量安装/自动拉取音色后是否自动无感优雅重启
   registry_cache_ttl_sec: int = 3600                             # registry.json 本地缓存有效期（秒）
   registry_fallback_min_local_score: int = 20                    # 本地最佳候选低于此分且在线明显更优时触发按需拉取
   registry_fallback_score_margin: int = 12                       # 在线最佳候选至少领先本地此分差才触发按需拉取
   ```
   - 同步确保 `config.py` 的保存/读取与 `SettingsView` 校验支持 `list[str]` 类型的 `voice_registry_urls`（对空字符串去重清洗）。
2. **`VoiceProfile`（`app/schemas.py`）与字段语义分工**：
   - 保持既有 `source: str = "custom"` 表示**安装渠道**（取值：`"preset" | "pack" | "registry" | "custom"`）；
   - 新增向后兼容字段：
     - `archived: bool = False`（归档/隐藏，默认不参与新角色选角与默认展示）
     - `registry_version: str = ""`（已安装的远程版本，用于增量更新比对）
     - `registry_source: str = ""`（来源注册表 `registry_id`）
     - `breeze_sha256: str = ""`（已安装 `.breeze` 校验和，辅助精确识别内容更新）
     - `origin_type: str = "custom"`（声纹生产工艺：`"neural_seed" | "design_curated" | "community" | "custom"`）
3. **`TASK_KINDS`（`app/task_manager.py`）**：
   - 在 `TASK_KINDS` 元组中新增 `"registry_install"`。
4. **标准 `registry.json` 契约**：
   ```json
   {
     "schema_version": 1,
     "registry_id": "breeze_studio_official_curated",
     "name": "Breeze 演播级音色库",
     "engine_compat": "breeze-tts-2",
     "updated_at": "2026-12-05T12:00:00Z",
     "version": "2026.12.05",
     "packs": [
       { "pack_id": "core_starter", "name": "核心基础包（推荐）", "description": "30 个高频旁白与主力角色", "count": 30 },
       { "pack_id": "narrator_core", "name": "核心旁白包", "description": "悬疑/古风/现代演播旁白", "count": 20 },
       { "pack_id": "xianxia_cast", "name": "古风仙侠剧组", "description": "剑客、宗主、师姐、谋士等", "count": 50 }
     ],
     "voices": [
       {
         "voice_id": "reg_m_adult_cold_sword_01",
         "version": "1.0.0",
         "name": "剑客·冷峻低沉",
         "description": "成年男声，低沉磁性，咬字干脆，极具古风演播质感。",
         "gender": "M",
         "age": "adult",
         "category": "character",
         "language": "zh",
         "is_narrator": false,
         "timbre_tags": ["低沉", "磁性"],
         "persona_tags": ["冷峻", "克制", "疏离"],
         "genres": ["古风", "悬疑"],
         "pack_name": "xianxia_cast",
         "pack_ids": ["core_starter", "xianxia_cast"],
         "origin_type": "design_curated",
         "sample_text": "风过长廊，他按住剑柄，目光平静地落在来人身上。",
         "base_cps": 4.5,
         "breeze_url": "https://.../breeze/reg_m_adult_cold_sword_01.breeze",
         "breeze_sha256": "...",
         "breeze_size_bytes": 184320,
         "sample_url": "https://.../samples/reg_m_adult_cold_sword_01.opus",
         "sample_sha256": "..."
       }
     ]
   }
   ```
   - 说明：`pack_ids`（可选列表）兼容单值 `pack_name`，允许一个精选音色同时归属 `core_starter` 与对应题材包。

#### 1.3 `RegistryStore` 核心能力（`app/store/registry_store.py`）
- **HTTP 客户端规范**：
  - 支持注入自定义 `transport: httpx.AsyncBaseTransport | None = None`（用于离线测试）；
  - 默认构造 `httpx.AsyncClient(trust_env=True, follow_redirects=True, timeout=...)`；
  - 强校验 URL Scheme（仅 `https://`，测试/本地开发允许 `http://127.0.0.1` / `http://localhost` / mock transport）与响应体积上限（`registry.json` ≤ 10MB、`.breeze` ≤ 5MB、`.opus` ≤ 2MB）。
- **多源拉取、按 URL 分片缓存与容错**：
  - 每个订阅 URL 按 `sha256(url)[:16]` 在 `<data_dir>/registry_cache/` 下独立保存 `<hash>.json` 与 `<hash>.meta.json`（含 `etag`、`fetched_at`、`url`、`registry_id`、`engine_compat`）；
  - 支持 `If-None-Match`（304 命中复用缓存）与 `force_refresh=True`；
  - **多源合并规则**：按 `voice_registry_urls` 顺序合并，靠前源的 `voice_id` 优先；单个源超时/网络失败/Schema 非法时记录到 `source_errors: list[{url, error}]`，不阻塞其余可用源；若 `engine_compat` 与当前引擎（`"breeze-tts-2"`）不匹配，标记 `compatible: false` 并拒绝静默安装。
- **本地状态 Diff**：
  - `diff_with_local(local_voices)` 标注每个远程音色状态：
    - `"not_installed"`：本地无对应 `.breeze` 文件或目录条目；
    - `"installed"`：本地已存在，且 `version` 与 `breeze_sha256`（若提供）一致，或本地为 `source == "custom"`（附加 `conflict_custom: true`）；
    - `"update_available"`：本地已安装且非 `custom`，但远程 `version` 变更或非空 `breeze_sha256` 变更。
- **并发下载与原子安装**：
  - `install_voices(voice_ids: list[str], *, concurrency: int = 4, on_progress=None, is_cancelled=None) -> dict[str, Any]`：
    - 校验每个 `voice_id` 符合 `VoiceStore.is_safe_voice_id()` 且目标源 `compatible == True`；
    - 跳过本地 `source == "custom"` 同名冲突音色并记入 `skipped_custom`；
    - 使用 `asyncio.Semaphore(concurrency)` 并发下载 `.breeze`（必选）与 `.opus`（可选，失败记告警不阻断 `.breeze`）；
    - 写入同目录临时文件 → 校验非空与 `sha256`（失败重试最多 2 次）→ `os.replace` 落盘到 `voices_dir/{voice_id}.breeze` 与 `voices_dir/samples/{voice_id}.opus`；
    - 调用 `VoiceStore` 写入/更新 `catalog_meta.json`：`source="registry"`、`registry_version`、`registry_source`、`breeze_sha256`、`origin_type`、`archived=False` 及完整多维标签；**更新既有条目时保留用户原有 `favorite` 与 `default_cfg`**；
    - 返回 `{installed: [...], updated: [...], skipped: [...], failed: [{voice_id, error}], needs_restart: bool}`。
- **样音按需缓存代理**：
  - `get_or_fetch_sample_opus(voice_id: str) -> bytes | None`：
    1. 若本地已装 `voices_dir/samples/{voice_id}.opus` 存在则直接返回；
    2. 否则查 `<data_dir>/registry_cache/samples/{voice_id}.opus`；
    3. 未命中则从远程 `sample_url` 下载、校验 `sample_sha256`（若提供）与 ≤ 2MB 上限后原子写入缓存并返回。

#### 1.4 统一引擎重载协调器（`app/engine_reload.py`）
- 封装类 `EngineReloadCoordinator(supervisor, worker, gate, provider)` 并挂在 `app.state.engine_reloader`（同时将引用注入 `StudioWorker`）：
  - `can_auto_restart() -> bool`：仅当 `supervisor is not None` 且 `supervisor.status()["managed"]` 为 `True`（排除 `external` / `remote` / `stopped`）时返回 `True`。
  - `async def graceful_restart(*, wait_ready: bool = True, expected_voice_ids: Sequence[str] = (), idle_timeout_sec: float = 120.0) -> dict[str, Any]`：
    1. 使用内部 `asyncio.Lock` 串行防重入，避免并发触发多次重启；
    2. 若 `not can_auto_restart()`：若 `supervisor is not None` 调用 `supervisor.mark_voices_changed()`，返回 `{"restarted": False, "reason": "unmanaged_engine"}`；
    3. 持有 `worker.acquire_system_hold()`（确保 `try/finally` 必释放），依次等待：
       - `await worker.wait_slots_idle(timeout=idle_timeout_sec)`
       - `await gate.wait_for_idle(timeout=idle_timeout_sec)`（若提供 `gate`）
       - 重启期间获取 `gate` 锁（或暂停接受实时合成），确保红线 B 零竞态；
    4. 执行 `await asyncio.to_thread(supervisor.restart, wait=wait_ready)`；
    5. 若 `wait_ready=True` 且 `expected_voice_ids` 非空：轮询 `provider.list_voices()`（短重试 3 次，间隔 0.5s），验证目标 `voice_id` 已在引擎侧可见，返回 `{"restarted": True, "loaded_voice_ids": [...], "missing_voice_ids": [...]}`。
  - 既有 `POST /api/desktop/engine/graceful-restart` 同步改用此协调器（前端点击“立即重启”可继续 `wait_ready=False` 非阻塞返回，后台仍严格等批量与实时 gate 空闲）。

#### 1.5 旧音色归档与 `VoiceStore` 更新（`app/store/voice_store.py`）
- `VoiceStore.save_voice_metadata(...)` 与 `update_voice_metadata(...)` 支持持久化 `archived`、`registry_version`、`registry_source`、`breeze_sha256`、`origin_type`（其中 `update_voice_metadata` 允许用户改 `archived`，拒绝随意篡改 `breeze_sha256`）。
- 新增 `VoiceStore.set_archived(voice_ids: Sequence[str], archived: bool) -> list[str]`：批量修改并返回实际生效的 `voice_id` 列表，**绝不删除磁盘上的 `.breeze` / `.opus` 文件**。
- `VoiceStore.merge_with_server_voices(..., include_archived: bool = False)`：
  - 默认过滤 `archived == True`；
  - `GET /v1/voices` 新增查询参数 `include_archived: bool = False` 透传；
  - `GET /api/desktop/voices/facets` 默认只统计未归档音色（支持 `?include_archived=true`）。

#### 1.6 新增后端 REST 接口（`app/desktop_api.py`）
- `GET /api/desktop/registry/voices`：
  - 查询参数：`refresh: bool = False`、`pack_id: str | None`、`status: str | None`（`all | not_installed | installed | update_available`）、`gender`、`age`、`genre`、`timbre`、`persona`、`search`；
  - 返回：`{ voices, packs, facets, update_count, installed_count, total_count, compatible, engine_compat, source_errors, can_auto_restart, updated_at }`。
- `GET /api/desktop/registry/voices/{voice_id}/sample`：
  - 通过 `RegistryStore.get_or_fetch_sample_opus(voice_id)` 返回 `audio/ogg`（带 `Cache-Control: public, max-age=86400`），供前端零下载试听与波形解码。
- `POST /api/desktop/registry/install`：
  - 请求体：`{ voiceIds?: string[], packId?: string, syncAll?: boolean, updatesOnly?: boolean, autoRestart?: boolean }`；
  - 通过 `DesktopTaskManager.submit("registry_install", runner, exclusive_inference=False, dedupe_key="registry_install")` 异步执行：
    - **关键**：下载阶段设 `exclusive_inference=False` 不阻塞后台正在合成的章节；
    - 全部下载完成后，若 `needs_restart` 为 True：先 `supervisor.mark_voices_changed()`；若请求 `autoRestart`（未传则取 `config.auto_restart_engine_on_voice_install`）且 `engine_reloader.can_auto_restart()`，调用 `engine_reloader.graceful_restart(wait_ready=True, expected_voice_ids=installed_ids)`。
- `POST /api/desktop/voices/archive-batch`：
  - 请求体：`{ voiceIds?: string[], archiveDefaultPresets?: boolean, archived: boolean }`；
  - 当 `archiveDefaultPresets=True` 时，自动匹配 `DEFAULT_VOICES` 中的 `voice_id` 集合及 `source == "preset"` 的本地音色进行批量归档/恢复，返回 `{ updated: string[], count: int, archived: bool }`。

#### 1.7 验收测试（`tests/test_voice_registry.py`）
- **T1（缓存、多源与兼容性）**：Mock `ETag` 304 缓存命中、强制刷新、`diff_with_local` 三态判定、多源优先级与单源失败降级（`source_errors`）、`engine_compat` 不兼容拦截。
- **T2（完整性、安全与冲突保护）**：验证 `sha256` 校验与损坏文件拦截、非法 `voice_id` 拒绝、`source == "custom"` 冲突保护、更新既有 `registry` 音色时保留本地 `favorite` / `default_cfg`。
- **T3（样音代理与归档兼容）**：验证 `/api/desktop/registry/voices/{voice_id}/sample` 缓存命中与透传；验证 `archived=True` 后默认不在 `/v1/voices` 出现、`.breeze` 文件仍在磁盘、传 `include_archived=True` 可查出且 `valid_voice_ids` 仍包含它。
- **T4（重载协调器安全）**：验证协调器同时等待 `worker` slots 与 `RealtimePriorityGate` 空闲后再 `restart(wait=True)`，并在非托管模式下安全返回 `restarted=False`。

---

### Batch 2（P0）：导演“本地优先、缺口按需拉取” + 换声自动安装联动

#### 2.1 目标文件
- `app/pipeline/director.py`
- `app/pipeline/worker.py`
- `app/desktop_api.py`
- `app/main.py`
- `tests/test_registry_ondemand_casting.py`（新建）

#### 2.2 核心逻辑规格

1. **`director.py` 适配 `reg_*` 前缀与混合评分**：
   - 更新 `_has_modern_char_voices()`：识别 `voice_id.lower().startswith(("char_", "reg_"))`，防止归档旧 `char_*` 后误把历史 `voc_*` 老音色放回选角池。
   - 扩展 `_VoiceInfo` 与 `ScoredVoiceCandidate`：增加 `installed: bool = True`、`sample_url: str = ""`、`registry_source: str = ""`（向后兼容默认值）。
   - **导演自动选角策略（严格实现“本地优先，缺口才拉在线”）**：
     - 入口接收 `local_voices`（未归档本地音色）与可选 `registry_voices`（仅当 `config.auto_download_registry_voices=True` 且 `engine_reloader.can_auto_restart()` 时由 `worker` 传入未安装在线音色）；
     - 为某个**新角色**选角时，按以下顺序决策：
       1. 先仅在 `local_voices` 中运行 `rank_voices_for_character(...)`；
       2. 判断本地是否“可用且足够匹配”：
          - 存在同性别（或适用性别）且**未被本章其他角色占用**（`occupied_by` 为空）的本地候选，**并且**本地第一名分数 `local_best.score >= config.registry_fallback_min_local_score`；
          - 若满足，再与 `registry_voices` 最高分 `remote_best.score` 对比：只有当 `remote_best.score - local_best.score >= config.registry_fallback_score_margin` 时才改选在线；否则直接选用 `local_best`（零下载、零重启）。
       3. 若本地无合适候选（同性别池为空、或本章已被全部占用、或 `local_best.score < registry_fallback_min_local_score`），则从 `registry_voices` 中取最高分可用音色（选中后标记为待拉取）。
     - **旁白选角**：若用户未显式锁定旁白且本地无可用未归档旁白音色，允许从在线 Registry 的 `is_narrator=True` 音色中兜底拉取。
   - **用户手动换声推荐（`rank_voices_for_character`）**：
     - 与自动选角不同，前端 `CastVoiceDrawer` 调用推荐接口时，**始终合并本地未归档音色 + 在线未安装音色一起打分返回**，让用户在抽屉里直接看到全局最贴合的在线音色（每条推荐附带 `installed: bool`、`sampleUrl: str`、`packName: str`）。

2. **`worker.py` 开章前批量按需拉取 + 单次等待式重启 + 降级回写**：
   - **构建 `valid_voice_ids`（严守红线 A）**：
     - 在 `_build_plan()` 中：
       - `all_local_voices = voice_store.merge_with_server_voices(server_voices, include_archived=True)` → 用于构造 `valid_voice_ids`（叠加已安装与候选在线 ID），确保旧书已绑定的归档音色绝不被 `cast_store.merge_cast` 洗掉；
       - `active_local_voices = [v for v in all_local_voices if not v.archived]` → 作为导演本地候选池。
   - **开章前统一拉取入口（放在 `process_chapter()`，绝不放 `_build_plan()`）**：
     - 在 `process_chapter()` 完成 `plan` 加载（无论来自实时 `_build_plan`、`_prefetch_loop` 缓存命中还是断点续跑）并构造 `segments` 之后、进入 `pending` 合成循环之前：
       1. 收集本章所有 `pending` 分句中引用到的 `voiceId`；
       2. 过滤出“不在本地已落盘 `.breeze`（且不在 `provider.list_voices()`）但存在于 `RegistryStore` 索引中”的去重集合 `missing_voice_ids`；
       3. 若 `missing_voice_ids` 非空：
          - 更新章节状态/进度提示（如 `message="正在下载本章所需音色..."`）；
          - 调用 `registry_store.install_voices(missing_voice_ids)` 一次性并发下载；
          - 对成功落盘的集合 `downloaded_ids`：调用 `await self.engine_reloader.graceful_restart(wait_ready=True, expected_voice_ids=downloaded_ids)`，合并执行 **1 次**等待式重启；
          - **失败/未加载降级与状态一致性回写**：对仍下载失败或重启后未加载成功的 `failed_voice_ids`：
            - 为每个受影响角色在本地已装未归档音色中通过 `rank_voices_for_character` 选出同性别最高分替代音色 `fallback_voice`（若全本地为空则退回任意可用本地音色）；
            - 同步替换内存中当前章所有对应 `segments` 的 `voiceId` / `voiceName`；
            - 同步回写落盘 `plan.json`；
            - 对未锁定（`lockedByUser == False`）的对应 `cast_store` 角色同步更新为 `fallback_voice`，并记录 `WARNING` 日志，**绝不阻塞整章失败**。

3. **角色换声推荐与重算接口联动（`app/desktop_api.py`）**：
   - `GET /api/desktop/books/{book_hash}/cast/{character_name}/recommendations`：
     - 新增查询参数 `include_registry: bool = True`；
     - 合并本地未归档音色与在线未安装音色（带 `installed: bool`、后端代理试听路径 `sampleUrl: "/api/desktop/registry/voices/{id}/sample"`、以及 `timbreTags` / `personaTags` / `genres` / `packName`）；
     - 对旁白角色 `_narrator_recommendations` 同样纳入在线 `is_narrator=True` 音色。
   - `POST /api/desktop/books/{book_hash}/cast/{character_name}/regen-all`：
     - **顺序修正（防止产生幽灵锁定）**：若目标 `voiceId` 不在本地但存在于在线 Registry：
       - **不要**在提交任务前就把未安装 `voiceId` 锁进 `cast_store`；
       - 在异步 `runner(ctx)` 内部依次执行：
         1. `ctx.update(message=f"正在下载在线音色 {voice_id}...")` → 调用 `registry_store.install_voices([voice_id])`（下载失败直接任务报错返回，不污染 `cast_store`）；
         2. `ctx.update(message="正在重启引擎加载新声纹...")` → 调用 `engine_reloader.graceful_restart(wait_ready=True, expected_voice_ids=[voice_id])`（若非托管模式则明确报错提示需先手动重启引擎）；
         3. 安装并加载成功后，再按 `lockCast` 规则写入正确的 `voice_id` / `voiceName` 到 `cast_store` 并 `invalidate_pending_plans(book_hash)`；
         4. `ctx.update(message=f"正在重算 {character_name} ...")` → 逐句执行 `worker.regenerate_segment(...)`。

#### 2.3 验收测试（`tests/test_registry_ondemand_casting.py`）
- **T5（本地优先原则）**：本地已有匹配同性别且高分音色时，验证导演直接复用本地，不触发下载也不触发重启。
- **T6（本地缺口按需拉取 + 单次重启）**：本地仅有 2 个旁白音色、在线 Registry 有多个角色音色，验证导演自动选中在线音色，`process_chapter` 在开章前批量下载 3 个缺失音色且仅触发 **1 次** `graceful_restart(wait_ready=True)` 后完成整章合成；且第二章再出现同角色时零下载零重启。
- **T7（Prefetch 命中安全边界）**：模拟 `_prefetch_loop` 提前生成含未安装在线音色的 `plan.json`，验证 `_prefetch_loop` 期间 **0 次重启**，直到下一章 `process_chapter` 开跑前才触发下载与重启。
- **T8（下载失败降级与一致性）**：模拟下载超时/失败，验证自动降级至本地同性别可用音色，同步更新 `plan.json` 与未锁定 `cast_store`，且旧书已绑定的归档音色在跨章时不被 `valid_voice_ids` 洗掉。
- **T9（`regen-all` 原子顺序）**：验证对未安装在线音色调用 `regen-all` 时，若下载失败则 `cast_store` 不被污染；下载成功后自动加载、锁定并完成重算。

---

### Batch 3（P0）：前端「在线音色广场」、换声抽屉联动与设置页

#### 3.1 目标文件
- `frontend/src/api/client.ts`
- `frontend/src/views/VoiceWorkshopView.vue`
- `frontend/src/components/studio/CastVoiceDrawer.vue`
- `frontend/src/views/SettingsView.vue`

#### 3.2 前端功能规格

1. **API 客户端封装（`frontend/src/api/client.ts`）**：
   - 补全 `VoiceProfile` 新字段（`archived?`, `registry_version?`, `registry_source?`, `origin_type?`）；
   - 新增类型与方法：`getRegistryVoices(params)`、`registryVoiceSampleUrl(voiceId)`、`installRegistryVoices(payload)`、`archiveVoicesBatch(payload)`；
   - `castRecommendations` 支持传入 `includeRegistry: true`，响应项补充 `installed?: boolean`、`sampleUrl?: string`、`packName?: string`。

2. **`VoiceWorkshopView.vue` 新增「在线广场」Tab + 本地归档管理**：
   - `WorkshopTab` 扩展为 `"all" | "marketplace" | "defaults" | "design" | "clone"`（新增「在线广场」Tab，带待更新数量红点徽标）。
   - **「在线广场」Tab**：
     - 顶部工具条：
       - 「检查更新」按钮（`refresh=true`）+ 待更新数量红点徽标；
       - 「一键更新全部」（`updatesOnly: true`，有更新时高亮）与「同步全部（200+）」（`syncAll: true`，弹出二次确认提示体积与预计耗时）；
       - 题材包快捷安装胶囊（优先置顶「核心基础包（推荐）」，其次各题材包，显示 `已装 / 总数`，一键安装整包）；
       - 若后端返回 `source_errors` 或 `compatible === false`，顶部显示清晰警示条。
     - 多维筛选栏：性别、年龄、题材、声学质感、人设气质、安装状态（全部 / 未安装 / 已安装 / 可更新）+ 搜索框。
     - 音色卡片：
       - **零下载在线试听**：播放按钮统一请求 `api.registryVoiceSampleUrl(voice.voice_id)`（后端缓存代理，兼容 `audioHub` 互斥播放与波形渲染）；
       - 状态按钮：「安装」/「更新」/「已安装」/「自定义冲突（已保护）」；安装走后台任务并在完成后自动刷新本地音色列表与引擎状态。
   - **「全部音色（本地）」Tab**：
     - 顶部新增「显示已归档」开关（切换 `include_archived`）与**「一键归档旧版默认音色」**按钮（弹出 `ConfirmModal` 展示实际匹配的旧预设数量，确认后调 `/api/desktop/voices/archive-batch`），支持对已归档音色单个或批量恢复。

3. **`CastVoiceDrawer.vue` 必须联动在线广场音色**：
   - 打开抽屉时请求 `castRecommendations(..., { includeRegistry: true })` 并加载在线广场缓存音色，**推荐候选区与底部全库浏览器均合并展示本地未归档音色 + 未安装在线音色**（后者显示「在线」角标，并支持按“全部 / 仅本地 / 在线广场”快速切换）。
   - **未安装音色试听体验**：
     - 点击未安装在线音色的试听按钮时，自动走样音预览（请求 `api.registryVoiceSampleUrl(voiceId)`），不向本地 `breeze-server` 发 `live` 实时合成请求，并在试听条旁提示“在线样音预览，点击应用后自动下载”。
     - 多候选盲听对比（Batch Audition）遇到未安装候选时，同样自动使用其在线样音 URL 参与对比，不报错。
   - **应用与重算流程**：
     - **整章 / 整书换声（`scope: "chapter" | "book"`）**：直接调用 `regen-all`，抽屉顶部实时轮询任务 `message` 展示阶段流转（`正在下载在线音色 → 正在重启引擎加载新声纹 → 正在重算 3/12 句`），完成后刷新 `appStore` 本地音色列表；
     - **单句换声（`scope: "segment"`）**：若选中音色 `installed === false`，前端**先调用 `installRegistryVoices({ voiceIds: [targetVoiceId], autoRestart: true })` 并轮询该安装任务完成**（在抽屉顶部显示下载与加载状态），安装成功后再调用 `regenerateSegment(...)`，避免同步 HTTP 请求超时。

4. **`SettingsView.vue`**：
   - 新增「在线音色源」设置卡片：
     - 多行文本/列表编辑器维护 `voice_registry_urls`（带 URL 格式校验提示）；
     - 开关：`auto_download_registry_voices`（“本地无合适音色时允许导演自动拉取在线音色”）；
     - 开关：`auto_restart_engine_on_voice_install`（“安装新音色后自动无感重启引擎加载”）。

---

### Batch 4（P1）：200+ 演播级音色离线生产与静态发布工具链

#### 4.1 目标文件
- `pyproject.toml`（新增可选依赖组 `[project.optional-dependencies] factory = ["edge-tts>=6.1"]`）
- `scripts/harvest_neural_voices.py`（新建）
- `scripts/refine_voice_design.py`（新建）
- `scripts/publish_voice_registry.py`（新建）
- `scripts/voice_factory_presets/`（新建，存放轨道一配置 JSON 与轨道二 160+ 人设矩阵 JSON）
- `tests/test_voice_factory_scripts.py`（新建，离线单测覆盖初筛指标、HTML 生成、`registry.json` 打包与 SHA256 计算）

#### 4.2 工具链规格

1. **`scripts/harvest_neural_voices.py`（轨道一：30–40 个演播骨架转制工厂）**：
   - 读取 `scripts/voice_factory_presets/neural_skeletons.json`（精选 30–40 个高辨识度中文/方言/多语种 `edge-tts` 配置，`pitch` 严格克制在 `[-6Hz, +6Hz]` 且优先 `0Hz`）。
   - **所有配置强制使用中性平稳、30–38 字的标准演播范文**（拒绝强情绪参考文本），并内置请求限流（间隔 0.5–1.5s）与指数退避重试（应对 `edge-tts` 限流/403）。
   - 通过 `ffmpeg` / `audio_post` 自动清洗首尾静音、校验时长（5.0–10.5s）与 RMS 响度、串行调用本地 `breeze-server`（`/v1/voices` 注册后读取或复制对应 `.breeze`）、合成 48 kHz `.opus` 样本并计算 `base_cps`。
   - 支持 `--dry-run`、`--only <id1,id2>`、断点续跑（跳过已产出目录），输出标准中间产物目录（`breeze/`、`samples/`、`meta.json`）。

2. **`scripts/refine_voice_design.py`（轨道二：160–170 个人设多 Seed 炼丹与盲选工具）**：
   - 读取 `scripts/voice_factory_presets/design_personas.json`（涵盖 160–170 个按题材/性别/年龄/气质/质感分层的细化人设，描述遵循 Breeze TTS 2 自然中文演播格式）。
   - **阶段 A（生成与自动初筛，`--generate`）**：
     - 严格以 **`cfg_scale = 4.0`** 为每个设定生成 `N` 个不同 Seed（默认 5 个），支持断点续跑与 `--only` 分批跑；
     - 仅依赖标准库 + `ffmpeg` / `audio_post` 做自动声学初筛：剔除 `cps < 2.8` 或 `> 6.2`、`silence_ratio > 0.45`、时长 `< 4.0s` 或 `> 12.0s`、峰值削波异常的样本，对保留候选计算综合自然度分并降序排列；
     - 自动生成自包含本地单页盲选页面 `review.html`：
       - 按初筛分排好每组候选，展示声学指标（时长、`cps`、静音比）；
       - 键盘快捷键：`Space` 播/停、`1–6` 选最佳 Seed、`X` 淘汰整组、`Enter` / `→` 下一组、`←` 上一组；
       - **所有选择实时写入 `localStorage`**（关闭重开不丢进度），顶部显示 `已完成 / 总组数` 与筛选器（全部 / 未标 / 已淘汰），支持一键导出 `selected_seeds.json`。
   - **阶段 B（批量固化，`--bake-selected selected_seeds.json`）**：
     - 仅对人工选定的最佳 Seed 批量调用本地 `breeze-server` 固化最终 `.breeze` 与 48 kHz `.opus` 样音，计算 `base_cps` 并输出与轨道一完全一致的标准中间目录结构。

3. **`scripts/publish_voice_registry.py`（静态注册表打包与冷启动自检发布器）**：
   - 合并轨道一 + 轨道二中间目录，校验 `voice_id` 唯一性与合法性（`is_safe_voice_id`）、所有必填 5 维标签非空、`origin_type` 合法；
   - 自动计算全部 `.breeze` 与 `.opus` 的 `sha256` 与字节大小；
   - 自动按 `pack_ids` / `pack_name` 汇总生成 `packs` 摘要（含推荐的 30 音色 `core_starter` 包）；
   - 按 `--base-url`（如 `https://huggingface.co/datasets/<user>/<repo>/resolve/main` 或 GitHub Releases 资产前缀）生成标准 `registry.json` 与待上传发布目录；
   - 提供 `--bench-local-voices <count>` 可选子命令/参数，用于在发布前生成测试目录辅助压测 `breeze-server` 加载 200+ `.breeze` 的冷启动耗时。

---

## 四、最终验收标准与 AI Coding Agent 启动指令

### 最终验收清单
1. 后端全量回归：`python -m pytest tests -q` 全部通过（含新建的 `test_voice_registry.py`、`test_registry_ondemand_casting.py`、`test_voice_factory_scripts.py`），且全程无真实外网请求。
2. 前端生产构建：`cd frontend && npm run build` 零错误通过。
3. 手工端到端核验：
   - 配置一个本地/远程 `registry.json` URL 后，在「在线广场」可零下载筛选并试听样音（走后端缓存代理、波形正常渲染）；
   - 一键归档旧版 36 个默认音色后，新书选角不再选中旧预设，但旧书已绑定章节仍可正常回放与重算；
   - 新书开跑时本地有合适音色优先用本地（零重启），本地缺口时自动批量下载缺失音色并仅执行 1 次等待式无感重启后完成合成；
   - 在 `CastVoiceDrawer` 换声时可看到并试听未安装的在线广场音色，应用后自动下载、加载并完成重算。

### 一键启动指令（复制给 AI Coding Agent）

> 请完整阅读 `docs/BREEZE_VOICE_LIBRARY_SPEC.md`，严格遵守第一章的所有工程红线（A–F），按 **Batch 1 → Batch 2 → Batch 3 → Batch 4** 的顺序分批实现。
>
> 执行要求：
> 1. 每个 Batch 动手前先核对目标文件中的既有符号与调用方，避免破坏现有测试与契约；
> 2. 特别注意红线 A（`valid_voice_ids` 必须包含已归档音色）、红线 B（`EngineReloadCoordinator` 同时等待批量与实时 gate 空闲、`wait_ready=True`、绝不在 `_build_plan` 中重启、非托管模式降级）、红线 F（`RegistryStore` 显式 `trust_env=True` + `follow_redirects=True`、样音走后端缓存代理）；
> 3. 每完成一个 Batch，补齐对应单元测试并先跑该 Batch 定向测试，通过后再跑 `python -m pytest tests -q`（涉及前端的 Batch 同时运行 `cd frontend && npm run build`），确认零失败后再进入下一批。
