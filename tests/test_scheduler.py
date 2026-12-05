import asyncio

from app.domain.errors import PermanentDeliveryError, TransientDeliveryError
from app.scheduler.dispatcher import run_dispatcher_tick
from app.scheduler.planner import run_planner_sweep
from tests.conftest import COOK, utc


async def test_reminders_fire_at_9am_ist(t):
    s = await t.signup()
    await s.req("POST", "/v1/obligations", COOK)

    assert (await t.tick("2026-12-29T03:29:00Z")).claimed == 0   # 08:59 IST: too early
    assert (await t.tick("2026-12-29T03:30:00Z")).sent == 1      # 09:00 IST, 3 days before
    assert (await t.tick("2026-12-29T03:31:00Z")).claimed == 0   # never twice
    assert (await t.tick("2027-01-01T03:30:00Z")).sent == 1      # due day
    assert (await t.tick("2027-01-02T03:30:00Z")).sent == 1      # overdue (not paid)

    assert [m["message"] for m in t.notifier.sent] == [
        "Coming up: ₹8,000 salary for Ramesh (Cook) is due in 3 days (Fri, 1 Jan).",
        "Due today: ₹8,000 salary for Ramesh (Cook).",
        "Overdue: ₹8,000 salary for Ramesh (Cook) was due on Fri, 1 Jan. Mark it paid once done.",
    ]


async def test_mark_paid_cancels_remaining(t):
    s = await t.signup()
    await s.req("POST", "/v1/obligations", COOK)
    await t.tick("2026-12-29T03:30:00Z")
    occ = (await s.req("GET", "/v1/occurrences")).json()["data"][0]
    await s.req("POST", f"/v1/occurrences/{occ['id']}/mark-paid", {})
    assert (await t.tick("2027-01-01T10:00:00Z")).claimed == 0
    assert len(t.notifier.sent) == 1


async def test_planner_rolls_window_idempotently(t):
    s = await t.signup()
    await s.req("POST", "/v1/obligations", COOK)
    t.set_now("2027-01-15T00:00:00Z")  # Feb 1 is now inside the 35-day horizon
    assert await run_planner_sweep(t.db, utc("2027-01-15T00:00:00Z"), t.cfg) == 1
    assert await run_planner_sweep(t.db, utc("2027-01-15T00:00:00Z"), t.cfg) == 0  # rerun: no duplicates

    occ = (await s.req("GET", "/v1/occurrences?from=2027-01-01&to=2027-03-31")).json()["data"]
    assert [(o["due_date"], o["status"]) for o in occ] == [("2027-01-01", "overdue"), ("2027-02-01", "upcoming")]


async def test_concurrent_planners_do_not_duplicate(t):
    s = await t.signup()
    for _ in range(5):
        await s.req("POST", "/v1/obligations", COOK)
    now = utc("2027-01-15T00:00:00Z")
    results = await asyncio.gather(*(run_planner_sweep(t.db, now, t.cfg) for _ in range(4)))
    assert sum(results) == 5  # SKIP LOCKED: each obligation planned by exactly one sweeper


async def test_concurrent_dispatchers_never_double_send(t):
    s = await t.signup()
    for _ in range(20):
        await s.req("POST", "/v1/obligations", COOK)
    t.set_now("2026-12-29T03:30:00Z")
    now = utc("2026-12-29T03:30:00Z")
    results = await asyncio.gather(*(run_dispatcher_tick(t.db, t.notifier, now, t.cfg) for _ in range(4)))
    assert sum(r.sent for r in results) == 20
    assert len(t.notifier.sent) == 20 and len({m["key"] for m in t.notifier.sent}) == 20


async def test_pause_and_resume(t):
    s = await t.signup()
    ob = (await s.req("POST", "/v1/obligations", COOK)).json()
    paused = (await s.req("PATCH", f"/v1/obligations/{ob['id']}", {"status": "paused"})).json()
    assert paused["next_due_date"] is None
    assert (await t.tick("2027-01-03T00:00:00Z")).claimed == 0

    t.set_now("2027-01-10T00:00:00Z")
    resumed = (await s.req("PATCH", f"/v1/obligations/{ob['id']}", {"status": "active"})).json()
    assert resumed["next_due_date"] == "2027-03-01"  # Feb 1 materialised
    assert (await t.tick("2027-01-29T03:30:00Z")).sent == 1


async def test_edit_due_day_moves_future_reminders(t):
    s = await t.signup()
    ob = (await s.req("POST", "/v1/obligations", COOK)).json()
    await s.req("PATCH", f"/v1/obligations/{ob['id']}", {"due_day": 10})

    occ = (await s.req("GET", "/v1/occurrences")).json()["data"]
    assert [o["due_date"] for o in occ] == ["2026-12-10"]
    assert (await t.tick("2026-12-07T03:30:00Z")).sent == 1       # 3 days before Dec 10
    await s.req("POST", f"/v1/occurrences/{occ[0]['id']}/mark-paid", {})
    assert (await t.tick("2026-12-29T03:30:00Z")).claimed == 0    # old Jan 1 reminder was cancelled


