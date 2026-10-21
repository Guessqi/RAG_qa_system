FROM python:3.14.4-slim-bookworm

ARG HTTP_PROXY
ARG HTTPS_PROXY
ARG NO_PROXY

RUN export http_proxy=$HTTP_PROXY https_proxy=$HTTPS_PROXY no_proxy=$NO_PROXY && \
    apt-get update && apt-get install -y --no-install-recommends \
    libgl1 \
    libglib2.0-0 \
    libsm6 \
    libxext6 \
    libxrender1 \
    gcc \
    libreoffice-writer \
    libreoffice-impress \
    libreoffice-draw \
    imagemagick \
    fonts-noto-cjk \
    rpm \
    libmagic1 \
    && rm -rf /var/lib/apt/lists/*

RUN pip install uv

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project

COPY . .

RUN uv sync --frozen

# 离线安装 spaCy 模型（wheel 已打包在项目中，不依赖外网下载）
COPY wheels/ /wheels/
RUN uv pip install --find-links /wheels/ /wheels/en_core_web_sm-3.8.0-py3-none-any.whl

ENTRYPOINT ["uv", "run", "run.py"]
