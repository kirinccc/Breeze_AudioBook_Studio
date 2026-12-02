# Inkpaper 有声书导演选角与合成质量改造（SPEC v2）交接文档

- **仓库**：`d:\Android_Project\legado`（基线提交：`e9971c0f5`）
- **关联本地资产**：`D:\Ant_Project\breeze-tts2-local`（`voices/`、`seed_wavs/`、`bin/breeze-tts-2-v0.1.7-windows-x64-vulkan/`）
- **交接时间**：2026-12-02
- **当前总进度**：**Batch 1–6（P0–P2 全部）与第四章本地运维收尾已全部完成并验证通过。**

---

## 一、不可违背的工程红线（新会话必读）

1. **硬件与推理约束**：RTX 4060 Laptop GPU (8 GB VRAM) + Vulkan 版 `breeze-server v0.1.7`（`--parallel 4`，剩余显存仅约 ~900 MiB）。
2. **红线 A（禁止无指令开 CFG）**：`breeze-server` 在 `instruction` 为空时默认回落英文 `"Speak clearly and naturally."`，且 `cfg_scale != 1.0` 会触发 Breeze 2-slot 规则（占 2 个 GPU slot，并发腰斩并增加毛刺）。**严禁**为无 `emotion` 且无气口标签的对白强行抬高 `cfg_scale`（保持无指令句 `cfg_scale = 1.0`）。
3. **红线 B（禁止 ASR 抢占 GPU 显存）**：`faster_whisper` 必须显式锁定 `device="cpu", compute_type="int8"`，且默认配置必须为 `asr_check_mode: "off"`。
4. **红线 C（保护 UTF-16 高亮偏移）**：`splitter.py` 与 `director.py` 产出的 `open_offset_utf16` / `inner_start_utf16` / `inner_end_utf16` / `close_end_utf16` 是安卓端逐句高亮契约，不得破坏。
5. **红线 D（保护双端 JSON 兼容性）**：`book_{hash}.json` 在 PC Studio 与 Android `BreezeCastStore.kt` 间双向同步。PC 端新增 `CastEntry` 字段必须有默认值，Android 端 `CharacterCastEntry` 必须同步声明。
6. **红线 E（严禁修改或提交密钥）**：严禁修改、打印或提交 `tools/breeze-studio/config.yaml` 中的 `llm_api_key`。
7. **本地音色库与热加载注意**：`D:\Ant_Project\breeze-tts2-local\voices\catalog_meta.json` 当前混存 24 个音色（6 个旧版 `voc_*` + 18 个新版 `char_*` / `narr_*`）；重烘焙 `.breeze` 后**必须重启 `breeze-server.exe`** 才生效。

---

## 二、已完成进度与当前测试基线

### Batch 1（P0：两阶段导演与 Gap-Fill 补查）— 已完成
- `tools/breeze-studio/app/pipeline/director.py`：
  - Stage A 全章人物卡提取（`>= 2` 条对白触发、`> 8000` 字分段提取去重）、别名归并与存量分裂条目合并、龙套 `ephemeral` 隔离、Stage A 失败/超时平滑降级至 Stage B。
  - Stage B 缩窗（`max_chars=2600` / `max_quotes_per_window=25`）、`response_format: json_object` 及 400/422 降级重试、非对白退回旁白（保留 UTF-16 偏移）、截断/漏标 Gap-Fill 补查（完整空响应 `"[]"` 不误触发）。
  - 整章 LLM 阶段（Stage A + Stage B + Gap-Fill）复用单个 `httpx.AsyncClient`。
- `tools/breeze-studio/tests/test_director_casting.py`：已补齐 **T3–T7**。

