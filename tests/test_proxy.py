"""Claude Code's API calls: keys, choosing and switching accounts, and what comes back."""

import asyncio
import time

import aiohttp
import pytest

from hotpocket import pool, proxy, store
from hotpocket.usage import UNIFIED as U

from conftest import block, call, dev, status, toks, use_accounts


async def test_keyless_requests_never_reach_the_api(gw, caplog):
    assert (await gw.head("/api/hello")).status == 200  # Claude Code's connectivity check
    assert (await gw.get("/favicon.ico")).status == 403
    assert "favicon" not in caplog.text  # browser probes leave no log line
    assert gw.seen == []


async def test_missing_or_wrong_key_is_403_never_401(gw):
    # Claude Code retries a 401 for minutes before giving up.
    resp, body = await call(gw, headers={})
    assert resp.status == 403 and b"developer key" in body
    assert (await call(gw, headers=dev("hp-wrong")))[0].status == 403


async def test_limited_account_is_skipped_then_remembered(gw):
    resp, body = await call(gw)
    assert resp.status == 200 and body.count(b"event: ") == 3
    await call(gw)
    assert toks(gw) == ["LIMITED", "GOOD", "GOOD"]


async def test_a_session_moves_only_when_another_account_serves_it(gw):
    use_accounts("GOOD", "THROTTLE")
    await call(gw)  # s1 is served by good
    block(gw, "GOOD", "limit", time.time() + 60)
    assert (await call(gw))[0].status == 429  # throttle refuses it, so nothing served it
    assert gw.pool.sessions["s1"][0] == "good"  # and its prompt cache is still on good


async def test_responses_stream_through_as_they_arrive(gw):
    use_accounts("SLOW")
    started = time.monotonic()
    resp = await gw.post("/v1/messages", headers=gw.dev, data=b"{}")
    await resp.content.readany()
    first = time.monotonic() - started
    await resp.read()
    assert first < 0.25 and time.monotonic() - started > 0.3


async def test_headers_going_up_and_coming_back(gw):
    resp, _ = await call(gw)
    # One account's usage would make Claude Code warn while the pool still has room.
    assert not any(k.lower().startswith(U) for k in resp.headers)
    assert gw.seen[-1]["path"] == "/v1/messages?beta=true"  # the query string goes along
    sent = gw.seen[-1]["headers"]
    assert sent["authorization"] == "Bearer sk-ant-oat01-GOOD"
    assert sent["anthropic-beta"] == "claude-code-20250219,oauth-2025-04-20"
    assert not {"x-api-key", "x-hotpocket-key", "tailscale-user-login", "x-forwarded-for"} & {k.lower() for k in sent}


async def test_key_in_its_own_header_keeps_the_developers_claude_login_out(gw):
    # Claude Code still logged in to claude.ai sends its own token as the bearer and the key alongside.
    key = gw.dev["authorization"].removeprefix("Bearer ")
    headers = dict(gw.dev, authorization="Bearer sk-ant-oat01-ALICES-OWN-LOGIN", **{"x-hotpocket-key": key})
    assert (await call(gw, headers))[0].status == 200
    sent = gw.seen[-1]["headers"]
    assert sent["authorization"] == "Bearer sk-ant-oat01-GOOD" and "x-hotpocket-key" not in sent
    assert "ALICES-OWN-LOGIN" not in str(dict(sent))  # the developer's own token never reaches upstream
    assert (await call(gw, dict(headers, **{"x-hotpocket-key": "hp-wrong"})))[0].status == 403


async def test_chunked_request_body(gw):
    async def body():
        yield b'{"model":'
        yield b' "chunked"}'
    assert (await call(gw, data=body()))[0].status == 200
    assert gw.seen[-1]["body"] == b'{"model": "chunked"}'


async def test_absolute_form_target_goes_to_the_api_not_its_host(gw):
    # "http://evil.example/..." glued onto the upstream URL would send a token elsewhere.
    reader, writer = await asyncio.open_connection(gw.host, gw.port)
    writer.write(f"POST http://evil.example/v1/messages HTTP/1.1\r\nHost: x\r\n"
                 f"authorization: {gw.dev['authorization']}\r\ncontent-length: 2\r\n\r\n{{}}".encode())
    status_line = await reader.readline()
    writer.close()
    assert b" 200 " in status_line and gw.seen[-1]["path"] == "/v1/messages"


