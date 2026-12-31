# chain-watch

Track deposits and confirmations: follow addresses, count confirmations,
survive reorgs, and notify once and only once.

Crediting a deposit is a one-way door: once the balance moves, the customer can
spend it. A chain is under no such obligation and may change its mind about
what happened a few blocks ago. chain-watch sits between the two. It holds
every transfer until it is buried deep enough, reports it once, and hands it
back if the chain takes the block away.

## Status

Early stage. The public API is not stable yet.

## Installation

```bash
pip install chain-watch
```

## The model

One protocol and a handful of immutable values. Nothing here opens a socket or
writes a row; where the data comes from and where the credit lands are both
yours.

**`ChainSource`** is the one thing you implement: `tip()` returns the best
block, `transfers(addresses=..., since_height=...)` returns the incoming
payments to those addresses at or above that height. It is a view of the chain
as it looks right now, not a log of what was ever seen.

**`Transfer`** is what the source found: `tx_id`, `output_index`, `address`,
`amount`, `asset`, and the `block` it currently sits in. It validates on
construction — the amount must be positive and finite, and a `float` is refused
outright in favour of `Decimal`, `int` or `str`, so no payment is rounded on
its way in. Anything impossible raises `InvalidTransfer` rather than becoming a
quiet zero.

**`DepositKey`** is the `(tx_id, output_index)` pair: the transaction output
the payment landed on. It names *what* was paid, not *where* it was mined.

**`Deposit`** is a transfer that reached the required depth, plus the
`confirmations` it had when it was reported. It forwards the transfer's fields,
so `deposit.address`, `deposit.amount` and `deposit.block` all work directly.
Two reports of one payment need not be equal values: a key that was reverted
and mined again is reported on its new `block`, and a poll that arrives late
reports the `confirmations` it actually found rather than the depth the policy
asked for. So match a report against what you already credited on
`deposit.key`, the `(tx_id, output_index)` pair, never on the deposit as a
whole.

**`PollResult`** is what one poll changed: `confirmed` and `reverted`. It is
falsy when both are empty, so `if not watcher.poll()` reads as "nothing
happened".

**`WatcherState`** is everything the watcher remembers, as a value you can
serialise.

## Usage

Plug in the source and poll on whatever schedule your chain deserves:

```python
from chain_watch import DepositWatcher

watcher = DepositWatcher(source, ["addr-1", "addr-2"], policy=3)

result = watcher.poll()
for deposit in result.confirmed:
    print(deposit.address, deposit.amount, deposit.asset)
    print(deposit.confirmations, deposit.block.height, deposit.block.hash)
```

Depth counts the block itself, so a transfer sitting in the tip has one
confirmation. A deposit is returned once it reaches the depth its asset needs,
and never returned again, no matter how often the source keeps reporting the
same transfer. Transfers that are still too shallow wait in `watcher.pending`.

## The watched set

Addresses are matched exactly after stripping surrounding whitespace, and a
source that answers with more than it was asked for is filtered: a transfer to
an address you are not watching is dropped rather than credited.

The set also moves while the watcher runs, which is what a wallet deriving a
fresh address per customer needs:

```python
watcher.watch("addr-3", "addr-4")   # credited from the next poll on
watcher.unwatch("addr-1")           # no new credits on it
```

Both return the resulting set, both strip whitespace and ignore blanks, and
both take effect on the next poll. A newly watched address is read from the
same floor as every other, so it is seen from the range the poll was going to
read anyway rather than from the start of the chain; point a watcher at
`start_height` if you need history. Retiring the last address is refused, the
way an empty set is at construction: a watcher with nothing to watch would drop
whatever it still holds.

The set may also shrink between runs, because it is not part of the snapshot —
it is handed to the constructor every time. A watcher that retired an address,
by `unwatch` or by resuming with a shorter list, still asks the source about
every address holding a pending or revertible entry, so those entries confirm
or settle on their own terms instead of reverting for want of an answer. A
payment arriving on a retired address is still not credited, and once its last
entry settles the address drops out of the query.

## The depth policy

How deep is deep enough is the caller's call, and it differs per asset. A chain
with ten-second blocks and a chain that settles in minutes do not deserve the
same number, and a stablecoin worth more per transfer than the coin it rides on
may deserve a stricter one than its own chain.

```python
from chain_watch import ConfirmationPolicy, DepositWatcher

policy = ConfirmationPolicy(default=6, per_asset={"ETH": 12, "USDT": 12})
watcher = DepositWatcher(source, ["addr-1"], policy=policy)

policy.depth_for("BTC")   # 6, the default
policy.depth_for("USDT")  # 12, the override
```

The `policy=` argument takes a policy, a bare `int` or a mapping:

