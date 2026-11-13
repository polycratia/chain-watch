"""Randomised chain schedules: the invariants hold whatever the chain does.

A seeded schedule of mines, stalls, forks and replays drives the scripted
chain, polling at gaps no wider than the reorg window. Whatever the schedule
turns out to be, the reports read the same way: per key, credits and
withdrawals alternate; a settled key never comes back; and every transfer deep
enough on the chain the run ends on was credited exactly one more time than it
was taken back.
"""

from __future__ import annotations

import random
from dataclasses import dataclass

from chain_watch import (
    ConfirmationPolicy,
    DepositKey,
    DepositWatcher,
    confirmations_for,
)
from scripted_chain import Payment, ScriptedChain, pay

ADDRESSES = ("addr-1", "addr-2", "addr-3")
ASSETS = ("BTC", "ETH")
POLICY = ConfirmationPolicy(default=2, per_asset={"ETH": 3})
REORG_DEPTH = 5
SEEDS = range(12)
STEPS = 40


@dataclass(frozen=True, slots=True)
class _Step:
    """One move of the chain, plus whether the poller runs after it."""

    kind: str
    count: int = 1
    back: int = 0
    payment: Payment | str | None = None
    poll: bool = False


def _schedule(seed: int, *, steps: int) -> list[_Step]:
    """Build a run of mines, stalls and forks, some of them carrying a payment."""
    rng = random.Random(seed)
    minted = 0
    plan: list[_Step] = []
    for _ in range(steps):
        move = rng.random()
        if move < 0.2:
            plan.append(_Step("stall", count=0, poll=rng.random() < 0.8))
            continue
        payment: Payment | str | None = None
        carried = rng.random()
        if carried < 0.45:
            minted += 1
            payment = pay(
                f"tx-{minted}",
                output_index=rng.choice((0, 0, 1)),
                address=rng.choice(ADDRESSES),
                asset=rng.choice(ASSETS),
            )
        elif carried < 0.6:
            payment = "replay"
        if move < 0.7:
            plan.append(
                _Step(
                    "mine",
                    count=rng.randint(1, REORG_DEPTH),
                    payment=payment,
                    poll=rng.random() < 0.7,
                )
            )
        else:
            # A fork is always polled before the chain moves on again: its
            # blocks are rebuilt below the old tip, so only the poll that
            # follows immediately is sure to meet them above the read floor.
            plan.append(
                _Step(
                    "fork",
                    count=rng.randint(1, REORG_DEPTH),
                    back=rng.randint(0, REORG_DEPTH + 2),
                    payment=payment,
                    poll=True,
                )
            )
    return plan


class _Ledger:
    """Every report the watcher made, per key, in the order it arrived."""

    def __init__(self, watcher: DepositWatcher, seed: int) -> None:
        self._watcher = watcher
        self._seed = seed
        self.history: dict[DepositKey, list[str]] = {}
        self.polls = 0

    def poll(self) -> bool:
        settled = self._watcher.settled
        result = self._watcher.poll()
        self.polls += 1
        reverted = [deposit.key for deposit in result.reverted]
        confirmed = [deposit.key for deposit in result.confirmed]
        where = f"seed {self._seed}, poll {self.polls}"
        assert len(set(reverted)) == len(reverted), f"{where}: a key reverted twice"
        assert len(set(confirmed)) == len(confirmed), f"{where}: a key confirmed twice"
        assert set(reverted).isdisjoint(confirmed), (
            f"{where}: a key was reverted and confirmed by one poll"
        )
        assert settled.isdisjoint(reverted + confirmed), (
            f"{where}: a settled key was reported again"
        )
        for key in reverted:
            self._record(key, "reverted", where)
        for key in confirmed:
            self._record(key, "confirmed", where)
        return bool(result)

    def _record(self, key: DepositKey, event: str, where: str) -> None:
        seen = self.history.setdefault(key, [])
        # Nothing precedes the first report, and a revert cannot open a
        # history: the first thing that happens to a key is a credit.
        previous = seen[-1] if seen else "reverted"
        assert previous != event, f"{where}: {key} was {event} twice running"
        seen.append(event)

    def count(self, key: DepositKey, event: str) -> int:
        return self.history.get(key, []).count(event)

    def total(self, event: str) -> int:
        return sum(events.count(event) for events in self.history.values())