async def test_truncated_upstream_stream_reaches_the_developer_as_an_error(gw, caplog):
    use_accounts("TRUNC")
    resp = await gw.post("/v1/messages", headers=gw.dev, data=b"{}")
    with pytest.raises(aiohttp.ClientPayloadError):
        await resp.read()
    assert "stream ended early" in caplog.text


# --------------------------------------------------------------------------- accounts that turn a request down

async def test_all_accounts_limited_looks_like_a_usage_limit(gw):
    use_accounts("LIMITED")
    resp, _ = await call(gw)
    assert resp.status == 429 and resp.headers[U + "status"] == "rejected"
    assert int(resp.headers[U + "reset"]) > time.time() + 7000
    # With several, Claude Code hears about the one back first: when, and which of its limits it hit.
    use_accounts("A", "B")
    block(gw, "A", "limit", time.time() + 5 * 86400, "seven_day")
    block(gw, "B", "limit", time.time() + 7200, "five_hour")
    h = (await call(gw))[0].headers
    assert h[U + "representative-claim"] == "five_hour" and int(h[U + "reset"]) < time.time() + 7300


async def test_rejected_and_throttled_accounts_are_skipped(gw):
    use_accounts("BAD", "THROTTLE", "GOOD")
    assert (await call(gw))[0].status == 200 and toks(gw) == ["BAD", "THROTTLE", "GOOD"]
    acc = (await status(gw))["accounts"]
    assert acc["bad"]["blocked_kind"] == "auth" and "blocked_kind" not in acc["throttle"]  # a plain 429 blocks no one


@pytest.mark.parametrize("suffixes", [["THROTTLE"], ["THROTTLE", "SLOWDOWN"]])
async def test_a_429_from_every_account_comes_back_as_is_and_blocks_no_one(gw, caplog, suffixes):
    # Such a 429 can be about the request itself, so one request mustn't lock everyone out.
    use_accounts(*suffixes)
    resp, body = await call(gw)
    last = suffixes[-1]
    assert resp.status == 429 and f"{last} says no".encode() in body and U + "status" not in resp.headers
    assert resp.headers.get("retry-after") == ("2" if last == "SLOWDOWN" else None)  # Anthropic's, if any
    assert resp.headers.get("x-should-retry") == ("false" if last == "SLOWDOWN" else None)
    assert resp.content_type == "application/json"
    assert not any("blocked_kind" in a for a in (await status(gw))["accounts"].values())
    assert f"(429: {last} says no)" in caplog.text


async def test_a_429_that_isnt_json_comes_back_as_an_api_error(gw, caplog):
    use_accounts("GARBLED")
    resp, _ = await call(gw)
    assert resp.status == 429 and (await resp.json())["error"]["type"] == "rate_limit_error"
    assert "(429: <html>slow down</html>)" in caplog.text


async def test_an_organization_without_oauth_is_blocked_so_credits_take_over_when_the_rest_are_limited(gw):
    # It refuses every request: left unblocked, it kept counting as a seat that's up, so its 403 went back to
    # the developer instead of the request going to credits (2026-11-17).
    use_accounts("NOOAUTH", "LIMITED")
    store.save_account("credits", "sk-ant-api03-CREDITS")
    assert (await call(gw))[0].status == 200 and toks(gw) == ["NOOAUTH", "LIMITED", "CREDITS"]
    assert (await status(gw))["accounts"]["nooauth"]["blocked_kind"] == "auth"


async def test_a_revoked_token_is_blocked_and_any_other_403_tries_the_next_account(gw):
    # Anthropic answers a revoked token with a 403, which Claude Code would take for its own login revoked.
    use_accounts("REVOKED", "NOMODEL", "GOOD")
    assert (await call(gw))[0].status == 200 and toks(gw) == ["REVOKED", "NOMODEL", "GOOD"]
    acc = (await status(gw))["accounts"]
    assert acc["revoked"]["blocked_kind"] == "auth" and "blocked_kind" not in acc["nomodel"]  # that 403 was about the request
    use_accounts("NOMODEL")
    resp, body = await call(gw)
    assert resp.status == 403 and b"NOMODEL says no" in body  # no account takes it: Anthropic's own answer


