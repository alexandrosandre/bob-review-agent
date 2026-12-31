"""Streamed calls to an Azure AI Foundry model through the Responses API, and what they cost."""
import datetime
import email.utils
import http.client
import json
import os
import random
import ssl
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

# TODO: list your own deployments here, at the prices Azure shows today (prices.azure.com); these
# are examples and go out of date. The cost in the summary comment comes from them, and a model
# without a price is refused before any call (review.py).
# List prices in USD per million tokens: uncached input, cached input, output. Uncached input is
# charged as a cache write, the dearer of the two input rates, so a reported cost is an upper
# bound.
PRICES = {
    "gpt-6.1-terra": (1.25, 0.05, 5.00),
    "gpt-6.2-sol": (2.50, 0.10, 10.00),
}
# A call of more than this many input tokens is billed as long context, the whole call: twice the
# input prices and one and a half times the output price (Azure uses OpenAI's threshold per model).
LONG_CONTEXT_TOKENS = 272_000
LONG_CONTEXT_INPUT, LONG_CONTEXT_OUTPUT = 2.0, 1.5
# A request may ask for Azure's Flex tier (`service_tier`), which serves the same model at half the
# standard price on every meter when it has room, and refuses the request when it has none. TODO:
# check which of your models Azure offers it on; not all have it. The two tiers keep prompt caches
# apart: a call that changes tier pays for its whole prompt again.
FLEX = "flex"
FLEX_PRICE_SHARE = 0.5
NO_FLEX_ROOM = "no_capacity"
RETRIED_STATUSES = {408, 409, 429, 500, 502, 503, 504}
TRANSIENT_ERRORS = ("server_error", "rate_limit", "overloaded")
# What a connection cut in the middle of a streamed response raises, besides a plain timeout: a
# chunked body that ends early, a dropped TLS session, a `data:` line cut in half.
STREAM_FAILURES = (ConnectionError, TimeoutError, urllib.error.URLError, http.client.HTTPException,
                   ssl.SSLError, json.JSONDecodeError)
MAX_ATTEMPTS = 8
# A connection that carries nothing for this long has stalled: a healthy stream goes quiet for
# seconds, high effort included. It also bounds how far a call that stalls can run past a deadline.
QUIET_SECONDS = 120
# A wait Azure names beyond this is longer than a review lasts: the call gives up, since a retry
# sent sooner is refused again.
LONGEST_NAMED_WAIT = 900


class ModelError(RuntimeError):
    """The model call failed in a way a retry does not fix. `usage` is what Azure says the failed
    call used, when it says, and `tier` the serving tier it ran on: a response cut at its output
    limit is billed like any other."""

    usage = None
    tier = None


class Throttled(ConnectionError):
    """Azure said inside the stream that the deployment is over its rate limit: retried like a
    cut connection, and reported as a throttle when it is what the last attempt met."""


class NoFlexRoom(ModelError):
    """Azure answered inside the stream that it has no room for the request on the tier it asked
    for. It says so at once and names a wait; as a status it is a 429 with the same code."""


class NotAnswered(ModelError):
    """The deployment is over its rate limit or the caller is out of time: the last attempt the
    retries allow met the rate limit, Azure named a wait longer than a review lasts, or the
    deadline passed. It says nothing against the request, which the same deployment may answer
    later, and any other request sent now would meet the same. What the last attempt met decides:
    it is the newest word on the deployment, and a call judged wrongly either way costs little."""


