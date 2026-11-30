# 从参考分镜到东南亚故事字幕

为品牌方、跨境电商和技术面试官展示一条可重复执行的内容生产链：拆解参考、控制镜头一致性、生成或导入素材、裁切合片，再输出本地化双语故事字幕。

![公开演示素材故事板](assets/hero_storyboard.jpg)

这些图片由打包器从公开沙盒素材自动生成。沙盒使用预置镜头与确定性模拟审片，不代表真实客户广告、模型生成质量或商业转化结果。

## 看得见的交付

![参考与沙盒拼接六帧对照](assets/compare_6frame.jpg)

上排为演示参考视频，下排为演示分段素材合片，各取六帧。用于说明对照检查入口；不能据此推断独立生成的复刻保真度。

[看同一段画面的四种可切换字幕视频](https://liuzihan314-wq.github.io/ai-commercial-video-replicator/demo/#localize-title)。支持泰英、越英、印尼英和中英。正式投放前由目标语言使用者校对。

## 批量低成本复刻，如何核算

| 生产方式 | 单条成本口径 | 周期口径 | 多语种变体边际成本 | 人工参与 |
| --- | --- | --- | --- | --- |
| 传统商业广告实拍 | 人员、设备、场地、演员、后期，按项目询价 | 筹备、档期、拍摄、后期 | 翻译、配音、重剪，可能补拍 | 全流程 |
| 传统代拍团队 | 服务报价、寄样、修改与授权费 | 寄样、排期、修改轮次 | 按语言、配音与版本报价 | 简报、反馈、验收 |
| 本工作台半自动 | 生成服务费用、人工工时、本机算力 | 镜头生成、下载、返工、合片 | 文案翻译校对、字幕渲染，必要时重做口型 | 素材准备、投喂、审片 |
| 本工作台 API 辅助 | 调用量乘服务单价，加失败重试和人工 | 配额、调用延时与返工轮次 | 翻译调用、渲染、校对 | 配置、异常处理、最终验收 |

以上是核算框架，不是市场报价或效果承诺。建议每批记录成功镜头数、调用费、返工次数、人工分钟数与交付版本数，再计算每条可用素材成本。当前 API 模式具备模型审片调用；图像与视频生成接口仍需适配，现有流程复用本地镜头。

## 广告主建议提供的四件套

| 素材 | 具体要求 | 在哪一步起作用 |
| --- | --- | --- |
| 产品图与使用场景 | 高清白底、多角度单品图、关键结构细节、真实使用场景参考 | 定妆、首尾帧约束、产品一致性验收 |
| 品牌人设与风格 | 已获授权的模特参考、品牌人设或风格情绪板 | 人物设定、服装、光线与构图统一 |
| 对标参考视频 | 15–60 秒链接，说明喜欢的节奏和镜头，确保使用权限 | 分镜拆解、动作与剪辑节奏反推 |
| 音乐与卖点 | 已获使用授权的纯音乐 BGM、核心卖点、故事关键词、禁用表达 | 混音、本地化故事文案、字幕与投放审核 |

“可免费下载”不等于可商用。品牌方应确认音乐、模特、商标与参考素材的授权范围。

## 三分钟零 API 体验

前置条件：Python 3.10+、ffmpeg/ffprobe，ffmpeg 含 libass。首次字体下载需要联网；字体和素材准备完毕后，以三分钟作为体验目标，实际用时取决于机器。

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe scripts\subtitle_artist.py fetch-fonts --with-cjk
.\.venv\Scripts\python.exe scripts\pipeline_runner.py run --task-dir examples\taofeng_demo --mode sandbox --lang th --out-dir .tmp\demo
```

沙盒不需要安装第三方 Python 包。输出包含合片、双语字幕成片、事件记录与六帧对照图；审片重试仅用于演示状态机。macOS/Linux 使用 `.venv/bin/python`，并把命令路径中的反斜线改为斜线。

单独生成泰语、越南语、中文版本：

```powershell
.\.venv\Scripts\python.exe scripts\subtitle_artist.py render --video .tmp\demo\merged_taofeng_demo.mp4 --template examples\taofeng_demo\subtitles.json --langs th,vi,zh --out-dir .tmp\localized --source template
```

合片实际文件名以流水线返回的 `merged_video` 为准，必要时替换上面的 `--video` 参数。

## 批量生产 SOP

1. 为每个产品建立独立任务目录，保存四件套和素材授权记录。
2. 按 `prompts/reverse-video.md` 拆解分镜，区分作者公开提示词与 AI 反推词。
3. 准备定妆、各镜首尾帧和动作词，人工检查外观、空间、动线与叙事。
4. 在生成服务逐镜投喂，或导入已有镜头。浏览器自动化遇登录、人机验证或风控立即停止，人工处理后再继续。
5. 将短镜头放入任务目录的 `04_videos/` 或 `generated/`，以 `semi` 模式运行流水线，逐任务验收后再处理下一项。
6. 批量渲染目标语言，人工核对翻译、画面遮挡、音乐与卖点合规性，记录实际成本和返工。

```powershell
.\.venv\Scripts\python.exe scripts\pipeline_runner.py run --task-dir data\product_demo --mode semi --lang vi --out-dir .tmp\product_vi
```

技术评审可重点观察：确定性编排与模型调用的边界、逐阶段事件落盘、审片重试上限、硬质检，以及独立导出包的白名单和隐私审计。演示图片由标准库编排 ffmpeg 生成，不依赖图像处理第三方库。
