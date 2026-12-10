FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY nw ./nw
ENV PORT=8000
CMD ["sh", "-c", "uvicorn nw.app:app --host 0.0.0.0 --port ${PORT}"]