@dataclass
class Usage:
    """Tokens and time spent by one or more model calls."""

    calls: int = 0
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    seconds: float = 0.0
    cost_usd: float = 0.0
    by_model: dict = field(default_factory=dict)
    # Requests that asked for the Flex tier, and those of them answered at the standard tier, at
    # its price, after Flex failed them.
    flex_requests: int = 0
    flex_fallbacks: int = 0

    def add(self, model, usage, seconds, tier=None):
        """Count one call. `tier` is the serving tier Azure says it answered on."""
        cached = usage.get("input_tokens_details", {}).get("cached_tokens", 0)
        uncached_price, cached_price, output_price = PRICES[model]
        long = usage["input_tokens"] > LONG_CONTEXT_TOKENS
        input_rate, output_rate = (LONG_CONTEXT_INPUT, LONG_CONTEXT_OUTPUT) if long else (1, 1)
        cost = (((usage["input_tokens"] - cached) * uncached_price + cached * cached_price)
                * input_rate + usage["output_tokens"] * output_price * output_rate) / 1e6
        if tier == FLEX:
            cost *= FLEX_PRICE_SHARE
        self.calls += 1
        self.input_tokens += usage["input_tokens"]
        self.cached_tokens += cached
        self.output_tokens += usage["output_tokens"]
        self.seconds += seconds
        self.cost_usd += cost
        self.by_model[model] = self.by_model.get(model, 0.0) + cost

    def merge(self, other):
        self.calls += other.calls
        self.input_tokens += other.input_tokens
        self.cached_tokens += other.cached_tokens
        self.output_tokens += other.output_tokens
        self.seconds += other.seconds
        self.cost_usd += other.cost_usd
        self.flex_requests += other.flex_requests
        self.flex_fallbacks += other.flex_fallbacks
        for model, cost in other.by_model.items():
            self.by_model[model] = self.by_model.get(model, 0.0) + cost

    def as_dict(self):
        return {
            "calls": self.calls, "input_tokens": self.input_tokens,
            "cached_tokens": self.cached_tokens, "output_tokens": self.output_tokens,
            "model_seconds": round(self.seconds, 1), "cost_usd": round(self.cost_usd, 4),
            "cost_by_model": {model: round(cost, 4) for model, cost in self.by_model.items()},
            "flex_requests": self.flex_requests, "flex_fallbacks": self.flex_fallbacks,
        }


def _read_stream(response, give_up_at=None):
    """Return the finished response object from a Responses API event stream, read no later than
    `give_up_at`."""
    for raw_line in response:
        if give_up_at is not None and time.monotonic() > give_up_at:
            raise NotAnswered("out of time: the response was still streaming")
        line = raw_line.decode("utf-8", "replace").strip()
        if not line.startswith("data:"):
            continue
        payload = line[5:].strip()
        if payload == "[DONE]":
            break
        event = json.loads(payload)
        kind = event.get("type")
        if kind == "response.completed":
            return event["response"]
        if kind in ("response.failed", "response.incomplete", "error"):
            detail = event.get("response", event)
            reason = detail.get("error") or detail.get("incomplete_details") or detail
            message = f"{kind}: {json.dumps(reason)[:500]}"
            if NO_FLEX_ROOM in message:
                raise NoFlexRoom(message)
            # Azure reports its own transient failures, and a deployment over its tokens-per-minute
            # cap, inside the stream; the same request then succeeds.
            transient = any(word in message for word in TRANSIENT_ERRORS)
            if kind != "response.incomplete" and transient:
                raise (Throttled if "rate_limit" in message else ConnectionError)(message)
            failure = ModelError(message)
            failure.usage, failure.tier = detail.get("usage"), detail.get("service_tier")
            raise failure
    raise ConnectionError("the stream ended before the response completed")


