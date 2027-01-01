ANDROID_API ?= 21
HOST_TAG ?= linux-x86_64
NDK_ROOT := $(or $(ANDROID_NDK_HOME),$(ANDROID_NDK_ROOT))
HOST_CC ?= cc

ifeq ($(origin CC),default)
  ifneq ($(strip $(NDK_ROOT)),)
    CC := $(NDK_ROOT)/toolchains/llvm/prebuilt/$(HOST_TAG)/bin/aarch64-linux-android$(ANDROID_API)-clang
  else
    CC :=
  endif
endif

SOURCE := adb_bridge.c
HELPER_SOURCES := adb_bridge_clients.c adb_bridge_diag.c
HELPER_HEADERS := adb_bridge_clients.h adb_bridge_diag.h
ALL_SOURCES := $(SOURCE) $(HELPER_SOURCES)
ALL_DEPS := $(ALL_SOURCES) $(HELPER_HEADERS)
TARGET := adb_bridge
MANIFEST := adb_bridge.manifest.json
TEST_SOURCE := test_adb_bridge.c
TEST_BIN ?= test_adb_bridge
HOST_CFLAGS ?= -std=c99 -Wall -Wextra -Werror

.PHONY: all test clean

all: $(TARGET)

$(TARGET): $(ALL_DEPS)
	@if [ -z "$(strip $(CC))" ]; then \
		echo "Error: set ANDROID_NDK_HOME, ANDROID_NDK_ROOT, or CC to an aarch64-linux-android$(ANDROID_API)-clang binary." >&2; \
		exit 1; \
	fi
	@if [ ! -x "$(CC)" ] && ! command -v "$(CC)" >/dev/null 2>&1; then \
		echo "Error: Android NDK compiler not found or not executable: $(CC)" >&2; \
		exit 1; \
	fi
	@set -eu; \
	SRC_SHA256="$$(sha256sum "$(SOURCE)" | awk '{print $$1}')"; \
	CLIENTS_C_SHA="$$(sha256sum adb_bridge_clients.c | awk '{print $$1}')"; \
	CLIENTS_H_SHA="$$(sha256sum adb_bridge_clients.h | awk '{print $$1}')"; \
	DIAG_C_SHA="$$(sha256sum adb_bridge_diag.c | awk '{print $$1}')"; \
	DIAG_H_SHA="$$(sha256sum adb_bridge_diag.h | awk '{print $$1}')"; \
	"$(CC)" $(ALL_SOURCES) -std=c99 -Werror -fPIE -pie \
		-DADB_BRIDGE_SOURCE_SHA256="\"$$SRC_SHA256\"" \
		-o "$(TARGET)"; \
	BIN_SHA256="$$(sha256sum "$(TARGET)" | awk '{print $$1}')"; \
	printf '{\n  "android_api": %s,\n  "binary_file": "%s",\n  "binary_sha256": "%s",\n  "bind_address": "127.0.0.1:43555",\n  "helper_sources": {\n    "adb_bridge_clients.c": "%s",\n    "adb_bridge_clients.h": "%s",\n    "adb_bridge_diag.c": "%s",\n    "adb_bridge_diag.h": "%s"\n  },\n  "source_file": "%s",\n  "source_sha256": "%s",\n  "target_arch": "aarch64"\n}\n' \
		"$(ANDROID_API)" "$(TARGET)" "$$BIN_SHA256" \
		"$$CLIENTS_C_SHA" "$$CLIENTS_H_SHA" "$$DIAG_C_SHA" "$$DIAG_H_SHA" \
		"$(SOURCE)" "$$SRC_SHA256" > "$(MANIFEST)"

test: $(TEST_SOURCE) $(HELPER_SOURCES) $(HELPER_HEADERS)
	"$(HOST_CC)" $(HOST_CFLAGS) $(TEST_SOURCE) $(HELPER_SOURCES) -o "$(TEST_BIN)"
	@case "$(TEST_BIN)" in /*|./*) "$(TEST_BIN)" ;; *) ./"$(TEST_BIN)" ;; esac

clean:
	rm -f "$(TARGET)" "$(MANIFEST)" "$(TEST_BIN)"
