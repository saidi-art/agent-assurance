FROM python:3.12-slim
WORKDIR /app
COPY checker/requirements.txt checker/requirements.txt
RUN pip install --no-cache-dir -r checker/requirements.txt
COPY checker/ checker/
CMD ["uvicorn", "checker.main:app", "--host", "0.0.0.0", "--port", "8080"]
