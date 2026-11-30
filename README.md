# Framecraft · 爆款复刻与故事字幕工作台

![Python standard library](https://img.shields.io/badge/Python-standard_library-3776AB)
![零 API 沙盒](https://img.shields.io/badge/Demo-zero_API-2E8B57)
![MIT](https://img.shields.io/badge/License-MIT-blue)

**Turn a reference into a repeatable storyboard, then localize the story.**
面向品牌内容团队的商业短片复刻与东南亚双语故事字幕工作台。

![Public demo storyboard](docs/assets/hero_storyboard.jpg)

> 公开沙盒素材的流程演示。图像不代表真实广告客户效果；沙盒审片为确定性模拟。

## Quick start · 三步体验

预装 Python 3.10+、ffmpeg/ffprobe（含 libass）。首次字体下载需要联网。
三分钟是素材和字体就绪后的体验目标，实际取决于机器性能。

1. 创建隔离环境：`python -m venv .venv`。
2. 准备字体：`.venv/Scripts/python.exe scripts/subtitle_artist.py fetch-fonts --with-cjk`。
3. 跑沙盒：`.venv/Scripts/python.exe scripts/pipeline_runner.py run --task-dir examples/taofeng_demo --mode sandbox --lang th --out-dir .tmp/demo`。

macOS/Linux 将 `.venv/Scripts/python.exe` 换成 `.venv/bin/python`。
沙盒运行只用标准库与 ffmpeg，不需要 pip 安装；YouTube 采集可选安装 requirements.txt。

## Architecture · 工作流

```mermaid
flowchart LR
  A[授权参考与品牌素材] --> B[分镜与双语画布]
  B --> C[人工 Flow 生成或自带素材]
  C --> D[裁切与合片]
  D --> E[本地化故事字幕]
  E --> F[六帧对照与人工验收]
```

![上排参考，下排沙盒拼接](docs/assets/compare_6frame.jpg)

## Production economics · 成本与周期

| 方式 | 单条成本 | 周期 | 多语种边际成本 | 人工环节 |
| --- | --- | --- | --- | --- |
| 商业实拍 | 人员、场地、设备与后期，按项目报价 | 筹备、拍摄、后期排期 | 翻译、配音、重剪，必要时补拍 | 全流程 |
| 代拍团队 | 服务费、样品与修改费，按供应商报价 | 寄样与交付排期 | 按语言和版本追加费用 | 简报、审片、返工 |
| 本工作台半自动 | 模型生成费、人工工时、本机算力 | 按镜头并行，受生成与返工影响 | 翻译校对、字幕渲染及必要的口型重做 | 素材、生成投喂、验收 |
| API 辅助 | 模型调用量乘单价，加重试与人工 | 受配额、网络与审片影响 | 文案调用、渲染、校对 | 配置、审片、异常处理 |

不承诺固定节省比例。API 模式可调用模型审片，图像/视频生成仍为可替换接口，当前复用本地镜头。

## Brand input kit · 品牌素材速查

产品多角度高清图与场景参考 → 外观约束；模特参考或情绪板 → 定妆与风格；
15–60 秒授权参考视频 → 节奏与分镜；已获授权的纯音乐 BGM 与卖点关键词 → 混音与字幕叙事。

详见 [展示与批量生产 SOP](docs/SHOWCASE.md)。素材、音乐、商标与肖像的使用权需自行确认。

## Next milestones · 演进方向

- 扩展真实生成提供方适配与质量评估。
- 补充经授权的商业案例和可复现成本记录。
- 强化多语种人工校对与版本管理。

MIT 适用于本仓库代码；第三方字体和用户输入媒体遵循各自许可。
