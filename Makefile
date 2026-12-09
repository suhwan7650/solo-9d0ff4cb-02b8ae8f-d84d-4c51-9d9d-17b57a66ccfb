# Makefile for the chamber sampling diagnostic project.
#
#   make           build the Linux ELF timer sample into bin/elf-sampler
#   make test      run Python unit/integration tests
#   make e2e       run the HTTP end-to-end canonical scenario (spawns server)
#   make check     elf + unit tests + e2e (full local verification)
#   make run       start the diagnostic API on :8080
#   make demo      run the ELF standalone canonical scenario
#   make drive     run the ELF HTTP driver against BASE_URL (default :8080)

# Pin gcc (make's built-in CC defaults to `cc`, which is a wrapper in some
# sandboxes). Override for another compiler with `make CC=clang`.
CC := gcc
CFLAGS ?= -std=c11 -O2 -Wall -Wextra -Wpedantic -D_GNU_SOURCE
PY ?= python3
ELF := bin/elf-sampler
BASE_URL ?= http://127.0.0.1:8080
PORT ?= 8080

.PHONY: all elf test e2e check run demo drive clean help

all: elf

$(ELF): elf/elf_sampler.c
	mkdir -p bin
	$(CC) $(CFLAGS) -o $@ $<
	@file $@

elf: $(ELF)

test:
	$(PY) -m unittest discover -s tests -v

e2e:
	$(PY) scripts/e2e_check.py

check: elf test e2e
	@echo ""
	@echo "==== make check: all local verification passed ===="

run:
	DIAG_API_PORT=$(PORT) $(PY) -m service

demo: elf
	./$(ELF)

drive: elf
	./$(ELF) --drive $(BASE_URL)

clean:
	rm -f $(ELF) tmp-e2e-server.log
	find . -type d -name __pycache__ -prune -exec rm -rf {} +

help:
	@echo "targets: all(elf) test e2e check run demo drive clean"