def _payments(
    step: _Step, chain: ScriptedChain, minted: dict[DepositKey, Payment]
) -> tuple[Payment, ...]:
    if step.payment is None:
        return ()
    if isinstance(step.payment, Payment):
        return (step.payment,)
    # Only a payment the chain has dropped is replayed, so one output never
    # sits in two blocks of the same chain.
    live = {
        transfer.key
        for transfer in chain.transfers(addresses=ADDRESSES, since_height=0)
    }
    dropped = [payment for key, payment in minted.items() if key not in live]
    return (dropped[0],) if dropped else ()


def _run(seed: int, *, steps: int) -> _Ledger:
    chain = ScriptedChain()
    watcher = DepositWatcher(
        chain, ADDRESSES, policy=POLICY, reorg_depth=REORG_DEPTH
    )
    ledger = _Ledger(watcher, seed)
    minted: dict[DepositKey, Payment] = {}
    unread = 0

    for step in _schedule(seed, steps=steps):
        payments = _payments(step, chain, minted)
        if step.kind == "mine":
            if unread + step.count > REORG_DEPTH:
                ledger.poll()
                unread = 0
            chain.mine(*payments, count=step.count)
            unread += step.count
        elif step.kind == "fork":
            chain.fork(
                max(1, chain.height - step.back), *payments, length=step.count
            )
            unread = 0
        else:
            chain.stall()
        for payment in payments:
            minted[(payment.tx_id, payment.output_index)] = payment
        if step.poll:
            ledger.poll()
            unread = 0

    for _ in range(30):
        busy = ledger.poll()
        if not busy and not watcher.pending and not watcher.revertible:
            break
        chain.mine(count=REORG_DEPTH)
    else:
        raise AssertionError(f"seed {seed}: the watcher never came to rest")

    tip = chain.tip()
    final = {
        transfer.key: transfer
        for transfer in chain.transfers(addresses=ADDRESSES, since_height=0)
    }
    for key, transfer in final.items():
        depth = confirmations_for(transfer.block, tip)
        if not POLICY.is_confirmed(transfer.asset, depth):
            continue
        assert ledger.count(key, "confirmed") == ledger.count(key, "reverted") + 1, (
            f"seed {seed}: {key} is {depth} deep on the final chain but was "
            f"credited {ledger.count(key, 'confirmed')} times and taken back "
            f"{ledger.count(key, 'reverted')} times"
        )
        assert key in watcher.settled, f"seed {seed}: {key} never settled"

    assert watcher.pending == (), f"seed {seed}: transfers left pending"
    assert watcher.revertible == (), f"seed {seed}: deposits left revertible"
    assert watcher.settled == {
        key for key, events in ledger.history.items() if events[-1] == "confirmed"
    }, f"seed {seed}: the settled set and the reports disagree"
    return ledger


def test_randomised_schedules_keep_credits_and_withdrawals_alternating():
    credits = 0
    withdrawals = 0
    for seed in SEEDS:
        ledger = _run(seed, steps=STEPS)
        credits += ledger.total("confirmed")
        withdrawals += ledger.total("reverted")

    assert credits > 0, "no schedule ever credited anything"
    assert withdrawals > 0, "no schedule ever took a deposit back"


def test_the_generated_schedules_pull_every_lever():
    kinds = set()
    payloads = set()
    for seed in SEEDS:
        for step in _schedule(seed, steps=STEPS):
            kinds.add(step.kind)
            payloads.add(
                "new" if isinstance(step.payment, Payment) else step.payment
            )

    assert kinds == {"mine", "stall", "fork"}
    assert payloads == {"new", "replay", None}


def test_a_schedule_is_the_same_run_every_time():
    assert _schedule(3, steps=STEPS) == _schedule(3, steps=STEPS)
    assert _schedule(3, steps=STEPS) != _schedule(4, steps=STEPS)
