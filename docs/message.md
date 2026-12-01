Здравствуйте!
Отправляю тестовое задание по вакансии **AI Generalist / AI Automation Specialist**.

**Прототип:** http://<your-vps-ip>:9980
**Репозиторий:** https://github.com/<you>/shelfsense-supplier-discovery
**API docs:** http://<your-vps-ip>:9981/docs

**Что внутри:**
- FastAPI + Postgres (pg_trgm + tsvector) + Redis/arq + OpenRouter + Vite/React, всё в docker-compose на VPS.
- **Поиск и discovery** как две первые функции: поиск по курируемому корпусу + `POST /discover` — агент сам находит новые источники по запросу и региону, LLM классифицирует страницы, воркер краулит.
- Ранжированная лента в стиле e-commerce: цена, MOQ, регион, полнота данных, «почему связаться» от LLM (с кэшем).
- Личный кабинет: избранное, заметки, история поиска. RU/EN.
- Агент-эндпоинт `POST /agent/query` — NL → структурированные фильтры через read-only tools.

**Осознанные trade-offs (в README):**
- Redis+arq вместо Kafka — 3 дня; абстракция `Queue` готова к миграции на Kafka (топики, `pause`, `lag`).
- Postgres full-text вместо Qdrant — по масштабу MVP; интерфейс `SearchBackend` оставит место.
- Сравнение поставщиков, magic links, admin UI — в roadmap.

**Структура:** README → разделы Architecture / Data flow / Trade-offs / Run. Промпт агента — `docs/agent_prompt.md`.

Готов обсудить детали и расширение (Qdrant, Kafka, сравнение, Camoufox-адаптеры).
