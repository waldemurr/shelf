CRAWL_REQUESTS = "crawl.requests"
CRAWL_RESULTS = "crawl.results"
SUBAGENT_CRAWL = "crawl.subagent"  # R6B: isolated planner-driven crawl job
SUPPLIER_UPSERTS = "supplier.upserts"
SUPPLIER_ENRICH = "supplier.enrich"
DISCOVER_REQUESTS = "discover.requests"
DLQ = "dlq"

ALL_TOPICS = [
    CRAWL_REQUESTS,
    CRAWL_RESULTS,
    SUBAGENT_CRAWL,
    SUPPLIER_UPSERTS,
    SUPPLIER_ENRICH,
    DISCOVER_REQUESTS,
    DLQ,
]
