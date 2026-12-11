FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN pip install --no-cache-dir 'requests>=2.31,<3' 'exchange-calendars>=4.8,<5' tzdata \
    && mkdir -p /state && chown 10001:10001 /state
COPY scanner_watchdog.py scanner_launch.py delivery_policy.py external_scanner_watchdog.py /app/
USER 10001:10001
VOLUME ["/state"]
ENTRYPOINT ["python", "/app/external_scanner_watchdog.py"]
CMD ["--loop"]