### Batch 2（P0：同章强互斥选角与三层隔离）— 已完成
- `tools/breeze-studio/app/store/voice_store.py`：`merge_with_server_voices` 向 `VoiceProfile` 透传 `tags` 与 `is_narrator`（注意：P1 的 `schemas.py` 显式字段定义将在 Batch 4 补齐）。
- `tools/breeze-studio/app/pipeline/director.py`：
  - 全旁白隔离 `_is_narrator_voice`（含 `narr_*`、`voc_narrator_*`、含 `"旁白"`/`"播音"` 标签）。
  - 系统音正向门禁 `_is_system_ai_voice` / `_is_system_ai_character`（非系统 `U` 角色严禁命中 `char_u_system_ai`）。
  - 旧版 `voc_*` legacy 隔离（存在 `char_*` 时不主动分配给新角色）。
  - 同章 `-1000` 硬互斥 / 跨章 `-15` 软惩罚、老年冲突平滑降级、Pass 2 分配优先级排序、`_build_casting_roster` 放宽至 `[:20]`（`personal` 优先、`default` 补充）。
- `tools/breeze-studio/tests/test_director_casting.py`：已补齐 **T1、T2、T8、T9、T10** 及老年降级测试。

### Batch 3（P0：高危 Bug 修复、脏数据清洗与 Android 同步对齐）— 已完成
- `tools/breeze-studio/app/pipeline/splitter.py`：`DirectedSpan` 新增 `is_ephemeral_speaker: bool = False`。
- `tools/breeze-studio/app/pipeline/director.py`：
  - `sanitize_character_name(raw, *, strict_rule: bool = False)` 双严格度（`strict_rule=True` 限长 `1..4` 且过滤高频动词/副词片段）。
  - 修复 `_apply_llm_attributions` 中空/垃圾 `speaker` 丢弃后仍覆写规则层猜错角色性别的串位 Bug；支持合法泛指龙套设置 `is_ephemeral_speaker=True` 而不写回 `book_cast`。
  - `_merge_stage_a_with_cast` 记录 `self.last_alias_merges`。
  - 规则层加固：移除单字性别线索 `"娘"/"妈"/"姐"/"爹"/"爸"/"哥"`，扩充 `_OBJECT_PRONOUN_RE` 与 `_OBJECT_PREPOSITION_PREFIX_RE`，`after` 上下文开启 `ignore_object_pronouns=True`，`_infer_speaker` 跳过宾语位置人名。
- `tools/breeze-studio/app/store/cast_store.py`：新增 `_DISALLOWED_CAST_NAMES` 在 `load_cast`/`merge_cast`/`update_after_chapter` 统一拦截；`merge_alias` 支持主名未建档时的重命名；`_merge_pair` 支持规范名提升。
- `tools/breeze-studio/app/pipeline/worker.py`：移除提前调用的 `update_after_chapter`，改为先处理 `director.last_alias_merges` 再单次调用 `merge_cast`，恢复 `_merge_pair` 的 `progressed` 语义。
- `tools/breeze-studio/scripts/clean_dirty_casts.py`：新增 `--dry-run` / `--apply` 清洗脚本（带 `.bak` 备份）。
  - 已对 `tools/breeze-studio/data/casts/` 试跑 `--dry-run`，检出 3 个 `book_*.json` 共 28 条脏数据/冲突绑定（如 `"人物对白"`、`"鬼脸"`/`"红薯"` 错绑 `char_u_system_ai`、`"六月雪"` `M` 绑 `voc_youth_female`、`"转口"`/`"萧筱默诧异"` 等）；**尚未运行 `--apply`**（待收尾或按需执行）。
- `tools/breeze-studio/tests/test_director_casting.py`：已补齐 **T11、T12、T13**、规则加固测试及 `clean_dirty_casts` 测试。
- Android 端对齐：
  - `app/src/main/java/io/legado/app/inkpaper/tts/BreezeCastStore.kt`：`CharacterCastEntry` 同步新增 `genderConfidence`、`genderVotes`、`personaTags`、`castStabilized`（且 `name` 赋默认值 `""` 以生成无参构造，防止 Gson `Unsafe` 置空默认字段）；同步 `chapterUsedVoices` 互斥、旁白/系统音/legacy 隔离、老年降级、Roster 放宽至 20 及双模式 `sanitizeCharacterName`。
  - `app/src/main/java/io/legado/app/inkpaper/tts/BreezeScriptParser.kt`：同步单字线索、宾语正则、`afterContext` 忽略宾语代词、跳过宾语位置人名及 `strictRule = true`。
  - `app/src/test/java/io/legado/app/inkpaper/tts/BreezeDirectorCastingTest.kt`：已补齐 **T17**。

