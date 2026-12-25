# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [2.2.0] - 2026-12-25

### Added

- 支持对全部识别到的 0.2× 慢动作与镜头回正区间按需裁剪，联动跳过裁剪区预览、OSD、整段导出与原速分段导出（D-071～D-073、D-079）：
  - 开启「分析时标记回正」后，镜头回正检测与自动模板分析共用一次解码，模拟跳过暂停和 0.2× 后的接缝并检查镜头回正；
  - 识别出的回正段默认全部保留（时间轴单色橙条 `#FF872B`），支持单段二态切换（保留 ⇄ 裁剪，裁剪态显示压暗斜纹橙条且紧贴暂停后的青色手柄同步跟随，允许拖动青色手柄在回正区自由微调删留边界并联动预览与导出）、批量应用（含手动修改保护与全一致态亮灯）、数字跳选与 50 步撤销/重做；
  - 新增「上一回正 / 下一回正」（默认 `Alt+[` / `Alt+]`）与「回正切换」（默认 `鼠标右键`，允许与「暂停切换」共用同一按键并按时间轴点击位置/上下文智能识别，旧版偏好自动平滑迁移）。

### Changed

- 主界面与设置面板重构（D-079）：
  - 全界面术语统一为书面用语「回正」与标准乘号 `×`，时间轴上方左侧精简为 5 项图例（`1×`、`2×`、`0.2×`、`保留操作`、`回正`），右侧换为 `[撤销 | 重做]`；
  - 「基本」页纯移项瘦身为「变速与回正」+「时间轴与预览」+ 默认展开的「快捷键与鼠标」，将批处理大小/处理分辨率/线程数与完整 `FFmpeg` 卡片移入「性能/GPU」页；
  - 「暂停/回正」页上方并列展示同款暂停（`保留 / 按设置裁剪 / 裁剪`）与回正（`保留 / 裁剪`）单段导航卡（无底色居中详情，选中常亮），中部默认折叠「暂停动作检测参数」并展示数值摘要，底部拆为暂停（暗黄）、回正（橙色）与 0.2×（青绿，与基本页 0.2× 区域加速双向同步）三张独立批量应用卡片（全部一致时亮灯、任意混合或手柄微调即灭灯，按钮高亮配色与时间轴进度条一一对应）。
- 回正检测与自动模板分析纯 CPU 性能与内存优化（D-077、D-078）：
  - 4K 兜底 SIFT 启用整数 2× 降采样保护并加互斥串行，避免单处 4K SIFT 触发约 1.1 GiB 瞬时内存尖峰；接缝并发改为按 CPU 核数自适应（2～4 路）并改为非阻塞完成排空；
  - `jitter_r11` 新增无损剪枝：惰性缩放缓存、无候选项早停、相同预处理图复用、迭代式惰性 `ref`（候选窗内严格等价）、部分列 FFT 与按需右参照/地形早停；
  - 新增通用 x86-64 进程内 H.264 亮度解码模块 `arknight_luma.dll`（静态链接 LGPL 2.1+ FFmpeg 7.1 子集，仅随完整包分发，严格白名单并保持模板批大小不变），开启回正标记分析提速约 2.0–2.3×，1080p 常规分析提速约 1.8×，缺失 DLL 或遇到非白名单格式自动无感回退 `ffmpeg.exe`。
- 1× 同步预览高密裁剪区流畅度优化（D-080）：
  - 预览音频新增 0.20–10.0 秒同流绝对采样点精准快进（零子进程重启、零累计漂移、8 ms 淡入与挂起防漏音）、在途预热流接管、后台异步回收及穿透短暂停的 2 秒前瞻预热，消除密集跨跳时的 `wait_stream_ready` 冻屏与重复冷启 `ffmpeg.exe` 卡顿；
  - 预览视频预读门槛由 30 帧下调至 8 帧、引入自适应耗时孤岛连环打包与成本感知有界在途等待（进入等待前先并行静音/快进音频，新命令到达即刻中止不落入重复 seek），2.8K60 三项全裁 1× 连续预览的 `>100 ms` 跨跳卡顿归零。

### Fixed

- 整仓核验边界加固（D-081，`fix/v2.2-audit-hardening`）：
  - 手动拖动青色手柄越过回正区或向右折叠收口后，批量「全部保留/全部裁剪」及时间轴手动标牌、状态栏 `| 手动` 统一识别并受手动保护，不再静默覆写手调边界；
  - 修正 `0.2×` 中段未绑定保留态回正被所属片段手柄半裁或全裁时，时间轴斜纹拆分、状态栏、统计摘要与「暂停/回正」单段卡片的状态一致性，重复点击或右键被手柄覆盖的未绑定回正不再压入空撤销记录；
  - 开启「分析时标记回正」但输入录像不满足 R11 分辨率/后端要求（如 `2560×1440`、`1280×720`、非 16:9 或 OpenCV 后端）时，在分析日志与完成汇总弹窗明确提示已切换兼容检测模式；
  - 自动模板分析进入 FFmpeg 或进程内 `arknight_luma.dll` 解码前先校验容器声明时长与尾部偏移，提前拦截包边界截断的 `faststart` MP4/MKV/AVI/TS 坏片，且报错提示不再引导切换 OpenCV 绕过校验。

## [2.1.0] - 2026-12-14

### Added

- 打开录像后即可查看音频波形，放大时间轴可查看逐帧刻度。预览声音、波形和缩略图按首个显示画面对齐。

- 1× 同步预览音频、3B 跨暂停预热与竖向音量浮层（D-058，`feat/v2.1-preview-audio`，PA-01..PA-05 / PA-07）：
  - **零新增依赖预览音频引擎**：新增 `video_io/audio.py`（全仓仍维持 3 个直接运行依赖），基于内置 `ffmpeg.exe` 48 kHz 16-bit 立体声 PCM 管道与 Windows 原生 `winmm.dll`（严格 `_pack_=1` ABI 5 槽环缓、播放保活、停止闲置 3 秒自动释放防热插拔耳机占死、软件音量缩放 + 8 ms 线性淡入不动系统混音器、`waveOutGetPosition` 硬件时钟微调、永久关门闩杜绝 `ffmpeg.exe` 残留，无声卡/非 Windows/无音轨/缺 `ffmpeg` 静默降级，不触碰 `exporter/` 导出源音轨策略）；
  - **1× 发声范围与 3B 跨暂停无缝预热**：仅在有效 1.0× 连贯播放时发声，暂停、逐帧微调、拖动、手动非 1× 倍速与进入 1×/0.2× 自动倍速段（策略 2A）时 `< 5 ms` 瞬停；复用 6B-Chain 下一裁剪段终点预判后台预热 PCM 流，跨暂停无缝接声并对齐 VFR / `start_time` 偏移容器；
  - **紧凑喇叭与竖向圆角音量浮层**：底部倍速下拉旁新增 32 px 四态矢量喇叭按钮（默认开声 80%，支持 `M` 快捷键静音、左键切换与悬停/右键展开带 `WindowDoesNotAcceptFocus` 的竖向音量浮层，滚轮 `±5%` 微调，静音态后台保留 `saved_volume` 并在用户静音与 2A 自动静音间视觉分离），偏好持久化至便携 `config/ui_prefs.json`；新增 10 项单测 `tests/test_preview_audio.py` 纳入 `gate_fast`（23 项必跑）。

