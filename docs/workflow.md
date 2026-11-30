# 端到端工作流与断点续跑 SOP

## 一、总流程（每日北京时间 23:00 自动反推 + 成片自动质检）

1. **读取 Notion 待办列表**
   - 通过 Notion MCP 全量查询 `爆款视频拆解库` 中所有 `状态 == 待处理` 的页面（不限制编辑时间为当天，防止跨天未开机漏单）。
   - 若无记录，直接进入第 4 步成片自动质检扫描。

2. **逐条串行处理（严禁攒批回写）**
   对每一条命中的记录，严格按以下 4 步闭环：
   - **步骤 A（锁单）**：将 Notion 该条记录状态更新为 `处理中`。
   - **步骤 B（采集落盘）**：
     - X / YouTube：运行 `.\.venv\Scripts\python.exe scripts\fetch_video.py --url "<原始链接>" --task-id "<notion-page-id>"`。
     - 抖音 / 小红书（阶段 2）：先执行 `ego-browser skill` 确认命令，再用 `ego-browser` 在独立后台 Space 打开清洗后的链接，复用已登录态提取无水印视频直链与作者原文，下载至 `data/<task-id>/source/` 并写入 `meta.json`。
     - 若遇登录过期或滑块验证：立即停止该条，将 Notion 状态改为 `需人工验证` 并写明原因，继续下一条。
   - **步骤 C（原生视频逆向）**：
     - 直接读取 `data/<task-id>/source/` 中的视频文件与 `meta.json` 原文。
     - 按 `prompts/reverse-video.md` 生成拆解与 Muse 提示词，保存至 `data/<task-id>/analysis.md`。
   - **步骤 D（回写 Notion）**：
     - 将 `analysis.md` 写入对应 Notion 页面正文。
     - 回填 `名称`、`平台`、`需要垫图`、`本地路径`，并将 `状态` 更新为 `已反推`。

3. **本地双语无限画布工作台投喂与一键剪辑合成（`http://127.0.0.1:8765`）**
   - 运行 `.\.venv\Scripts\python.exe scripts\flow_workbench.py build --all --open`（或双击桌面 `爆款视频工作台` 图标）自动启动后台合片微服务端并打开 100% 大字双语画布 `data/flow_workbench.html`。
   - **投喂生成**：在画布上点 `展开看词 ▾` 查看英文原词与中文翻译对照，点 `📋 复制英文` 仅复制纯英文词；先在 Flow 用 Nano Banana 2 免费生成基准垫图与分镜首尾帧图（尾帧挂入 `①首帧图 + 对应垫图` 防背景跳戏），再拖入「视频 + 帧」生成短镜视频。
   - **一键剪辑拼接**：将下载的分段 MP4 放入 `data/<task-id>/generated/`，直接在画布「✂️ 自动剪辑合成台」点击 **「⚡ 一键自动剪辑拼接成片 & 生成 6 帧对比图」**（也可使用 CLI `flow_workbench.py concat --task-id <id> --sort mtime --auto-trim --trim-start 0.3`），合成完毕后直接在画布最终成片播放器中与原片同步播放对比。

4. **成片自动质检（每日 `23:00` 巡检末尾自动执行）**
   - **主入口（Notion 页面末尾上传）**：查询 `爆款视频拆解库` 中 `状态 == 已反推` 且近期更新的页面，调用 `notion-fetch`（`include_file_urls: true`）检测页面末尾是否存在用户上传的 Muse 成片视频块；对尚未在 `data/<task-id>/qc_report.md` 登记的新视频附件，通过签名链接下载至 `data/<task-id>/generated/<filename>.mp4`（多段 Clip 逐个下载）。
   - **本地兼容入口**：同时扫描 `data/<task-id>/generated/*.mp4` 与 `data/qc_inbox/*.mp4` 中尚未质检的新成片（已存在对应 `data/<task-id>/keyframes/qc_<stem>.jpg` 并在 `qc_report.md` 登记过的自动跳过，保持幂等）。
   - **质检、返工词与方案 A 通知闭环**：对每条新成片调用 `scripts/qc_compare.py compare` 生成 6 帧上下并排对比图，原生读取对比图与成片视频，按四维（人物/服装一致性、手部与空间物理逻辑、叙事因果落地、音画与口型匹配）打分并输出客观质检报告至 `data/<task-id>/qc_report.md`（`< 8.5/10` 时必须附带 2–3 句面向 Muse 原会话的英文 `[Revision Prompt]` 代码块），并通过 `insert_content` 追加精简质检结论到对应 Notion 页面末尾（绝不覆盖正文提示词与已上传的视频块）；随后执行 **方案 A 主动通知**：通过 `notion-create-comment` 在该页面发表含「分数 + 核心问题 + 英文返工词」的评论提醒，并将状态流转为 `待返工`（`< 8.5`）或 `已达标`（`≥ 8.5`）；最后重建本地画布工作台使分数徽章与「一键复制返工词」生效。来自 `data/qc_inbox/` 且匹配成功的成片自动归档至对应 `data/<task-id>/generated/`。

## 二、断点续跑与防超时原则

- 长任务（约 1 小时）可能触发会话断流；因为每条记录都在本地落盘 `data/<task-id>/meta.json` 和 `analysis.md` 且逐条回写 Notion，断流后重新运行只需继续处理仍为 `待处理` 或中断在 `处理中` 的记录。
- 单条视频默认时长上限为 `180` 秒（可在脚本参数 `--max-duration` 调整），防止误投喂几十分钟长视频拖垮下载与分析。
- Muse 单次原生生成上限为 `10s`；`11–15s` 连续一镜拆分为「主段 `0–10s` + `[Muse 续拍]` `10–15s`」，`16–45s` 长混剪统一按 `10s` 整数倍分段。
