# 锁死基础镜像 digest，防止基础层漂移导致 torch 依赖层缓存失效、每次 rebuild 重推 241MB
FROM python:3.12-slim@sha256:09f7da3bc104798d0afb40bc08d23ab2da20a76130cec1f2ef170848f5d85217
ENV PYTHONUNBUFFERED=1

ENV TZ=Asia/Shanghai
RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

WORKDIR /app

RUN pip install --no-cache-dir torch==2.13.0 --index-url https://download.pytorch.org/whl/cpu
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple

COPY . /app/文件/程序

WORKDIR /app/文件/程序

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8080"]
