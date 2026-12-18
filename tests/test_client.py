import asyncio
import dataclasses
import json
import sqlite3

import httpx
import pytest

from jevkit_runtime import (
    Answers,
    AnswerStore,
    Backend,
    Budget,
    Client,
    JevBudgetExceeded,
    JevError,
    JevFatal,
    Noul,
)

BACKEND = Backend(
    "typesafe", "https://fixture.invalid/v1", "requested-alias", key="test-key", price_per_mtok=0.042
)
QUESTIONS = {"q": Noul("matches"), "r": Noul("relevant")}
WIRE = {qid: q.body() for qid, q in QUESTIONS.items()}


class Fake:
    def __init__(self, *, model="resolved-v1", usage=None, answer=None, delay=0.0):
        self.bodies, self.model, self.delay = [], model, delay
        self.usage = {"input_tokens": 100, "cost": 0.002} if usage is None else usage
        self.answer = answer or (lambda qid: {"noul": 0.75})

    async def __call__(self, request):
        body = json.loads(request.content)
        self.bodies.append(body)
        if self.delay:
            await asyncio.sleep(self.delay)
        data = {"answers": {qid: self.answer(qid) for qid in body["questions"]}, "usage": self.usage}
        if self.model is not None:
            data["model"] = self.model
        return httpx.Response(200, json=data)

    def client(self, **kwargs):
        return Client(BACKEND, transport=httpx.MockTransport(self), **kwargs)


def run(coroutine):
    return asyncio.run(asyncio.wait_for(coroutine, 5))


def test_a_request_is_sent_once_then_answered_from_the_store(tmp_path):
    fake = Fake()
    store = AnswerStore(tmp_path / "answers.sqlite")

    async def exercise():
        async with fake.client(store=store) as client:
            first = await client.ask("évidence", QUESTIONS)
            assert isinstance(first, Answers) and first == {"q": {"noul": 0.75}, "r": {"noul": 0.75}}
            assert fake.bodies == [{"model": "requested-alias", "state": "évidence", "questions": WIRE}]
            origin = first.origins["q"]
            assert (origin["source"], origin["resolved_model"]) == ("api", "resolved-v1")
            assert (origin["provider"], origin["requested_model"]) == ("typesafe", "requested-alias")
            again = await client.ask("évidence", QUESTIONS)
            assert again == first
            assert (
                again.origins["r"]["source"] == "cache"
                and again.origins["r"]["resolved_model"] == "resolved-v1"
            )
            assert len(fake.bodies) == 1
            meter = client.meter
            assert (meter.calls, meter.cached, meter.input_tokens, meter.cost) == (1, 1, 100, 0.002)
            assert meter.model == "resolved-v1" and meter.cost_sources == {"reported_by_api": 1}
            assert meter.provider == "typesafe" and meter.requested_model == "requested-alias"
            assert meter.summary() == "1 calls, 1 cached; 100 tokens; $0.0020"
            key = client.plan("évidence", QUESTIONS).keys["q"]
            assert store.entry(key).metadata["provider"] == "typesafe"

    run(exercise())
    store.close()