### Changed

- Windows 发行版只提供内置 FFmpeg 7.1 的完整版。使用默认路径 `auto` 时优先加载程序旁的 FFmpeg。
- 同一次导出可以复用已核验的时间戳，减少重复读取。仍会检查整段录像、所选音轨和成品帧数。
- 分段导出先准备各段成品。全部准备成功后再依次替换目标文件，避免某一段编码失败时提前覆盖旧文件。
- 读取录像期间会临时保护源文件。换源后过期的后台结果不会继续写回原会话。
- 导出页双导出主次辨识度与目录联动优化（D-057，`feat/v2.1-export-ui-clarity`，PA-06）：
  - 在现有 2 卡 0 增高布局下，将顶/下卡标题明确为「导出设置与整段成片」（Tooltip 标明上方路径与编码参数两套共用）与「分段独立导出（原速素材）」（移除过时「多线程极速秒切」并注明不套用 1×/0.2× 自动倍速，适合剪映/PR 二剪）；
  - 按钮文案升级为 **`导出整段视频`**（主按钮 + 单段画框图标）与 **`导出原速分段`**（新增 `accentSoft` 淡蓝描边次主按钮 + 三段分离矢量图标），并为分段卡片补齐齐平的 **`打开目录`** 按钮；
  - 新增可划选单行自动省略控件 `_ElidedLabel`（锁定纯文本防特殊文件名误解析），实时随上方输出路径联动显示 `原速拆段不合并 → 「<输出名>_segments/」`（悬停查看完整绝对路径），超长文件名绝不折行撑高面板。

### Fixed

- 修正部分录屏在预览、跳过暂停和拖动后出现的音画偏移。改善短音轨、变帧率和首画面延迟时的预览与导出。
- 修正部分 MKV、MP4 在导出时丢失末帧停留时间、AVI 混入选区外声音，以及重复旋转画面的问题。
- 检测到 TS 残包或选区经过分辨率变化时停止导出，减少截断录像或旧画面覆盖已有文件的风险。缺少 FFmpeg 和 ffprobe 时，TS 及未识别容器不再尝试静音导出。
- 审计收口加固（D-069，`fix/v2.1-post-audit-hardening`）：修正 M2TS 头部误判与尾包校验、OBS 片头重复时间戳导出 MKV、无损直通取消与同伴失败早停、FAT32/SMB 无变更时间时自动回退文件抽样校验、`.ts` 预览波形校准、打开后立即导出返回时自动补齐帧数/缩略图/波形并处理导出期间换源、含 `NOPTS` 缩略图连扫与晚起 MKV/WebM 单帧抽图、`0→N` 分析完结画面刷新及高倍放大帧刻度右边界防裁剪。
- 日常交互与静音环境体验小修（D-070，`fix/v2.1-ux-gate-polish`）：后台 PTS 校准更新总帧数时保留用户已缩放/滚动/选中的时间轴视图与拖拽状态（同时保留非线性 VFR 缩略图补抽与帧秒读数宽度）；输入框获得焦点时分析中仍支持按 `Esc` 取消分析（不影响快捷键录制与普通编辑）；无音频输出设备时预览播放不再反复拉起 FFmpeg 音频解码并支持插入耳机后自动恢复。
- 传统导出 VFR/时基偏移防错帧、16:9 强制 `.mp4` 与未分析导出加固（D-056，`fix/v2.0.1-vfr-export-hardening`）：
  - **传统路径锚点防错帧**：新增严格白名单 `_mp4_cfr_check` 与带容器 `start_time` 起播对齐核验及缓存的 `_cfr_anchor_safe`，传统滤镜导出、分块并行导出与音频混流遇到 VFR、60fps MKV+AAC 负起始偏移或 `elst` 延迟 MP4 时自动禁用 `-ss {base/fps}` 偏移跳转改从第 0 帧解码（分块回退单遍滤镜），根治通过帧数核验的静默错帧；
  - **16:9 自动模式防静默降级**：有可用 FFmpeg 时，16:9 自动模式整段导出与战斗范围模式统一强制要求 `.mp4` 输出，不再对 `.avi`/`.mkv` 静默降级传统链路（缺失 FFmpeg 时仍放行 OpenCV 兼容回退）；
  - **未分析导出可取消帧数校对与边界修复**：整段和分段导出都会在后台解码检查整段录像，检查期间可以取消。未分析且没有手动选段时，按实解帧数校对总长度，避免 OpenCV 低估帧数导致尾部丢失，并保留 `split_by_speed` 文件标签。同步修复预览预读 `speedup_02_factor` 缺省值（`2 -> 10`）与 `set_single_pause_mode` 重复点同一已锁定暂停模式多压空撤销记录的问题。
- V2.0.0 专项诊断 10 项核心缺陷分两批闭环修复（D-055，`fix/v2.0.1-legacy-export-and-truncation` + `fix/v2.0.1-session-preview-vfr`）：
  - **传统导出完整性与容器封装**：传统滤镜导出固定 `[0:v:0]`/`[a:0]` 并补齐恒定帧率与末帧显示时长（消除特定帧数 MP4 末包 `DISCARD` 少帧），发布前统一复核实解帧数与时长（缺失 `ffprobe` 自动回退内置 `ffmpeg.exe`）；无损直通移除 `±1` 关键帧容差、显式锁定 `0:v:0` 轨道并引入零解码包索引、封闭 GOP B 帧安全白名单与逐包 `(size, CRC)` 核验（未命中安全回退重编码）；选择 `.avi` 等非 MP4 后缀时发布前自动无损重封装为目标容器（覆盖有声/静音/关音频/分块/逐帧路径），并在 `export_ranges` 逐帧回退前拦截非法/重叠区间。
  - **截断录像识别**：普通自动分析在 `ffmpeg` 返回码为 0 时流式检查明确的截断/损毁解码错误并交由分析失败回调，不再以实解帧数静默发布半截结果，同时保留对 OBS 良性 `[rawvideo] non monotonically increasing dts` 与普通非致命解码告警的兼容。
  - **会话代际隔离、加速边界与 VFR 预览/缩略图对齐**：`EditorSession` 新增仅在换源成功时递增的 `_video_gen`，加载坏文件失败或导出后重建预览线程不再污染在途/排队分析或死锁「取消分析」按钮；预览加速段跨步严格止步于段尾 `e + 1` 并统一处理区间内短暂停（与 `analyzer.build_delete_set` 导出删除掩码逐帧一致）；普通预览模式在 `PreviewPtsIndex` 已校准时按真实 PTS 跨度控速（长停帧不再以平均帧率快播）；未分析时间轴的缩略图绘制、视口补抽与缓存重载统一改走“横坐标 → 帧号 → 真实 PTS”，非线性 VFR 在 `1.0×` 及缓存重载时自动精确补抽，彻底消除点击画面与缩略图错位。