async def test_rejected_tokens_get_a_try_only_when_nothing_else_is_left(gw):
    use_accounts("BAD", "GOOD")
    block(gw, "BAD", "auth")
    gw.pool.accounts["bad"]["blocked_until"] = 0  # however long ago that was
    await call(gw)
    assert toks(gw) == ["GOOD"]
    # So if Anthropic rejected every token at once, the first request after it recovers brings the pool back.
    use_accounts("GOOD")
    block(gw, "GOOD", "auth")
    assert (await call(gw))[0].status == 200
    assert "blocked_kind" not in (await status(gw))["accounts"]["good"]
    # Tokens that stay rejected cost each request one try, the longest-rejected first, not one per token.
    use_accounts("BAD", "REVOKED")
    for tok in ("BAD", "REVOKED"):
        block(gw, tok, "auth")
    for expected in ("BAD", "REVOKED", "BAD"):
        seen = len(gw.seen)
        assert (await call(gw))[0].status == 403 and toks(gw, seen) == [expected]


async def test_rejected_token_is_403_and_its_replacement_used_at_once(gw):
    use_accounts("BAD")
    resp, body = await call(gw)
    assert resp.status == 403 and b"rejected" in body
    store.save_account("bad", "sk-ant-oat01-FIXED")  # same label, new token: a block belongs to the token
    assert (await call(gw))[0].status == 200 and toks(gw)[-1] == "FIXED"


# --------------------------------------------------------------------------- an API key's credits

async def test_an_api_key_is_used_only_when_every_seat_is_out(gw):
    store.save_account("credits", "sk-ant-usr01-CREDITS")  # a personal key (others are sk-ant-api...)
    await call(gw)
    assert toks(gw) == ["LIMITED", "GOOD"]  # seats first
    block(gw, "GOOD", "limit", time.time() + 60)
    oauth = {**dev(store.new_key("bob")), "anthropic-beta": "claude-code-20250219,oauth-2025-04-20"}  # on claude.ai
    assert (await call(gw, oauth))[0].status == 200 and toks(gw)[-1] == "CREDITS"
    sent = gw.seen[-1]["headers"]
    assert sent["authorization"] == "Bearer sk-ant-usr01-CREDITS"
    assert sent["anthropic-beta"] == "claude-code-20250219"  # an API key needs no OAuth beta
    assert (await status(gw))["accounts"]["credits"]["month_cost"] > 0
    gw.pool.accounts["good"]["blocked_until"] = 0  # the seat is back
    await call(gw)
    assert toks(gw)[-1] == "GOOD"  # and the session with it


async def test_a_seat_that_only_throttles_keeps_the_request_off_the_credits(gw):
    use_accounts("THROTTLE")
    store.save_account("credits", "sk-ant-api03-CREDITS")
    assert (await call(gw))[0].status == 429 and toks(gw) == ["THROTTLE"]


# Out of credits (the spend cap's 429, a 402, or a 400 saying so), the key is blocked, and every account being out looks
# like a usage limit; any other 400 is about the request, and comes back as is.
@pytest.mark.parametrize("suffix, code, kind", [("SPENT", 429, "credit"), ("BROKE", 429, "credit"), ("LOWBAL", 429, "credit"),
                                                ("CAPPED", 429, "credit"), ("INVALID", 400, None)])
async def test_an_api_key_out_of_credits_is_blocked(gw, suffix, code, kind):
    use_accounts("LIMITED")
    store.save_account("credits", f"sk-ant-api03-{suffix}")
    assert (await call(gw))[0].status == code and toks(gw) == ["LIMITED", suffix]
    assert (await status(gw))["accounts"]["credits"].get("blocked_kind") == kind


async def test_only_empty_api_keys_left_is_a_403_without_a_made_up_time(gw):
    store.write("DELETE FROM accounts")
    store.save_account("credits", "sk-ant-api03-LOWBAL")
    resp, body = await call(gw)
    assert resp.status == 403 and b"out of API credits" in body and "retry-after" not in resp.headers


