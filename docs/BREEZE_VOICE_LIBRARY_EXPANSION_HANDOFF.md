# Breeze Audiobook Studio 本地音色库扩充与「人设定声」交接文档

- **代码仓库**：`D:\Android_Project\Breeze_AudioBook_Atudio`（基线提交：`5f6338e`，当前工作区包含本轮改动及前置未提交改动，尚未 `git commit`）
- **关联本地资产**：
  - 音色库目录：`D:\Ant_Project\breeze-tts2-local\voices`（`*.breeze`、`samples/*.opus`、`catalog_meta.json`）
  - 推理引擎：`D:\Ant_Project\breeze-tts2-local\bin\breeze-tts-2-v0.1.7-windows-x64-vulkan\breeze-server.exe`（RTX 4060 Laptop 8GB / Vulkan0）
  - 工厂中间产物与质检报告：`D:\Android_Project\Breeze_AudioBook_Atudio\data\voice_factory\`（已 gitignore）
  - 本地离线 ASR 模型缓存：`D:\Android_Project\Breeze_AudioBook_Atudio\data\models\faster-whisper-tiny`（已 gitignore）
- **交接时间**：2026-12-06
- **当前总进度**：**本地音色库扩充（99 活跃精品 + 30 归档兼容，磁盘与目录 1:1 对齐）、三道质检 + 人工听审、精修页「按小说人设量身捏音色」前后端闭环及定向单测/前端构建已全部完成。**

---

## 一、需求基线与不可违背的工程红线（新会话必读）

1. **核心审美定位**：
   - 标杆为 **「番茄 AI 多人有声书」的品质升级版**：干净、克制、商业听书朗读感；旁白可偏硬朗稳重，对白要自然耐听。
   - **明确排除**：现实路人干声（生活化太重出戏）、二游/动漫配音腔（端着演戏出戏）、传统真人多人广播剧拿腔拿调。
2. **数量与演进策略**：
   - 采用 **「~100 纯精品本地常驻起步 + 精修按人设现捏自然生长至 150+」**，不为了凑数塞次品。
   - 个人纯本地自用定位，全部音色常驻本地 `voices/` 目录（已实测 `breeze-server` 一次性加载 150 个 `.breeze` 冷启动 `/health` 90.13s、`/v1/voices` 仅 **0.002s**）。
3. **红线 A（旧书兼容，严禁物理删除旧 `.breeze`）**：
   - 原有 30 个旧预设（6 个 `voc_*` + 24 个 `char_*`/`narr_*`）已通过 `archived: true` 归档隐藏，磁盘 `.breeze` 文件完整保留，保证旧书 `cast` 绑定与回放 100% 兼容，新书选角不会选中旧预设。
4. **红线 B（现代音色前缀约束）**：
   - `app/pipeline/director.py` 中 `_has_modern_char_voices()` 仅识别 `char_` 与 `reg_` 前缀；所有新增音色统一使用 `reg_` 前缀（微软骨架 `reg_m_*`/`reg_f_*`，云端采血 `reg_bc_*`），确保自动压制历史 `voc_*`。
5. **红线 C（安全与密钥隔离）**：
   - 严禁将任何云端 API Key（`BREEZE_CLOUD_API_KEY`、`llm_api_key`）写入代码库、日志或 JSON 产物；本轮临时 key 文件已删除。
6. **红线 D（听音审核分工）**：
   - 代码编写与单测委派 DSH，但**音频主观听感审核绝不外包给 DSH**，必须由支持音频多模态的主模型直接读取 `.wav` 抽审或由用户把关。
7. **红线 E（本机 Windows 网络 / 依赖避坑）**：
   - 本机系统代理 `127.0.0.1:7897` 对直连 HTTPS/HF 易触发 `SSL: UNEXPECTED_EOF_WHILE_READING`；请求 `https://api.breeze.blue` 与 `127.0.0.1:8080` 须用 `trust_env=False`；
   - `.venv`（Python 3.14.7）下 `av==19.0.2` 与 `faster-whisper==1.2.1` 的 `av.open(..., metadata_errors=...)` 不兼容，已在 `scripts/voice_qc.py` 中改用 `wave + numpy` 直接喂 16kHz float32 数组绕过 PyAV，并固定 `initial_prompt="以下是普通话简体中文句子。"` 防止 Whisper 输出繁体拉高 CER；
   - 离线 ASR 务必显式传本地目录 `data/models/faster-whisper-tiny` 且锁定 `device="cpu", compute_type="int8"`，绝不抢占 RTX 4060 显存。

---

## 二、本地音色库现状（已落盘验收）

### 1. 磁盘与元数据对齐
- `D:\Ant_Project\breeze-tts2-local\voices\*.breeze`：**129** 个
- `D:\Ant_Project\breeze-tts2-local\voices\catalog_meta.json`：**129** 条（**99 活跃 + 30 归档**，磁盘与目录 1:1 零差异）
- 来源构成（99 活跃）：
  - **云端 Breeze Blue 采血（`origin_type="cloud_breeze_seed"`）**：**85** 个（总消耗约 **630 积分**，原 7,000 积分账户尚余约 **6,370 积分**）
  - **微软免费骨架（`origin_type="neural_seed"`）**：**14** 个（`edge-tts` 已下线的部分偏门音色自动跳过）

