FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements-web.txt requirements-constraints.txt ./
RUN --mount=type=bind,source=deploy,target=/deps,ro \
    if find /deps/wheels -name '*.whl' -print -quit | grep -q .; then \
        (cd /deps/wheels && sha256sum -c /deps/wheels.sha256) && \
        pip install --no-index --find-links=/deps/wheels --no-cache-dir -c requirements-constraints.txt -r requirements-web.txt; \
    else \
        pip install --timeout 12 --retries 2 --no-cache-dir -c requirements-constraints.txt -r requirements-web.txt; \
    fi
COPY adm_accounting ./adm_accounting
USER 10001:10001
EXPOSE 8080
CMD ["gunicorn", "--bind=0.0.0.0:8080", "--workers=1", "--threads=8", "--timeout=145", "adm_accounting.web:create_app()"]
