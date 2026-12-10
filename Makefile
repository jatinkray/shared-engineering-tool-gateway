.PHONY: install test run build clean

install:
	python -m pip install -e ".[dev]"

test:
	pytest

run:
	uvicorn shared_tool_gateway.main:app --reload --host 127.0.0.1 --port 8000

build:
	python -m build

clean:
	rm -rf build dist *.egg-info .pytest_cache .ruff_cache
