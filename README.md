# Framecraft · 从参考短片到可交付的本地化视频

面向品牌内容团队和跨境电商的短视频制作工作台。把获授权的爆款广告拆成可复用的分镜，逐镜制作和验收，同一版成片可输出多套双语字幕。用镜头级返工和多语言复用控制批量生产成本。

## 案例 · 陶风与海风

<a href="https://liuzihan314-wq.github.io/ai-commercial-video-replicator/demo/#work"><img src="docs/demo/case-cover.jpg" alt="陶风与海风成片画面，林间的一串陶铃" width="285"></a>

[**打开作品集与同步对比**](https://liuzihan314-wq.github.io/ai-commercial-video-replicator/demo/) · [参考原片 MP4](docs/demo/reference.mp4) · [泰英复刻 MP4](docs/demo/remake.mp4)

15 镜公开案例。原片和复刻成片均以 24 帧/秒视频播放。作品集另有同段剪辑的泰英、越英、印尼英、中英字幕版本，可直接切换观看。 [查看字幕效果](https://liuzihan314-wq.github.io/ai-commercial-video-replicator/demo/#localize-title)

## 三种制作模式

| 模式 | 现在能做什么 |
| --- | --- |
| **沙盒** | 免 API Key，用内置镜头真实合片、烧录字幕和生成六帧质检记录。审片分数与重试为模拟。 |
| **手工 + Ego 浏览器** | 在双语画布确认分镜和产品素材，Ego 辅助向 Google Flow 投喂首尾帧与动作词，核对时长、画幅和数量。已实测单镜生成与下载。 |
| **API 自动化** | 本地自带凭据的多供应商接入路线，目标覆盖 **Veo、Kling 可灵、Seedance**。Gemini 审片接口已实现，生成适配和端到端重试待接入。 |

[查看实际工作台截图](https://liuzihan314-wq.github.io/ai-commercial-video-replicator/demo/#modes) · [参考文章 · 浏览器制作流程的实践](https://mp.weixin.qq.com/s/zY85r5IQGzOl8k0kfnrOOA)

## 多 Agent 质检

工作流以 Notion 收单，按片型路由到对应制作轨。素材下载后先检查黑帧、冻帧、硬切和削波，再进入两个独立审片角色。每个角色有各自的指令和结构化输出。

| 审片角色 | 看什么 | 返回什么 |
| --- | --- | --- |
| **Keyframe Critic** | 首尾帧的人物、产品、构图和跨镜连续性 | 分数、问题、英文返工提示 |
| **Clip QC & Cut Agent** | 动作是否完整、是否穿帮，哪些区间能接下一镜 | 分数、问题、英文返工提示和保留区间 |

默认通过阈值为 8.5。按镜记录返工和保留区间，减少重复生成。已验收的画面可以复用到四种双语字幕版本。批次成本按生成费、审片时间、返工和交付数量核算。 [查看详细工作流](https://liuzihan314-wq.github.io/ai-commercial-video-replicator/demo/#workflow)

## 在本机跑一遍

需要 Python 3.10+ 和带 libass 的 FFmpeg。首次下载字体需要联网。

~~~
python scripts/subtitle_artist.py fetch-fonts --with-cjk
python scripts/pipeline_runner.py run --task-dir examples/taofeng_demo --mode sandbox --lang th --out-dir .tmp/demo
~~~

输出包括 15 镜合片、泰英字幕成片、六帧对比和处理日志。打开工作台、采集配置与素材清单见 [制作指南](docs/SHOWCASE.md)。

代码采用 MIT 许可证。公开样例用于演示流程。制作商业内容时，请使用已获授权的参考视频、音乐和肖像素材。
