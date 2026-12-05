from pydantic import BaseModel
from pydantic_settings import BaseSettings


class PlannerConfig(BaseModel):
    horizon_days: int = 35          # how far ahead occurrences + reminder jobs are materialised
    batch_size: int = 500
    interval_s: float = 15 * 60


class DispatcherConfig(BaseModel):
    batch_size: int = 500
    concurrency: int = 50           # in-flight provider calls per worker
    lease_s: int = 300              # a claimed job becomes re-claimable after this (worker crash)
    max_attempts: int = 5
    poll_s: float = 2.0
    max_lateness_s: int = 12 * 3600 # after an outage, drop reminders too old to be useful


class Config(BaseSettings):
    database_url: str = "postgresql://reminders:reminders@localhost:55432/reminders"
    db_pool_size: int = 10
    auth_secret: str = "dev-only-secret-change-me"
    enable_dev_routes: bool = False
    jitter_window_minutes: int = 15  # spread the 09:00-on-the-1st spike
    max_obligations_per_user: int = 50
    planner: PlannerConfig = PlannerConfig()
    dispatcher: DispatcherConfig = DispatcherConfig()
