ARG BUILD_FROM=ghcr.io/home-assistant/base:3.23
FROM ${BUILD_FROM}

WORKDIR /app
COPY requirements.txt .
RUN apk add --no-cache python3 py3-pip \
	&& python3 -m venv /opt/venv \
	&& /opt/venv/bin/pip install --no-cache-dir -r requirements.txt
COPY cc2_notify ./cc2_notify
COPY run.sh /run.sh
RUN chmod a+x /run.sh
ENV PYTHONDONTWRITEBYTECODE=1
CMD ["/run.sh"]
