from tests.conftest import COOK


async def test_create_plans_next_cycle_immediately(t):
    s = await t.signup()
    r = await s.req("POST", "/v1/obligations", COOK)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["next_due_date"] == "2027-02-01"  # Jan 1 materialised, cursor moved on
    assert body["version"] == 1

    occ = (await s.req("GET", "/v1/occurrences")).json()["data"]
    assert [(o["due_date"], o["status"], o["obligation"]["payee_name"]) for o in occ] == [("2027-01-01", "upcoming", "Ramesh")]


async def test_crud_list_cursor_patch_delete(t):
    s = await t.signup()
    ids = []
    for category, payee in [("cook", "Ramesh"), ("cleaner", "Sunita"), ("driver", "Raju"), ("dog_walker", "Vikram")]:
        ids.append((await s.req("POST", "/v1/obligations", {**COOK, "category": category, "payee_name": payee})).json()["id"])
    await s.req("POST", "/v1/obligations", {"kind": "bill", "category": "rent", "payee_name": "Mr. Sharma",
                                            "amount_minor": 3500000, "due_day": 5})
    r = await s.req("POST", "/v1/obligations", {"kind": "bill", "category": "electricity", "payee_name": "BESCOM", "due_day": 15})
    assert r.status_code == 201 and r.json()["amount_minor"] is None  # variable amount bill

    p1 = (await s.req("GET", "/v1/obligations?limit=4")).json()
    assert len(p1["data"]) == 4 and p1["next_cursor"]
    p2 = (await s.req("GET", f"/v1/obligations?limit=4&cursor={p1['next_cursor']}")).json()
    assert len(p2["data"]) == 2 and p2["next_cursor"] is None
    assert len((await s.req("GET", "/v1/obligations?kind=bill")).json()["data"]) == 2

    assert (await s.req("GET", f"/v1/obligations/{ids[0]}")).json()["payee_name"] == "Ramesh"

    patched = await s.req("PATCH", f"/v1/obligations/{ids[0]}", {"amount_minor": 900000}, {"if-match": "1"})
    assert patched.status_code == 200
    assert (patched.json()["amount_minor"], patched.json()["version"]) == (900000, 2)

    stale = await s.req("PATCH", f"/v1/obligations/{ids[0]}", {"notes": "x"}, {"if-match": "1"})
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "VERSION_CONFLICT"

    assert (await s.req("DELETE", f"/v1/obligations/{ids[0]}")).status_code == 204
    assert (await s.req("GET", f"/v1/obligations/{ids[0]}")).status_code == 404
    assert (await s.req("DELETE", f"/v1/obligations/{ids[0]}")).status_code == 404


async def test_validation(t):
    s = await t.signup()

    bad = await s.req("POST", "/v1/obligations", {**COOK, "amount_minor": -5, "due_day": 32})
    assert bad.status_code == 400
    err = bad.json()["error"]
    assert err["code"] == "VALIDATION_ERROR" and err["request_id"]
    assert sorted(d["path"] for d in err["details"]) == ["amount_minor", "due_day"]

    assert (await s.req("POST", "/v1/obligations", {**COOK, "dueday": 3})).status_code == 400       # unknown field
    assert (await s.req("POST", "/v1/obligations", {**COOK, "amount_minor": "8000"})).status_code == 400  # strict int

    rule = await s.req("POST", "/v1/obligations", {**COOK, "category": "rent"})
    assert rule.status_code == 422 and rule.json()["error"]["code"] == "INVALID_OBLIGATION"
    no_amount = {k: v for k, v in COOK.items() if k != "amount_minor"}
    assert (await s.req("POST", "/v1/obligations", no_amount)).status_code == 422  # salary needs amount
    assert (await s.req("POST", "/v1/obligations",
                        {**COOK, "start_date": "2027-03-01", "end_date": "2027-01-01"})).status_code == 422
    assert (await s.req("POST", "/v1/obligations", {**COOK, "start_date": "2027-02-30"})).status_code == 400
    assert (await s.req("POST", "/v1/obligations", {**COOK, "remind_days_before": [3, 3]})).status_code == 422
    assert (await s.req("PATCH", f"/v1/obligations/{'0' * 8}-0000-7000-8000-{'0' * 12}", {})).status_code == 400  # empty patch

    assert (await t.client.post("/v1/users", json={"name": "X", "timezone": "Mars/Olympus"})).status_code == 400
    assert (await t.client.post("/v1/users", json={"name": "X", "channels": ["sms"]})).status_code == 422

    bad_json = await t.client.post("/v1/users", content=b"{nope", headers={"content-type": "application/json"})
    assert bad_json.status_code == 400 and bad_json.json()["error"]["code"] == "INVALID_JSON"

    big = await t.client.post("/v1/users", content=b"x" * 20_000, headers={"content-type": "application/json"})
    assert big.status_code == 413

    assert (await s.req("GET", "/v1/obligations/not-a-uuid")).status_code == 400


