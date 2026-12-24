import os

DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://recourse:recourse@localhost:5432/recourse")
KAFKA_BOOTSTRAP = os.getenv("KAFKA_BOOTSTRAP", "localhost:9092")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
APP_ENV = os.getenv("APP_ENV", "production")
JWT_SECRET = os.getenv("JWT_SECRET", "")
RATE_LIMIT_PER_MINUTE = int(os.getenv("RATE_LIMIT_PER_MINUTE", "60"))

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "rules")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.groq.com/openai/v1")
LLM_MODEL = os.getenv("LLM_MODEL", "")
LLM_API_KEY = os.getenv("LLM_API_KEY", "")

TOPIC_OPENED = "dispute.opened"
TOPIC_RESOLVED = "dispute.resolved"
TOPIC_DEAD = "dispute.dead"
PARTITIONS = 6

# Limits on what may happen without a person.
AUTO_REFUND_LIMIT_PAISE = 200_000  # Rs 2,000
MIN_CONFIDENCE = 0.8
MAX_RECENT_DISPUTES = 3
