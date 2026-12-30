# core/ — 后端核心模块（无 HTTP 纯逻辑层）

FastAPI 路由（`server.py`）与 CLI（`main.py`）共用的业务层。**不依赖 HTTP / FastAPI**。工作纪律（反向依赖铁律 / 测试 mock / 硬边界）见同目录 [AGENTS.md](AGENTS.md)。

## 本地常用命令

- 全部 core 测试：`.venv\Scripts\python.exe -m pytest tests/test_core_*.py`
- 单文件测试：`.venv\Scripts\python.exe -m pytest tests/test_core_config.py -v`
- Ruff 检查：`.venv\Scripts\python.exe -m ruff check core`

## 该目录特有坑

- `canvas.py` 只是兼容 shim（星号 re-export registry + graphstore），**不在这里加新逻辑**
- pytest 默认临时目录即可；WinError 5 属 `%TEMP%\pytest-of-speak` 的 ACL 被改坏（解法见 [../tests/README.md](../tests/README.md) 坑清单）
- 单测不真调上游：`api.py` 走 monkeypatch mock 保持接口可注入（纪律细则见 [AGENTS.md](AGENTS.md)）
- 展示与导入同源防错条（ARCHITECTURE 9.9）：`resolve_history_asset_path` 在 `server.py`，不在 core

## 文件索引（每个文件：职责 / 关键导出 / 被谁依赖 / 改后必测）

### [config.py](config.py)
- 职责：配置中心——profile 解析（优先级：环境变量 > config.json > 内置）、API Key、尺寸/质量选项、成本表、**配置来源视图**（每个值的来源层，供 `/api/config` 下发给前端呈现，前端不自行推断分层）
- 关键导出：`resolve_profile_config()`、`unknown_profile_keys()`、`get_api_key()`、`get_api_key_source()`、`build_profile_view()`（纯函数）/ `describe_config()`（薄包装）、`build_provider_catalog()` / `provider_catalog()`（**来源目录**：`config.json` 里全部 profile 归一化成 `{name,label,baseUrl,apiPath,defaultModel,sizes,models}`，供前端按地址换价目表、并在切换来源时列出该来源的模型）、`cost_for_size()` + 模块常量（`SIZE_OPTIONS` / `QUALITY_OPTIONS` / `RATIOS` / `WORK_ROOT` / `DEFAULT_OUTPUT_DIR` 等）
- 被谁依赖：`server.py`、`api.py`、`main.py`、`registry.py`、`history.py`、`config_write.py`
- 改后必测：`tests/test_core_config.py` + `tests/test_core_config_override.py`（本机覆盖通道）
- 注意：新增 config.json profile 键必须同步 `unknown_profile_keys` 白名单 + 测试
- 注意：`TRANSPORT`（渠道字段块）与 `model_params()`（模型字段）在加载时归一化，坏块**整块丢弃 + 警告**（fail-open）；两者都只喂给 [payload.py](payload.py)，配置语义见 [../docs/provider-config.md](../docs/provider-config.md)
- 注意：**本机覆盖通道**只开这五个键：`ACTIVE_PROFILE`（全局，不带后缀）与 `BASE_URL_` / `MODEL_` / `API_PATH_` / `API_KEY_<PROFILE 大写>`；未设环境变量时回退路径必须与没有覆盖时逐字相同（有单测锁死）。运行时取常量用 `config.xxx`，不用模块顶层 `from core.config import XXX` 的名字（那是导入时快照）
- 注意：**`ACTIVE_PROFILE` 是其余覆盖键的父级** —— `BASE_URL_<P>` / `MODEL_<P>` 都挂在选中的来源下，所以同一次写请求里既切来源又改字段时，字段键必须按**选中**的来源拼（`MODEL_VOLC`），不能按当前生效的拼，否则切过去后覆盖对不上任何生效的键
- 注意：`config.json` 是**出厂目录**（git 跟踪），界面永不写；本机偏好写 `.env`。见 [../docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md) 4.4
- 注意：加载时会把 `providers.local.json` 的本机来源并进 `profiles`（见 [provider_store.py](provider_store.py)）；`reload_config()` 重读三个文件并重算全部常量 —— 两个写接口（`POST /api/config`、`/api/config/secret`）落盘后都调它，所以**经界面改配置当场生效**，`pending` 只在绕过界面直接改文件时非空。改常量求值时，新常量必须一并加进 `reload_config()` 的 `global` 列表，否则会出现「一半热、一半旧」
- 注意：`_load_env_file()` 用 `name in os.environ and name not in _ENV_FILE_KEYS` 区分来源 —— 「已存在就不覆盖」是错的（首次导入已把 .env 灌进 os.environ，热加载时每个键都「已存在」→ 一个都不更新）；同时必须把上一轮来自 .env、这一轮被删/注释掉的键从 `os.environ` 撤掉，否则「清空密钥」热加载后仍能读到旧值

