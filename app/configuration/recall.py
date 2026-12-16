from decouple import config

RECALL_API_KEY = config("RECALL_API_KEY", cast=str)
RECALL_API_BASE = config(
    "RECALL_API_BASE", default="https://us-west-2.recall.ai/api/v1", cast=str
)
# Speaker-boundary word repair for Recall transcripts. Default off so production
# live users are unchanged until an explicit env enable (staging-first).
RECALL_TRANSCRIPT_BOUNDARY_REPAIR_ENABLED = config(
    "RECALL_TRANSCRIPT_BOUNDARY_REPAIR_ENABLED", default=False, cast=bool
)