### 当前实测通过的验证命令
- **Python 全量（112 passed）**：
  ```powershell
  Set-Location 'd:\Android_Project\legado\tools\breeze-studio'
  .venv\Scripts\python.exe -m pytest tests/ -q
  ```
- **Android Inkpaper TTS 单测（BUILD SUCCESSFUL）**：
  ```powershell
  Set-Location 'd:\Android_Project\legado'
  .\gradlew.bat :app:testAppDebugUnitTest --tests "io.legado.app.inkpaper.tts.*" --console=plain
  ```

---

## 三、待执行任务规格（Batch 4 – Batch 6）

> 注：接手会话时注意 `dsh-worker` MCP 工具是否在线（若未挂载，可用主模型直接编辑或提示用户重连插件）。工作区中同时混有**改造前原本未提交的 Tier 2 性能优化改动**、**Batch 1–3 改动**，以及初始化 `.venv` 生成的未跟踪文件 `tools/breeze-studio/uv.lock` 和 `tools/breeze-studio/breeze_studio.egg-info/`。

### Batch 4（P1）：动态性别纠偏、人设标签全链路与 12 组人设匹配
- **目标文件**：
  - `tools/breeze-studio/app/schemas.py`
  - `tools/breeze-studio/app/main.py`
  - `tools/breeze-studio/app/store/voice_store.py`
  - `tools/breeze-studio/app/pipeline/director.py`
  - `tools/breeze-studio/app/store/cast_store.py`
  - （可选同步 Android `BreezeCastStore.kt` 中 `personaTraits` 扩充至 12 组与动态投票字段对齐）
  - `tools/breeze-studio/tests/test_director_casting.py`（补齐 **T14、T15、T16**）
- **核心需求**：
  1. **打破 `lineCount <= 2` 锁死的动态性别纠偏**：
     - `CastEntry`（`schemas.py`）新增：
       - `genderConfidence: str = "low"`（`"low" | "medium" | "high"`）
       - `genderVotes: dict[str, int] = Field(default_factory=lambda: {"M": 0, "F": 0})`
       - `personaTags: list[str] = Field(default_factory=list)`
       - `castStabilized: bool = False`
     - 投票权重：Stage A `gender_confidence == "high"` 且有非空 `gender_evidence` 计 **+3**；Stage A/B 普通 LLM 计 **+2**；规则层计 **+1**。
     - `director.py` 累加本章对角色投票进 `entry.genderVotes[M/F]`；`cast_store._merge_pair` 合理合并各性别票数（防重复累加）。
     - 翻转条件（仅针对 `not entry.lockedByUser`，**不再限制 `lineCount <= 2`**）：设当前性别 `cur`，对立性别 `opp`；当 `entry.genderVotes[opp] >= entry.genderVotes[cur] + 2`（或单章出现 Stage A `high` 置信度对立强证据且本章无当前性别反证）时，翻转 `entry.gender = opp`、清空 `voice_id`/`voiceName`、释放 `used_counts`、置 `castStabilized = False` 并立即按新性别互斥重选。
  2. **结构化 `tags` / `is_narrator` 全链路透传**：
     - `schemas.py`：`VoiceProfile`、`VoiceBakeRequest` 新增 `tags: list[str] = Field(default_factory=list)`、`is_narrator: bool = False`。
     - `main.py`：`/api/studio/voices/bake` 接收并调用 `voice_store.save_voice_metadata(..., tags=payload.tags, is_narrator=payload.is_narrator)` 持久化。
     - `voice_store.py`：`merge_with_server_voices` 正式传入 `VoiceProfile` 的 `tags` 与 `is_narrator`。
  3. **人设匹配升级与防跳音**：
     - 扩充 `_PERSONA_TRAITS`（PC 与 Android 同步）至 **12 组**：保留原有 6 组（清冷高傲、温柔知性、活泼元气、沉稳男主/成熟、苍老沧桑、系统机械），新增 6 组：粗犷豪迈（粗犷/浑厚/豪爽/大汉/沙哑/莽撞/战将）、阴柔诡谲（阴柔/诡谲/谋士/城府/算计/邪魅/阴沉/反派）、妩媚妖娆（妩媚/慵懒/妖女/戏谑/风情/魅惑）、干练女强（干练/利落/强势/女强/飒爽/英气/果断）、儒雅书生（儒雅/书生/公子/清润/温润/文雅）、桀骜轻狂（桀骜/轻狂/纨绔/傲慢/挑衅/张扬/嚣张）。
     - `_pick_voice` 优先对 `character.personaTags` 与 `voice.tags` 做直接交集匹配（每命中 1 个标签 **+14**，上限 **+42**），再叠加 `_PERSONA_TRAITS` 模糊匹配。
     - `_build_casting_roster` 取消 `[:48]` 截断，放宽至 **100 字**并附带 `[标签: ...]`；Prompt 中 `persona` 限制从 6 字放宽至 **15 字**。
     - 修正元数据错位：在 `_classify_voice_text` 的青年关键词补充 `"青年"`（使“青年男声”等描述匹配青年分类，与 `char_m_adult_gentle` 等协同；Batch 5 中同步对齐 `char_m_adult_gentle` 的 `age` 或描述）。
     - 收紧早期人设重选防跳音：仅当 **`not entry.lockedByUser` 且 `original_line_count <= 2` 且原 `entry.persona` 为空（且 `not entry.castStabilized`）**，新一章获得明确 `personaTags` 且新候选音色匹配分比原音色高出 **`>= 25` 分**时，才静默重选一次并置 `entry.castStabilized = True`；`original_line_count >= 3`（性别未翻转时）保持声线稳定。
  4. **新增单测**：
     - T14 `test_gender_correction_works_above_two_lines`
     - T15 `test_tags_pipeline_and_persona_match_rough_sly_charm_capable`
     - T16 `test_early_recast_only_when_empty_persona_and_low_lines`

