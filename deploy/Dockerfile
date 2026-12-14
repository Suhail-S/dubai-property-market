FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PF_DATA_DIR=/data
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY scraper/ scraper/
COPY config/ config/
RUN useradd --uid 1000 --create-home scraper && mkdir /data && chown scraper /data
USER scraper
VOLUME /data
ENTRYPOINT ["python", "-m", "scraper.pf_scraper"]
