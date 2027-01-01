ANDROID_API ?= 21
HOST_TAG ?= linux-x86_64
NDK_ROOT := $(or $(ANDROID_NDK_HOME),$(ANDROID_NDK_ROOT))

ifeq ($(origin CC),default)
  ifneq ($(strip $(NDK_ROOT)),)
    CC := $(NDK_ROOT)/toolchains/llvm/prebuilt/$(HOST_TAG)/bin/aarch64-linux-android$(ANDROID_API)-clang
  else
    CC :=
  endif
endif

DETERMINISTIC_CFLAGS := -ffile-prefix-map=$(CURDIR)=.
ifneq ($(strip $(NDK_ROOT)),)
  DETERMINISTIC_CFLAGS += -ffile-prefix-map=$(NDK_ROOT)=/android-ndk
endif
DETERMINISTIC_LDFLAGS := -Wl,--build-id=none

SOURCE := adb_bridge.c
TARGET := adb_bridge
MANIFEST := adb_bridge.manifest.json

.PHONY: all clean

all: $(TARGET)

$(TARGET): $(SOURCE)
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
	"$(CC)" "$(SOURCE)" -std=c99 -Werror -fPIE -pie \
		$(DETERMINISTIC_CFLAGS) $(DETERMINISTIC_LDFLAGS) \
		-DADB_BRIDGE_SOURCE_SHA256="\"$$SRC_SHA256\"" \
		-o "$(TARGET)"; \
	BIN_SHA256="$$(sha256sum "$(TARGET)" | awk '{print $$1}')"; \
	printf '{\n  "android_api": %s,\n  "binary_file": "%s",\n  "binary_sha256": "%s",\n  "bind_address": "127.0.0.1:43555",\n  "source_file": "%s",\n  "source_sha256": "%s",\n  "target_arch": "aarch64"\n}\n' \
		"$(ANDROID_API)" "$(TARGET)" "$$BIN_SHA256" "$(SOURCE)" "$$SRC_SHA256" > "$(MANIFEST)"

clean:
	rm -f "$(TARGET)" "$(MANIFEST)"
