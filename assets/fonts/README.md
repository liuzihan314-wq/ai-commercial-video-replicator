# 字幕字体（OFL）

本目录存放 `scripts/subtitle_artist.py` 烧录东南亚语字幕所需的字体。字体文件（`*.ttf` / `*.otf`）已加入 `.gitignore`，不随仓库分发，请运行脚本自动下载。

## 字体与来源

| 字体 | 用途 | 上游路径（google/fonts，OFL） |
| --- | --- | --- |
| Cormorant Garamond | 英文副行、印尼语主行 | `ofl/cormorantgaramond/` |
| Be Vietnam Pro | 越南语主行 | `ofl/bevietnampro/` |
| Noto Serif Thai | 泰语主行 | `ofl/notoserifthai/` |
| Noto Serif SC | 中文主行（体积大，按需下载） | `ofl/notoserifsc/` |

上游仓库：https://github.com/google/fonts 。所有字体均以 SIL Open Font License 1.1 发布，可免费用于个人与商业项目，分发时需保留许可文本（见各字体上游目录中的 `OFL.txt`）。

## 下载

```bat
.\.venv\Scripts\python.exe scripts\subtitle_artist.py fetch-fonts
.\.venv\Scripts\python.exe scripts\subtitle_artist.py fetch-fonts --with-cjk
```

- 默认只下载泰语 / 越南语 / 印尼语 / 英文所需字体；中文回退系统宋体。
- `--with-cjk` 额外下载 `Noto Serif SC`，首次约数十 MB，请耐心等待。
- 已存在的字体自动跳过；下载脚本会逐个探测候选文件名（可变字体或静态字体），以实际仓库文件为准。

## 备注

- 若系统缺少某字体且本目录未下载，libass 会回退到系统字体，可能出现字形风格不一致，但不应出现豆腐块。
- 字体文件名、路径含中文或空格时，脚本会自动转义 `subtitles=` / `fontsdir=` 滤镜参数。
