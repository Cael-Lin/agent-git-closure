FROM node:22-bookworm

# pi 的 grep/find 工具需要 ripgrep 和 fd；fd-find 在 Debian 里的命令名是 fdfind。
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates fd-find git ripgrep \
    && ln -s /usr/bin/fdfind /usr/local/bin/fd \
    && rm -rf /var/lib/apt/lists/*

# 版本固定，验证和正式执行使用同一个执行器。
RUN npm install -g @earendil-works/pi-coding-agent@1.7.0

# 为只读提示和可写 agent 目录提供挂载点。
RUN mkdir -p /agc/pi-agent && touch /agc/prompt.md

WORKDIR /workspace