async def test_auth_and_ownership(t):
    alice, bob = await t.signup(), await t.signup(name="Bob")
    ob = (await alice.req("POST", "/v1/obligations", COOK)).json()

    assert (await t.client.get("/v1/obligations")).status_code == 401
    forged = await t.client.get("/v1/obligations", headers={"authorization": f"Bearer {bob.user['id']}.forged"})
    assert forged.status_code == 401
    assert (await bob.req("GET", f"/v1/obligations/{ob['id']}")).status_code == 404     # not 403: no existence leak
    assert (await bob.req("DELETE", f"/v1/obligations/{ob['id']}")).status_code == 404


async def test_idempotency_key(t):
    s = await t.signup()
    h = {"idempotency-key": "abc-123"}
    a = await s.req("POST", "/v1/obligations", COOK, h)
    b = await s.req("POST", "/v1/obligations", COOK, h)
    assert a.status_code == b.status_code == 201
    assert a.json() == b.json()
    assert len((await s.req("GET", "/v1/obligations")).json()["data"]) == 1

    c = await s.req("POST", "/v1/obligations", {**COOK, "amount_minor": 1}, h)
    assert c.status_code == 422 and c.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"


async def test_per_user_limit(t):
    t.cfg.max_obligations_per_user = 2
    s = await t.signup()
    await s.req("POST", "/v1/obligations", COOK)
    await s.req("POST", "/v1/obligations", COOK)
    r = await s.req("POST", "/v1/obligations", COOK)
    assert r.status_code == 422 and r.json()["error"]["code"] == "LIMIT_EXCEEDED"


async def test_mark_paid_idempotent_and_skip_conflict(t):
    s = await t.signup()
    await s.req("POST", "/v1/obligations", COOK)
    occ = (await s.req("GET", "/v1/occurrences")).json()["data"][0]

    p1 = await s.req("POST", f"/v1/occurrences/{occ['id']}/mark-paid", {})
    assert p1.status_code == 200
    assert (p1.json()["status"], p1.json()["paid_amount_minor"]) == ("paid", 800000)
    assert (await s.req("POST", f"/v1/occurrences/{occ['id']}/mark-paid")).status_code == 200  # double tap

    skip = await s.req("POST", f"/v1/occurrences/{occ['id']}/skip")
    assert skip.status_code == 409 and skip.json()["error"]["code"] == "INVALID_STATE"

    future = await s.req("POST", f"/v1/occurrences/{occ['id']}/mark-paid", {"paid_at": "2030-01-01T00:00:00Z"})
    assert future.status_code == 200  # already paid -> idempotent return, no re-validation


async def test_duplicate_phone(t):
    await t.signup(phone="+919812345678")
    r = await t.client.post("/v1/users", json={"name": "Y", "phone": "+919812345678"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "PHONE_TAKEN"


async def test_unknown_route(t):
    r = await t.client.get("/v1/nope")
    assert r.status_code == 404 and r.json()["error"]["code"] == "ROUTE_NOT_FOUND"


async def test_upcoming_reminders_listing(t):
    s = await t.signup()
    await s.req("POST", "/v1/obligations", COOK)
    up = (await s.req("GET", "/v1/notifications?status=scheduled")).json()["data"]
    assert [(n["kind"], n["fire_at"], n["payee_name"], n["due_date"]) for n in up] == [
        ("before_3d", "2026-12-29T03:30:00Z", "Ramesh", "2027-01-01"),
        ("due_day", "2027-01-01T03:30:00Z", "Ramesh", "2027-01-01"),
        ("overdue", "2027-01-02T03:30:00Z", "Ramesh", "2027-01-01"),
    ]
    assert (await s.req("GET", "/v1/notifications?status=bogus")).status_code == 400


async def test_web_ui_and_dev_status(t):
    page = await t.client.get("/")
    assert page.status_code == 200 and "Dues Scheduler" in page.text
    assert (await t.client.get("/static/app.js")).status_code == 200
    assert (await t.client.get("/dev/status")).json()["enabled"] is True
