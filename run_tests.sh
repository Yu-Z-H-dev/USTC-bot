#!/usr/bin/env bash
# 离线业务测试；首次同步依赖需要访问 PyPI 或已有 uv 缓存。
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

# 保留下载依赖所需的代理，仅在运行测试时清除它们。
exec uv run --locked --group dev -- env \
    -u ALL_PROXY -u all_proxy -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY \
    -u socks_proxy -u socks5_proxy python -m pytest tests/ "$@"
