PYTHON ?= python3

# Each test in its own process, several at once (JOBS=n to change how many).
test:
	$(PYTHON) tests/parallel.py

# One process, in order: easier to read when debugging.
test-serial:
	$(PYTHON) -m unittest discover -s tests

.PHONY: test test-serial