async def test_an_api_key_out_of_credits_is_tried_again_now_and_then_when_needed(gw):
    use_accounts("LIMITED", "GOOD")
    store.save_account("credits", "sk-ant-api03-CREDITS")  # it answers: more credits came
    block(gw, "LIMITED", "limit", time.time() + 7200)
    gw.pool.block("credits", "sk-ant-api03-CREDITS", "credit")
    gw.pool.accounts["credits"]["checked_at"] -= pool.RECHECK
    await call(gw)
    assert toks(gw) == ["GOOD"]  # not needed
    block(gw, "GOOD", "limit", time.time() + 7200)
    resp = await gw.post("/v1/messages/count_tokens", headers=gw.dev, data=b"{}")  # free, so it says nothing of credits
    assert resp.status == 429 and toks(gw) == ["GOOD"]
    assert (await call(gw))[0].status == 200 and toks(gw) == ["GOOD", "CREDITS"]
    assert "blocked_kind" not in (await status(gw))["accounts"]["credits"]


async def test_an_api_key_still_out_of_credits_is_tried_once_per_interval(gw, caplog):
    use_accounts("LIMITED")
    block(gw, "LIMITED", "limit", time.time() + 7200)
    store.save_account("credits", "sk-ant-api03-LOWBAL")
    await call(gw)
    await call(gw)
    assert toks(gw) == ["LOWBAL"]  # just heard it's out
    gw.pool.accounts["credits"]["checked_at"] -= pool.RECHECK
    assert (await call(gw))[0].status == (await call(gw))[0].status == 429 and toks(gw) == ["LOWBAL", "LOWBAL"]
    assert caplog.text.count("out of API credits") == 1


async def test_an_api_key_with_credits_again_is_back_once_its_reply_starts(gw):
    use_accounts("LIMITED")
    block(gw, "LIMITED", "limit", time.time() + 7200)
    store.save_account("credits", "sk-ant-api03-SLOW")
    gw.pool.block("credits", "sk-ant-api03-SLOW", "credit")
    gw.pool.accounts["credits"]["checked_at"] -= pool.RECHECK
    trying = asyncio.create_task(call(gw))
    async with asyncio.timeout(5):
        while gw.pool.accounts["credits"]["blocked_kind"]:
            await asyncio.sleep(0.01)
    assert not trying.done()  # still streaming, and others can use the key already
    assert (await call(gw))[0].status == (await trying)[0].status == 200


@pytest.mark.parametrize("kind", ["credit", "auth"])
def test_a_reply_to_a_request_sent_before_a_block_doesnt_end_it(gw, kind):
    use_accounts("GOOD")
    sent = time.time() - 1
    block(gw, "GOOD", kind)
    gw.pool.answered("good", sent)
    gw.pool.served("good", "s1", "alice", None, {})  # its reply finishes too
    assert gw.pool.accounts["good"]["blocked_kind"] == kind
    gw.pool.answered("good", time.time())
    assert gw.pool.accounts["good"]["blocked_kind"] is None


async def test_a_rejected_seat_gets_a_try_before_credits(gw):
    # So if Anthropic rejects every seat's token for a while, credits fill in, and the seats are back once it recovers.
    use_accounts("BAD")
    store.save_account("credits", "sk-ant-api03-CREDITS")
    for _ in range(2):
        seen = len(gw.seen)
        assert (await call(gw))[0].status == 200 and toks(gw, seen) == ["BAD", "CREDITS"]
    use_accounts("GOOD")
    store.save_account("credits", "sk-ant-api03-CREDITS")
    block(gw, "GOOD", "auth")
    seen = len(gw.seen)
    assert (await call(gw))[0].status == 200 and toks(gw, seen) == ["GOOD"]


@pytest.mark.parametrize("failures, status", [(1, 200), (proxy.CONNECT_TRIES, 502)])
async def test_a_connection_that_cant_be_made_is_made_again(gw, monkeypatch, caplog, failures, status):
    real, fails = aiohttp.ClientSession.request, [aiohttp.ConnectionTimeoutError("Connection timeout")] * failures
    def request(self, method, url, **kw):  # the connection to the API hangs, this many times
        if str(url).startswith(proxy.UPSTREAM) and fails:
            raise fails.pop()
        return real(self, method, url, **kw)
    monkeypatch.setattr(aiohttp.ClientSession, "request", request)
    assert (await call(gw))[0].status == status
    assert caplog.text.count("couldn't connect") == min(failures, proxy.CONNECT_TRIES - 1)