### [config_write.py](config_write.py)
- 职责：配置文件的**行级原地更新**（surgical write-back）—— 只改目标行，用户的注释 / 空行 / 键顺序 / 引号风格逐字保留
- 关键导出：`split_key_value()`（与 `config._load_env_file` 同一套解析规则）、`update_env_text()` / `comment_out_keys()`（纯函数）、`read_env_values()`、`update_env_file()` / `comment_out_env_file()` / `write_text_atomic()`（落盘）
- 被谁依赖：`server.py`（POST /api/config 与 /api/config/secret）。**界面只走 `/api/config` 写 `ACTIVE_PROFILE` 与 `MODEL_<PROFILE>`**；`comment_out_*` 那条路（清空密钥）当前无界面入口，留给脚本 / 手工恢复场景
- 改后必测：`tests/test_core_config_write.py`
- 注意：写盘必须原子（`.bak` → 临时文件 → `fsync` → `os.replace`）——这是密钥文件，截断的 `.env` 会让服务起来后完全无法生图
- 注意：**值为空 = 不修改**；清空密钥用注释掉而非删除（可手工恢复，因此不做「重置」按钮）
- 注意：`update_env_text()` 拒绝键/值包含 `\r` / `\n` / `\0`（值里夹换行会注入额外环境变量行），抛 `ValueError`；`update_env_file` 在写盘前就失败（不留 `.bak`）

### [config_guard.py](config_guard.py)
- 职责：**全部 `/api/*` 的浏览器访问信任边界**（Host 只认回环；非安全方法 Origin 同源校验 + 拒 `Sec-Fetch-Site: cross-site`）+ `/api/config` 写操作（POST/PUT/PATCH/DELETE，含 DELETE 来源）的进程内令牌 + 覆盖键命名 + profile 名白名单
- 关键导出：`CONFIG_TOKEN`、`guard_api_request()`、`guard_config_write()`、`host_allowed()`、`origin_allowed()`、`fetch_site_allowed()`、`token_response_header()`、`profile_env_names()`、`safe_profile_path()`
- 被谁依赖：`server.py`（`ConfigGuardMiddleware` + 两个写路由）
- 改后必测：`tests/test_server_config_write.py` + `tests/test_server_config_profile.py` + `tests/test_server_trust_guard.py`（ASGI 全链路：伪造 Host / 跨站 Origin / DELETE 绕过）
- 注意：令牌**不落盘**（进程内随机，重启即失效）；`GET /api/config` 不校验令牌，但非安全方法（含 DELETE）必须过 Origin + 令牌；Host 校验覆盖所有 `/api/*`（pytest 下放行 `testserver` / `testclient`）
- 注意：作用域仅「单人本机」；支持远程访问前必须重新设计安全层（见 [../docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md) 4.3）