---

### Batch 5（P1）：扩充 24 音色库、修复标点并本地重烘焙
- **目标文件**：`tools/breeze-studio/scripts/bake_default_voices.py`（及 `tests/test_director_casting.py` 中 `test_bake_default_voices_script_presets_and_dedup` 适配）
- **核心需求**：
  1. `VoicePreset` 新增 `tags: tuple[str, ...]` 与 `is_narrator: bool = False`，请求 `/api/studio/voices/bake` 时随 JSON 一并发送。
  2. 在现有 18 个预设基础上新增 **6 个高冲突稀缺音色**（总计 **24 个**）：
     - `char_m_elder_stern` | 宗主·威严老者 | M / elder | `["威严", "洪亮", "强势", "长辈", "宗主"]`
     - `char_m_elder_sly` | 怪老头·沙哑狡黠 | M / elder | `["沙哑", "狡黠", "怪诞", "沧桑", "反派"]`
     - `char_f_elder_stern` | 太后·威严老妇 | F / elder | `["威严", "凌厉", "沉稳", "长辈", "强势"]`
     - `char_m_youth_arrogant` | 纨绔·桀骜轻狂 | M / youth | `["桀骜", "轻狂", "傲慢", "挑衅", "少爷"]`
     - `char_f_youth_cold` | 剑姬·冷冽少女 | F / youth | `["清冷", "倔强", "少女", "干脆", "冷冽"]`
     - `char_f_adult_warm_sister` | 师姐·飒爽明快 | F / adult | `["飒爽", "爽朗", "亲切", "大方", "英气"]`
  3. 同步修正 `char_m_adult_gentle` 元数据错位（`age` 对齐为 `"youth"` 或描述改为“成年儒雅男声”保持一致）。
  4. 全面修正全部 24 个音色的 `sample_text`：补全自然中文逗号、句号（必要时配感叹/疑问语调），长度控制 **28–42 字**。
  5. 跑通 `pytest tests/test_director_casting.py -k bake`（及全量 pytest）后，执行本地运维：
     - 可选备份旧 `voc_*.breeze`；
     - 运行 `bake_default_voices.py --force` 重烘焙 24 个音色；
     - **重启 `breeze-server.exe`** 使新 `.breeze` 生效，并顺手确认 `D:\Ant_Project\breeze-tts2-local\start_breeze.bat` 入口是否仍指向旧 `inkpaper_bridge.py`（建议清理/新建指向 `tools/breeze-studio` 的启动脚本）。