### 2. 活跃音色分布（99 个）
| 分类 | 数量 | 明细 |
| :--- | :---: | :--- |
| **旁白主力** | **18** | 男旁白 **11**（youth 2 / adult 7 / middle 1 / elder 1）、女旁白 **7**（adult 7） |
| **青年男（对白）** | **18** | 含 `青葱电台`、`晨光记录员`、`暖阳叙事者`、`虚空执事`（AI/系统风）等 |
| **成年 / 中年男** | **13** | adult 11 + middle 2（含 `麦田`、`旷野牧歌`、`闽南儒雅书生` 等） |
| **少女 / 青年女** | **19** | 含 `素言叙事`、`热血辩才` 等 |
| **成年 / 熟女** | **16** | adult 13 + middle 3 |
| **长者男女** | **9** | 男老者 5 + 女老者 4 |
| **童声** | **6** | 男童 4 + 女童 2 |

### 3. 质检与主模型亲耳抽审处置记录
完整机审数据见 `data/voice_factory/full_qc_summary.json`（全量 CPU F0 + 30 维频谱指纹查重 + 28 条定向本地克隆 GPU 试念 & 本地 Whisper ASR 复核 + 15 条重点/边缘音频人工耳审）：
- **已淘汰并清理出本地目录（8 条）**：
  - `reg_bc_char_m_adult_jyaht7vcv5`（京城百事通，16.8s 评书拉腔过重）
  - `reg_bc_char_m_adult_q3ujeuupz8`（晨间活力主播，电视喊麦腔）
  - `reg_bc_char_m_adult_u8xu2qqqts`（砚边沉思者，拉长音端腔重）
  - `reg_bc_char_m_elder_z6ync9etjm`（莫高守望者，20.9s 气若游丝）
  - `reg_bc_narr_f_elder_26baw8pafp`（吴韵雅集，2.23 CPS 过慢 + 重吴语口音）
  - `reg_m_yunxi_suspense_34`（与 `reg_m_yunxi_narrator_01` 相似度 0.9935，同底模重复）
  - `reg_m_hk_wanlung_25`、`reg_f_hk_hiugaai_24`（粤语底模读普通话串味，CER 0.62）
- **已修正云端误标性别（2 条）**：
  - `reg_bc_narr_m_youth_jx52yugbfs`（月下吟诵者）→ 修正为 `gender="F", age="adult"`（温润女旁白）
  - `reg_bc_char_m_youth_s5zwk2xqja`（热血辩才）→ 修正为 `gender="F", age="youth"`（清脆干练青年女声）

---

## 三、本轮新增与修改的代码清单

### 1. 离线音色采血与通用质检工具链
- `scripts/voice_qc.py` **[NEW]**：
  - `estimate_f0_median_hz` / `expected_f0_range` / `check_gender_age_f0`（男女/年龄基频门禁）
  - `compute_voice_fingerprint`（逐帧跨 14 频带去均值频谱包络 + F0 的 30 维 L2 归一化声学指纹）与 `find_duplicate_pairs`
  - `run_optional_asr_cer`（直喂 16kHz numpy 绕过 PyAV 兼容问题、简体中文 `initial_prompt`、按模型名缓存）
  - `evaluate_voice_pcm`（时长/语速/RMS/削波/F0/ASR 综合判定）
- `scripts/harvest_breeze_cloud_voices.py` **[NEW]**：
  - 对接 `https://api.breeze.blue`（`GET /v1/voices` 0 积分免费；`POST /v1/text-to-speech/{voice_id}?output_format=mp3`，注意 `output_format` 必须是 Query 参数，不能放 JSON body 否则 422）
  - 支持 `--dry-run`（精确按 CJK=2 units / 其余=1 unit / 10 units=1 credit 估算积分）、`--only`、`--limit`、`--no-verify-local-clone`、`--asr-check`、`--asr-model`、`--install-local`、`--force`
  - `is_complete` 按磁盘 `.breeze` + `.opus` 非空判定，断点续跑绝不重复消耗云端积分；严禁打印或落盘 API Key
- `scripts/voice_factory_presets/breeze_cloud_curated.json` **[NEW]**：从云端 532 个中文音色（317 标准普通话）中剔除二游/动漫/喊麦/带货后精选的 90 条配置清单。
- `tests/test_harvest_breeze_cloud.py` **[NEW]**：离线单测（6 用例）。