async def test_a_seat_at_its_limit_is_checked_now_and_then_in_case_it_was_reset(gw, caplog):
    use_accounts("RESET", "SPARE")  # both answer: RESET's limit was reset early
    block(gw, "RESET", "limit", time.time() + 7200)
    assert (await call(gw))[0].status == 200 and toks(gw) == ["SPARE"]  # just heard it's limited: not checked yet
    gw.pool.accounts["reset"]["checked_at"] -= pool.RECHECK
    n = len(gw.seen)  # counting tokens is answered even at the limit, so it can't check one
    assert (await gw.post("/v1/messages/count_tokens", headers=gw.dev, data=b"{}")).status == 200 and toks(gw, n) == ["SPARE"]
    n = len(gw.seen)
    assert (await call(gw))[0].status == 200 and toks(gw, n) == ["RESET"]  # a check goes first, session or not
    assert "blocked_kind" not in (await status(gw))["accounts"]["reset"]  # back in use
    assert "account reset: its usage limit was reset; back in use" in caplog.text


def test_a_limit_heard_again_isnt_logged_again(gw, caplog):
    use_accounts("LIMITED")
    until = time.time() + 7200
    for _ in range(3):  # say, a check that finds it still at its limit, or requests alongside each other
        block(gw, "LIMITED", "limit", until)
    assert caplog.text.count("account limited: usage limit reached") == 1


async def test_a_seat_still_at_its_limit_is_blocked_again_and_checked_one_at_a_time(gw):
    use_accounts("LIMITED", "RESET", "SPARE")
    block(gw, "LIMITED", "limit", time.time() + 7200)
    block(gw, "RESET", "limit", time.time() + 7200)
    store.save_account("credits", "sk-ant-api03-CREDITS")
    gw.pool.block("credits", "sk-ant-api03-CREDITS", "credit")
    for label, at in (("limited", -1), ("reset", 0), ("credits", -2)):  # all long due, the API key longest
        gw.pool.accounts[label]["checked_at"] = at
    assert (await call(gw))[0].status == 200 and toks(gw) == ["LIMITED", "SPARE"]  # one check per request
    acc = (await status(gw))["accounts"]
    assert acc["limited"]["blocked_kind"] == acc["reset"]["blocked_kind"] == "limit"  # blocked again; RESET not tried
    n = len(gw.seen)
    assert (await call(gw))[0].status == 200 and toks(gw, n) == ["RESET"]
    n = len(gw.seen)
    await call(gw, {**gw.dev, "x-claude-code-session-id": "s3"})
    assert toks(gw, n) == ["RESET"]  # LIMITED isn't checked again before RECHECK; credits aren't while a seat is up


def test_a_reply_to_a_request_sent_before_the_limit_doesnt_end_it(gw):
    use_accounts("LIMITED")
    sent = time.time() - 1  # a reply that was slow to start, to a request sent just before another hit the limit
    block(gw, "LIMITED", "limit", time.time() + 7200)
    gw.pool.observe("limited", {U + "status": "allowed"}, sent)
    assert gw.pool.accounts["limited"]["blocked_kind"] == "limit"


def test_a_check_slow_to_answer_ends_the_block_though_another_went_out_since(gw):
    use_accounts("GOOD")
    block(gw, "GOOD", "limit", time.time() + 7200)
    a, accounts, sent = gw.pool.accounts["good"], store.load_accounts(), time.time()
    for _ in range(2):  # the second goes out before the first's reply starts
        a["checked_at"] -= pool.LAST_RECHECK
        assert gw.pool.choose(accounts, "s1", [], check=True) == "good"
    gw.pool.observe("good", {U + "status": "allowed"}, sent)
    assert a["blocked_kind"] is None
    block(gw, "GOOD", "auth")
    sent = time.time()
    a["checked_at"] = sent + 1
    gw.pool.answered("good", sent)
    assert a["blocked_kind"] is None


FABLE, OPUS = b'{"model": "fable"}', b'{"model": "opus"}'


