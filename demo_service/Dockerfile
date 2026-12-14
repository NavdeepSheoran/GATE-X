FROM python:3.10-slim

WORKDIR /app

RUN pip install --no-cache-dir fastapi uvicorn[standard]

COPY demo_service /app/demo_service

EXPOSE 8001

CMD ["uvicorn", "demo_service.app:app", "--host", "0.0.0.0", "--port", "8001"]

