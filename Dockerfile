# -- Stage 1 for copc

FROM rust:1.89-slim AS copc-builder

RUN apt-get update && apt-get install -y \
    pkg-config \
    build-essential \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN cargo install copc_converter

# -- Stage 2 for Python
FROM python:3.12.8-slim

WORKDIR /code

RUN apt-get update && apt-get install -y \
    ca-certificates \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY --from=copc-builder /usr/local/cargo/bin/copc_converter /usr/local/bin/copc_converter

COPY ./requirements.txt /code/requirements.txt
RUN pip install --no-cache-dir --upgrade -r /code/requirements.txt

COPY ./app /code/app

RUN copc_converter --help

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "80", "--workers", "4"]

# If running behind a proxy like Nginx or Traefik add --proxy-headers
# CMD ["fastapi", "run", "main.py", "--port", "80", "--proxy-headers"]