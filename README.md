# Framecraft · 从参考短片到可交付的本地化视频

面向品牌内容团队和跨境电商的短视频制作工作台。把获授权的爆款广告拆成可复用的分镜，逐镜制作和验收，同一版成片可输出多套双语字幕。用镜头级返工和多语言复用控制批量生产成本。

## 先看片，再看流程

### 《陶风与海风》｜15 镜公开样例

[![左侧是参考原片，右侧是复刻成片。点击打开同步播放器。](docs/demo/preview.gif)](https://liuzihan314-wq.github.io/ai-commercial-video-replicator/demo/)

**[打开同步视频对比 ↗](https://liuzihan314-wq.github.io/ai-commercial-video-replicator/demo/)** · [单独看参考原片](docs/demo/reference.mp4) · [单独看复刻成片](docs/demo/remake.mp4)

左侧是公开样例的参考视频，右侧是用仓库自带的 15 段镜头重新合成并烧入泰英故事字幕的成片。可以用同一个播放键，对照构图、动作节奏、转场和字幕落版。视频展示真实的拼接与字幕输出，零 API 沙盒使用已有镜头并模拟审片重试。

## 三种模式，按制作阶段选

| 模式 | 适合什么 | 现在能做什么 |
| --- | --- | --- |
| **01 沙盒** | 第一次体验、给团队演示或检查环境 | 使用仓库内置的 15 镜样例，免 API Key 跑通裁切合片、泰英故事字幕和六帧对比。审片打分与重试使用模拟结果。 |
| **02 手工 + Ego 浏览器** | 已有参考片，想做一条真实广告或一批短片变体 | 在画布确认路线、分镜、首尾帧和中英提示词。Ego 浏览器可辅助把首尾帧和动作词投到 Google Flow，提交前检查两帧、目标时长、9:16 和 x1。已完成单镜生成和下载验证。下载素材可交给「本地成片加工」合片及上字幕。 |
| **03 API 自动化** | 需要通过 API 调度生成、审片和有限重试 | 工作台已开放路线预览。API 生图、生视频与独立审片的完整串联仍待验收，运行按钮标为待开放。 |

[![工作台三种运行模式，API 自动复刻显示待接入](docs/assets/workbench-modes.png)](https://liuzihan314-wq.github.io/ai-commercial-video-replicator/demo/#modes)

[![本地工作台截图，展示镜头卡、首尾帧、双语提示词和合片工具](docs/assets/workbench-canvas.png)](https://liuzihan314-wq.github.io/ai-commercial-video-replicator/demo/#workbench)

[查看左侧工具栏截图](docs/assets/workbench-sidebar.png) · [查看完整制作展示](https://liuzihan314-wq.github.io/ai-commercial-video-replicator/demo/#workflow)

## 多轮质检怎样控制批量制作成本

1. **收单与拆镜。** Notion 记录参考链接、任务状态、分镜结果与质检结论。现有部署扫描所有待处理项，按短片结构选择 Muse、Flow 连续长镜或商业精品轨。工作台保留每镜的首尾帧、动作词和建议时长，制作与审片共用镜号。
2. **提交前检查。** 先核对人物、产品和机位是否一致。Ego 模式校验真实挂载的首尾帧以及时长、画幅和生成数量，避免规格错误消耗生成次数。
3. **分镜筛查与返工。** 本地检测画幅、黑帧、冻帧、中段异常硬切和削波。审片环节再看人物、产品、动作和镜头衔接，记录该重做哪一镜、改什么、保留哪一段。沙盒演示低分打回和重试，API 独立盲审完整流程仍待验收。
4. **成片复核与字幕。** 把可用镜头裁切合片，对照原片和成片的六帧图检查节奏与构图，再核对字幕断句、落版和译文。可复用同一版成片输出泰英、越英、印尼英和中英故事字幕。

成本主要从两处控制。发现问题时优先返工相关镜头，换语言时复用已经验收的画面。批次成本可以按生成费、人工审片时间、返工次数和验收通过的成片数核算。 [查看批量生产与成本口径](docs/SHOWCASE.md)

[![本地化字幕排版样例，依次展示泰英、越英和中英](docs/assets/subtitles_showcase.jpg)](https://liuzihan314-wq.github.io/ai-commercial-video-replicator/demo/#workflow)

Notion 收单和定时巡检需要自己的部署配置。公开沙盒可直接在本机运行。

## 在本机跑一遍

需要 Python 3.10+ 和带 libass 的 FFmpeg。首次下载字体需要联网。

~~~
python scripts/subtitle_artist.py fetch-fonts --with-cjk
python scripts/pipeline_runner.py run --task-dir examples/taofeng_demo --mode sandbox --lang th --out-dir .tmp/demo
~~~

输出包括 15 镜合片、泰英字幕成片、六帧对比和处理日志。打开工作台、采集配置与素材清单见 [制作指南](docs/SHOWCASE.md)。

代码采用 MIT 许可证。公开样例用于演示流程。制作商业内容时，请使用已获授权的参考视频、音乐和肖像素材。