## [2.0.0] - 2026-12-02

### Added

- 未分析时间轴剪映风格深青色画面条、全项目 Qt 汉化去下划线与取色吸管图标（D-054，`feat/v2-timeline-filmstrip-and-color-dialog`）：
  - 打开视频未分析前，时间轴改为剪映同款深青色顶/底条与固定 `16:9` 瓦片平铺缩略图条（彻底避免放大后画面拉伸发糊），支持后台 4 并发初始抽帧 + 缩放/平移停手 180ms 视口按需补抽（单批 24 帧、超宽屏左右均匀抽样、超高倍精细放大改单进程 FFmpeg 流式连扫提速至 ~2 秒、128 帧 LRU 内存缓存并按 16 时间桶锁定全片锚点、早缩放复位 `1.0×` 自动补洞自愈、零落盘、`-map 0:v:0` 防多轨串画，切视频/开始分析/导出/关窗立即终止子进程，分析完成后由彩色区段接管）；
  - 全应用挂载 `qtbase_zh_CN.qm`（显式打包进单文件 `.exe` 并附静态词表双保险），全面汉化 `QColorDialog`、全部 `QMessageBox` 及输入框/数字框右键菜单，自动剥除 `(&X)` 尾巴并润色术语（`屏幕取色`/`色号：`/`撤销`/`增大`/`减小`）；
  - 全局以代理样式关闭 Fusion 的 `SH_UnderlineShortcut`，彻底消除弹窗与控件怪异首字母下划线，并为取色窗口「屏幕取色」补齐深/浅主题自适应 45° 矢量吸管图标、取色时高对比双描边吸管鼠标光标（热点精准对准针尖，退出自动还原）与 Win11 DWM 标题栏同步。
- Windows V2.0.0 极简双包发行体系与元数据统一（D-052，`feat/v2-release-packaging`）：
  - 全仓版本号同步至 `2.0.0`（`pyproject.toml`、`uv.lock`、`app_core.APP_VERSION`、`main.py --check`、主窗口标题 `明日方舟剪辑工具 v2.0.0`、`QApplication` 应用版本与 Windows EXE `VSVersionInfo` 版本资源）；
  - 统一 Windows 发行产物为 `剪暂停v2.exe` 与 `v2.0.0-win-lite.zip`（98.9 MiB）/ `v2.0.0-win-full.zip`（128.7 MiB），移除 `-uv.zip` 与外层重复 9.1 MiB `source_images_*`（单份内嵌进 `.exe`，外层仅留 ~95 KiB `templates_*`、`README.md` 与 `LICENSE`）；
  - 重写面向玩家的极简 `README.md`（顶部致谢原项目 `liemark/arknight-auto-editing` 与 MIT 许可，附双包下载指引与快捷键速查）。

### Fixed

- 4K60/长视频分段精确导出提速、实时子进度与分析前时间轴体验优化（D-053，`fix/v2-segment-export-and-timeline`）：
  - `exporter/` 新增单段/首块安全 GOP `-ss` 跳转精确编码（Fail-Closed，核验失败自动回退从头顺序编码，零丢帧）与 `prepare_exact_keyframes` 共享关键帧索引，消除多碎片从第 0 帧重复解码瓶颈（4K60 中/尾段实测提速 7.5×–13.5×）；
  - `editor_session/export.py` 分段精确导出改为一次性探测共享关键帧，并接入按总帧数汇总的实时子进度、卡顿监测心跳与单调序号/取消门卫，消除长时间“无新进度”误报；
  - `qt_ui/timeline.py` 在打开视频未分析前绘制视频底轨条与引导提示，并在默认 `1.0×` 缩放下绘制自适应粗粒度时间标尺（兼容 VFR、截断 PTS 与 150% 高 DPI）。
- V2.0.0 打包边界、无控制台启动与配置嵌套非有限浮点收口（D-052，`feat/v2-release-packaging`）：
  - `main.py` 新增 `_report_startup_error` 防护 PyInstaller `console=False` 下 `sys.stderr is None` 引发的二次崩溃；
  - `tools/build_windows.py` 将 FFmpeg 伴随 DLL 拷贝收紧为 8 类官方库前缀白名单，对缺失/无效 `--ffmpeg-dir` 在编译前立即报错，修正 8.3 短路径 `%TEMP%` 误判 `RollbackError`，并将生产源码包/目录拓扑纳入 PyInstaller 热缓存哈希（冷构建自动清空旧 `build/pyinstaller/`）；
  - `build.ps1` 引入 `Invoke-Native` 避免 Windows PowerShell 5.1 重定向 `2>&1` 时因 `stderr` 正常日志中止构建；
  - `ui_prefs.py` 新增迭代 `_has_nonfinite_float` 清洗未知扩展键内嵌套 `dict`/`list`/`tuple` 中的 `NaN`/`±Infinity`；
  - `tests/test_windows_packaging.py` 扩展至 26 项回归（覆盖 8.3 短路径与非规范路径、PS 5.1 `2>&1 | Out-String`、DLL 白名单、无效/空 `--ffmpeg-dir`、`AAE_APP_VERSION` 覆盖、版本真源一致、包拓扑缓存失效与冻结/非冻结 `sys.stderr=None`）。
- V2 P1 健壮性加固与跨批次拆包收尾（D-051，`fix/v2-p1-robustness-and-polish`）：
  - **跨批次拆包规范统一**：`video_io/common.py` 升级标准三层 `_resolve_hook`（含显式 `None` 透传）并补齐 `video_io/` 6 层 AST 无环 DAG 守护测试；`qt_ui/settings_panel` 与 `qt_ui/main_window` 收紧为严格 `_ORIG_HOOKS[name]` 查表；清理 `editor_session/__init__.py` 与 `qt_ui/theme/__init__.py` 冗余内部重导出并加固 2 处历史单测隔离与竞态；
  - **预览与精确导出并发健壮性**：`video_io/thread.py` 实现 `CMD_SEEK_LATEST` 原子节流（不打乱控制命令顺序、无空窗）并保留无 `request` 的 `CMD_SET_TOTAL` 活跃请求号；`video_io/pts_index.py` `_ProcGroup` 补终止/强杀门闩防晚注册子进程漏杀；`exporter/{exact_export,legacy_export}.py` 将同目录 `concat.txt`/`alist.txt` 改为相对 basename、临时目录启用 `ignore_cleanup_errors=True` 并在并行拼接完成或回退单遍前立即删分片；`exporter/probe.py` 修复 `_has_audio_stream` 瞬时异常不再污染缓存并补齐 `_index_partial` 的 `fps`/`ffmpeg_path` 透传；
  - **桌面体验与数据安全**：修复 Windows 路径含空格/逗号/`&` 时「打开输出文件夹」定位失效；`app_core.py` 补 JSON 持锁读取、禁用 `NaN`、`os.replace` 5 次短退避重试与损坏关键帧条目容错；`ui_commands.py`/`ui_prefs.py`/`actions.py` 补非 ASCII 数字拒绝、大数溢出捕获与偏好字段严格类型清洗；CPU 分段导出尊重用户 `export_workers` 并按并发度限制单任务 `encode_threads` 防线程过载；修复暂停跳转输入框持焦回车不回写钳位值、切视频残留旧帧/拖拽状态、`undo/redo` 残留拖拽快照、非选中态误发暂停选中信号、孤立暂停帧吞并后续普通帧及窗口最小化覆写正常坐标。
