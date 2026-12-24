FROM python:3.13-slim@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements-web.txt requirements-constraints.txt ./
RUN --mount=type=bind,source=deploy,target=/deps,ro \
    if find /deps/wheels -mindepth 1 ! -name .keep -print -quit | grep -q .; then \
        python /deps/wheelhouse.py verify /deps/wheels && \
        pip install --no-index --only-binary=:all: --find-links=/deps/wheels --no-cache-dir -c requirements-constraints.txt -r requirements-web.txt; \
    else \
        pip install --timeout 12 --retries 2 --no-cache-dir -c requirements-constraints.txt -r requirements-web.txt; \
    fi
COPY --chown=0:10001 adm_accounting ./adm_accounting
RUN chmod -R u=rwX,g=rX,o= ./adm_accounting
USER 10001:10001
EXPOSE 8080
CMD ["gunicorn", "--bind=0.0.0.0:8080", "--workers=1", "--threads=8", "--timeout=145", "adm_accounting.web:create_app()"]
