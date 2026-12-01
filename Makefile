.PHONY: install test run
install:
	python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
test:
	.venv/bin/python -m pytest -q
run:
	.venv/bin/uvicorn app.main:app --reload --port 8000
