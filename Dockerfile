ARG PG_MAJOR=16
FROM rust:1.85-bookworm AS build
ARG PG_MAJOR=16
ARG PG_VERSION=16.16
RUN test "${PG_VERSION%%.*}" = "$PG_MAJOR"
RUN apt-get update && apt-get install -y --no-install-recommends build-essential bison flex zlib1g-dev curl ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /build
RUN curl -fsSL "https://ftp.postgresql.org/pub/source/v${PG_VERSION}/postgresql-${PG_VERSION}.tar.bz2" | tar -xj \
 && cd "postgresql-${PG_VERSION}" \
 && ./configure --prefix=/opt/pg --without-readline --without-icu --without-llvm \
 && make -j4 && make install
WORKDIR /extension
COPY Cargo.toml Cargo.lock Makefile pg_dml_guard.control ./
COPY src ./src
COPY sql ./sql
RUN make PG_CONFIG=/opt/pg/bin/pg_config && make install PG_CONFIG=/opt/pg/bin/pg_config
FROM postgres:${PG_MAJOR}-bookworm
ARG PG_MAJOR=16
COPY --from=build /opt/pg/lib/postgresql/pg_dml_guard.so /usr/lib/postgresql/${PG_MAJOR}/lib/
COPY --from=build /opt/pg/share/postgresql/extension/pg_dml_guard* /usr/share/postgresql/${PG_MAJOR}/extension/
CMD ["postgres", "-c", "shared_preload_libraries=pg_dml_guard"]