async def test_a_models_own_limit_blocks_an_account_for_that_model_only(gw, caplog):
    use_accounts("FABLEOUT", "GOOD")
    assert (await call(gw, data=FABLE))[0].status == 200 and toks(gw) == ["FABLEOUT", "GOOD"]
    n, other = len(gw.seen), {**gw.dev, "x-claude-code-session-id": "s2"}
    await call(gw, other, OPUS)
    await call(gw, other, FABLE)
    assert toks(gw, n) == ["FABLEOUT", "GOOD"]  # opus still goes there (it has the most room); fable's limit is remembered
    row = (await status(gw))["accounts"]["fableout"]
    assert "blocked_kind" not in row and row["blocked_models"] == {}  # its use says so
    assert row["seven_day_overage_included"] == 1.01 and row["seven_day_overage_included_reset"] > time.time() + 7000
    assert row["windows"] == ["five_hour", "seven_day"] and set(row["weight"]) == {"five_hour", "seven_day"}  # not in the totals
    assert "usage limit reached for fable (seven_day_overage_included); back in" in caplog.text
    assert "was reset" not in caplog.text  # opus working there says nothing about fable's limit


async def test_every_account_at_a_models_limit_says_so_while_other_models_go_on(gw):
    use_accounts("FABLEOUT")
    resp, body = await call(gw, data=FABLE)
    assert resp.status == 429 and b"usage limit for fable" in body
    assert resp.headers[U + "representative-claim"] == "seven_day_overage_included"  # Claude Code names the limit
    assert (await call(gw, data=OPUS))[0].status == 200


async def test_every_seat_at_a_limit_is_checked_before_a_request_is_refused(gw, monkeypatch):
    use_accounts("FABLEOUT", "WEEKOUT")
    for _ in range(2):  # they're found out, and not checked again right away
        assert (await call(gw, data=FABLE))[0].status == 429 and toks(gw) == ["FABLEOUT", "WEEKOUT"]
    store.save_account("good", "sk-ant-oat01-GOOD")  # just reset, but the last to be checked
    block(gw, "GOOD", "limit", time.time() + 7200, "seven_day_overage_included", "fable")
    monkeypatch.setattr(pool, "LAST_RECHECK", 0)
    assert (await call(gw, data=FABLE))[0].status == 200 and toks(gw)[2:] == ["FABLEOUT", "WEEKOUT", "GOOD"]


async def test_seats_at_their_limit_arent_all_checked_while_credits_work(gw, monkeypatch):
    use_accounts("LIMITED")
    block(gw, "LIMITED", "limit", time.time() + 7200)
    store.save_account("credits", "sk-ant-api03-CREDITS")
    monkeypatch.setattr(pool, "LAST_RECHECK", 0)
    assert (await call(gw))[0].status == 200 and toks(gw) == ["CREDITS"]


async def test_a_model_at_its_limit_on_every_seat_is_refused_rather_than_paid_from_credits(gw):
    use_accounts("FABLEOUT", "WEEKOUT")  # one still works for other models
    store.save_account("credits", "sk-ant-api03-CREDITS")
    for _ in range(2):  # found out, then remembered
        resp, body = await call(gw, data=FABLE)
        assert resp.status == 429 and b"all 2 team accounts are at their usage limit for fable" in body
        assert int(resp.headers["retry-after"]) > 7000
    assert "CREDITS" not in toks(gw)
    assert (await call(gw, data=OPUS))[0].status == 200 and toks(gw)[-1] == "FABLEOUT"
    block(gw, "FABLEOUT", "limit", time.time() + 7200, "seven_day")  # now nothing works on any seat
    assert (await call(gw, data=FABLE))[0].status == 200 and toks(gw)[-1] == "CREDITS"


@pytest.mark.parametrize("suffix", ["FABLEOUT", "THROTTLE"])
async def test_a_rejected_token_thats_accepted_again_keeps_the_request_off_the_credits(gw, suffix):
    use_accounts(suffix)  # its retry gets a 429, so the token works, and so does the seat for other models
    store.save_account("credits", "sk-ant-api03-CREDITS")
    block(gw, suffix, "auth")
    assert (await call(gw, data=FABLE))[0].status == 429 and toks(gw) == [suffix]
    assert "blocked_kind" not in (await status(gw))["accounts"][suffix.lower()]


