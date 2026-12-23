.PHONY: install dev demo test lint format docker-build docker-up docker-down smoke

install:          ## Install locked dependencies (incl. dev tools)
	uv sync --locked

dev:              ## Run with real providers from .env, auto-reload, readable logs
	LOG_FORMAT=text uv run uvicorn app.main:app --reload --host 127.0.0.1 --port 8000

demo:             ## Run with no keys: mock speech + limited local reasoning
	SPEECH_PROVIDER=mock AUTO_PUBLISH_SAMPLE=true LOG_FORMAT=text uv run uvicorn app.main:app --host 127.0.0.1 --port 8000

test:             ## Offline test suite (no credits used)
	uv run pytest -q

lint:             ## Lint with ruff
	uv run ruff check .

format:
	uv run ruff check . --fix

docker-build:
	docker build -t awaazdesk:local .

docker-up:        ## Build and start the demo container
	docker compose up --build -d

docker-down:
	docker compose down

smoke:            ## Hit the health and readiness endpoints of a running server
	curl -fsS http://localhost:8000/api/health && echo && curl -fsS http://localhost:8000/api/ready && echo
