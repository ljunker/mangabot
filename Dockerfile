FROM python:3.13-alpine AS build

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /build

RUN apk add --no-cache build-base libffi-dev

COPY pyproject.toml README.md /build/
COPY src /build/src

RUN pip wheel --no-cache-dir --wheel-dir /dist .

FROM python:3.13-alpine AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN adduser -D -h /app appuser

COPY --from=build /dist /dist
RUN pip install --no-cache-dir --no-compile /dist/*.whl \
    && rm -rf /dist

USER appuser

CMD ["python", "-m", "mangabot.main"]
