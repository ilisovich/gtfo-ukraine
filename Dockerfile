FROM python:3.12-slim
RUN pip install --no-cache-dir tzdata
WORKDIR /app
COPY app.py routes.py refresh_ground.py ./
COPY data ./data
ENV PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["python3", "app.py", "--host", "0.0.0.0", "--port", "8080", "--no-open"]
