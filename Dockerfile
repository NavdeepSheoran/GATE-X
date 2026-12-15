
FROM python:3.10-slim

WORKDIR /app

COPY pyproject.toml README.md /app/
COPY src /app/src

RUN pip install --no-cache-dir ".[db]"

EXPOSE 8000

CMD ["uvicorn", "gatex.main:app", "--host", "0.0.0.0", "--port", "8000"]