### 2. 精修换声「按小说人设量身捏音色」前后端闭环
- `app/pipeline/persona_designer.py` **[NEW]**：
  - `analyze_character_for_voice_design(...)`：读取角色 `CastEntry` 与代表性台词，调已配置 LLM（`config.llm_*`）输出“克制商业听书风”中文音色描述与 28–36 字中性陈述试听句；无 Key / 超时 / 500 时自动降级为确定性规则描述（`usedLlm=False`）。
  - `generate_persona_voice_candidates(...)`：生成 1–4 个（默认 3 个）不同 Seed 的候选预览 WAV，通过 `VoiceStore.create_preview` 持久化并返回 `previewId`、`seed`、`durationMs`、`cps`、`audioUrl`。
- `app/desktop_api.py` **[MOD]**：新增 3 个路由：
  - `POST /api/desktop/books/{book_hash}/cast/{character_name}/analyze-persona`
  - `POST /api/desktop/books/{book_hash}/cast/{character_name}/design-by-persona`
  - `GET /api/desktop/voices/previews/{preview_id}/audio`（严格校验 `is_valid_preview_id`）
  - 固化复用既有 `POST /api/desktop/voices/save-preview`。
- `tests/test_persona_voice_design.py` **[NEW]**：离线单测（覆盖 LLM 解析、无 Key/500 降级、3 候选生成、预览流 200/400/404 与 `save-preview` 闭环）。
- `frontend/src/api/client.ts` **[MOD]**：新增 `PersonaDesignBrief`、`DesignByPersonaRequest`、`PersonaVoiceCandidate`、`DesignByPersonaResponse` 及 `analyzeCastPersona`、`designCastByPersona`、`previewAudioUrl`、`fetchPreviewAudioBlobUrl`。
- `frontend/src/components/studio/PersonaVoiceDesignPanel.vue` **[NEW]**：默认折叠卡片，首次展开自动分析人设并允许编辑名称/描述/试听句/性别/年龄 → 一键生成 3 候选 → 通过 `audioHub.playExclusive("cast-drawer-audition", ...)` 互斥播放带鉴权拉取的 WAV Blob URL（卸载自动 revoke）→ 点击「固化到本地并选中」调 `savePreviewVoice` 并通知父抽屉。
- `frontend/src/components/studio/CastVoiceDrawer.vue` **[MOD]**：挂载 `PersonaVoiceDesignPanel`，固化后执行 `await refreshVoices()` 并自动选中新 `voice_id`，可直接点底部「仅重算本章 / 整书换声」生效。

### 3. `.venv` 新增依赖
已在 `D:\Android_Project\Breeze_AudioBook_Atudio\.venv` 安装：`edge-tts==7.4.2`、`faster-whisper==1.2.1`、`ctranslate2==4.9.2`、`onnxruntime==1.32.0`、`numpy==2.5.5`、`av==19.0.2`。

---

## 四、已通过的验证基线（可直接复跑）

- **后端定向回归（37 passed in 2.83s）**：
  ```powershell
  Set-Location D:\Android_Project\Breeze_AudioBook_Atudio
  .\.venv\Scripts\python.exe -m pytest `
    tests/test_persona_voice_design.py `
    tests/test_harvest_breeze_cloud.py `
    tests/test_voice_registry.py `
    tests/test_registry_ondemand_casting.py `
    tests/test_voice_factory_scripts.py -q
  ```
- **前端生产构建（零错误通过）**：
  ```powershell
  Set-Location D:\Android_Project\Breeze_AudioBook_Atudio\frontend
  npm run build
  ```
- **云端采血预检（0 积分）**：
  ```powershell
  Set-Location D:\Android_Project\Breeze_AudioBook_Atudio
  .\.venv\Scripts\python.exe scripts/harvest_breeze_cloud_voices.py --dry-run
  ```

---

## 五、后续待办与可选扩展（给下一位接手人）

1. **真机端到端验收（优先）**：
   - 重启打开 Breeze Audiobook Studio，确认引擎加载 **99 活跃 + 30 归档 = 129** 音色正常、旧书回放正常、新书导演自动选角仅命中新 `reg_*` 音色；
   - 在精修页打开 `CastVoiceDrawer` → 展开**「按小说人设量身捏音色」** → 走一遍“分析人设 → 生成 3 候选试听 → 固化到本地并重算本章”。
2. **补跑全量后端测试 & 整理 Git 提交**：
   - 当前工作区同时包含前置未提交的 Batch 1–4 改动与本轮改动，建议运行全量 `.\.venv\Scripts\python.exe -m pytest tests -q` 后按功能拆 commit 提交（注意不要提交 `config.yaml` 与 `data/`）。
3. **后续按需再扩充至 150+**：
   - 日常听书遇到某条不顺耳的音色，在 Studio 音色工坊直接点「归档/隐藏」即可；
   - 若未来想再补 30–50 个音色，Breeze Blue 云端目录还有 **440+ 个未采中文音色**（且原账户仍有 ~6,370 积分）：只需往 `scripts/voice_factory_presets/breeze_cloud_curated.json` 追加新条目，设置 `$env:BREEZE_CLOUD_API_KEY="brz_..."` 后重跑 `harvest_breeze_cloud_voices.py --no-verify-local-clone --install-local` 即可自动跳过已采的 90 条、增量补齐。