- V2 P0 核心稳定性修复与未分析态精准总帧数（D-050，`fix/v2-p0-core-stability`）：
  - **防静默截尾与总帧数同步**：`pipeline.py` 解耦常规全片分析的 `decode_to_eof=True` 与 `strict_stderr`，消除容器头帧数偏小导致的尾帧静默裁切同时保持 OBS 非致命告警仅降级记录；未分析视频打开时由 `PreviewPtsIndex` 在通过 Gate B+C 尾帧可达校验（`tail_verified=True`）后自动回填真实总帧数并同步刷新时间轴与画布帧号 OSD，导出后重建预览传入已知真实帧数；
  - **OpenCV 元数据清洗与句柄防漏**：`media_utils.py` 新增 `sanitize_cv_fps` / `sanitize_cv_total_frames`，覆全 5 处 OpenCV 入口并修复预览线程构造异常漏句柄与负帧数误判 EOF；
  - **精确音频流式混流加固**：`exporter/exact_audio.py` 新增 `mux.stdout` 独立读泵线程支持非阻塞取消，解码器异常退出时立即报错中止不再灌入静音，并严格按「停信号 → 杀进程 → 等两线程 → 关管」顺序回收资源；
  - **会话代际锁与取消状态一致**：`editor_session/` 引入 `_analysis_gen`/`_export_gen`/`_seg_export_gen` 防止快速切换/导出竞态卡住界面，导出预检取消补发取消信号，移除后台线程越界重建预览兜底；
  - **桌面交互与关窗防护**：`qt_ui/settings_panel/prefs.py` 参数校验改用当前区域 `QLocale` 解析兼容逗号小数；`qt_ui/main_window/` 增加关窗确认重入锁、退出态任务/警告/报错弹窗抑制与全部模态框/导出双确认 `_closing` 门卫。

### Changed

- 按职责将 `qt_ui/main_window.py`（3,336 行）拆分为同名子包 `qt_ui/main_window/`（D-049，`refactor/split-qt-main-window`，Batch 4B-3）：
  - 内部按 5 层严格无环 DAG 拆分为 10 个子模块 + `__init__.py` 兼容门面：`helpers.py`（主窗口通用常量、控件工厂、滚轮模式解析与三层 `_resolve_hook`）、`bridge.py`（`_SessionBridge` 29 信号线程桥接）、`widgets.py`（`_TransportFlowLayout` 与 `_CompactSpeedComboBox`）、`osd_popup.py`（OSD 样式常量、`_ColorSwatchButton` 与 `OsdStylePopup`）、5 个互不导入的功能混入（`layout.py` 布局与信号接线、`shortcuts.py` 命令/快捷键/滚轮与长按连发、`session_callbacks.py` 会话回调/状态栏与卡顿看门狗、`actions.py` 载入/播控/时间轴/OSD 弹窗与分析导出动作、`theme_prefs.py` 主题过渡遮罩/几何与偏好持久化）以及 `window.py`（`MainWindow` 主类装配、全部 9 项 Qt 生命周期/事件覆写与 `run_qt_app`）；
  - `tests/test_bugfixes_regression.py` 新增 `qt_ui/main_window/` 5 层无环 DAG、5 混入互不依赖、域隔离、`_SessionBridge` 29 信号注册及三层打桩契约回归用例，`tests/test_qt_regressions.py` 同步升级 `qt_ui/` 递归扫描为 `rglob("*.py")`。
- 按职责将 `qt_ui/settings_panel.py`（3,530 行）拆分为同名子包 `qt_ui/settings_panel/`（D-048，`refactor/split-qt-settings-panel`，Batch 4B-2）：
  - 内部按 5 层严格无环 DAG 拆分为 9 个子模块 + `__init__.py` 兼容门面：`helpers.py`（常量、控件工厂、数值夹紧、FFmpeg 能力格式化与三层 `_resolve_hook`）、`controls.py`（`_FlowLayout`/`SegmentedTabWidget`/`ShortcutCaptureWidget`/`_WheelDir*`/`_RichComboDelegate`/`_RightAlignedComboBox`）、6 个互不导入的功能混入（`tab_basic.py` 基础与 FFmpeg、`shortcuts.py` 快捷键与滚轮录制、`tab_perf.py` 性能/GPU 与日志、`tab_match_pause.py` 识别阈值与暂停处理、`tab_export.py` 导出与码率进度、`prefs.py` 偏好读写与参数校验）以及 `panel.py`（`QtSettingsPanel` 主类装配、16 信号与 Qt 生命周期）；
  - `tests/test_bugfixes_regression.py` 新增 `qt_ui/settings_panel/` 5 层无环 DAG、6 混入互不依赖、域隔离与三层打桩契约回归用例。
- 按职责将 `qt_ui/theme.py`（2,357 行）拆分为同名子包 `qt_ui/theme/`（D-047，`refactor/split-qt-theme`，Batch 4B-1）：
  - 内部按 4 层严格无环 DAG 拆分为 5 个子模块 + `__init__.py` 兼容门面：`palette.py`（调色板/字体/DPI 对齐/按键映射/DWM 标题栏与 `_resolve_hook`，资源路径适配至 `qt_ui/assets` 并以 `_set_current_palette` 就地同步共享字典）、`icons.py`（矢量图标自绘与缓存）、`widgets.py`（弹窗/下拉壳层/Tooltip/`ToggleSwitch`/`ThemeRevealOverlay`）、`qss.py`（Win11 Fluent QSS 与 `QPalette` 构建缓存）与 `apply.py`（全局主题应用入口），其中 `icons`/`widgets`/`qss` 互不导入，核心可打桩点支持三层打桩兼容；
  - `tests/test_bugfixes_regression.py` 新增 `qt_ui/theme/` 无环 DAG、资源路径与共享调色板一致及三层打桩契约回归用例。
