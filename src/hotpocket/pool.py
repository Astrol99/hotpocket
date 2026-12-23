"""The pool: each account's usage and blocks, which account takes a request, and what each developer
used. It all runs on the event loop's one thread, so no locks are needed."""

import asyncio
import logging
import math
import time
from collections import Counter

from aiohttp import web
from humanize import naturaldelta

from .store import is_api_key, key_hash, key_names, load_accounts, save_usage, saved_usage
from .usage import ALL_WINDOWS, PLANS, TOKEN_FIELDS, UNIFIED, WINDOWS, api_cost, limits, models_limit, next_month, own_limit

log = logging.getLogger(__name__)

STICKY_MAX_UTIL = 0.95  # a session moves off its account above this use
SESSION_TTL = 6 * 3600  # a session not seen for this long is forgotten
RECHECK = 900  # an account at a usage limit or out of credits is tried this often, in case it's back early
LAST_RECHECK = 10  # and one at a usage limit this often when a request would be refused otherwise
REASONS = {"auth": "token rejected", "limit": "usage limit reached", "credit": "out of API credits"}  # blocked_kind
# The kinds with no known end, and what ends them; their blocked_until is when they were last heard.
LASTING = {"auth": "replace its token on the status page", "credit": "tried again while it's needed"}


def used(account, period, now):
    """An account's tally for a period: a window's use (0-1, None if unknown), or the month's API cost. Once the
    period's reset time passes it is back to 0."""
    reset = account.get(period + "_reset")
    return 0 if reset is not None and reset <= now else account.get(period)


def windows_of(account):
    """The limits an account has: the windows its last reply reported (all of them until it's heard from). Some
    plans have only a weekly limit, or lose their 5-hour one: a window already over by then wasn't in it. (One without a
    reset time can't be told to be over, so it stays.)"""
    heard = account.get("usage_at")
    return [w for w in WINDOWS if heard is None or account.get(w + "_reset", math.inf if w in account else 0) > heard]


