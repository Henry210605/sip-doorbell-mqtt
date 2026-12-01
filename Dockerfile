FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY sip_doorbell ./sip_doorbell

RUN useradd --system --uid 10001 --no-create-home doorbell
USER doorbell

CMD ["python", "-m", "sip_doorbell"]
