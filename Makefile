PYTHON ?= $(if $(wildcard /usr/bin/python3),/usr/bin/python3,python3)
BLOOD ?= blood
WRITERS ?= 2
# The local macOS loopback stack struggles with a simultaneous 100k burst.
LARGE_RATE ?= $(if $(filter Darwin,$(shell uname -s)),135000,0)
PROFILE = $(PYTHON) tests/load.py --profile --idle 2 --edges 1 --ports 8 --writers $(WRITERS)

.PHONY: build check test test-package sanitize bench profile scale

build:
	mkdir -p bin
	$(BLOOD) build relay.main --opt 3 -o bin/omen

check:
	$(BLOOD) check
	$(BLOOD) lint

test: check build
	$(BLOOD) test --release
	$(PYTHON) tests/integration.py

test-package:
	BLOOD="$(BLOOD)" $(PYTHON) tests/package.py

sanitize:
	$(BLOOD) test --release --asan
	$(BLOOD) test --release --ubsan

bench: build
	$(PYTHON) tests/load.py

# Loopback uses two descriptors per client, split across the server and readers.
profile: build
	$(PROFILE) --clients 100 --rounds 40
	$(PROFILE) --clients 1000 --rounds 40
	$(PROFILE) --clients 10000 --rounds 40
	$(PROFILE) --clients 100000 --rounds 20 --rate $(LARGE_RATE)

scale: build
	$(PROFILE) --clients 100000 --rounds 5 --rate $(LARGE_RATE)
	$(PYTHON) tests/load.py --clients 100000 --edges 8 --rate 10000 --bytes 24 --burst 32 --rounds 5
