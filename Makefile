.PHONY: up health seed test eval load down clean chat

up:
	docker compose up --build -d

health:
	curl --fail "http://$$(docker compose port app 8000 | sed 's/.*://')/health"

seed:
	docker compose run --rm app python tools/seed.py

test:
	docker compose run --rm app python -m pytest -q

eval:
	docker compose run --rm -e CONFIG_NAME=$${CONFIG:-baseline} app python tools/eval.py --split eval --runs 2 --configs $${CONFIG:-baseline}

load:
	docker compose run --rm -e CONFIG_NAME=$${CONFIG:-baseline} app python tools/load.py --concurrency $${CONCURRENCY:-4} --requests 30

down:
	docker compose down

clean:
	@echo "This removes only NimbusDesk project volumes. Type CLEAN to continue."
	@read answer; test "$$answer" = CLEAN
	docker compose down -v

chat:
	docker compose run --rm app python tools/chat.py
