# 给 Glama / MCP 注册表用的最小镜像。
#
# 设计要点：
#   1. 这里装的是 **PyPI 上的最新发布版**，不是仓库代码——注册表的自动检查
#      每次都跑一次构建，装发布版才能保证检查的就是用户实际会装到的东西。
#   2. 入口直接给 `appport-bridge-mcp`（stdio MCP server，无参数 = 原语档，
#      共 10 个工具），这样 `docker run -i --rm <image>` 就是一个可以立刻响应
#      initialize / tools.list 的 MCP 服务器。
#   3. 真正驱动 Windows 桌面软件仍然需要 Windows 主机 + UI Automation；
#      这个镜像的用途是让注册表能验证「服务器能启动并响应内省」。
FROM python:3.11-slim

LABEL org.opencontainers.image.title="appport-bridge" \
      org.opencontainers.image.description="MCP server that turns Windows desktop apps into semantic tools (no API required)" \
      org.opencontainers.image.source="https://github.com/RookieApe-tao/appport-bridge" \
      org.opencontainers.image.url="https://pypi.org/project/appport-bridge/" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONIOENCODING=utf-8

# --no-cache-dir 让镜像不残留 wheel 缓存；不锁版本，注册表每次 build
# 都会拿到当时的最新发布版。
RUN pip install --no-cache-dir appport-bridge

# stdio MCP server：无参数启动即为原语档（6 个 UIA 原语 + 4 个 meta 工具）。
ENTRYPOINT ["appport-bridge-mcp"]