### [provider_store.py](provider_store.py)
- 职责：**本机来源层**（`providers.local.json`，git 忽略）—— 界面上「添加第三方供应商」落盘的地方。`config.py` 加载时把它的 `profiles` 合并进出厂 `config.json` 的 `profiles`，于是 `resolve_profile_config` / `provider_catalog` / `describe_config` / 已注册名单**全部零改动**就认得新来源
- 关键导出：`validate_name()` / `validate_base_url()` / `resolve_api_paths()` / `dedupe_version_prefix()`（校验）、`build_profile()`（表单 → profile）、`load_local_providers()` / `merge_profiles()`（读取与合并，宽容坏文件）、`add_provider()` / `remove_provider()` / `write_local_providers()`（落盘）、`PROTOCOL_PRESETS`、`LOCAL_FILE_NAME`、`ProviderError`
- 被谁依赖：`config.py`（`_merge_local_providers`）、`server.py`（`POST /api/config/providers` 与 `/probe`）
- 改后必测：`tests/test_core_provider_store.py` + `tests/test_server_config_providers.py`
- 注意：**为什么单开一个文件而不写 `config.json`**：config.json 是出厂目录（git 跟踪，界面永不写），冲突解决时一句 `git checkout config.json` 会静默丢掉用户刚加的来源；而 `.env` 的覆盖通道只有四个扁平键、且都挂在**已注册** profile 下，凭空造不出新 profile
- 注意：**密钥绝不进本文件**（只写 `.env` 的 `API_KEY_<NAME>`）—— 混在一起会让「备份配置」等于「备份密钥」，有单测锁死
- 注意：新建来源**默认不切换**（`activate` 才写 `ACTIVE_PROFILE`）：换 profile = 换整条解析链，与「目录多一条」是两件事
- 注意：**地址与路径的版本段必须去重**（`dedupe_version_prefix`）。中转站标准写法是地址带 `/v1`（这样 `/models` 才通），而 OpenAI 兼容的图片端点路径本身也以 `/v1` 开头，直拼就是 `.../v1/v1/images/generations`，必然 404 且报错看不出是路径重复。只在版本段**完全相同**时剥（`/v1` 对 `/v1`）；`/v2` 地址配 `/v1` 路径属于真实不一致，不能擅自抹平
- 注意：单价一律填 **0**（价目表属出厂目录，界面不编辑；真实单价只有用户知道，不编假数字）——费用显示 0、预算看板不统计这家
- 注意：读取必须宽容（缺失 / 坏 JSON / 单条非 dict 都只跳过并告警），半截文件不该让服务起不来

### [api.py](api.py)
- 职责：上游生图 API 封装（全项目唯一外部网络调用点）
- 关键导出：`generate_image()`、`list_models()`（探测某地址的可用模型清单，`GET {base}/models`）、`format_error()`、`align_output_extension()`（按文件头校正落盘扩展名，见下条）、`resolve_size_with_ratio()`、`build_default_output_path()`、`write_file_with_retry()`
- 被谁依赖：`server.py`（/api/generate）、`main.py`（gen 子命令）
- 改后必测：`tests/test_core_api.py` + `tests/test_main_cli.py`
- 注意：**`generate_image()` 返回最终落盘路径**，调用方必须用它而不是自己预设的 `dest`。上游同一个模型可能回静态 PNG，也可能回**多帧动画 GIF**（提示词里点明帧数时），`align_output_extension()` 会按文件头把 `.png` 改成 `.gif` 再返回；不接返回值就会拿到一个已不存在的路径。认不出文件头（测试桩的假字节 / 损坏）时原样返回，不改名
- 注意：单测已 mock 上游，不花钱；改接口签名要同步 `server.py` 与 `main.py` 两处调用；落盘统一走 `write_file_with_retry`（Windows 杀软/云同步瞬时锁，只重试 PermissionError，见 [../docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md) 9.6）
- 注意：**蒙版局部重绘**（`mask_path` / `mask_data_url`，后者优先被前者覆盖）。语义按 OpenAI `images/edits` 约定：**透明像素 = 要重绘的区域，不透明像素 = 保持原样**（前端 `MaskBrushDialog` 产出的正是这个格式）。有 mask 就必须走 edits 接口，所以 mask 没有底图时直接报 `mask 需要至少一张底图（image_path / images）`——OpenAI 契约里 mask 不能单独存在。`mask_data_url` 在函数内解析成临时文件、`try/finally` 保证返回前删除；**绝不能把 data URL 原样塞进 multipart**（上游必 400）
- 注意：请求体不在这里硬拼。基线字典交给 [payload.py](payload.py) 的 `build_payload()` 叠加渠道 / 模型字段；**默认零配置时结果与引入该机制前逐字相同**

