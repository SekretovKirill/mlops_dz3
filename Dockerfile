FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/src
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY src ./src
COPY data ./data
COPY configs ./configs
COPY tools ./tools
COPY tests ./tests
EXPOSE 8000
CMD ["uvicorn", "nimbusdesk.main:app", "--app-dir", "src", "--host", "0.0.0.0", "--port", "8000"]
