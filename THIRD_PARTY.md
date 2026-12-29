# 第三方组件

除了 `assets/vendor/`，这个仓库里都是自己写的代码。运行时用到的下面这些各按自己的许可证：

| 组件 | 用在哪 | 许可证 |
| --- | --- | --- |
| [FFmpeg](https://ffmpeg.org/) | 剪切、压制、抽音频（自己安装，不随仓库分发） | LGPL / GPL，看用的是哪个构建 |
| [mpegts.js](https://github.com/xqq/mpegts.js) | 浏览器里播 FLV（`assets/vendor/mpegts.js`，1.8.2 原样） | Apache-2.0 |
| [FastAPI](https://github.com/fastapi/fastapi)、[Uvicorn](https://github.com/encode/uvicorn) | 本机网页 | MIT、BSD-3-Clause |
| [HTTPX](https://github.com/encode/httpx) | 调 API | BSD-3-Clause |
| [NumPy](https://numpy.org/)、[Pillow](https://python-pillow.org/) | 音频、图片 | BSD-3-Clause、MIT-CMU |
| [pypinyin](https://github.com/mozillazg/python-pinyin) | 按拼音搜索、对念到的弹幕 | MIT |
| [tomlkit](https://github.com/python-poetry/tomlkit) | 改配置时保留注释 | MIT |
| [ONNX Runtime](https://onnxruntime.ai/) | 可选：声纹、VAD | MIT |
| [Silero VAD](https://github.com/snakers4/silero-vad) | 可选：找转写漏掉的段 | MIT |
| [WeSpeaker ResNet34](https://huggingface.co/pyannote/wespeaker-voxceleb-resnet34-LM)（pyannote 发布） | 可选：声纹模型 | CC-BY-4.0 |

云端服务（火山引擎、阿里云百炼等）按各家的服务条款使用，费用由使用者自己承担。
