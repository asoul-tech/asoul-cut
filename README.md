# asoul-cut

把几小时的直播录播变成一条条能发布的切片：语音转写 → 弹幕热度 → 话题时间线 → AI 选片 → **人工审核** → 标题、封面 → 本地出片。

全程在你自己的电脑上跑，用你自己的 API key，不要显卡。AI 只给候选，剪哪段、叫什么、封面用哪张由你定。

**QQ 交流群：1130873557**（使用问题、建议都可以来说，也可以提 [Issue](../../issues)）

![审核页面](docs/manual/images/review.jpg)

## 能做什么

| 环节 | 做的事 |
| --- | --- |
| **转写** | 火山引擎语音识别，每句带时间、分说话人；弹幕里刷得多的词当热词。识别漏掉的段能单独重转 |
| **弹幕** | 每秒热度（和这场平时比高几倍），刷问号、念 SC、读弹幕的地方单独标出来 |
| **话题** | 按时间分话题、写摘要、找回扣，在时间轴页面上边看边核对 |
| **AI 选片** | 8 分钟一窗地读转写 + 热度 + 话题，给出起止、标题、理由和类别；另外找 2～15 分钟的长片段和前后呼应的回扣串 |
| **审核** | 直接播录播原片，拖入点出点、剪掉中间、跨段拼接、改错字、标说话人、按拼音搜字幕和弹幕 |
| **标题** | 概括 / 原话复述 / 关键原话 / 简短四种写法一起起，每条附依据的原话，另一个模型核对有没有歪曲 |
| **封面** | 抽帧、看图模型挑画面、程序叠字；图层编辑器能加贴纸、特效、换字体 |
| **出片** | 字幕按成员上色；能叠滚动弹幕、SC 卡片、弹幕气泡、片尾；统一响度；N 卡 / A 卡 / Intel / CPU 都行 |
| **直播中** | 跟着录播姬正在写的文件边录边转写、边选片，直播没完就能切 |

一场 2 小时 17 分的直播（4.7 万条弹幕、2679 句话），从录播到 8 条成片，API 一共花了 4.12 元（按官网标价算）。

## 安装（Windows 10 / 11，64 位）

**解压即用**：到 [Releases](../../releases) 下载 `asoul-cut-…-win64.zip`，解压到路径里没有空格和中文的地方（比如 `D:\asoul-cut`），双击 `start_live.cmd`。Python、ffmpeg、声音模型都在包里，不用另外装东西。

第一次打开会停在「设置」，填上你自己的 API key 就能用。**火山必填，百炼可选**：只填火山，能出字幕、认说话人，片段自己切、标题自己写；加上百炼，AI 才会挑片段、起标题。

- **火山引擎**（必填）「豆包语音 · 录音文件识别」：转写，约 0.8 元 / 小时
- **阿里云百炼**（可选）：选片、分话题、标题、封面挑图，每场几毛到一块多

**从源码跑**：装好 [Python 3.12](https://www.python.org/downloads/)，克隆仓库后双击 `install.cmd`（建环境、装依赖，没有 ffmpeg 用 winget 装），再双击 `start_live.cmd`。或者手动：

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -e .
copy config.example.toml config.toml
copy secrets.example.toml secrets.toml
.venv\Scripts\asoul-cut start
```

## 开始用

**处理录好的录播**：左边「处理录播」选一个 `.flv` 文件。旁边有同名 `.xml` 弹幕文件就一起用上（[录播姬](https://github.com/BililiveRecorder/BililiveRecorder) 录出来的就是这样一对），没有弹幕也能处理。

**不用 AI、自己切**：「处理录播」勾上「不用 AI 挑片段」，只转写、认说话人，在「话题时间轴」里边看边切。跟直播也行。

**只要字幕和封面**：片段自己剪好了，「处理录播」上面选「剪好的片段」，导入 `.mp4` 等视频，只识别字幕和说话人，不选片、不起标题，改好直接出字幕版和封面。这两种用法只要火山的 key。

**边录边切**：录制用[录播姬](https://rec.danmuji.org/)，直播间、画质、登录都在录播姬里设。它的 Webhook V2 填 `http://127.0.0.1:8766/bililive`，我们这边设置第 2 步填录播姬的工作目录。开录以后自动跟着转写、选片，下播后自动定稿。

每一步怎么操作、每个功能在哪，看[使用说明](docs/使用说明.md)（程序里左边「使用说明」也能打开）。

成片在 `data/work/<场次>/clips/<片段>/`：

```
clip.mp4      成片            cover.jpg    封面
clip.srt      字幕            draft.ass    给 Aegisub 精修的字幕草稿
info.json     标题、简介、标签和各文件的位置
```

## 加别的说话人

自带嘉然、贝拉、乃琳三位的名字和配色。只带这三位，是因为作者目前只做过、测过这三位的音色识别。其他人自己加：设置第 5 步「添加说话人」填名字、选颜色，或者在 `config.toml` 里写一行：

```toml
[subtitle.colors]
"小明" = "#22AAFF"
```

加完就出现在标说话人的菜单里。发布包能自动认出这三位在说话；自己加的人要再注册一次声纹，步骤见[使用说明](docs/使用说明.md#voice)。代码仓库里没有声纹，从源码跑的话这三位的也要自己注册。

## 命令行

页面上能做的，命令行也能做，`asoul-cut <命令> --help` 看用法：

```powershell
.venv\Scripts\asoul-cut prepare <录播.flv>            # 转写 → 弹幕 → 话题 → 选片
.venv\Scripts\asoul-cut prepare <片段.mp4> --clip     # 剪好的片段：只出字幕和说话人
.venv\Scripts\asoul-cut prepare <录播.flv> --no-ai    # 整场录播不用 AI 挑，自己切
.venv\Scripts\asoul-cut review                        # 审核页面 http://127.0.0.1:8765
.venv\Scripts\asoul-cut finish <录播.flv> --ids c01   # 标题 → 渲染 → 封面 → 清单
.venv\Scripts\asoul-cut modules                       # 看各模块状态、缺什么
```

## 更新

下载新的发布包，解压覆盖到原来的文件夹（从源码跑的 `git pull` 后再双击一次 `install.cmd`）。`config.toml`、`secrets.toml` 和 `data/` 不会动，旧的工作目录新版本照样能打开。

## 开发

```powershell
.venv\Scripts\python -m pip install -e ".[dev]"
.venv\Scripts\python -m pytest -q
```

测试不联网、不调模型。代码在 `src/asoul_cut/`，页面是 `src/asoul_cut/review/*.html`（没有前端构建步骤）。提问题时附上 `data/logs/` 里当天的日志，先看一眼里面有没有不想公开的内容。

## 作者

**[Victor_AZ12](https://github.com/VictorAZ12)**（asoul-tech），B 站 [@一个魂在这里](https://space.bilibili.com/3510653)：设计、开发、维护。

用在别处时请保留署名，注明来自 asoul-cut。

## 许可和声明

代码按 [AGPL-3.0](LICENSE) 发布，第三方组件见 [THIRD_PARTY.md](THIRD_PARTY.md)。

这是粉丝自制的工具，和 A-SOUL 官方、哔哩哔哩都没有关系。直播画面、声音、角色形象的权利归原权利人。请只处理你有权使用的录播，发布切片时遵守平台规则和权利人的二创要求。
