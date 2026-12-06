FROM rust:1.85.1-bullseye@sha256:033a8da97a1e4d53d51fcef8f8eefaba69ff2208fbee583c4ea84f704b307db2 AS rust

FROM ubuntu:22.04@sha256:b000e69a50ff940390233025e7a337fb8469b509e2334fa4d018ac30f3e18cdb AS database
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential bison flex cmake curl ca-certificates zlib1g-dev libssl-dev \
    python3 python3-pip python3-tomli binutils git \
    && rm -rf /var/lib/apt/lists/*
ARG PG_VERSION=16.2
RUN mkdir /build && cd /build \
    && curl -fsSL --retry 3 "https://ftp.postgresql.org/pub/source/v${PG_VERSION}/postgresql-${PG_VERSION}.tar.bz2" | tar -xj \
    && cd "postgresql-${PG_VERSION}" \
    && ./configure --prefix=/opt/pg --without-readline --without-icu --without-llvm --with-openssl \
    && make -j4 && make install && make -C contrib/pg_stat_statements install
ARG TIMESCALE_VERSION=2.14.2
RUN cd /build \
    && curl -fsSL --retry 3 "https://codeload.github.com/timescale/timescaledb/tar.gz/refs/tags/${TIMESCALE_VERSION}" | tar -xz \
    && cd "timescaledb-${TIMESCALE_VERSION}" \
    && ./bootstrap -DPG_CONFIG=/opt/pg/bin/pg_config -DREGRESS_CHECKS=OFF -DWARNINGS_AS_ERRORS=OFF -DSEND_TELEMETRY_DEFAULT=OFF \
    && cmake --build build -j4 && cmake --install build
RUN useradd -m postgres && python3 -m pip install --no-cache-dir 'psycopg[binary]>=3.2,<4'
ENV PATH=/opt/pg/bin:/usr/local/cargo/bin:$PATH \
    CARGO_HOME=/usr/local/cargo RUSTUP_HOME=/usr/local/rustup
COPY --from=rust /usr/local/cargo /usr/local/cargo
COPY --from=rust /usr/local/rustup /usr/local/rustup
WORKDIR /extension
COPY . .
RUN rustc --version && make PG_CONFIG=/opt/pg/bin/pg_config && make install PG_CONFIG=/opt/pg/bin/pg_config