async def test_a_seat_at_its_own_limit_and_the_models_leaves_the_request_to_credits(gw):
    use_accounts("BOTHOUT")  # the refusal names the model's limit, but nothing works there
    store.save_account("credits", "sk-ant-api03-CREDITS")
    assert (await call(gw, data=FABLE))[0].status == 200 and toks(gw) == ["BOTHOUT", "CREDITS"]
    row = (await status(gw))["accounts"]["bothout"]
    assert row["blocked_kind"] == "limit" and row["blocked_until"] < time.time() + 3700  # its own reset, not fable's


async def test_a_models_limit_is_checked_by_requests_for_that_model(gw, caplog):
    use_accounts("GOOD", "SPARE")  # GOOD answers: its limit for fable was reset early
    block(gw, "GOOD", "limit", time.time() + 7200, "seven_day_overage_included", "fable")
    gw.pool.accounts["good"]["models"]["fable"]["checked_at"] -= pool.RECHECK
    assert list((await status(gw))["accounts"]["good"]["blocked_models"]) == ["fable"]  # its use hasn't been heard yet
    await call(gw, data=FABLE)
    assert toks(gw) == ["GOOD"] and "account good: its usage limit for fable was reset; back in use" in caplog.text
    assert (await status(gw))["accounts"]["good"]["blocked_models"] == {}


async def test_a_model_still_blocked_shows_once_another_ones_reply_says_their_limit_has_room(gw):
    use_accounts("GOOD")
    gw.pool.accounts["good"] = {"requests": 1}
    for model in ("fable", "fable-2"):  # they share the limit, but each has its own block
        block(gw, "GOOD", "limit", time.time() + 7200, "seven_day_overage_included", model)
    gw.pool.observe("good", {U + "status": "allowed", U + "7d_oi-utilization": "0.05"}, time.time(), "fable")
    assert list((await status(gw))["accounts"]["good"]["blocked_models"]) == ["fable-2"]


async def test_a_check_turned_down_for_the_models_limit_ends_the_accounts_block(gw):
    use_accounts("FABLEOUT", "GOOD")  # FABLEOUT's own limit was reset early; fable's wasn't
    block(gw, "FABLEOUT", "limit", time.time() + 9999, "seven_day")
    gw.pool.accounts["fableout"]["checked_at"] -= pool.RECHECK
    await call(gw, data=FABLE)
    await call(gw, {**gw.dev, "x-claude-code-session-id": "s2"}, OPUS)
    assert toks(gw) == ["FABLEOUT", "GOOD", "FABLEOUT"]  # else fable's checks would keep opus off it
    row = (await status(gw))["accounts"]["fableout"]
    assert "blocked_kind" not in row


def test_a_models_limit_doesnt_end_the_accounts_block_while_its_own_window_is_rejected(gw):
    use_accounts("GOOD")
    block(gw, "GOOD", "limit", time.time() + 7200, "five_hour")
    gw.pool.observe("good", {U + "status": "rejected", U + "representative-claim": "seven_day_overage_included",
                             U + "5h-status": "rejected"}, time.time(), "fable")
    assert gw.pool.accounts["good"]["blocked_kind"] == "limit"


@pytest.mark.parametrize("body", [b"", b"\xff\xfe", b"[]", b"null", b'{"model": 3}', b'{"a": ' + b"[" * 200_000])
def test_a_body_without_a_readable_model_has_none(body):
    assert proxy.model_of(body) is None


@pytest.mark.parametrize("suffix", ["LIMITED", "WEEKOUT"])  # a limit without a name, and the account's weekly one
async def test_an_accounts_own_limit_still_blocks_every_model(gw, suffix):
    use_accounts(suffix, "GOOD")
    await call(gw, data=FABLE)
    await call(gw, {**gw.dev, "x-claude-code-session-id": "s2"}, OPUS)
    assert toks(gw) == [suffix, "GOOD", "GOOD"]


def test_an_account_at_two_limits_is_back_after_the_later_one(gw):
    use_accounts("GOOD")
    now = time.time()
    block(gw, "GOOD", "limit", now + 7200, "five_hour")
    block(gw, "GOOD", "limit", now + 9999, "seven_day_overage_included", "fable")
    accounts = store.load_accounts()
    assert gw.pool.first_back(accounts, "fable") == (now + 9999, "seven_day_overage_included")
    assert gw.pool.first_back(accounts, "opus") == (now + 7200, "five_hour")