- 按职责将单文件 `editor_session.py`（3,370 行）拆分为同名包目录 `editor_session/`（D-046，`refactor/split-editor-session`）：
  - 内部拆分为 8 个严格无循环依赖子模块：`models.py`（会话常量、`SessionCallbacks`、默认参数与 `_resolve_hook`）、`segments.py`（纯函数区段操作、时间基换算、源保护与导出报告拼装）、5 个互不依赖的功能混入（`playback.py` 视频加载/预览线程/PTS 与精确时钟缓存、`timeline.py` 时间/OSD/摘要统计、`editing.py` 撤销重做/区段与暂停模式编辑、`analysis.py` 模板与硬件画像/战斗范围/后台分析、`export.py` 整段与分段导出调度）以及 `session.py`（`EditorSession` 主类装配、生命周期与任务状态）；通过 `__init__.py` 门面完整导出全部公开与兼容符号，跨模块与外部可打桩调用点经 `_resolve_hook` 支持门面/定义子模块/调用子模块三层打桩兼容；
  - 同步 `.gitattributes`（`/editor_session.py` → `editor_session/** text eol=lf`）及 `tests/test_bugfixes_regression.py` 包结构无环 DAG、5 混入互不依赖与三层打桩契约回归用例。
- 按职责将单文件 `exporter.py`（3,334 行）拆分为同名包目录 `exporter/`（D-045，`refactor/split-exporter`）：
  - 内部拆分为 8 个严格无循环依赖子模块：`common.py`（公共常量、异常、共享缓存、编码参数与带进度 FFmpeg 运行器）、`probe.py`（传统路径音轨/时长/帧数探测与关键帧索引）、`exact_clock.py`（精确源帧时钟读取、片头 PTS 规范化与缓存辅助）、`exact_audio.py`（精确时钟流式 PCM 音频裁剪与 AAC 混流）、`exact_keyframes.py`（精确导出 MP4 `moov` 关键帧解析与 GOP 并行分块规划）、`legacy_export.py`（无损直通、单遍/并行滤镜、音频混流与逐帧管道回退阶梯）、`exact_export.py`（精确视频滤镜、并行/单遍精确导出与成片核验）、`dispatch.py`（对外入口 `export_video` / `export_ranges`），通过 `__init__.py` 门面完整导出全部公开与兼容符号，核心可打桩调用点经 `_resolve_hook` 支持门面/定义子模块/调用子模块三层打桩兼容；
  - 同步 `.gitattributes`（`/exporter.py` → `exporter/** text eol=lf`）及 `tests/test_bugfixes_regression.py` 包结构无环 DAG 与三层打桩契约回归用例。
- 按职责将单文件 `video_io.py`（3,809 行）拆分为同名包目录 `video_io/`（D-044，`refactor/split-video-io`）：
  - 内部拆分为 6 个无循环依赖子模块：`common.py`（常量、`PreviewPtsIndex`、`video_file_key` 与辅助函数）、`container_fast.py`（纯 Python MP4 `moov` / MKV EBML 预览 PTS 快速建表）、`pts_index.py`（FFmpeg `framecrc` 兜底与首尾帧探针编排）、`seek.py`（PTS 校验精准 seek 与校准）、`prefetch.py`（6B-Chain 备胎句柄连环预读工人）、`thread.py`（主预览线程 `VideoIOThread`），并通过 `__init__.py` 门面保持全部公开及兼容符号零破坏导出；
  - `tools/pause_eval_data.py` 扩展支持对包目录（`video_io/`）所有 `.py` 文件计算确定性脏代码哈希，`.gitattributes` 同步声明 `video_io/** text eol=lf`。

### Removed

- 剥离运行期 CUDA/PyTorch 下载、废弃分析后端、`autotune` 与 `imageio` 备胎依赖（D-043，`refactor/strip-legacy-backends`）：
  - `gpu_caps.py` 移除运行期 `uv.exe`/2.5GB CUDA(`torch`) 下载安装器与首启弹窗、移除根目录 `gpu_pack.ps1` 及 `arknight.spec` 中的全量 Python 标准库 `_stdlib_hiddenimports()`；保留导出阶段显卡硬件编码器（`nvenc`/`qsv`/`amf`）检测与并发控制；
  - `pipeline.py`、`matcher.py`、`analyzer.py`、`gpu_caps.py` 收口分析路径为解码 `A_PT`（`ffmpeg_sw_passthrough`）+ `OpenCV` 回退、匹配 `CPU 批量` + `cv2 直算`，移除 8 种历史硬件解码变体、`torch_cuda`/`torch_dml`/`opencl`/`cpu_pool` 与进程池死代码；
  - 移除 `matcher.autotune`（含 `editor_session.py`、`qt_ui/main_window.py`、`qt_ui/settings_panel.py` 自动测速与重新测速按钮、`app_core.py` 测速读写函数与 `ui_prefs.py` 的 `match_autotune` 默认键），Tab「性能/GPU」下拉精简为「分析解码」3 项与「模板匹配」3 项（旧配置历史后端键自动告警回退默认项）；
  - 移除 `imageio` 依赖与 `exporter.py`/`gpu_caps.py`/`main.py` 中的 `imageio` / `imageio_ffmpeg` 回退分支，缺 FFmpeg 时逐帧导出直落 `cv2.VideoWriter`；`pyproject.toml` 直接依赖精简至 3 个（`numpy`、`opencv-python`、`PySide6-Essentials`），同步重生成 `uv.lock` 与 `requirements.txt`（锁文件与依赖清单清零 `imageio`/`pillow`/`torch`），并在 `arknight.spec` 中排除 `imageio`/`PIL`/`Pillow`；
  - 将全仓最后一个上游 CRLF 文件 `analyzer.py` 转为 LF，清零 `.gitattributes` 与 `tools/gate_fast.py` 全部历史 CRLF 豁免（`LEGACY_CRLF = set()`）。
- 下线旧版 Tkinter 桌面界面（D-042，`refactor/remove-legacy-tk`）：
  - 移除 `preview_player.py`、`settings_panel.py`、`ui_theme.py`、`timeline_widget.py`、`win_dnd.py`（共 5,850 行）以及 `main.py` 中的 `main_tk()` / `--tk` CLI 参数与 `--check` 的 `Pillow/ImageTk` 检查，V2 全面转向纯 `PySide6`（Qt6）桌面端；
  - 从 `pyproject.toml`（及 `uv.lock` / `requirements.txt` 直接依赖项）移除 `pillow`（因 `imageio` 仍传递依赖，将于第二批随 `imageio` 一并彻底卸载），`arknight.spec` 移除 `PIL.ImageTk` 并排除 `tkinter`；
  - 7 个受影响测试文件全部迁移至无头 `EditorSession` / 纯 Qt 路径（另同步 `tests/test_scale_wiring.py` 1 处注释），历史 CRLF 豁免缩减至仅剩 `analyzer.py`。

### Added