def test_a_client_closes_a_store_it_opened_and_only_that(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
    fake = Fake()

    async def exercise(store):
        async with fake.client(store=store) as client:
            await client.ask("évidence", QUESTIONS)
            return client.store

    for opened in (True, tmp_path / "path.sqlite", str(tmp_path / "text.sqlite")):
        store = run(exercise(opened))
        with pytest.raises(sqlite3.ProgrammingError):  # closed with the client
            store.get("any key")
        with AnswerStore(store.path) as reopened:  # and its answers were kept
            assert reopened.db.execute("SELECT COUNT(*) FROM answers").fetchone()[0] == 2
    assert AnswerStore.default_path().parent == tmp_path / "xdg" / "jev"
    with AnswerStore(tmp_path / "theirs.sqlite") as theirs:
        assert run(exercise(theirs)) is theirs
        assert theirs.db.execute("SELECT COUNT(*) FROM answers").fetchone()[0] == 2  # still open
    assert run(exercise(None)) is None and run(exercise(False)) is None


def test_an_owned_store_opens_when_used_and_closes_even_if_shutdown_fails(tmp_path):
    fake = Fake()
    with pytest.raises(ValueError, match="workers"):  # nothing was opened, so nothing leaks
        Client(BACKEND, store=tmp_path / "never.sqlite", transport=httpx.MockTransport(fake), workers=2)
    assert not (tmp_path / "never.sqlite").exists()

    client = fake.client(store=tmp_path / "answers.sqlite")
    assert not (tmp_path / "answers.sqlite").exists()

    async def exercise():
        await client.ask("évidence", QUESTIONS)
        store = client.store

        async def broken():
            raise RuntimeError("connection pool")

        client._http.aclose = broken
        with pytest.raises(RuntimeError):
            await client.close()
        with pytest.raises(sqlite3.ProgrammingError):  # closed all the same
            store.get("any key")
        again = await client.ask("évidence", QUESTIONS)  # used again: the store reopens
        assert again.origins["q"]["source"] == "cache" and len(fake.bodies) == 1
        del client._http.aclose
        await client.close()

    run(exercise())


def test_only_missing_questions_are_sent_and_a_malformed_stored_answer_is_asked_again(tmp_path):
    fake = Fake()
    store = AnswerStore(tmp_path / "answers.sqlite")

    async def exercise():
        async with fake.client(store=store) as client:
            key = client.plan("text", QUESTIONS).keys["q"]
            store.put(key, {"noul": 0.2})
            answers = await client.ask("text", QUESTIONS)
            assert answers == {"q": {"noul": 0.2}, "r": {"noul": 0.75}}
            assert list(fake.bodies[0]["questions"]) == ["r"]
            assert answers.origins["q"] == {"source": "cache"}
            assert client.meter.unknown_model_answers == 1 and client.meter.resolved_models == ["resolved-v1"]
            assert client.meter.model == ""
            store.put(key, {"noul": 2})
            again = await client.ask("text", QUESTIONS)
            assert again["q"] == {"noul": 0.75} and list(fake.bodies[1]["questions"]) == ["q"]
            assert store.get(key) == {"noul": 0.75}

    run(exercise())
    store.close()


@pytest.mark.parametrize("answers", [None, [], {"q": {"noul": 0.9}}, {"q": {"noul": 0.9}, "r": {}}])
def test_invalid_responses_are_billed_but_never_partially_stored(tmp_path, answers):
    store = AnswerStore(tmp_path / "answers.sqlite")
    budget = Budget(1.0)
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"answers": answers, "usage": {"cost": 0.01}})
    )

    async def exercise():
        async with Client(BACKEND, store=store, budget=budget, transport=transport) as client:
            with pytest.raises(JevError, match="answer"):
                await client.ask("text", QUESTIONS)
            assert client.meter.calls == 1 and client.meter.cost == 0.01
            assert store.db.execute("SELECT COUNT(*) FROM answers").fetchone()[0] == 0

    run(exercise())
    assert (budget.spent, budget.held) == (0.01, 0.0)
    store.close()


def test_invalid_usage_is_fatal_before_anything_is_counted():
    fake = Fake(usage={"cost": "free"})

    async def exercise():
        async with fake.client() as client:
            with pytest.raises(JevFatal, match="invalid API usage"):
                await client.ask("text", QUESTIONS)
            assert client.meter.calls == 0

    run(exercise())


def test_one_owner_pays_and_a_caller_without_room_can_still_join_the_flight():
    fake = Fake(delay=0.05)

    async def exercise():
        async with fake.client() as client:
            one = client.plan("s", QUESTIONS).cost * 1.5  # room for this request at the reserve margin
            client.budget = budget = Budget(one * 1.01)
            first = asyncio.create_task(client.ask("s", QUESTIONS))
            await asyncio.sleep(0.01)
            assert budget.held > 0 and budget.remaining < one
            second = asyncio.create_task(client.ask("s", QUESTIONS))
            assert await first == await second
            assert len(fake.bodies) == 1
            assert first.result().origins["q"]["source"] == "api"
            assert second.result().origins["q"]["source"] == "shared"
            assert (client.meter.calls, client.meter.cached) == (1, 1)
            assert not client._flights and budget.held == 0 and budget.spent == 0.002
            with pytest.raises(JevBudgetExceeded, match="budget has"):
                await client.ask("other", QUESTIONS)
            assert len(fake.bodies) == 1 and budget.exhausted

    run(exercise())


