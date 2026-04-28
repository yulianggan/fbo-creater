FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY . ./ozon_fbo_shipment_service/

ENV PYTHONUNBUFFERED=1 \
    LABEL_DOWNLOAD_DIR=/app/labels \
    FBO_SERVICE_PORT=4182

EXPOSE 4182

CMD ["uvicorn", "ozon_fbo_shipment_service.app:app", "--host", "0.0.0.0", "--port", "4182"]
