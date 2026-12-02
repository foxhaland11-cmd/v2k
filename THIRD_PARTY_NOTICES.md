# 第三方组件说明

本仓库发布 Python 源码、网页静态资源、依赖清单和合成测试。下列外部组件由使用者另行安装或下载，各组件以其上游许可证及随软件提供的通知为准。源码发布不附带依赖安装包、wheel、动态库、浏览器、FFmpeg 可执行文件或语音模型权重。

- Web 与网络依赖：[FastAPI](https://github.com/fastapi/fastapi)、[Pydantic](https://github.com/pydantic/pydantic)、[Uvicorn](https://github.com/Kludex/uvicorn)、[Requests](https://github.com/psf/requests) 和 [Certifi](https://github.com/certifi/python-certifi)。
- 浏览器自动化使用 [Playwright for Python](https://github.com/microsoft/playwright-python)。小鹅通浏览器功能调用另行安装的 BrowserSkill 命令行工具。系统浏览器和外部工具适用各自条款。
- 媒体下载使用 [yt-dlp](https://github.com/yt-dlp/yt-dlp#license)。不同下载产物可能包含其他许可证的组件。
- 音频解码与本地语音识别使用 [PyAV](https://github.com/PyAV-Org/PyAV)、[faster-whisper](https://github.com/SYSTRAN/faster-whisper) 和 [CTranslate2](https://github.com/OpenNMT/CTranslate2)。PyAV 使用 [FFmpeg](https://ffmpeg.org/legal.html)，具体许可取决于所安装的构建及其配置。语音模型权重适用具体模型仓库列出的条款。
- Windows 安装包或其他二进制分发应按实际捆绑件核对并附上相应许可证、通知和适用的源码交付材料。

`requirements.txt` 和 `requirements.lock.txt` 记录 Python 依赖与版本。平台及产品名称用于标识项目所连接的服务或使用的组件。

源码中 `bili2text/bili_api.py` 注明 WBI 置换表来自哔哩哔哩前端协议实现。项目的 MIT 许可针对项目权利人有权授权的部分。访问相应服务时适用其平台条款。[哔哩哔哩用户协议](https://www.bilibili.com/blackboard/protocal/licence.html)