| Passed | Means |
| --- | --- |
| `ConfirmationPolicy(...)` | used as is |
| `3` | three confirmations for every asset |
| `{"ETH": 12}` | twelve for ETH, one for everything else |

A mapping deliberately leaves the default at one confirmation rather than at
infinity: an asset nobody listed is still reported, so a new token appearing on
a watched address shows up as a shallow deposit instead of disappearing into a
queue forever. Depths must be integers of at least one; zero would mean
crediting a payment that is not yet in a block.

Asset names are matched exactly as the chain source spells them. `"usdt"` and
`"USDT"` are two different assets, and only one of them has an override.

`policy.max_depth` is the deepest requirement anywhere in the policy, and
`policy.with_asset(asset, depth)` returns a copy with one more override — the
policy is frozen, so tightening a requirement never mutates a policy some other
watcher is already using.

## The reorg contract

Blocks disappear. Every poll re-reads the bottom of the chain and compares it
with what the watcher saw last time.

The window is the last `reorg_depth` blocks below the tip. Its floor is
`tip.height - reorg_depth + 1`, never below `start_height`. Everything at or
above it is provisional; everything below it is history.

```python
watcher = DepositWatcher(source, ["addr-1"], policy=3, reorg_depth=20)

result = watcher.poll()
for deposit in result.reverted:
    withdraw(deposit)
for deposit in result.confirmed:
    credit(deposit)
```

Inside the window, three rules:

- a pending transfer the source stops returning is dropped silently — it was
  never credited, so there is nothing to take back;
- a reported deposit whose block is gone, or whose transfer turned up in a
  different block, comes back in `reverted` so the credit can be withdrawn;
- a transfer that is mined again is held from scratch and confirms a second
  time, on the new block, with a fresh confirmation count — but in a later
  poll than the one that reverted it, never in the same result.

That last clause is what keeps a replacement block readable: a transfer
re-mined by the very reorg that dropped it would otherwise land in `reverted`
and in `confirmed` of one poll, and the two entries would describe the same
key. Holding it to the next poll makes credits and withdrawals of a key
strictly alternate, whatever order the caller applies a result in.

Below the window a deposit is settled: never reverted, never reported again,
whatever the source says afterwards. That is the whole point of the number —
`reorg_depth` is how long you are still willing to change your mind.

It defaults to `policy.max_depth`, which means a deposit settles the moment it
is credited: the cheapest possible bookkeeping, and the right choice only if a
reorg deeper than your confirmation depth is something you would handle by
hand anyway. Set it higher to keep watching after the credit — with
`policy=3, reorg_depth=20` a deposit is credited at three confirmations and
stays revertible for another seventeen blocks.

A shorter chain is not by itself a reorg. If the tip drops but the block
holding the transfer survives, nothing is reverted; only a block that is gone
or replaced takes a deposit back.

This makes one demand on the chain source, and it is the demand everything else
rests on: `transfers()` must describe the current best chain. A transfer it
stops returning is a transfer the chain no longer has. A source that answers
from an append-only log of everything it ever saw will never revert anything,
because nothing ever vanishes from its answer.

Three properties expose the window at any moment: `watcher.pending` (seen, not
deep enough), `watcher.revertible` (reported, still inside the window) and
`watcher.settled` (keys below it).

## How far back a poll reads

The window decides what is still revertible. It does not decide where the read
starts, because a poller is not guaranteed to run once per block: a process
that was asleep, throttled or restarted from an older snapshot can wake up to a
tip far above the window floor, with every block it never read in between.
Asking only for the window would skip them, and a deposit mined in the gap
would never be seen at all.

So `since_height` is the lowest of three heights, and never below
`start_height`:

- the window floor, `tip.height - reorg_depth + 1`, which is what the revert
  check needs;
- the last tip this watcher polled, plus one — the first block it has not read
  yet, which is what closes the gap a sleeping poller opens;
- the block of the oldest transfer still pending, so a transfer waiting for a
  depth deeper than `reorg_depth` is re-read on every poll.

One rule falls out of that, and it is the point of the arrangement: every
transfer the watcher still holds an opinion about sits inside the range it just
read, on an address it just asked about. A pending transfer the answer no
longer holds is therefore dropped, however deep its block was — nothing matures
on a memory the chain was never asked to confirm. A transfer held back by a
revert is pending too, so the poll that credits it reads its block again rather
than trusting the one it was handed.

## Resume semantics

A watcher is told where to begin in one of two ways, and they answer different
questions. `start_height` is a floor the caller sets: no read ever goes below
it, so a fresh watcher can be pointed at the part of the chain that concerns it
and stay off everything mined before. `state=` restores a snapshot, which
carries its own `start_height` along with the last tip it polled and
everything it was still holding.

