<div align="center">

# Framecraft · AI 商业短片拆解与复刻工作台

**把获授权的参考短片拆成可复用分镜，逐镜复刻验收，一套剪辑输出多国双语故事字幕。**

[![Live Demo](https://img.shields.io/badge/Live_Demo-在线同步对比-202f24?style=for-the-badge)](https://liuzihan314-wq.github.io/ai-commercial-video-replicator/demo/)
[![Python](https://img.shields.io/badge/Python-3.10+-3776AB?style=for-the-badge&logo=python&logoColor=white)](#三步本地体验)
[![FFmpeg](https://img.shields.io/badge/FFmpeg-libass-007808?style=for-the-badge&logo=ffmpeg&logoColor=white)](#三步本地体验)
[![License](https://img.shields.io/badge/License-MIT-blue?style=for-the-badge)](LICENSE)

<br>

<a href="https://liuzihan314-wq.github.io/ai-commercial-video-replicator/demo/">
  <img src="docs/assets/workbench-canvas.png" alt="Framecraft 双语分镜画布工作台" width="100%">
</a>

<sub>双语分镜画布与本地合片工作台实机界面 · 点击上方图片进入在线视频对比页</sub>

</div>

---

## 案例 · 山下有松复刻版

> **15 镜商业短片全流程复刻**：两边均为 **9:16 竖屏、24 fps** 完整 MP4，同镜石桌陶铃起始对照，支持在线同步播放、切换原声与 4 语种双语故事字幕（泰英 / 越英 / 印尼英 / 中英）。

<table>
  <tr>
    <th width="50%">参考原片（9:16 竖屏）</th>
    <th width="50%">山下有松复刻版 · 泰英（9:16 竖屏）</th>
  </tr>
  <tr>
    <td align="center">
      <a href="https://liuzihan314-wq.github.io/ai-commercial-video-replicator/demo/#work">
        <img src="docs/demo/reference.jpg" alt="山下有松参考原片石桌陶铃画面" width="320">
      </a>
    </td>
    <td align="center">
      <a href="https://liuzihan314-wq.github.io/ai-commercial-video-replicator/demo/#work">
        <img src="docs/demo/remake-poster.jpg" alt="山下有松复刻版泰英石桌陶铃画面" width="320">
      </a>
    </td>
  </tr>
  <tr>
    <td colspan="2" align="center">
      <a href="https://liuzihan314-wq.github.io/ai-commercial-video-replicator/demo/#work"><strong>▶ 打开在线同步对比与四语切换</strong></a>
      &nbsp;·&nbsp;
      <a href="docs/demo/reference.mp4">参考原片 MP4</a>
      &nbsp;·&nbsp;
      <a href="docs/demo/remake.mp4">山下有松复刻版 MP4</a>
      &nbsp;·&nbsp;
      <a href="https://liuzihan314-wq.github.io/ai-commercial-video-replicator/demo/#localize-title">四语字幕切换</a>
    </td>
  </tr>
</table>

### 东南亚多语种故事字幕（一套画面，四国本地化）

<div align="center">
  <img src="docs/assets/subtitles_showcase.jpg" alt="泰英、越英、中英双语故事字幕同框效果" width="100%">
  <sub>同一版验收成片直接输出泰英、越英、印尼英、中英双语杂志风 ASS 字幕（开源 OFL 字体 + FFmpeg libass 烧录）</sub>
</div>

---

## 核心工作流与多 Agent 质检

```mermaid
flowchart LR
  A[Notion 收单与原片采集] --> B[三轨路由与逐镜反推]
  B --> C[双语画布确认首尾帧]
  C --> D[手工 / Ego Flow / API 生成]
  D --> E[本地硬质检 + 双 Agent 盲审]
  E -->|未达 8.5 分单镜返工| D
  E -->|通过| F[按镜合片 + 四语故事字幕 + 6 帧对照]
```

素材下载后先通过本地确定性硬检测（黑帧、冻帧、中段硬切、音频削波），再交由两个上下文隔离的审片角色分工打分：

| 审片角色 | 检查维度 | 结构化返回 |
| --- | --- | --- |
| **Keyframe Critic** | 首尾帧人物、产品、手部、构图与跨镜背景连续性 | 分数、问题清单、英文返工提示词 |
| **Clip QC & Cut Agent** | 动作完整性、穿帮与形变检测、可衔接黄金片段区间 | 分数、问题清单、英文返工提示词、起止保留区间 |

<div align="center">
  <img src="docs/assets/compare_6frame.jpg" alt="原片与复刻成片 6 帧上下并排质检对照图" width="100%">
  <sub>自动生成的 6 帧上下并排质检图（上排参考原片，下排复刻成片）</sub>
</div>

---

## 三种制作模式

| 模式 | 当前状态 | 说明 |
| --- | --- | --- |
| **01 · 沙盒体验** | 立即可跑 | 免 API Key，使用内置 15 镜样例真实完成合片、烧录泰/越/印尼/中双语字幕与 6 帧质检输出。 |
| **02 · 双语画布 + Ego 浏览器** | 已实测 | 在本地无限画布管理垫图、首尾帧与中英提示词；Ego 浏览器辅助投喂 Google Flow 并校验画幅与时长。 |
| **03 · BYOK API 自动化** | 架构已就绪 | 本地自带凭据的多供应商编排路线（目标覆盖 **Veo / Kling 可灵 / Seedance**），已实现 Gemini 审片接口与状态机重试框架。 |

<details>
<summary>点击展开：查看模式面板与侧栏实机截图</summary>
<br>
<img src="docs/assets/workbench-modes.png" alt="三种制作模式本地入口面板" width="100%">
</details>

---

## 三步本地体验

环境要求：Python 3.10+、带 `libass` 的 FFmpeg（首次下载开源字体需联网；沙盒模式仅使用 Python 标准库与 FFmpeg，无需额外安装第三方包）。

```bash
# 1. 下载开源多语字体（含中日韩与东南亚语系）
python scripts/subtitle_artist.py fetch-fonts --with-cjk

# 2. 零 API 跑通 15 镜沙盒合片 + 泰英字幕烧录 + 6 帧质检
python scripts/pipeline_runner.py run --task-dir examples/taofeng_demo --mode sandbox --lang th --out-dir .tmp/demo

# 3. 启动本地双语画布工作台（可选）
python scripts/flow_workbench.py serve --port 8765
```

完整素材准备清单、Notion 接入与工作台操作说明见 [docs/SHOWCASE.md](docs/SHOWCASE.md) 与 [docs/workflow.md](docs/workflow.md) 。

---

## 许可与合规说明

代码采用 MIT 许可证。公开样例仅用于流程演示；用于商业内容生产时，请使用已获授权的参考视频、音乐与肖像素材。