### [payload.py](payload.py)
- 职责：请求体组装的**唯一规则处**（纯函数，无 I/O、不发请求）：`基线 → 按 drop 摘 → 叠 transport.request → 叠 models[].params`
- 关键导出：`build_payload()`（返回 payload + `notes` 标注来源）、`normalize_transport()` / `normalize_model_params()`（坏块整体丢弃，fail-open）、`check_block()`、`describe()`
- 被谁依赖：`core/api.py`（唯一调用点）、`core/config.py`（加载时归一化）、`scripts/check_provider.py`（自检预览）
- 改后必测：`tests/test_core_payload.py` + `tests/test_core_api.py`（接线断言）
- 注意：**与插件的 `src/host/payload.js` 同语义**，两边靠同名断言防漂移；改这里必须让插件 `scripts/smoke-host.mjs` 的 `payload:` 段同时通过
- 注意：分层判据是「换模型还成立吗 / 换服务器还成立吗」，别把渠道差异写进模型字段（理由与实测见 [../docs/provider-config.md](../docs/provider-config.md)、[../.agents/notes/2026-11-18-request-payload-layers.md](../.agents/notes/2026-11-18-request-payload-layers.md)）

### [tasks.py](tasks.py)
- 职责：生成任务状态机（纯内存 TaskManager：queued → running → done/failed/cancelled，终态 TTL 清理）
- 关键导出：`TaskManager`（`submit` / `snapshot` / `cancel`）、`GenerationTask`、`MAX_CONCURRENCY`
- 被谁依赖：`server.py`（/api/generate、/api/tasks/*）
- 改后必测：`tests/test_core_tasks.py` + `tests/test_server_tasks.py`
- 注意：任务表纯内存；uvicorn 必须单 worker（见 ARCHITECTURE 9.8）
- 注意：`GenerationTask.mask_data_url` 存的是**data URL 字符串而非临时文件路径**——任务可能排队很久，临时文件会被系统清理，data URL 随任务对象一起回收，不需要额外清理逻辑

### [registry.py](registry.py)
- 职责：资产注册表（`output/.assets`，v2 包装，内容 sha1 去重，kind=canvas/result/ref，永不自动清理）
- 关键导出：`register_asset()`、`resolve_asset()`（可选预载 entries：批量解析一次读盘）、`delete_asset()`、`list_assets()`、`import_assets()`、`image_url()`、`safe_ref_path_allowlist()`、`migrate(apply, rebuild, backfill)`（迁移入口）；锁/严格读/异常：`acquire_registry_lock()`、`release_registry_lock()`、`registry_write_lock()`、`registry_lock_dir()`、`load_registry_strict()`、`RegistryBusy`（code=EREGISTRYLOCK）、`RegistryCorruptError`（code=EREGISTRYCORRUPT）
- 被谁依赖：`graphstore.py`、`server.py`（/api/canvas/*、/api/history）、`main.py`（CLI 旁路）、`scripts/migrate.py`、`core/canvas.py`（shim）
- 改后必测：`tests/test_core_canvas.py` + `tests/test_core_migrate.py` + `tests/test_core_registry_lock.py` + `tests/test_server_helpers.py`（history 注册表解析）
- 注意：**跨进程锁协议 v1 必须与 `dsh-imagora-desk` 的 `src/host/store.js` 逐字对齐**（锁目录 `<assetsDir>/registry.json.lock/`、owner.json 字段/TTL 10s/deadline 15s/退避 20–80ms/STALE_GRACE 2s、release 先 rename 到 `.release.<token>` 再校验；Python 侧 owner=`imagora-py`）；改任何步骤/常量必须两边同批改并跑两侧测试
- 注意：**变更路径必须用 `load_registry_strict()`（fail-closed）**：坏 JSON/顶层非对象/v2 images 非对象/entry 非对象或缺少合法 id → 抛 `RegistryCorruptError`，原文件一字节不动；展示读 `load_registry()` 仍宽容（跳过坏 entry）。所有写盘路径必须走 `registry_write_lock()`（进程内 threading.Lock + 跨进程锁），锁内只读-合并-原子写，不在临界区做哈希/复制大文件（`register_asset` 锁外准备临时文件）；`delete_asset` 的 best-effort unlink 也在锁内；`rebuild_registry(apply=True)` 把扫描+条目构造+写盘整体放在锁内；`relocate_asset_dir` **仅限离线执行**（服务/插件停止时搬整个目录的迁移例外，见 ARCHITECTURE 5.5）
- 注意：`registry.json` 与资产文件本体一律唯一临时名（pid+tid+随机）+ fsync + 对 EPERM/EACCES/EBUSY 有界重试 replace；失败清 tmp。禁止再用固定 `registry.json.tmp`
- 注意：**改存储格式（schema/目录/字段语义）必须先 Handoff 确认**（硬边界）

### [graphstore.py](graphstore.py)
- 职责：图/工作流存储——workflow（手动工作流）/ submission（提交快照）/ recovery（恢复快照），原子写
- 关键导出：`workflow_save()` / `workflow_list()` / `workflow_load()`、`submission_save()` / `submission_load()`、`recovery_save()` / `recovery_latest()`、`persist_submission_assets()`（server/CLI 共用资产旁路）、`register_input_assets()`（提交阶段注册参考图进 .assets，防排队期间源文件被删漏记）、`migrate_workflows()`、`next_submission_id()`、`sanitize_workflow_name()`
- 被谁依赖：`server.py`（/api/canvas/workflow/*、/api/canvas/import-submission、recovery、/api/generate 提交时注册）、`main.py`（CLI 旁路）、`scripts/migrate.py`、shim
- 改后必测：`tests/test_core_canvas.py` + `tests/test_server_canvas.py` + `tests/test_main_cli.py` + `tests/test_server_tasks.py`（提交时注册回归）
- 注意：`persist_submission_assets` 两端共用，改前查 server 与 main 两处调用；`input_asset_ids` 非空时按 id 解析参考图、不重复注册，为空时按 ref_paths 现场注册兜底；**改存储格式必须先 Handoff 确认**

### [history.py](history.py)
- 职责：生成历史 JSONL 读取（容错坏行、筛选、**聚合只压失败不压成功**）+ 账本迁移（backfill）
- 关键导出：`iter_ledger_lines_reversed()`（**从文件尾部按块倒序产出行**，列表与统计共用）、`read_generation_history()` / `read_generation_history_paged()`（分页 {items,total}，offset 为聚合后偏移，供滚动加载）、`read_raw_history()`（**原始行**口径：不去重、不截断 500 行，供成本统计/计费）、`dedupe_generation_history()`（成功行全留；同参数失败行只留最新一条并让位给更新的成功行）、`resolve_output_path()`、`backfill_output_asset_ids()`
- 被谁依赖：`server.py`（/api/history、/api/history/import，白名单同源判定——注册表副本 + 账本 output 原路径双收，见 ARCHITECTURE 9.9；/api/history/stats 走 `read_raw_history`）、`core/cost.py`（统计读原始行）
- 改后必测：`tests/test_core_history.py` + `tests/test_server_helpers.py`
- 注意：展示与导入同源（ARCHITECTURE 9.9）——改路径解析逻辑必须两端一致；**搜索对换行鲁棒**：query 与账本字段两侧都做空白折叠（账本 prompt 存 CRLF，用户粘进单行搜索框换行被浏览器归一/移除，折叠后才不整串错位）；**列表口径 vs 计费口径**：展示用聚合+500 行上限，统计/预算必须用 `read_raw_history`（聚合会少算费用）；**两边都按块倒读**（列表凑够 `raw_limit` 就停、不碰文件更早的部分；统计要全量但内存只与块大小有关），整份 `read_text()` 会随账本线性吃内存，且任何一行非法 UTF-8 会让整份读取失败——现逐行解码，坏行只影响自己；**聚合只该压失败**：成功记录是一次真实产出（同卡片同参数连跑两次就是两张图），连成功一起折会导致「画布两张、历史一条」，且被折掉的那张连导入白名单都进不去（ARCHITECTURE 9.9 第 2 条）

### [cost.py](cost.py)
- 职责：成本统计与预算保护——账本原始行聚合（总量/成功率/费用/耗时/按天/按尺寸/按模式）+ 本机预算设置读写 + 超预算判定
- 关键导出：`summarize_records()`、`today_spent()`、`estimate_cost()`、`load_budget()` / `save_budget()`（`output/.budget.json`，原子写，git 忽略）、`normalize_budget()`、`check_budget()`（超限需 `confirmed=True` 才放行）
- 被谁依赖：`server.py`（/api/history/stats、/api/budget、/api/budget/check，以及 /api/generate 与 /api/generate/batch 的预算闸门）
- 改后必测：`tests/test_core_cost.py` + `tests/test_server_cost.py`
- 注意：费用唯一来源是 `core.config.cost_for_size`（config.json 的 size_options），此处不硬编码价格；预算语义是"超限需确认"而非硬拦（0 = 不限，默认不打扰）

### [logging.py](logging.py)
- 职责：`logs/generation.jsonl` 账本写入（线程安全、路径相对化）
- 关键导出：`log_generation()`
- 被谁依赖：`server.py`、`main.py`（gen/batch）
- 改后必测：`tests/test_core_logging.py`

### [console.py](console.py)
- 职责：终端输出（rich）——CLI 菜单/提示
- 关键导出：`console`、`print_success()`、`print_error()`、`print_info()`、`print_warn()`、`print_panel()`
- 被谁依赖：`main.py`
- 改后必测：无专项测试（纯展示，人工验证）

### [imageinfo.py](imageinfo.py)
- 职责：图片头解析（PNG/JPEG/GIF/WebP/BMP 宽高/格式）；`detect_format*` 还做魔数校验（BMP 严格校验 14 字节文件头大小/保留字段/像素偏移 + DIB 头长度/宽高/平面/位深/压缩，不只认 `BM` 前缀）
- 关键导出：`image_dimensions()`、`detect_format()`、`detect_format_bytes()`
- 被谁依赖：`registry.py`（登记时探测元数据）、`server.py`（`/api/image` 与上传校验）
- 改后必测：`tests/test_core_imageinfo.py`

### [clipboard.py](clipboard.py)
- 职责：把图片写进**系统剪贴板**（Windows，Win32 `SetClipboardData`，**同步**：返回即别的程序已能粘到）；**同时写两种格式**：`CF_DIB`（24 位，给微信/画图/老软件）+ 注册格式 `PNG`（原字节，保留 alpha，给 Photoshop/Office/浏览器）
- 关键导出：`put_image_on_clipboard()`、`dib_bytes()`（纯函数：BITMAPINFOHEADER + 24 位 BGR + 自下而上 + 4 字节行对齐 + **透明合成白底**）、`png_bytes()`（PNG 载荷：源是 PNG 用原字节、其它转 PNG）、`flatten_on_white()`、`supported()`、`ClipboardError`
- 被谁依赖：`server.py`（`POST /api/clipboard/image`，路由侧用 `_UI_LOCK` 串行化）
- 改后必测：`tests/test_core_clipboard.py` + `tests/test_server_clipboard.py`
- 注意：为什么绕开浏览器——`navigator.clipboard.write()` 写图片是异步投递，resolve 早于「能粘」100~300ms（页面失活更久、偶发整次丢弃），曾表现为「提示已复制、切到微信粘不出来」。**只有服务端这条路才敢把"已复制"当结论**。背景见 [../docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md) 9.4 第 14 条
- 注意：**透明背景别只写 DIB**。24 位 DIB 没有 alpha，只写它（2026-11-01 的第一版）会把透明背景的 PNG 粘成黑块——透明像素的 RGB 通常是 0，`convert("RGB")` 等于把 alpha 扔掉。正确做法是 DIB 合成到白底 + 另写一份 `PNG` 格式带 alpha（浏览器 `clipboard.write()` 也是这个组合）
- 注意：`SetClipboardData` 成功后句柄所有权移交系统，**不能再 `GlobalFree`**；`OpenClipboard` 被别的程序占着时返回 0（GetLastError=5），要短暂重试而不是当失败

### [pathtrust.py](pathtrust.py)
- 职责：路径白名单校验（`match_roots`，双根/跨盘安全）
- 关键导出：`match_roots()`
- 被谁依赖：`server.py`（safe_ref_path_allowlist 委托）、`registry.py`
- 改后必测：`tests/test_core_pathtrust.py`

### [batch.py](batch.py)
- 职责：CLI 批量编排（config 读取、模块过滤、dry-run 预览、串行生成）
- 关键导出：`load_batch_config()`、`resolve_base_image_paths()`、`filter_jobs_by_module()`、`run_batch_generation()`
- 被谁依赖：`main.py`（batch 子命令）
- 改后必测：`tests/test_core_batch.py`

### [canvas.py](canvas.py)
- 职责：**兼容 shim**——星号 re-export `registry` + `graphstore`（旧导入 `from core import canvas` 兼容）
- 被谁依赖：`server.py`（`from core import canvas`）
- 警告：不加新逻辑；新增公开函数应落在 registry/graphstore 本体

## 上下游依赖

### 本目录用到了谁
- 标准库：`pathlib` / `json` / `hashlib` / `threading` / `tempfile` / `time`
- 第三方：`requests`（api.py）、`rich`（console.py）
- 无 `server.py` / `main.py` 反向依赖（约束见 [AGENTS.md](AGENTS.md)，grep 已验证）

### 谁用到了本目录
- `server.py`：canvas / config / cost / graphstore / history / api / logging / tasks
- `main.py`：api / config / batch / console / logging / graphstore
- `scripts/migrate.py`：registry / graphstore / history
- `tests/`：全部测试文件（见 tests/README.md）

## 变更影响路由（改前必看）

- 改 `registry.py`
  → 查 `graphstore.py`（persist_submission_assets）与 `scripts/migrate.py` 调用方式
  → 跑 `tests/test_core_canvas.py` + `tests/test_core_migrate.py` + `tests/test_server_helpers.py`
  → 如改存储格式/schema → **必须 Handoff 确认**

- 改 `graphstore.py`
  → 查 `server.py` 路由与 `main.py` CLI 旁路
  → 跑 `tests/test_core_canvas.py` + `tests/test_server_canvas.py` + `tests/test_main_cli.py`
  → `persist_submission_assets` 改后端到两端均验证

- 改 `api.py`
  → 查 `tasks.py` / `server.py` / `main.py` gen 子命令
  → 跑 `tests/test_core_api.py` + `tests/test_main_cli.py`（已 mock 上游，不花钱）

- 改 `config.py`
  → 新增 profile 键必须同步 `unknown_profile_keys` 白名单
  → 跑 `tests/test_core_config.py`

- 改 `history.py`
  → 查 `server.py` /api/history 两路由
  → 跑 `tests/test_core_history.py` + `tests/test_server_helpers.py`
  → 验证展示与导入同源（ARCHITECTURE 9.9）

- 改 `tasks.py`
  → 查 `server.py` 任务路由
  → 跑 `tests/test_core_tasks.py` + `tests/test_server_tasks.py`

- 改 `logging.py` / `console.py` / `imageinfo.py` / `pathtrust.py` / `batch.py`
  → 跑对应单测（见文件索引「改后必测」）；console 无测试改后人工目验

## 参考

- 设计背景（注册表/旁路/防错）：[../docs/ARCHITECTURE.md](../docs/ARCHITECTURE.md) 2.2 / 5.5 / 6.1 / 7.1 / 9.7
- 测试命令细节：[../tests/README.md](../tests/README.md)
- 维护仪表盘（数字/待办/坑）：[../AGENTS.md](../AGENTS.md)
