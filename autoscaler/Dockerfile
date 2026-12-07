FROM python:3.13-alpine
WORKDIR /app
COPY gpu.py .
ENV PYTHONUNBUFFERED=1
RUN adduser -D -u 10001 app && mkdir /data && chown app /data
USER app
CMD ["python", "gpu.py", "run"]