@pytest.mark.parametrize("outcome", ["failure", "cancel"])
def test_a_shared_request_outlives_a_caller_who_stops_waiting_and_releases_its_key(outcome):
    entered, release = asyncio.Event(), asyncio.Event()

    async def respond(request):
        entered.set()
        await release.wait()
        return httpx.Response(500, json={"error": "boom"})

    async def exercise():
        async with Client(BACKEND, attempts=1, transport=httpx.MockTransport(respond)) as client:
            first = asyncio.create_task(client.ask("s", QUESTIONS))
            await entered.wait()
            second = asyncio.create_task(client.ask("s", QUESTIONS))
            await asyncio.sleep(0)
            assert len(client._flights) == 1
            if outcome == "cancel":
                first.cancel()
                await asyncio.sleep(0)
                assert len(client._flights) == 1  # the request goes on for the caller still waiting
            release.set()
            results = await asyncio.gather(first, second, return_exceptions=True)
            expected = asyncio.CancelledError if outcome == "cancel" else JevError
            assert isinstance(results[0], expected) and isinstance(results[1], JevError)
            assert not client._flights

    run(exercise())


def test_closing_a_client_stops_requests_nobody_waits_for():
    entered = asyncio.Event()

    async def respond(request):
        entered.set()
        await asyncio.sleep(10)

    async def exercise():
        client = Client(BACKEND, transport=httpx.MockTransport(respond))
        caller = asyncio.create_task(client.ask("s", QUESTIONS))
        await entered.wait()
        caller.cancel()
        await asyncio.gather(caller, return_exceptions=True)
        assert len(client._flights) == 1
        await client.close()
        assert not client._flights and client.budget.held == 0

    run(exercise())


def test_a_plan_is_sent_only_by_the_client_that_made_it():
    fake = Fake()
    other = Backend("laya", "http://127.0.0.1:8081/v1/systemone", "laya-421m")
    joint = Backend(
        "diffusiongemma", "http://127.0.0.1:8080/v1/systemone", "openjev-latest", joint_reads=True
    )

    async def exercise():
        async with fake.client() as dear, Client(other, transport=httpx.MockTransport(fake)) as cheap:
            with pytest.raises(ValueError, match="made for laya"):
                await dear.send(cheap.plan("s", QUESTIONS))
        async with Client(joint, transport=httpx.MockTransport(fake)) as client:
            plan = client.plan("s", QUESTIONS)
            partial = dataclasses.replace(plan, misses={"q": QUESTIONS["q"]})
            with pytest.raises(ValueError, match="answered whole"):
                await client.send(partial)
        assert not fake.bodies

    run(exercise())


def test_a_slow_call_is_hedged_and_the_first_answer_wins():
    calls = []

    async def respond(request):
        calls.append(request)
        if len(calls) == 1:
            await asyncio.sleep(5)
        return httpx.Response(200, json={"answers": {"q": {"noul": 0.9}}, "usage": {"cost": 0.001}})

    async def exercise():
        async with Client(BACKEND, transport=httpx.MockTransport(respond)) as client:
            quick = await client.ask("s", {"q": QUESTIONS["q"]}, hedge_after=0.05)
            assert quick == {"q": {"noul": 0.9}} and client.meter.hedges == 1
            await client.ask("t", {"q": QUESTIONS["q"]}, hedge_after=0.5)
            assert client.meter.hedges == 1 and len(calls) == 3
            for task in list(client._flights.values()):
                task.cancel()

    run(exercise())