class Pool:
    def __init__(self):
        saved = saved_usage()
        self.accounts = saved.get("accounts", {})  # label -> usage, block, and tallies
        self.devs = saved.get("devs", {})          # developer name -> tallies
        self.since = saved.get("since") or time.time()  # when the tallies started
        # Every request's tally, whichever accounts and developers were removed since (from the developers', the first time).
        devs = self.devs.values()
        self.total = saved.get("total") or {**{k: sum(d.get(k, 0) for d in devs) for k in ("requests", "cost")},
                                            "tokens": sum((Counter(d.get("tokens")) for d in devs), Counter())}
        self.sessions = {}                          # Claude Code session id -> (label, last seen)
        self.wake = asyncio.Event()  # set (and replaced) on every change; open status pages wait on it
        self.dirty = False

    def touch(self, stopping=False):
        """Something the status page shows changed: save it at the next tick, and wake open pages now.
        When stopping, they are woken one last time, to close."""
        self.dirty = True
        if self.wake:
            self.wake.set()
            self.wake = None if stopping else asyncio.Event()

    def _acct(self, label):
        return self.accounts.setdefault(label, {"requests": 0})

    def _util(self, label):
        a, now = self.accounts.get(label, {}), time.time()
        return max(used(a, w, now) or 0 for w in WINDOWS)

    # ------------------------------------------------------------------ choosing an account

    def blocks(self, label, model):
        """An account's blocks that matter to a request for this model: its own, and the one on just that model (some
        models have a limit of their own). Each is a dict of blocked_* fields, empty or lapsed when there's none."""
        a = self.accounts.get(label, {})
        return [a, a.get("models", {}).get(model, {})]

    def blocked(self, label, token, model=None):
        """The block that keeps an account from a request for this model (the longest, if there are two), or None."""
        # A block belongs to the token that earned it, so replacing a token clears it. A usage limit lasts until it
        # resets, the others until the token works again (see choose).
        now, token = time.time(), key_hash(token)[:16]
        return max((b for b in self.blocks(label, model) if b.get("blocked_token") == token
                    and (b.get("blocked_kind") in LASTING or b.get("blocked_until", 0) > now)),
                   key=lambda b: (b["blocked_kind"] in LASTING, b["blocked_until"]), default=None)

    def choose(self, accounts, session, exclude, model=None, check=False):
        """The account for a request's next try (None when there's none left): a seat, its session's while that
        has room, else the one with the most; API credits only once every seat is blocked for every model. A request that can
        `check` (a message, which counts toward the limits) also tries seats at their limit (see observe): one first if
        it's due, and all of them rather than be refused."""
        now, left = time.time(), [l for l in accounts if l not in exclude]
        blocked = {l: b for l, t in accounts.items() if (b := self.blocked(l, t, model))}

        def due(kind, wait=RECHECK):  # the account with this block that's gone longest without a check, if that's `wait`
            checked = {l: blocked[l].get("checked_at", 0) for l in left if l in blocked and blocked[l]["blocked_kind"] == kind}
            label = min(checked, key=checked.get, default=None)
            if not check or label is None or now - checked[label] < wait:
                return None
            blocked[label]["checked_at"] = now
            return label

        if not exclude and (label := due("limit")):  # only on a request's first try: one check per request
            return label

        def pick(labels):
            ready = [l for l in labels if l not in blocked]
            if ready:
                sticky = self.sessions.get(session, (None,))[0]
                return (sticky if sticky in ready and self._util(sticky) < STICKY_MAX_UTIL
                        else min(ready, key=self._util))  # ties go to the first in the pool's order
            # A rejected token is only tried again when nothing else is left here, so if Anthropic rejected every
            # token at once, the pool is back as soon as it recovers. Only one per request, the longest-rejected
            # first: revoked tokens cost a request one call, not one each.
            rejected = [l for l in labels if blocked[l]["blocked_kind"] == "auth"]
            if rejected and not any(self.accounts.get(l, {}).get("blocked_kind") == "auth" for l in exclude):
                return min(rejected, key=lambda l: self.accounts[l]["blocked_until"])
            return None

        # A seat is up unless it's blocked for every model, and while one is, nothing goes onto credits: a seat's plain
        # 429 goes back, and a model at its own limit on every seat is refused.
        seat_up = any(not is_api_key(t) and not self.blocked(l, t) for l, t in accounts.items())
        return (pick([l for l in left if not is_api_key(accounts[l])])
                or (None if seat_up else pick([l for l in left if is_api_key(accounts[l])]) or due("credit"))
                or due("limit", LAST_RECHECK))

    def first_back(self, accounts, model):
        """When the first of these accounts, all blocked for this model, is back, and which limit it hit; None if
        none has a known time."""
        blocks = [self.blocked(l, t, model) or {} for l, t in accounts.items()]
        timed = [(b.get("blocked_until", 0), b.get("blocked_claim")) for b in blocks if b.get("blocked_kind") not in LASTING]
        return min(timed, key=lambda t: t[0], default=None)

    # ------------------------------------------------------------------ what the API said

    def observe(self, label, headers, sent, model=None):
        """Record the account's live usage from a reply's headers, and end its usage-limit blocks if they say it
        isn't at a limit any more (its limit was reset early). A reply says nothing about other models' limits."""
        a = self._acct(label)  # an account that answered is counted (0 requests) even before it serves one
        allowed = headers.get(UNIFIED + "status", "rejected") != "rejected"
        # Turned down for the model's own limit, with neither of the account's rejected: the account isn't at one. (Else
        # that model's checks would keep putting off the ones that could end the account's block.)
        only_model = model and models_limit(headers) and not own_limit(headers)
        for b in self.blocks(label, model):
            # Only a request sent since the block was last heard (a check) can end it: a reply that was slow to start,
            # to one sent before the limit, says nothing about it now. (Not since checked_at: with checks LAST_RECHECK
            # apart, another may go out before a slow one's reply starts.)
            if ((allowed or (only_model and b is a)) and b.get("blocked_kind") == "limit" and b.get("blocked_until", 0) > time.time()
                    and sent >= b.get("heard_at", 0)):
                b["blocked_kind"], b["blocked_until"] = None, 0
                log.info(f"account {label}: its usage limit{'' if b is a else f' for {model}'} was reset; back in use")
                self.touch()
        if heard := limits(headers):
            a.update(heard)
            if any(w in heard for w in WINDOWS):  # a reply with only Fable's says nothing about these (see windows_of)
                a["usage_at"] = time.time()  # when they were last heard
            self.touch()

    def block(self, label, token, kind, until=None, claim=None, model=None):
        """Until a limit resets; the other kinds have no known end (LASTING). With a model, only for requests for
        that one."""
        b, token = self._acct(label), key_hash(token)[:16]  # which token earned it
        if model:
            b = b.setdefault("models", {}).setdefault(model, {})
        again = ((b.get("blocked_kind"), b.get("blocked_token")) == (kind, token)
                 and (kind in LASTING or b.get("blocked_until") == until))
        now = time.time()
        b.update(blocked_kind=kind, blocked_until=until or now, blocked_claim=claim, heard_at=now, checked_at=now,
                 blocked_token=token)
        self.touch()
        if again:  # a check that found it still blocked, or a request alongside: already logged
            return
        if until:
            which = f" for {model} ({claim})" if model else ""
            log.info(f"account {label}: {REASONS[kind]}{which}; back in {naturaldelta(until - time.time())}")
        else:
            log.warning(f"account {label}: {REASONS[kind]}; {LASTING[kind]}")

    def answered(self, label, sent):
        """An account's reply to a request it didn't turn down is starting: its token works, and has credits, again.
        As in observe, only a request sent since the block was last heard can tell."""
        a = self._acct(label)
        if a.get("blocked_kind") in LASTING and sent >= a.get("heard_at", 0):
            log.info(f"account {label}: no longer {REASONS[a['blocked_kind']]}; back in use")
            a["blocked_kind"], a["blocked_until"] = None, 0
            self.touch()

    def served(self, label, session, dev, model, usage):
        """An account served a request: it stays the session's account, and the request is counted."""
        a, d, now = self._acct(label), self.devs.setdefault(dev, {"requests": 0}), time.time()
        cost = api_cost(model, usage)
        self.sessions[session] = (label, now)  # where its prompt cache is
        windows = a.setdefault("spent", {})
        for w in WINDOWS:  # what each developer spent in the account's current windows, to split its use by
            spent = windows.get(w)
            if not spent or (spent["reset"] or 0) <= now:  # that window is over: this request starts the next
                spent = windows[w] = {"reset": a.get(w + "_reset"), "devs": {}}
            spent["devs"][dev] = spent["devs"].get(dev, 0) + cost
        for entry in (a, d, self.total):  # the same tally per account, per developer, and in all
            entry["requests"] += 1
            entry["cost"] = entry.get("cost", 0) + cost
            entry["tokens"] = Counter(entry.get("tokens"))
            entry["tokens"].update({f: usage.get(f) or 0 for f in TOKEN_FIELDS})
        d["last_seen"], d["last_account"] = now, label
        a["month_cost"], a["month_cost_reset"] = (used(a, "month_cost", now) or 0) + cost, next_month()  # API credits
        self.touch()

    # ------------------------------------------------------------------ the status page, and saving

    def snapshot(self, accounts, keys, plans):
        """What the status page shows about the accounts (with their plans) and the developers (with these keys)."""
        now, rows, shares = time.time(), [], {w: Counter() for w in WINDOWS}
        # The accounts in the pool's limits: not an API key (credits, no limits), nor a seat whose token was rejected,
        # since nobody can use what it has left.
        seats = {l for l, t in accounts.items() if not is_api_key(t) and (self.blocked(l, t) or {}).get("blocked_kind") != "auth"}
        # A plan this version doesn't know (set by a newer hotpocket) counts as unset.
        plans = {l: p for l, p in plans.items() if p in PLANS}
        size = {l: PLANS[plans[l]][1] if l in plans else 1 for l in accounts}  # in Pro plans; unset counts as one
        # The pool's limit for each window: the sizes of the seats that have it.
        cap = {w: sum(size[l] for l in seats if w in windows_of(self.accounts.get(l, {}))) for w in WINDOWS}
        for label, token in accounts.items():
            a = self.accounts.get(label, {})
            # Its share of the pool's limit in each window it has.
            weight = {w: size[label] / cap[w] for w in windows_of(a)} if label in seats else {}
            rows.append({
                "label": label, "api": is_api_key(token), "month_cost": used(a, "month_cost", now) or 0, "windows": windows_of(a),
                "plan": plans.get(label), "size": size[label], "weight": weight,
                **{w: used(a, w, now) for w in ALL_WINDOWS},
                **{k: a.get(k) for k in ("usage_at", "requests", "tokens", "cost", *(w + "_reset" for w in ALL_WINDOWS))},
                **({"blocked_kind": a["blocked_kind"], "blocked_reason": REASONS[a["blocked_kind"]],
                    "blocked_until": a["blocked_until"]} if self.blocked(label, token) else {}),
                # Models at a limit of their own there that no use above shows (as full), and when each is back.
                "blocked_models": {m: b["blocked_until"] for m in a.get("models", {})
                                   if (b := self.blocked(label, token, m)) and b is not a
                                   and (used(a, b["blocked_claim"], now) or 0) < 1},
            })
            # Developers' shares of the pool's limits: the account's use in its current window, split between
            # the developers who used it by what their requests would cost at API prices, times its share of the pool's.
            for w, part in weight.items():
                spent, use = a.get("spent", {}).get(w), min(1, used(a, w, now) or 0)
                if spent and (spent["reset"] or 0) > now and (total := sum(spent["devs"].values())):
                    for dev, cost in spent["devs"].items():
                        shares[w][dev] += use * cost / total * part
        devs = [{"name": n, **self.devs.get(n, {}), **{w: shares[w][n] for w in WINDOWS}} for n in keys]
        return {"accounts": rows, "developers": devs, "since": self.since, "total": self.total}

    def tick(self):
        """Every few seconds: forget idle sessions and removed accounts and developers, and save if anything changed."""
        cutoff = time.time() - SESSION_TTL
        self.sessions = {s: v for s, v in self.sessions.items() if v[1] > cutoff}
        for kept, current in ((self.accounts, load_accounts()), (self.devs, key_names())):
            for gone in kept.keys() - set(current):
                del kept[gone]
                self.dirty = True
        if self.dirty:
            save_usage({"accounts": self.accounts, "devs": self.devs, "since": self.since, "total": self.total})
            self.dirty = False


POOL = web.AppKey("pool", Pool)  # the app's one pool
