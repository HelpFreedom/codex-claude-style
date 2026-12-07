ORIGINAL ?= $(HOME)/.local/bin/codex

.PHONY: all test test-long clean
all: build/codex build/companion.pyz build/original

build:
	mkdir -p build

build/codex: native/main.go | build
	GOTOOLCHAIN=local GO111MODULE=off go build -trimpath -o $@ ./native

build/companion.pyz: $(wildcard companion/*.py) | build
	python3 -c 'import zipapp; zipapp.create_archive("companion", "$@.tmp", filter=lambda path: path.suffix == ".py")'
	mv $@.tmp $@

build/original: | build
	realpath -e "$(ORIGINAL)" > $@

test: all
	python3 -B -m unittest discover -s tests -v

test-long: all
	python3 -B tests/long_hold.py

clean:
	rm -f build/codex build/companion.pyz build/original
