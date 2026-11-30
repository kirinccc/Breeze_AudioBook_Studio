# Breeze Studio（InkPaper PC 端多角色 AI 有声书引擎与精修后台）

> 配套 InkPaper Android 端使用的本地 PC 有声书生产网关与轻量 WebUI（基于 FastAPI + SQLite WAL + Ogg/Opus 声学后期管线）。支持 **“PC 端离线批量预制 + 手机端命中预制包断网秒播”**，同时向下兼容实时流式听书兜底。

---

## 核心特性（Stage 1–4 完整能力）

1. **多引擎可插拔抽象（`TtsProvider`）**
   - 默认对接本地 `HoppouAI/Breeze-TTS-2.cpp`（`breeze-server` v0.1.7 Vulkan/CPU），自动复用 `.breeze` 持久化声纹（跳过参考音频重复编码）并按旁白/情绪句智能路由 `cfg_scale`（`1.0` vs `2.5`），内置实时请求抢占闸门（`RealtimePriorityGate`）与 `409 busy` 退避重试。
   - 阶段 4 新增 `OpenAiCompatProvider`（支持 OpenAI `/audio/speech` 兼容协议 / CosyVoice / IndexTTS2 等后端），通过配置 `tts_provider` 即可无缝切换，队列、后期、WebUI 与 Android 端零改动。
2. **有状态整章导演 + UTF-16 精确切分**
   - **先导演、后切分**：先结合跨章角色卡司表（`book_{bookHash}.json`）、最近 5 章活跃角色、上章末尾 3 段只读上下文整章分析对白归属、旁白情绪与句间停顿（`pauseAfterMs`），再按 `max_segment_chars`（默认 150 UTF-16 code units）拆分并计算精准句内偏移，确保 Android `PageView` 句级高亮与自动翻页零漂移。
   - **多音字词典隔离**：`pronunciation_{bookHash}.json` 仅作用于送合成的 `ttsText`，严禁污染阅读原文 `text`；严格校验官方气口标签白名单（`[笑]`、`[叹气]`、`[咳嗽]`、`[清嗓子]`）。
3. **动态保留声学后期与分层质检**
   - 首尾留白静音裁剪 + 8 ms 防爆音微淡入淡出 + 限幅响度平衡（钳位 `±6 dB` 保留耳语/呐喊动态层次）+ 统一输出 **48 kHz Ogg/Opus（40 kbps VBR）** 及独立 48 kHz 静音停顿片段。
   - 分层语速质检（区分 `< 6` 字短句绝对时长与长句有效字速，扣除气口标签容差）+ 可选本地 `faster-whisper` ASR CER 校验，异常自动递增 `seed` 重试或标 `warn_speed` / `warn_asr`。
4. **SQLite 断点续传队列与单页 WebUI（`GET /`）**
   - 服务重启自动恢复未完成章节并跳过已落盘分句；支持 ZIP 整包拉取（`ETag` / `304 Not Modified`）与单句 `.opus` 热替换。
   - 内置零构建单页 WebUI：包含 **任务队列监控（暂停/恢复/重试）**、**剧本精修台（仅看告警句、原生 `<audio>` 试听、换角/换音色、插入气口标签、单句重生成）** 与 **音色烘焙/卡司锁定/多音字词典管理**。

---

## 目录结构

```text
tools/breeze-studio/
├── pyproject.toml
├── config.example.yaml          # 完整配置示例（服务、LLM 导演、ASR 质检、多引擎切换）
├── app/
│   ├── main.py                  # FastAPI 入口、可选 Token 鉴权、REST 路由与 WebUI 托管
│   ├── config.py                # YAML + 环境变量配置加载
│   ├── schemas.py               # Pydantic v2 数据契约
│   ├── providers/               # TtsProvider 抽象层（breeze_cpp / openai_compat）
│   ├── pipeline/                # director / splitter / quality_gate / audio_post / worker
│   ├── store/                   # voice_store / cast_store / pack_store
│   └── web/index.html           # 单页剧本精修与音色烘焙 WebUI
├── scripts/
│   └── bake_default_voices.py   # 18 个标准中文音色一键批量烘焙（Voice Design）
└── tests/                       # Stage 1–4 单元测试（test_stage1.py ~ test_stage4.py）
```

