#!/bin/bash
set -e

# 更新 apt
apt-get update
apt-get install -y \
    curl \
    wget \
    git \
    build-essential \
    software-properties-common \
    ca-certificates \
    sudo \
    unzip \
    zip \
    locales \
    lsb-release

# 配置 UTF-8
locale-gen en_US.UTF-8
update-locale LANG=en_US.UTF-8

# 安装 Python3 + pip
apt-get install -y python3 python3-venv python3-pip

# 升级 pip
python3 -m pip install --upgrade pip

# 安装 Node.js (LTS 版本)
curl -fsSL https://deb.nodesource.com/setup_lts.x | bash -
apt-get install -y nodejs

# 检查安装
echo "Python version: $(python3 --version)"
echo "pip version: $(pip3 --version)"
echo "Node version: $(node -v)"
echo "npm version: $(npm -v)"

# 创建虚拟环境（可选）
python3 -m venv /opt/claude-env
source /opt/claude-env/bin/activate

# 安装 Claude CLI 依赖（如果官方 CLI 提供 npm 包或 zip，可以在这里下载）
# 假设官方 CLI 提供 tar.gz 下载链接：
# wget https://example.com/claude-cli-latest.tar.gz -O /tmp/claude-cli.tar.gz
# tar -xzf /tmp/claude-cli.tar.gz -C /usr/local/bin
# chmod +x /usr/local/bin/claude

echo "环境安装完成，虚拟环境路径: /opt/claude-env"

echo "现在你可以在虚拟环境里使用 pip 安装额外 Python 库，或使用 Node.js 安装 CLI 工具"