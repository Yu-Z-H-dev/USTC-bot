# 第三方软件声明

本项目自有代码采用 [MIT](LICENSE)。外部软件的著作权及许可归各自权利人所有。此源码仓库不捆绑虚拟环境、安装包或平台数据。

## 直接运行依赖

| 软件 | 上游许可 |
| --- | --- |
| [pyustc](https://github.com/USTC-XeF2/pyustc)、[lark-oapi](https://github.com/larksuite/oapi-sdk-python) | MIT |
| aiosqlite、APScheduler、beautifulsoup4、PyYAML | MIT |
| httpx | BSD-3-Clause |
| requests、openai | Apache-2.0 |

具体解析版本见 [uv.lock](uv.lock)。开发测试使用 pytest（MIT）。间接依赖也适用各自的条款，例如 certifi（MPL-2.0）和 tqdm（MPL-2.0 AND MIT）。发布镜像、二进制文件或离线包时，请根据实际随附的软件另行附上适用的许可、声明及源码信息。

## pyustc

本项目通过 pyustc 接入校园服务，包括场馆接口，并对部分行为做兼容适配。上游许可如下：

~~~text
MIT License

Copyright (c) 2026 XeF2

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
~~~