---

## 环境准备与启动

### 1. 依赖要求
- Python 3.11+
- 本地已运行的 `breeze-server`（默认 `http://127.0.0.1:8080`）或 OpenAI 兼容 TTS 服务
- FFmpeg（支持 `libopus` 与 `libmp3lame`，自动探测 `PATH` 或 `imageio-ffmpeg` 内置二进制）

### 2. 安装与配置
```bash
cd tools/breeze-studio
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -e .
cp config.example.yaml config.yaml   # Windows: copy config.example.yaml config.yaml
```

按需修改 `config.yaml`（**切勿提交个人真实密钥或内网地址**）：
```yaml
host: "0.0.0.0"
port: 8081
breeze_server_url: "http://127.0.0.1:8080"
studio_token: ""   # 可选；非空时除 / 与 /health 外均校验 X-Studio-Token

voices_dir: "D:/path/to/voices"       # 包含 *.breeze 与 catalog_meta.json
seed_wavs_dir: "D:/path/to/seed_wavs"

# 可选：LLM 导演（留空则纯规则本地运行）
llm_base_url: ""
llm_api_key: ""
llm_model: ""

# 可选：本地 faster-whisper ASR 校验
asr_check:
  enabled: false
  model: "tiny"
  max_cer: 0.25

# 可选：切换 TTS 引擎（"breeze-cpp" | "openai-compat"）
tts_provider: "breeze-cpp"
```

### 3. 启动服务
```bash
cd tools/breeze-studio
python -m uvicorn app.main:app --host 0.0.0.0 --port 8081
```
启动后：
- 浏览器访问 `http://127.0.0.1:8081/` 打开 PC 端剧本精修台与任务队列 WebUI；
- 调用 `GET /health` 可查看 `lan_ips` 局域网地址列表，在 InkPaper 手机端「Breeze TTS 2 有声剧工作室 → 本地 Studio」填入 `http://<PC_LAN_IP>:8081` 即可探活、推送章节预制与增量同步。

---

## 标准 18 音色与个人干声克隆

### 标准 18 音色一键烘焙

`scripts/bake_default_voices.py` 内置 18 个标准中文音色预设（旁白、少年/青年/成年/老者男声、少女/成年/老妪女声及中性系统音），每个预设固定 `voice_id`、`name`、`gender`、`age`、`description`、`seed` 与 25–35 字、无标点、情绪中性的标准普通话 `sample_text`，用于 Voice Design 烘焙与后续声纹对齐。

先离线预览将要处理的音色清单（**无需启动 Studio，连接失败也会正常退出 0**）：

```bash
cd tools/breeze-studio
python scripts/bake_default_voices.py --dry-run
```

确认无误后正式执行（默认逐行串行调用 `POST /api/studio/voices/bake` 并 `save=True`，全部结束后再次拉取 `GET /v1/voices` 核验落盘及 `gender`/`age` 完整性）：

```bash
python scripts/bake_default_voices.py
# 指定 Studio 地址与 Token（Token 也可通过 BREEZE_STUDIO_TOKEN 环境变量提供）
python scripts/bake_default_voices.py --studio-url http://127.0.0.1:8081 --token "<YOUR_TOKEN>"
# 只烘焙指定音色：voice_id、名称或 1-based 序号，逗号分隔
python scripts/bake_default_voices.py --only narr_male_steady,旁白·温润女声,3
```

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `--studio-url` | `http://127.0.0.1:8081` | Breeze Studio 服务地址 |
| `--token` | `$BREEZE_STUDIO_TOKEN` | Studio Token，非空时以 `X-Studio-Token` 请求头发送 |
| `--cfg-scale` | `3.5` | Voice Design 引导强度 |
| `--only` | 全部 18 个 | 逗号分隔的 `voice_id` / `name` / 1-based 序号筛选 |
| `--force` | 关闭 | 已存在音色默认跳过，开启后强制重新烘焙 |
| `--dry-run` | 关闭 | 仅打印清单，不发送烘焙请求，离线可用 |

默认判重会同时按 `voice_id` 与 `name` 匹配 `GET /v1/voices` 返回列表，兼容上游自生成 ID；全部结束后打印成功数、跳过数、失败数及实际注册 `voice_id`，存在失败项时退出码非零。