def test_a_joint_read_is_reused_whole_or_repeated_whole(tmp_path):
    fake = Fake()
    store = AnswerStore(tmp_path / "answers.sqlite")
    joint = Backend(
        "diffusiongemma", "http://127.0.0.1:8080/v1/systemone", "openjev-latest", joint_reads=True
    )

    async def exercise():
        async with Client(joint, store=store, transport=httpx.MockTransport(fake)) as client:
            first = await client.ask("s", QUESTIONS)
            assert await client.ask("s", QUESTIONS) == first and len(fake.bodies) == 1
            await client.ask("s", dict(reversed(QUESTIONS.items())))
            assert len(fake.bodies) == 2  # the same questions in another order are another read
            await client.ask("s", {"q": QUESTIONS["q"]})
            assert len(fake.bodies) == 3  # and so is one of them alone
            store.db.execute("DELETE FROM answers WHERE key = ?", (client.plan("s", QUESTIONS).keys["r"],))
            await client.ask("s", QUESTIONS)
            assert len(fake.bodies) == 4 and list(fake.bodies[-1]["questions"]) == ["q", "r"]
            assert client.meter.cached == 1

    run(exercise())
    store.close()


def test_a_scope_keeps_a_tool_s_answers_apart_but_never_replaces_the_key(tmp_path):
    fake = Fake()
    store = AnswerStore(tmp_path / "answers.sqlite")

    async def exercise():
        async with fake.client(store=store) as client:
            plain, scoped = client.plan("s", QUESTIONS), client.plan("s", QUESTIONS, scope="tool/v1")
            assert set(plain.keys.values()).isdisjoint(scoped.keys.values())
            await client.ask("s", QUESTIONS, scope="tool/v1")
            assert client.plan("s", QUESTIONS, scope="tool/v1").complete
            assert not client.plan("s", QUESTIONS).hits and len(fake.bodies) == 1

    run(exercise())
    store.close()


def test_a_plan_reads_the_store_and_sends_nothing(tmp_path):
    fake = Fake()
    store = AnswerStore(tmp_path / "answers.sqlite")

    async def exercise():
        async with fake.client(store=store) as client:
            await client.ask("s", {"q": QUESTIONS["q"]})
            plan = client.plan("s", QUESTIONS)
            assert plan.hits == {"q": {"noul": 0.75}} and plan.origins["q"]["source"] == "cache"
            assert list(plan.misses) == ["r"] and not plan.complete and plan.oversized is None
            assert plan.request == {"model": "requested-alias", "state": "s", "questions": {"r": WIRE["r"]}}
            assert len(fake.bodies) == 1 and client.meter.cached == 0
            answers = await client.send(plan)
            assert answers.origins["q"]["source"] == "cache" and answers.origins["r"]["source"] == "api"

    run(exercise())
    store.close()


def test_a_request_over_the_provider_s_token_limits_is_refused_before_it_is_sent():
    fake = Fake()
    limited = Backend(
        "typesafe", "https://fixture.invalid/v1", "m", key="k", max_request_tokens=600, max_read_tokens=400
    )

    async def exercise():
        async with Client(limited, transport=httpx.MockTransport(fake)) as client:
            assert client.plan("short", QUESTIONS).oversized is None
            plan = client.plan("x" * 700, QUESTIONS)
            assert "state and question of about" in plan.oversized
            with pytest.raises(JevError, match="over typesafe's limit"):
                await client.send(plan)
            many = {f"q{i}": Noul(f"rule number {i}") for i in range(40)}
            assert "request of about" in client.plan("s", many).oversized
            assert not fake.bodies

    run(exercise())


RELEVANT = {"rel": Noul("Passage {slot} is relevant")}


def test_packed_calls_are_reused_whole_by_default(tmp_path):
    fake = Fake()
    store = AnswerStore(tmp_path / "answers.sqlite")

    async def exercise():
        async with fake.client(store=store) as client:
            items = {"a": "one", "b": "two", "c": "three"}
            first = await client.ask_packed(items, RELEVANT, max_items=2)
            assert first == {item: {"rel": {"noul": 0.75}} for item in items} and not first.errors
            assert [list(b["state"].values()) for b in fake.bodies] == [["one", "two"], ["three"]]
            assert fake.bodies[0]["questions"]["p1.rel"]["instructions"] == "Passage p1 is relevant"
            assert (first.origins["b"]["slot"], first.origins["b"]["pack"]) == ("p1", 2)
            again = await client.ask_packed(items, RELEVANT, max_items=2)
            assert len(fake.bodies) == 2 and again.origins["c"]["source"] == "cache"
            await client.ask_packed({"b": "two", "c": "three"}, RELEVANT, max_items=2)
            assert len(fake.bodies) == 3  # "two" and "three" never shared a call

    run(exercise())
    store.close()


