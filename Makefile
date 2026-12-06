EXTENSION = pg_dml_guard
MODULE_big = pg_dml_guard
OBJS = src/bridge.o
DATA = $(wildcard sql/pg_dml_guard--*.sql)
PG_CONFIG ?= pg_config
SHLIB_LINK += $(CURDIR)/target/release/libpg_dml_guard_core.a -ldl -lpthread -lm
PGXS := $(shell $(PG_CONFIG) --pgxs)
include $(PGXS)
$(shlib): target/release/libpg_dml_guard_core.a
target/release/libpg_dml_guard_core.a: src/lib.rs Cargo.toml
	+cargo build --release --locked --target-dir target