def _named_wait(headers):
    """Return the seconds Azure asks to wait before the retry, 0 when it names none it can be
    held to: it says so in milliseconds (`retry-after-ms`), or in `Retry-After` as seconds or
    as a date."""
    def number(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    milliseconds = number(headers.get("retry-after-ms"))
    seconds = number(headers.get("retry-after"))
    if milliseconds is not None:
        wait = milliseconds / 1000
    elif seconds is not None:
        wait = seconds
    else:
        try:
            when = email.utils.parsedate_to_datetime(headers.get("retry-after"))
            wait = (when - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
        except (TypeError, ValueError):  # no date either, or one without a time zone
            return 0
    return wait if wait >= 0 else 0  # a NaN compares false


def _error_body(error):
    try:
        return error.read().decode("utf-8", "replace")[:500]
    except STREAM_FAILURES:
        return "(the error's body could not be read)"


def _request(body):
    # AZURE_OPENAI_BASE_URL is the resource's address up to and including `/openai`.
    base_url = os.environ["AZURE_OPENAI_BASE_URL"].rstrip("/")
    return urllib.request.Request(
        base_url + "/v1/responses", data=json.dumps({**body, "stream": True}).encode(),
        headers={"api-key": os.environ["AZURE_API_KEY"], "Content-Type": "application/json"})


def create_response(body, usage, give_up_at=None):
    """Send one Responses API request and return the finished response.

    The call streams: a proxy on the way to Azure can close a connection that carries no bytes for a
    while, as happens in a long reasoning step. A throttled or failed
    call is sent again, waiting the time Azure names, unless that is longer than a review lasts:
    then the call fails at once. Nothing goes on past `give_up_at`, a
    time.monotonic() value: not a retry whose wait would end after it, nor a response still
    streaming, and a connection gone quiet is dropped within `QUIET_SECONDS`. The caller has no
    use for an answer that late.

    A request for the Flex tier asks for it once. Whatever that attempt fails of, the ones after
    it ask for the standard tier, and at once when Azure answered that Flex has no room: the wait
    it names for room would cost a review more than the half price saves.
    """
    request = _request(body)
    if body.get("service_tier") == FLEX:
        usage.flex_requests += 1
    for attempt in range(1, MAX_ATTEMPTS + 1):
        started = time.monotonic()
        quiet = QUIET_SECONDS if give_up_at is None else min(QUIET_SECONDS, give_up_at - started)
        if quiet <= 0:
            raise NotAnswered("out of time")
        on_flex = body.get("service_tier") == FLEX
        try:
            with urllib.request.urlopen(request, timeout=quiet) as response:
                finished = _read_stream(response, give_up_at)
            usage.add(body["model"], finished["usage"], time.monotonic() - started,
                      finished.get("service_tier"))
            return finished
        except NoFlexRoom:
            if not on_flex:  # nothing but a Flex request has another tier to go to
                raise
            wait, reason = 0, "no room on the Flex tier"
        except ModelError as error:
            # Azure's own account of a call it failed: counted when it is whole, never a reason
            # to lose the failure itself.
            if error.usage:
                try:
                    usage.add(body["model"], error.usage, time.monotonic() - started, error.tier)
                except (KeyError, TypeError, AttributeError):
                    pass
            raise
        except urllib.error.HTTPError as error:
            detail = _error_body(error)
            if on_flex and NO_FLEX_ROOM in detail:
                wait, reason = 0, "no room on the Flex tier"
            else:
                if error.code not in RETRIED_STATUSES:
                    raise ModelError(f"HTTP {error.code}: {detail}") from error
                if attempt == MAX_ATTEMPTS:
                    failure = NotAnswered if error.code == 429 else ModelError
                    raise failure(f"HTTP {error.code}: {detail}") from error
                named = _named_wait(error.headers)
                if named > LONGEST_NAMED_WAIT:
                    raise NotAnswered(
                        f"HTTP {error.code}: Azure asks to wait {named:.0f}s") from error
                # Parallel passes are throttled together; apart, their retries do not collide. A
                # wait Azure named is only ever lengthened.
                wait = max(named * random.uniform(1.0, 1.3), min(60, 2 ** attempt))
                reason = f"HTTP {error.code}"
        except STREAM_FAILURES as error:
            if attempt == MAX_ATTEMPTS:
                failure = NotAnswered if isinstance(error, Throttled) else ModelError
                raise failure(f"no response after {MAX_ATTEMPTS} attempts: {error}") from error
            # A stream failure can be the tokens-per-minute cap, so the wait covers a good part of
            # the minute the cap is counted over.
            wait = min(60, 5 * 2 ** attempt) * random.uniform(0.7, 1.3)
            reason = str(error)[:160]
        if give_up_at is not None and time.monotonic() + wait > give_up_at:
            raise NotAnswered(f"out of time after {attempt} attempts: {reason}")
        again = f"retrying in {wait:.0f}s"
        if on_flex:
            body = {key: value for key, value in body.items() if key != "service_tier"}
            request = _request(body)
            usage.flex_fallbacks += 1
            again += " at the standard tier"
        print(f"model call to {body['model']} failed (attempt {attempt}: {reason}), {again}",
              file=sys.stderr, flush=True)
        if wait:
            time.sleep(wait)
    raise AssertionError("unreachable")