def test_item_reuse_serves_an_item_in_any_call_of_the_same_width(tmp_path):
    fake = Fake()
    store = AnswerStore(tmp_path / "answers.sqlite")

    async def exercise():
        async with fake.client(store=store) as client:
            items = {"a": "one", "b": "two", "c": "three", "d": "one"}
            first = await client.ask_packed(items, RELEVANT, reuse="item", max_items=2)
            assert [list(b["state"].values()) for b in fake.bodies] == [["one", "two"], ["three"]]
            assert first["d"] == first["a"]  # the same state is asked once
            plan = client.plan_packed(
                {"x": "three", "y": "one", "z": "four"}, RELEVANT, reuse="item", max_items=2
            )
            assert set(plan.hits) == {"x", "y"} and [list(c.slots.values()) for c in plan.calls] == [["z"]]
            await client.send_packed(plan)
            assert [list(b["state"].values()) for b in fake.bodies[2:]] == [["four"]]
            wider = client.plan_packed({"x": "three"}, RELEVANT, reuse="item", max_items=8)
            assert not wider.hits and wider.tokens > 0 and wider.cost > 0  # another width is another read

    run(exercise())
    store.close()


def test_several_questions_per_item_and_a_shared_context_travel_in_one_call():
    fake = Fake(answer=lambda qid: {"noul": 0.9 if qid.endswith(".fraud") else 0.1})
    questions = {
        "fraud": Noul("Record {slot} alleges fraud"),
        "late": Noul("Record {slot} mentions a late fee"),
    }

    async def exercise():
        async with fake.client() as client:
            answers = await client.ask_packed(
                {"a": "x", "b": "y"}, questions, context="complaints about banks", max_items=8
            )
            body = fake.bodies[0]
            assert body["state"] == {"context": "complaints about banks", "items": {"p0": "x", "p1": "y"}}
            assert list(body["questions"]) == ["p0.fraud", "p0.late", "p1.fraud", "p1.late"]
            assert answers["b"] == {"fraud": {"noul": 0.9}, "late": {"noul": 0.1}}
            with pytest.raises(ValueError, match="name their slot"):
                client.plan_packed({"a": "x"}, {"q": Noul("It fits")})

    run(exercise())


def test_a_packed_failure_belongs_to_its_items_and_the_rest_are_still_answered(tmp_path):
    calls = []

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        if "bad" in body["state"].values():
            return httpx.Response(400, json={"error": "cannot read that"})
        answers = {qid: {"noul": 0.5} for qid in body["questions"]}
        return httpx.Response(200, json={"answers": answers, "usage": {"cost": 0.001}})

    limited = Backend("typesafe", "https://fixture.invalid/v1", "m", key="k", max_read_tokens=400)

    async def exercise():
        async with Client(limited, transport=httpx.MockTransport(respond)) as client:
            items = {"a": "ok", "b": "bad", "c": "fine", "huge": "y" * 2000}
            answers = await client.ask_packed(items, RELEVANT, max_items=1)
            assert set(answers) == {"a", "c"}
            assert set(answers.errors) == {"b", "huge"} and "alone is too large" in str(
                answers.errors["huge"]
            )
            client.budget = Budget(0)
            refused = await client.ask_packed({"d": "new"}, RELEVANT)
            assert isinstance(refused.errors["d"], JevBudgetExceeded)

    run(exercise())
    assert len(calls) == 3


def test_one_requested_model_answered_by_several_is_flagged():
    from jevkit_runtime import Meter

    meter = Meter(provider="typesafe", requested_model="jev-1.13.0")
    for resolved in ("jev-1.13.0", "jev-1.13.0", None):
        meter.note_answer(
            {"provider": "typesafe", "requested_model": "jev-1.13.0", "resolved_model": resolved}
        )
    meter.note_answer({"provider": "gliner", "requested_model": "g", "resolved_model": "g"})
    assert meter.mixed_models == {}
    meter.note_answer(
        {"provider": "typesafe", "requested_model": "jev-1.13.0", "resolved_model": "jev-1.14.0"}
    )
    assert meter.mixed_models == {"typesafe/jev-1.13.0": ["jev-1.13.0", "jev-1.14.0"]}