- Qt6 进阶版预览帧号 OSD 与快捷键暂停胶囊精修（D-037，`feat/qt6-osd-and-ui-polish`）：
  - `ui_prefs.py` 新增 6 项严格清洗偏好（`osd_backdrop` / `osd_stroke_color` / `osd_opacity` / `osd_format` / `osd_font_weight` / `osd_lock_width`），保留 `DEPRECATED_KEYS` 兼容旧配置与 `--tk`；
  - `qt_ui/video_canvas.py` 与 `qt_ui/main_window.py` 新增 5 样式（无/投影/细描边/粗描边/暗底胶囊，半透明描边走离屏整层合成防发脏）、不透明度（20–100%）、4 内容格式（含 `editor_session.py` 同源 VFR 时间与多态段状态）、字重切换与右对齐定宽防跳动，OSD 仍仅预览不写入导出；
  - `qt_ui/settings_panel.py` 去掉快捷键暂停切换胶囊 `"✓ "`，新增 `tests/test_qt_osd.py` 10 例纳入 `gate_fast.py` 19 项必跑清单。
- 预览跳暂停 **6B-Chain 双 OpenCV 乒乓连环预读**（D-035，`feat/preview-pause-prefetch-6b`）：
  - 全部逻辑收口于 `video_io.py`（核心 7 文件与 GUI 0 改动），保持 0 构建等待、0 磁盘缓存、0 新重型依赖与 GPU 0% 休眠；
  - 单所有权主/备双 `cv2.VideoCapture` + `eta` 预算连环小岛预读（覆盖 `>30` 帧暂停与 `≤35` 帧短保留段，单批 ≤30 帧且 ≤128 MiB），并优化 `_grab_n()` 避免本地缓冲超前时倒退 seek；
  - 4K60《失控.mkv》跨暂停均值从 `239.0ms` 降至 **`7.2ms`**（快 33×），4 片 10 窗 `3,801/3,801` 帧 RGB bit-exact，停播释放副句柄且异常无感回退 `6A`；
  - 新增 13 例回归测试 `tests/test_video_io_prefetch.py` 纳入 `gate_fast.py` 必跑清单。
- 时间轴缩放中心三态可选项（D-031，`feat/timeline-zoom-anchor`）：
  - 在 Tab 0 卡片末尾新增 `82px` 右对齐下拉框（`跟随鼠标` / `红条原地` / `红条居中`），展开双列显示释义与完整 Tooltip，持久化至 `ui_prefs.json`（`test_qt_ui` 59 例 / `test_ui_polish_core` 34 例）。
- 纯 `PySide6`（`Qt 6.12.0`，LGPL-3.0）+ `A1×L1` / `A1×C` 桌面界面重写与 Plan B 交互重构（D-030，`feat/gui-qt6`）：
  - 新增无头会话引擎 `editor_session.py`、20 项键鼠/滚轮命令注册表 `ui_commands.py`（含 `R3-C3` 每模式独立滚轮方向对调与单修饰键防误触）及 `qt_ui/` 6 模块；
  - 实现三阶表面 / 3 档圆角 / 3 级蓝白配色、对称四角 OSD、`C1`/`C3` 时间轴、Tab 1–4 纵向滚动与 `M2-D` 徽标说明、`_TransportFlowLayout` 折行、多屏负坐标校验与 `<程序目录>/config/` 便携配置；
  - 新增 `tests/test_qt_ui.py`（58 例）与 `tests/test_ui_polish_core.py`（33 例）纳入 `gate_fast.py` 必跑清单与 `gate_full.py` 全量回归。
- 可控 GUI 改版与原生体验增强（D-029，`feat/gui-ui-polish`）：
  - 零第三方依赖实现 Windows 深/浅色主题（只读 `AppsUseLightTheme` + DWM 暗色标题栏）、`ctypes` `WM_DROPFILES` 拖放与 `ui_prefs.json` 原子持久化（绝不写注册表）；
  - 新增时间轴 7 色图例、跳段与 50 步撤销/重做、`显示帧号` 开关、可划选只读文本、Tab 1 `FFmpeg 路径` 透传、Tab 3 图标阈值展示、Tab 5 三选一码率模式、保留音频开关与二次确认；
  - 新增 `tests/test_ui_polish_core.py` 29 例纳入 `gate_fast.py` 必跑清单。
- 标准无黑边 16:9 录屏普通启动默认启用零延迟单趟因果暂停状态机（`pause_rules.PauseFsm16x9`），固定走 `FFmpeg 软件 scale=area + CPU 批量`；无须手工战斗范围即可区分战斗暂停、入场/片尾高亮棋盘与战败模糊，非 16:9 素材自动告警并回退旧字母判定（D-025 引入，D-028 移除暂停菜单模板与 `K=4` 回退缓冲）。单测 `tests/test_pause_fsm_16x9.py` 7 例纳入 `gate_fast` 必跑清单。
- 自动模板分析支持用 `--battle-scope` 指定原录像中已确认的战斗范围。在范围内逐帧识别右上角 ▶ 和 Ⅱ，范围外原速保留。三份原片的范围随评测清单提供（D-022；D-025 起普通启动对标准 16:9 默认改用因果状态机，`--battle-scope` 保留作显式覆盖）。
- 判定规则纯函数层 pause_rules.py + 双跑等价工具 tools/pause_dual_run.py（2/3/4.mp4 全部 PASS）
- pause_rules 边界单测 10 例（tests/test_pause_rules.py）
- 制度六件：AGENTS / docs/INVARIANTS / docs/DECISIONS / docs/STATE / docs/EVAL / CHANGELOG
- 提交级门禁 tools/gate_fast.py（EOL / 大文件 / 裸 except / pass-only ratchet / 单测）
- 门禁可删性修复：gate_fast 增加必跑测试文件清单，且要求文件里真有测试定义；删除/清空/只写注释的空壳都会失败（含守护测试 tests/test_gate_guard.py，7 例）
- 判定质量评测（D-009）：tools/eval_pause.py（score/compare/import-labels）与 tools/pause_eval_data.py（snapshot/sample/盲包），源帧真值、显式时基排除、不做总分
- 3.mp4 生产快照与 30 候选 / 10 盲标窗口（数据在 .cache/pause_eval，版本化清单在 eval/pause/v1）
- 测试：eval_pause 38 例、eval_pause_cli 21 例、pause_eval_data 14 例；另新增 scale_wiring 3 例（钉住比例提示的接线）与 gate_doctor 4 例（钉住 review 项的三条规则）；gate_fast PASS
- 素材比例与模板源图比例不一致时给出提示：分析前比较两者（容差 2%），不一致则弹窗并写运行事件（app_core.video_scale_warning；单测 tests/test_video_scale.py 9 例）。只提示，不改变判定行为。

### Changed