---

### Batch 6（P2）：动态确定性 Seed 与安全 CPU `selective` ASR 抽检
- **目标文件**：
  - `tools/breeze-studio/app/pipeline/director.py`
  - `tools/breeze-studio/app/config.py`
  - `tools/breeze-studio/app/pipeline/quality_gate.py`
  - `tools/breeze-studio/app/pipeline/worker.py`
  - `tools/breeze-studio/config.example.yaml`
  - `tools/breeze-studio/tests/test_director_casting.py`（补齐 **T18**）
- **核心需求**：
  1. **动态确定性 Seed（保持红线 A）**：
     - 取消 `director.py` 中硬编码 `seed=42`。
     - 新增：
       ```python
       def compute_segment_seed(book_hash: str, chapter_index: int, span_index: int) -> int:
           raw = f"{book_hash}:{chapter_index}:{span_index}".encode("utf-8")
           digest = hashlib.blake2b(raw, digest_size=4).digest()
           return (int.from_bytes(digest, "big") % 2_000_000_000) + 1
       ```
     - 重试仍沿用 `base_seed + attempt`。
     - **严禁**修改 `select_cfg_scale` 对无指令句返回 `1.0` 的行为，不新增 `default_plain_dialogue_cfg`。
  2. **安全可选 `selective` CPU ASR 抽检（保持红线 B）**：
     - `config.py` & `config.example.yaml`：`asr_check_mode: str = "off"`（`"off" | "selective" | "all"`，兼容旧布尔 `asr_check_enabled=True` 映射为 `"all"`）、`asr_check_device: str = "cpu"`、`asr_check_compute_type: str = "int8"`。
     - `quality_gate.py`：`_load_whisper_model` 显式传入 `device=asr_check_device`、`compute_type=asr_check_compute_type`、`cpu_threads=4` 到 `WhisperModel(...)`。
     - `selective` 触发规则（`flag == "ok"` 且命中以下任一条件）：
       1. 有效字符数 `> 60`；
       2. 语速接近边缘（`cps < 2.5` 或 `cps > 6.5`）；
       3. 包含连续数字/英文缩写或密集标点（`>= 6` 个标点）。
  3. **新增单测**：T18 `test_deterministic_seed_and_cpu_selective_asr`。

---

## 四、运维与收尾清单（已全部完成）

1. **执行存量脏数据清洗（来自 Batch 3）** — **已完成**：
   - 已执行 `clean_dirty_casts.py --apply --voices-meta D:\Ant_Project\breeze-tts2-local\voices\catalog_meta.json`，清洗 3 个 `book_*.json` 共 28 条脏数据/冲突绑定并生成 `.bak` 备份；二次 `--dry-run` 归零。
2. **重烘焙 24 音色并重启推理服务（来自 Batch 5）** — **已完成**：
   - 已备份旧 `voc_*.breeze` 及原 `catalog_meta.json` 至 `D:\Ant_Project\breeze-tts2-local\voices_legacy_backup\`。
   - 已执行 `bake_default_voices.py --force`（24/24 成功），并重启 `breeze-server.exe` 与 Breeze Studio（8080/8081 均健康在线）。
   - 已新建指向 `tools/breeze-studio`（`app.main:app`）的一键启动脚本 `D:\Ant_Project\breeze-tts2-local\start_breeze_studio.bat`。
3. **最终收尾检查** — **已完成**：
   - Python 全量 `pytest tests/ -q`：**116 passed**（含 T1–T16、T18）。
   - Android `:app:testAppDebugUnitTest --tests "io.legado.app.inkpaper.tts.*"`：**BUILD SUCCESSFUL**（含 T17 与 12 组人设/动态投票单测）。
   - 已在 `tools/breeze-studio/.gitignore` 中忽略 `*.egg-info/` 与 `uv.lock`。

---

## 五、新对话一键启动指令

新开对话后可直接发送：
> 阅读 `docs/BREEZE_DIRECTOR_SPEC_V2_HANDOFF.md`，从 **Batch 4** 开始按顺序继续执行（Batch 4 → Batch 5 → Batch 6），并完成第四章的运维收尾清单，每批完成后跑通测试再进入下一批。