| Passed | Where the watcher starts |
| --- | --- |
| neither | the reorg window below the current tip |
| `start_height=5` | never below height 5 |
| `state=snapshot` | the snapshot's own `start_height` |
| `start_height=0, state=snapshot` | the snapshot's own `start_height` |
| `start_height=5, state=snapshot` | `ValueError` |

Passing both is refused rather than resolved by guessing, with one exception
the signature forces: zero is the default, so a `start_height=0` beside a
state cannot be told apart from one that was never passed. It is accepted and
the snapshot's starting point is adopted. Reading it as an explicit floor
instead would drop a resumed watcher to zero and widen every read below the
height the snapshot was taken from.

The read floor and the reorg window are different numbers answering different
questions, and a resumed watcher is where they come apart. The window is
always the last `reorg_depth` blocks below the tip; the read floor is wherever
the poll has to start to see what it missed — the block after the snapshot's
last tip, or the block of the oldest transfer still pending, whichever is
lower. That is how a process that was down for an hour catches up. Reading
deeper makes nothing revertible again: a block below the window floor is read
and matched against what the watcher holds, but a key already settled stays
settled, however often the source serves it afterwards.

`watcher.last_since_height` is the height the last poll read from, and
`watcher.last_tip` the height of the tip it saw. `None` from
`last_since_height` says this process has not polled yet — not that a poll read
without a floor. It belongs to the watcher object rather than to the
bookkeeping, so a watcher resumed from a snapshot reports `None` until it
polls, however far the chain moved on in the meantime; the first poll then
reports a real height like any other. `last_tip` does survive the snapshot,
which is what lets that first poll reach back to the block after the one the
previous process stopped at.

A restart can also replay a report you already have. A key still inside the
reorg window when the snapshot was taken is still provisional: it can come
back in `reverted`, and a transfer mined again confirms a second time. The
second report is not a copy of the first. Its `block` may differ, because the
replacement was mined elsewhere, and its `confirmations` are whatever the poll
actually found — for a watcher catching up, usually deeper than the depth the
policy asked for. So deduplicate on `deposit.key`, the `(tx_id, output_index)`
pair, and never on the whole `Deposit`: two reports of one payment are two
different values naming the same transaction output.

## Exactly-once notification

The dedup key is `DepositKey`, the `(tx_id, output_index)` pair. Because it
says what was paid and not where it was mined, it survives the block moving
underneath it: duplicated blocks, replayed ranges, restarts and reorgs all
yield the same key. Every deposit carries it as `deposit.key`, which is also
the key to deduplicate on downstream.

The watcher guarantees:

- a transfer the source returns on every poll is confirmed once;
- a source that replays a range it already served changes nothing;
- an answer that gives one key two different transfers raises
  `InvalidTransfer` and changes nothing;
- a key that was reverted may confirm again, but never in the poll that
  reported the revert, so credits and withdrawals of a key strictly alternate
  across polls;
- a key below the reorg window is settled: never reverted, never reported
  again, whatever the source says afterwards.

### Surviving a restart

Memory is not a guarantee, so the bookkeeping is a value you can persist and
hand back:

```python
import json
from chain_watch import DepositWatcher, WatcherState

state = WatcherState.from_dict(json.loads(snapshot.read_text()))
watcher = DepositWatcher(source, ["addr-1"], policy=3, state=state)

result = watcher.poll()
notify(result)
snapshot.write_text(json.dumps(watcher.state.to_dict()))
```

What a restored snapshot decides, and what it leaves to the next poll, is
above under resume semantics. `to_dict()` is JSON-ready, with amounts as
strings so no decimal is rounded on the way out and back; `from_dict()` checks
the version and raises `InvalidState` on anything it cannot read, instead of
resuming from a snapshot it half understood. A snapshot that holds a key in two
places, across `pending`, `reported` and `settled` or twice within one of them,
is refused with `InvalidState` too, because resuming from it could notify the
same deposit again.

Where the snapshot is written decides what the whole pipeline delivers:

| Snapshot written | Delivery | Why |
| --- | --- | --- |
| in the same transaction as the notification | exactly once | both land or neither does |
| after the notification | at least once | a crash in between replays the poll |
| before the notification | at most once | the same crash drops the notification |

The watcher can only promise the first column is reachable; which one you get
is a property of your storage, not of this library.

Settled keys are kept for the lifetime of the state. That is what makes a
replay from height zero safe, and what makes the snapshot grow with the number
of deposits ever seen.

## Development

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
python -m pytest
```

The suite runs against a scripted chain (`tests/scripted_chain.py`) that mines,
stalls, forks and rolls back on demand, so every transition the watcher knows
is driven by a chain misbehaving rather than by a mock.

## License

MIT, see [LICENSE](LICENSE).

---

Maintained by [polycratia](https://polycratia.com).