> 烘焙依赖上游 Voice Design 推理，单个音色可能耗时较久；脚本按顺序逐个执行，请勿并发运行多个实例。

### 个人干声克隆导入规范

导入个人干声前请严格按以下要求准备参考音频，避免声纹跑偏或合成不稳定：

1. **音频格式**：单声道 WAV，采样率 **24 kHz 或 48 kHz**，建议 16-bit PCM。
2. **时长**：**6–12 秒**连续人声，过短会导致声纹不稳定，过长会增加编码耗时。
3. **音质**：无背景音乐、无环境噪声、无键盘/呼吸/爆音，避免明显混响与回声，尽量在安静小房间近距离录制。
4. **情绪**：平稳自然、语速正常，避免夸张演绎、刻意压低或拔高音调，保持与目标角色一致的日常发声状态。
5. **转写一致**：`ref_text` 必须与音频**逐字一致**（包含数字、英文的实际读法），否则声纹与文本对齐会漂移，直接影响克隆质量。
6. **元数据补全**：注册成功后，在 `voices_dir/catalog_meta.json` 中为对应音色补全：
   - `gender`：`M`（男）/ `F`（女）/ `U`（中性或未知）；
   - `age`：`youth`（青年）/ `adult`（成年）/ `elder`（老年）。

   缺失这两个字段会导致 WebUI 卡司筛选与手机端角色匹配不完整。示例：

   ```json
   {
     "voice_id": "char_1a2b3c4d",
     "name": "我的旁白男声",
     "description": "个人克隆的沉稳旁白男声",
     "voice_type": "personal",
     "gender": "M",
     "age": "adult"
   }
   ```

> **许可提醒**：Breeze-TTS-2 采用开源非商业许可，克隆音色请仅用于个人学习、研究等非商业用途；商业使用需自行确认上游授权，且不得未经声音权利人许可克隆他人声音。

---

## 主要 API 接口概览

| 方法与路径 | 用途 |
| :--- | :--- |
| `GET /` | 托管单页 WebUI（`Accept: application/json` 时返回服务摘要） |
| `GET /health` | 服务与上游连通性、队列统计、可用音色数及局域网 IP |
| `GET /v1/voices` | 兼容音色库查询（支持 `voice_type` / `search` / `page_size`） |
| `POST /v1/text-to-speech/{voice_id}/stream` | 实时流式语音合成（`opus` / `ogg` / `mp3`） |
| `POST /api/studio/voices/bake` | Voice Design 试听预览与 `.breeze` 声纹固化 |
| `POST /api/studio/jobs` | 提交章节批量离线预制任务 |
| `GET /api/studio/books` | 查询所有书籍任务汇总 |
| `GET /api/studio/books/{book_hash}/chapters` | 查询单书各章预制状态、进度与告警数 |
| `POST /api/studio/queue/pause` \| `/resume` | 暂停或恢复后台离线生产队列 |
| `POST /api/studio/books/{book_hash}/chapters/{content_digest}/retry` | 重新排队指定章节 |
| `GET /api/studio/packs/{book_hash}/{content_digest}.zip` | 下载章节离线包 ZIP（支持 `If-None-Match` / `304`） |
| `GET /api/studio/packs/{book_hash}/{content_digest}/manifest` | 获取章节分句剧本 `manifest.json` |
| `POST /api/studio/packs/{book_hash}/{content_digest}/segments/{segment_id}/regen` | 单句重生成并原子递增 `packVersion` |
| `GET /api/studio/packs/{book_hash}/{content_digest}/segments/{segment_id}.opus` | 下载单句 `.opus` 音频（供 WebUI 试听及手机端热替换） |
| `GET` / `PUT /api/studio/books/{book_hash}/cast` | 双向同步本书角色卡司与多音字替换表 |
| `POST /api/studio/books/{book_hash}/cast/merge-alias` | 合并同一角色别名 |

---

## 运行单元测试

全部测试均使用 Mock Provider 与真实 FFmpeg 验证管线，无需挂载 GPU 或运行中的 `breeze-server`：

```bash
python -m pytest tests -q
```