- 精确导出流式进度/分析时钟复用/GOP 并行提速、预览快建表与 Qt6 视觉还原（D-039，`fix/export-clock-progress-and-ui-restore`）：
  - `pipeline.py` / `exporter.py` / `editor_session.py`：16:9 `A_PT` 软解分析顺带采集精确解码时钟（5 片 296,683 帧热/冷一致）入同片内存缓存，精确导出新增流式读时钟确定百分比进度、GOP 关键帧跳越并行编码（`2.mp4` 端到端 `~182→64.3–68.9s`，提速 `2.6–2.8×`，编码前源帧/成片 PTS/音频 PCM 0 差异且异常 Fail-Closed 回退单遍）与短 MKV 片头前置剪枝/有界关键帧探测；
  - `video_io.py`：新增 Fail-Closed 纯 Python MP4 `moov` 与无缓冲 MKV EBML 预览 PTS 快建表并并发执行门禁 B/C（`1–4.mp4` `0.16–0.24s`、4K60《失控》`0.48s`，异常自动回退 `ffmpeg framecrc`）；
  - `qt_ui/{main_window,settings_panel,timeline}.py`：恢复「导出整段剪辑视频」蓝底 `role="primary"` 主按钮、「硬件能力（实测）」`#00CED1` 青绿色标识与双行导出状态区，时间轴/OSD/`lbl_time`/摘要统一优先走真实相对 PTS（保留 `X帧（Y.YYY秒）` 格式）；
  - `tools/gate_fast.py`：必跑 19 套件改按 LPT 顺序入并发池，门禁实测稳回 `8.2–8.7 s`（`<10 s` 预算）。
- 工程治理门禁提速与文档瘦身（D-036，`chore/gate-speedup-and-doc-trim`）：
  - `tools/gate_fast.py` 增补 `.agents`/`.codex` 跳过、4 张上游原图 `LEGACY_LARGE` 动态命中豁免与 `.spec`/`.githooks/*`/`LICENSE` EOL 检查，测试改用 `ThreadPoolExecutor` 并发（单套件 60s 超时、全 18 文件拦截 `Ran 0 tests`）提速至 `< 7s`，并以 `fast:nested` 账本隔离、按实跑项写 `checks` 及 `with open` 消除 `ResourceWarning`；
  - `tools/gate_full.py` 新增 `--skip-fast` / `--skip-fast-reason`、`tools/gate_doctor.py` 跳过 `fast:nested`，`.githooks/pre-push` 去重（约 110 秒）与补 `upstream/main` 回退；补齐 `.gitattributes` 全部自研根 `.py`/`.githooks/*`/`eval/**`/`pyproject.toml`/`requirements.txt` 的 `eol=lf`、`.gitignore` `.codex/` 及瘦身整理文档。
- 默认桌面入口由 Tkinter 切换为纯 `PySide6`（D-030，`feat/gui-qt6`）：
  - `main.py` 默认启动 Qt6 Fluent 界面（`--tk` 保留旧 Tk 备用入口一版），新增运行时依赖 `PySide6-Essentials==6.12.0` 并同步 `arknight.spec`；
  - Qt6 时间轴右键仅操作暂停段；`tools/gate_fast.py` 将 `.svg` 纳入 `--eol` 扫描、跳过本地 `config/` 目录，并配置快慢门禁分层。
- 暂停阈值与 Tk 交互精简（D-029，`feat/gui-ui-polish`）：
  - 暂停无操作阈值默认调整为直白 `4.0`（`BOUNDARY_HYSTERESIS=0.0`，与 `tools/pause_eval_data.py` 对齐且与 D-013 逐帧 0 差异）；
  - 顶栏路径框支持回车去引号直载，「自动模板分析」运行时改为原位可点取消按钮并去重快捷键提示。
- 简化 16:9 自动因果暂停状态机（D-028，`feat/drop-pause-menu-fsm`）：
  - 移除 `templates_battle/pause_menu_quit.png`、`load_pause_menu_templates`、`need_menu_mask` 惰性匹配与 `K=4` 回退缓冲，`PauseFsm16x9` 收简为 3 参数零延迟状态机；
  - 补齐 `auto_16x9=None` 编译失败回退时的战斗图标门禁；`3.mp4` 删留与基线 0 差异且分析提速至 `0.931 ms/帧`（`27.74 s`）。
- 标准 16:9 录屏在普通模式下导出 `.mp4`（且检测到可用 `ffmpeg`）时默认接入按原片源帧精确时钟导出（整片与分段共享一次原片时钟，D-026）；异常时 Fail-Closed 直接报错而不静默切回旧 `concat`。
- 指定战斗范围后，整片和分段 MP4 都按原片时间裁剪。两次暂停之间只恢复一帧时，这一帧保留原来的显示时长。音频沿用原片时间，短暂无声的缺口也会保留（D-023）。
- 战斗分析会检查完整视频轨。原片被替换、仍在写入、片尾损坏，或实际视频时长无法确认达到 60 秒时，会提示原因。重新分析后，两种导出入口均要求本次分析成功（D-023）。
- 批量重新应用 Auto 时使用与首次分析相同的暂停边界规则。
- 暂停段边界差分加入 4.0–6.0 保守带（默认阈值 5.0）：带内不再整段删除，以降低解码/缩放差异造成的删除量翻面（D-013）
- 本地 ffmpeg 放入程序目录（7.1 静态版），自检由 FAIL 转 PASS
- `tools/gate_full.py` 不再硬编码素材路径（原为 `D:/qq下载/920/3.mp4`）：改为 `--video` > `$ARKNIGHT_VIDEO` > `.cache/local.json`（gitignored）> 记 skip。换机不用改代码，显式给错路径也不会被悄悄换成别的素材。

### Fixed

- 切换配置目录后立即读取对应目录的设置。Qt 打开新片时，逐帧刷新读取当前会话的索引，同路径更换素材后重新校验。
- Windows 完整包在程序旁附带 FFmpeg；构建时可用的 uv 也随包分发。轻量包使用外部 FFmpeg。打包与验收可复用现有 Python 环境，包自检结束后回收临时目录。

- 修复多视频轨选轨漂移、精确导出冷/热时钟边界与 VFR 预览/摘要时长偏差（D-039，`fix/export-clock-progress-and-ui-restore`）：
  - `gpu_caps.py`：`build_decode_cmd` 无条件统一加入 `"-map", "0:v:0"`，消除双视频轨素材开/关时钟采集的选轨分歧；
  - `exporter.py` / `editor_session.py`：修正片头 `<32` 帧非单调 PTS 冷/热缓存时长一致、`truncated`/`tail_completed` 缓存边界、`frames_arg + 1` 真 EOF 探测、`<33` 帧短视频进度分母虚高、编码段 ETA 重置及 VFR 状态栏「预计保留」时长按实际保留 PTS 区间累加；
  - `video_io.py`：修复预滚 `elst` MP4 时间偏移、无 `elst` B 帧 VFR MP4 末帧解码序时长虚高与 VFR 末帧长停留总时长低估；回归单测扩充至 `test_exact_export_clock` 43 / `test_video_io_prefetch` 42 / `test_qt_ui` 71 / `test_gate_guard` 16 / `test_qt_osd` 11 例。