def test_a_packed_plan_needs_a_width_where_the_provider_publishes_no_limits():
    with pytest.raises(ValueError, match="publishes no request limits"):
        Client(BACKEND).plan_packed({"a": "x"}, RELEVANT)


def test_packed_calls_go_out_no_more_at_once_than_the_client_s_concurrency():
    in_air = peak = 0

    async def respond(request):
        nonlocal in_air, peak
        in_air += 1
        peak = max(peak, in_air)
        await asyncio.sleep(0.01)
        in_air -= 1
        body = json.loads(request.content)
        return httpx.Response(200, json={"answers": {q: {"noul": 0.5} for q in body["questions"]}})

    async def exercise():
        async with Client(BACKEND, concurrency=3, transport=httpx.MockTransport(respond)) as client:
            items = {f"i{n}": f"text {n}" for n in range(30)}
            answers = await client.ask_packed(items, RELEVANT, max_items=1)
            assert len(answers) == 30 and client.meter.calls == 30

    run(exercise())
    assert peak <= 3


def test_a_priority_caller_does_not_wait_behind_a_background_request_and_twins_are_metered():
    calls = []

    async def respond(request):
        calls.append(request.content)
        if len(calls) == 1:
            await asyncio.sleep(5)  # the background request is slow
        body = json.loads(request.content)
        return httpx.Response(200, json={"answers": {q: {"noul": 0.5} for q in body["questions"]}})

    async def exercise():
        async with Client(BACKEND, transport=httpx.MockTransport(respond)) as client:
            background = asyncio.create_task(client.ask("row", QUESTIONS))
            await asyncio.sleep(0.01)
            urgent = await asyncio.wait_for(client.ask("row", QUESTIONS, priority=True), 1)
            assert urgent["q"] == {"noul": 0.5} and client.meter.hedges == 1
            background.cancel()
            await asyncio.gather(background, return_exceptions=True)
            before = sum(p["count"] for p in client.meter.answer_provenance)
            twins = await client.ask_packed({"a": "same", "b": "same"}, RELEVANT, reuse="item", max_items=2)
            assert twins["a"] == twins["b"]
            assert sum(p["count"] for p in client.meter.answer_provenance) - before == 2

    run(exercise())


def test_a_hedge_the_budget_has_no_room_for_is_skipped_without_counting_a_refusal():
    async def respond(request):
        await asyncio.sleep(0.05)
        return httpx.Response(200, json={"answers": {"q": {"noul": 0.9}}, "usage": {"cost": 0.0}})

    async def exercise():
        one = Client(BACKEND).plan("s", {"q": QUESTIONS["q"]}).cost * 1.5
        async with Client(
            BACKEND, budget=Budget(one * 1.2), transport=httpx.MockTransport(respond)
        ) as client:
            await client.ask("s", {"q": QUESTIONS["q"]}, hedge_after=0.01)
            assert client.meter.hedges == 0 and not client.budget.exhausted

    run(exercise())


def test_under_a_budget_an_outage_does_not_send_requests_one_at_a_time():
    in_air = peak = 0

    async def respond(request):
        nonlocal in_air, peak
        in_air += 1
        peak = max(peak, in_air)
        await asyncio.sleep(0.02)
        in_air -= 1
        return httpx.Response(500, json={"error": "down"})

    async def exercise():
        budget = Budget(1.0)
        async with Client(
            BACKEND, attempts=1, budget=budget, concurrency=8, transport=httpx.MockTransport(respond)
        ) as client:
            results = await asyncio.gather(
                *(client.ask(f"text {i}", QUESTIONS) for i in range(8)), return_exceptions=True
            )
        assert all(isinstance(r, JevError) for r in results)
        assert budget.held == 0 and not budget.rates

    run(exercise())
    assert peak > 1  # the first failure frees the rest to go together
