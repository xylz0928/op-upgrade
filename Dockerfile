# op-upgrade — 单阶段构建，目标 <90MB（DESIGN.md §7 底包定稿）
# M1 依赖：openssh-client(探测，须 >=9 支持 scp -O) / rsync(M2 publish) / tzdata / bash(hook 兼容)
# M3 追加：curl(GitHub 下载)；M4 追加：dcron(计划)
FROM python:3.12-alpine

RUN apk add --no-cache openssh-client rsync tzdata bash

WORKDIR /app
# 版本号单源：config 接口对外提供当前版本
COPY VERSION .
COPY requirements.txt .
# 分两层：安装失败必须让 build 失败（绝不 || true 吞错）；删 pip 的失败可容忍
RUN pip install --no-cache-dir --no-compile -r requirements.txt
RUN pip uninstall -y pip >/dev/null 2>&1 || true

COPY app ./app
COPY web ./web

ENV OPUPGRADE_DATA=/data \
    TZ=Asia/Shanghai \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

VOLUME /data
EXPOSE 8080
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port 8080"]