- 修复重复 PTS 或微偏帧率容器（如 OBS 录制的 `2.mp4`）预览跳暂停闪出 PAUSE 的缺陷（D-038，`fix/preview-pts-verified-seek`）：
  - `video_io.py` 新增全容器零解码后台 PTS 索引 `PreviewPtsIndex`（`ffmpeg -c:v copy -f framecrc`，`2.mp4` 18.4 万帧约 `0.84s`）及独立未 seek 句柄首帧偏移校准（防 `.ts`/`.m2ts` `cap.set(0)` 偏移毒化），缺失 `ffmpeg`/异常均 Fail-Closed 安全降级且退出幂等回收子进程；
  - 6A 主句柄与 6B 备胎共享「先验再退」`_verified_seek_cap`（`grab()` 后读 `POS_MSEC`）与 `_grabbed_pos` 契约，消除吞帧偏 +1 与 `-2..+2` 帧 seek 漂移，`--battle-scope` 绝对隔离；
  - `editor_session.py` 按 `(path, mtime_ns, size)` 缓存索引并支持导出恢复免重建；`tests/test_video_io_prefetch.py` 扩至 30 例（含真实 `ffmpeg.exe` 多容器像素级 seek 单测）。
- 修复 Qt6 9pt 合成粗体发糊、多档 DPI 边框对齐、外观切换卡顿及预览粗糙时钟（D-034，`fix/qt6-crisp-theme-and-clock`）：
  - 清零全仓 `qt_ui/` 20 处 `600`/`DemiBold`（9pt 改 `400`，OSD/空态标题改真 `700`）；
  - 新增 `snap_px`/`snap_pen_width`/`snap_stroke_coord` 物理对齐与 5 档 DPI 时间轴裁剪（160/160 零断层/零漏角）；
  - 窗口级 QSS + `_ToolTipPolishFilter` + 缓存 + `apply_palette` 就地刷新，150% DPI 切换提速至 `207–233ms` 并新增 300ms `ThemeRevealOverlay` 圆形扩散动效；
  - `video_io.py` 切 `perf_counter()` + 2ms 分片等待、跨暂停重锚、`_safe_fps` 防除零及 `_VideoIOQuit` 单次释放（`test_qt_ui` 62/62、`test_ui_polish_core` 38/38）。
- 修复 Qt6 150% DPI 多项视觉瑕疵与 4K60 预览进/出暂停卡顿（D-033，`fix/qt6-visual-and-preview-polish`）：
  - 根治 5 类圆角漏直角（画布/时间轴 `QPainterPath` 裁剪、`QComboBox` 透明无框壳、`OsdStylePopup`/`open_row_menu` 去双壳、`scChip`、`QToolTip` `6px` 圆角过滤）；
  - 收紧 `speed_combo` 至 `78px`、去未装字体并消灭 `<9pt`/`11px` 半像素小字、画布按物理像素输出、统一竖线 `|` 与清理 `ui_prefs` 废弃键；
  - 精简 Tooltip 至 4 处、快捷键 3A 分割线与 `shortcuts_expanded` 持久化、顶栏「打开视频」回退左紧邻位；
  - 预览主线程瘦身与 `video_io.py` 自适应顺序 `grab`（60fps=180f，步骤 4 中断禁推旧帧，`失控.mkv` 45f 跳段提速 `3.54×`）。
- 修复 1×/2× 速度模板水平搜索 ROI 过窄导致偏移录屏误判为 0.2×（D-032，`feat/speed-roi-tolerance`）：
  - `analyzer.py` 新增 `SPEED_ROI_X_MARGIN_RATIO = 0.025`（400×225 下 ±10 px，距 `▶/Ⅱ` 保持 9–10 px 隔离），救回 3 条偏移 16:9 录屏漏检 `1×` 且 11 条基准/负样本片 0 差异（`test_battle_icons` 9 例）。
- 修复导出、编码器与解码/时间轴交互多项缺陷（D-027，`feat/gui-bugfixes`）：
  - 启用检测到时的 `libx265`（抑制 info 日志误判）、预设白名单、`check_source_output` 防覆写原片、同目录原子落盘与 `per_frame`/`export_ranges` 取消及错误回读；
  - `OpenCvGraySource`/`FfmpegGraySource` 坏流报错、`Esc` 协同取消、`load_video()` 先探活再替换旧会话、高核数并发上限 clamp、整/分段导出互斥及时间轴 `_static_gen` 增量底图消闪烁。
- 兼容 OBS/Lavf59 片头非单调 PTS 与流式音频收口（D-026，`feat/auto16x9-exact-export`）：
  - 允许片头 `n < 32` 非单调 PTS 线性重排，`n >= 32` 拒导；音频流水线改 4096 帧分块 O(1) 流式读写并响应段内取消，修正 `tools/check_frames.py` 的 `-enc_time_base:v demux`。
- 补齐《失控》（`[558,27955)`，+6 段 1,209 帧）与《生人》（`[1118,22581)`，+5 段 1,489 帧）的战斗范围并完成源码 GUI 修正版导出与全项音画复核（D-025）。
- 修复普通模式 GUI 分析完成后未同步 `total_frames = len(states)` 导致开变速/分段导出越界崩溃或全片尾部多 1 幽灵帧的问题，以及未封尾 MKV（`total=0`）传 `-frames:v 0`、`--onefile` 资产目录遮蔽和完成弹窗后端标签不同步等问题（D-025 盲审收口）。
- 修复 `Matcher.classify` / `Matcher.score_batch` 首个批次未执行批内静止帧跳过的问题，并将 16:9 自动模式固定为精确 `FFmpeg 软件 scale=area`（`A_PT`）+ `CPU 批量`，避免 `nv_scale_cuda` 缩放分差拆段与 `d3d11va`/`OpenCL` 速度退化（D-025，D-028 移除暂停菜单惰性匹配）。
- 补齐《人造物》首尾正常战斗的识别范围。两项加速关闭、批量「全部裁剪」时可再剪去 9 段暂停，共 14.583 秒，并完整保留胜利横幅和加载（D-024）。
- 指定战斗范围后，预览变帧率录像时能定位到所选的源帧并显示对应时间。边播放边重新分析时，预览也会跟随新的裁剪结果（D-023）。
- 两处类型标注与实际不符（外部类型检查器一次性审计发现，不引入该工具）：
  `tools/gate_runs.append_run` 声明返回 `dict` 但写账本失败时返回 `None`，改为 `dict | None`；
  `tools/eval_pause` 的 `item` 被推导为 `dict[str, int]` 后又写入 `kind`/`notes` 字符串，改为显式 `dict[str, object]`。两处都不改运行时行为。
- tools/gate_fast.py 的 except 扫描不再遍历 `.cache/`（gitignored 临时目录）：代理留下的探针脚本会把 pass-only 计数顶高（2026-11-14 曾 42→44；2026-11-15 已到 42→96），使产品代码未变时门禁变红。目录排除同时记入账本 skips（except-scan:skip-cache），跳过仍然可见。

## [0.0.0] - 2026-11-11

### Added

- 以上游 v26.10.07 为基线建立独立仓库（D-001）
- BASELINE.md：自检 / 分析 / 导出三项基线证据