async def test_timezone_change_replans(t):
    s = await t.signup()
    await s.req("POST", "/v1/obligations", COOK)
    await s.req("PATCH", "/v1/users/me", {"timezone": "America/New_York"})
    assert (await t.tick("2026-12-29T03:30:00Z")).claimed == 0    # 9am IST no longer valid
    assert (await t.tick("2026-12-29T14:00:00Z")).sent == 1       # 9am New York


async def test_outage_backlog_drops_stale(t):
    s = await t.signup()
    await s.req("POST", "/v1/obligations", COOK)
    r = await t.tick("2027-01-01T04:30:00Z")  # dispatcher was down Dec 28 -> Jan 1 10:00 IST
    assert (r.sent, r.skipped) == (1, 1)      # "due today" sent, stale "due in 3 days" dropped
    assert t.notifier.sent[0]["message"].startswith("Due today")


async def test_transient_retry_and_permanent_failure(t):
    s = await t.signup()
    await s.req("POST", "/v1/obligations", COOK)

    t.notifier.fail_next.append(TransientDeliveryError("FCM 503"))
    assert (await t.tick("2026-12-29T03:30:00Z")).retried == 1
    assert (await t.tick("2026-12-29T03:31:00Z")).sent == 1       # ~30s backoff has passed

    t.notifier.fail_next.append(PermanentDeliveryError("token unregistered"))
    assert (await t.tick("2027-01-01T03:30:00Z")).failed == 1
    job = await t.db.fetchrow("SELECT status, last_error FROM notification_jobs WHERE kind = 'due_day'")
    assert job == {"status": "failed", "last_error": "push: token unregistered"}


async def test_partial_channel_failure_does_not_resend(t):
    s = await t.signup(phone="+919812345678", channels=["push", "sms"])
    await s.req("POST", "/v1/obligations", COOK)

    class FlakySms:  # push always works; sms fails on its first attempt only
        def __init__(self):
            self.calls = []

        async def send(self, channel, to, message, key):
            self.calls.append(channel)
            if channel == "sms" and self.calls.count("sms") == 1:
                raise TransientDeliveryError("sms gateway down")

    flaky = FlakySms()
    t.set_now("2026-12-29T03:30:00Z")
    assert (await run_dispatcher_tick(t.db, flaky, utc("2026-12-29T03:30:00Z"), t.cfg)).retried == 1
    t.set_now("2026-12-29T03:32:00Z")
    assert (await run_dispatcher_tick(t.db, flaky, utc("2026-12-29T03:32:00Z"), t.cfg)).sent == 1
    assert flaky.calls == ["push", "sms", "sms"]  # push not re-sent on retry


async def test_crashed_worker_lease_expiry(t):
    s = await t.signup()
    await s.req("POST", "/v1/obligations", COOK)
    await t.db.execute("""UPDATE notification_jobs SET status = 'processing', attempts = 1,
                          locked_until = '2026-12-29T03:35:00Z' WHERE kind = 'before_3d'""")
    assert (await t.tick("2026-12-29T03:31:00Z")).claimed == 0  # lease still held
    assert (await t.tick("2026-12-29T03:36:00Z")).sent == 1     # lease expired -> re-claimed


async def test_stale_job_skipped_at_send_time(t):
    s = await t.signup()
    await s.req("POST", "/v1/obligations", COOK)
    await t.db.execute("UPDATE occurrences SET status = 'paid'")  # race: paid after planning, jobs not cancelled
    r = await t.tick("2026-12-29T03:30:00Z")
    assert r.skipped == 1 and not t.notifier.sent


async def test_snooze(t):
    s = await t.signup()
    await s.req("POST", "/v1/obligations", COOK)
    occ = (await s.req("GET", "/v1/occurrences")).json()["data"][0]
    t.set_now("2027-01-01T04:00:00Z")
    job = (await s.req("POST", f"/v1/occurrences/{occ['id']}/snooze", {"hours": 3})).json()
    assert job["fire_at"] == "2027-01-01T07:00:00Z"
    await t.tick("2027-01-01T07:00:00Z")
    assert t.notifier.sent[-1]["message"].startswith("Reminder:")
    assert len((await s.req("GET", "/v1/notifications")).json()["data"]) >= 1


async def test_dev_tick_endpoint(t):
    s = await t.signup()
    await s.req("POST", "/v1/obligations", COOK)
    r = await t.client.post("/dev/scheduler/tick", json={"now": "2026-12-29T03:30:00Z"})
    assert r.status_code == 200 and r.json()["dispatched"]["sent"] == 1
