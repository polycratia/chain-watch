"""Edge cases and failure modes of the transitions that arrived last.

Four mechanisms: the height a poll reports having read from, the key a revert
holds out of its own poll, the addresses a retired entry keeps in the query,
and the last tip a snapshot carries. Each is driven here into the awkward
corner it has: a read floor above the tip, a replacement block that moves
again before it is credited, a payment on an address nobody watches any more,
and a snapshot remembering a tip the chain no longer has.

The second half pushes on where those four meet each other: several keys
reverted by one fork, a long-pending key maturing in the very poll that takes
another one back, a restart in the gap between a revert and the credit that
replaces it, a remembered tip of zero, a snapshot whose floor sits above the
tip it stopped at, and snapshots carrying data no watcher can resume from.
"""

import json

import pytest

from chain_watch import (
    ConfirmationPolicy,
    Deposit,
    DepositWatcher,
    InvalidState,
    WatcherState,
)
from scripted_chain import ScriptedChain, pay


def keys(deposits):
    return [deposit.key for deposit in deposits]


def mined_transfer(tx_id):
    chain = ScriptedChain()
    chain.mine(pay(tx_id))
    return chain.transfers(addresses=["addr-1"], since_height=0)[0]


def test_the_read_height_is_what_the_source_was_asked_for():
    chain = ScriptedChain()
    watcher = DepositWatcher(chain, ["addr-1"], policy=3, reorg_depth=2)

    for step in range(4):
        chain.mine(pay(f"tx-{step}"), count=2)
        watcher.poll()
        assert watcher.last_since_height == chain.last_query[1]

    chain.fork(2, pay("tx-late"), length=4)
    watcher.poll()

    assert watcher.last_since_height == chain.last_query[1]


def test_a_stalled_poll_reports_the_same_read_height_again():
    chain = ScriptedChain()
    watcher = DepositWatcher(chain, ["addr-1"], policy=1, reorg_depth=3)
    chain.mine(count=5)

    assert not watcher.poll()
    assert watcher.last_since_height == 3

    chain.stall()

    assert not watcher.poll()
    assert watcher.last_since_height == 3
    assert watcher.last_tip == 5


def test_a_read_floor_above_the_tip_asks_for_an_empty_range():
    chain = ScriptedChain()
    watcher = DepositWatcher(
        chain, ["addr-1"], policy=1, start_height=10, reorg_depth=2
    )
    chain.mine(pay("tx-old"))
    chain.mine(count=2)

    assert not watcher.poll()
    assert watcher.last_since_height == 10
    assert watcher.last_tip == 3
    assert watcher.pending == ()

    chain.mine(count=6)
    block = chain.mine(pay("tx-new"))
    result = watcher.poll()

    assert chain.last_query == (("addr-1",), 10)
    assert watcher.last_since_height == 10
    assert keys(result.confirmed) == [("tx-new", 0)]
    assert result.confirmed[0].block == block


def test_a_revert_holds_back_only_its_own_key():
    chain = ScriptedChain()
    watcher = DepositWatcher(chain, ["addr-1"], policy=1, reorg_depth=4)
    original = chain.mine(pay("tx-a"))
    assert keys(watcher.poll().confirmed) == [("tx-a", 0)]

    chain.fork(1, pay("tx-a"), pay("tx-b"))
    result = watcher.poll()

    assert keys(result.reverted) == [("tx-a", 0)]
    assert result.reverted[0].block == original
    assert keys(result.confirmed) == [("tx-b", 0)]
    assert keys(watcher.pending) == [("tx-a", 0)]

    again = watcher.poll()

    assert again.reverted == ()
    assert keys(again.confirmed) == [("tx-a", 0)]


def test_a_held_key_is_credited_on_the_block_the_next_poll_finds():
    chain = ScriptedChain()
    watcher = DepositWatcher(chain, ["addr-1"], policy=1, reorg_depth=5)
    chain.mine(pay("tx-a"))
    assert keys(watcher.poll().confirmed) == [("tx-a", 0)]

    replacement = chain.fork(1, pay("tx-a"))
    assert keys(watcher.poll().reverted) == [("tx-a", 0)]
    assert [transfer.block for transfer in watcher.pending] == [replacement]

    chain.rollback(0)
    chain.mine()
    moved = chain.mine(pay("tx-a"))
    credit = watcher.poll()

    assert credit.reverted == ()
    assert keys(credit.confirmed) == [("tx-a", 0)]
    assert credit.confirmed[0].block == moved
    assert credit.confirmed[0].block != replacement


def test_a_key_held_by_a_revert_can_vanish_before_it_is_credited():
    chain = ScriptedChain()
    watcher = DepositWatcher(chain, ["addr-1"], policy=1, reorg_depth=4)
    chain.mine(pay("tx-a"))
    assert keys(watcher.poll().confirmed) == [("tx-a", 0)]

    chain.fork(1, pay("tx-a"))
    reorg = watcher.poll()

    assert keys(reorg.reverted) == [("tx-a", 0)]
    assert reorg.confirmed == ()
    assert keys(watcher.pending) == [("tx-a", 0)]

    chain.fork(1)

    assert not watcher.poll()
    assert watcher.pending == ()
    assert watcher.revertible == ()
    assert ("tx-a", 0) not in watcher.settled


def test_a_held_key_credited_below_the_window_is_settled_at_once():
    chain = ScriptedChain()
    watcher = DepositWatcher(chain, ["addr-1"], policy=1, reorg_depth=2)
    chain.mine(pay("tx-a"))
    assert keys(watcher.poll().confirmed) == [("tx-a", 0)]

    chain.fork(1, pay("tx-a"))
    assert keys(watcher.poll().reverted) == [("tx-a", 0)]
    assert keys(watcher.pending) == [("tx-a", 0)]

    chain.mine(count=3)
    result = watcher.poll()

    assert chain.last_query == (("addr-1",), 1)
    assert watcher.last_since_height == 1
    assert result.reverted == ()
    assert keys(result.confirmed) == [("tx-a", 0)]
    assert result.confirmed[0].confirmations == 4
    assert watcher.revertible == ()
    assert ("tx-a", 0) in watcher.settled
    assert not watcher.poll()


def test_several_keys_reverted_together_are_all_held_to_the_next_poll():
    chain = ScriptedChain()
    watcher = DepositWatcher(chain, ["addr-1"], policy=1, reorg_depth=5)
    chain.mine(pay("tx-a"), pay("tx-b"))
    assert keys(watcher.poll().confirmed) == [("tx-a", 0), ("tx-b", 0)]

    chain.fork(1, pay("tx-a"), pay("tx-b"), pay("tx-c"))
    reorg = watcher.poll()

    assert keys(reorg.reverted) == [("tx-a", 0), ("tx-b", 0)]
    assert keys(reorg.confirmed) == [("tx-c", 0)]
    assert keys(watcher.pending) == [("tx-a", 0), ("tx-b", 0)]

    credit = watcher.poll()

    assert credit.reverted == ()
    assert keys(credit.confirmed) == [("tx-a", 0), ("tx-b", 0)]
    assert not watcher.poll()


def test_a_revert_lets_a_long_pending_key_mature_in_the_same_poll():
    chain = ScriptedChain()
    watcher = DepositWatcher(
        chain,
        ["addr-1"],
        policy=ConfirmationPolicy(default=1, per_asset={"ETH": 5}),
        reorg_depth=6,
    )
    chain.mine(pay("tx-eth", asset="ETH"))
    original = chain.mine(pay("tx-btc"))

    first = watcher.poll()

    assert keys(first.confirmed) == [("tx-btc", 0)]
    assert keys(watcher.pending) == [("tx-eth", 0)]

    chain.fork(2, length=4)
    result = watcher.poll()

    assert keys(result.reverted) == [("tx-btc", 0)]
    assert result.reverted[0].block == original
    assert keys(result.confirmed) == [("tx-eth", 0)]
    assert result.confirmed[0].confirmations == 5


def test_a_held_key_with_a_shallow_replacement_waits_without_reverting_again():
    chain = ScriptedChain()
    watcher = DepositWatcher(chain, ["addr-1"], policy=3, reorg_depth=6)
    original = chain.mine(pay("tx-a"))
    chain.mine(count=2)
    assert keys(watcher.poll().confirmed) == [("tx-a", 0)]

    chain.fork(1, pay("tx-a"))
    reorg = watcher.poll()

    assert keys(reorg.reverted) == [("tx-a", 0)]
    assert reorg.reverted[0].block == original
    assert keys(watcher.pending) == [("tx-a", 0)]

    assert not watcher.poll()
    chain.mine()
    assert not watcher.poll()

    chain.mine()
    credit = watcher.poll()

    assert credit.reverted == ()
    assert keys(credit.confirmed) == [("tx-a", 0)]
    assert credit.confirmed[0].confirmations == 3
    assert credit.confirmed[0].block == chain.block_at(1)


def test_a_snapshot_taken_between_a_revert_and_its_credit_resumes_cleanly():
    chain = ScriptedChain()
    watcher = DepositWatcher(chain, ["addr-1"], policy=1, reorg_depth=4)
    chain.mine(pay("tx-a"))
    assert keys(watcher.poll().confirmed) == [("tx-a", 0)]

    replacement = chain.fork(1, pay("tx-a"))
    assert keys(watcher.poll().reverted) == [("tx-a", 0)]

    snapshot = json.loads(json.dumps(watcher.state.to_dict()))

    assert [item["tx_id"] for item in snapshot["pending"]] == ["tx-a"]
    assert snapshot["reported"] == []

    resumed = DepositWatcher(
        chain,
        ["addr-1"],
        policy=1,
        reorg_depth=4,
        state=WatcherState.from_dict(snapshot),
    )
    result = resumed.poll()

    assert result.reverted == ()
    assert keys(result.confirmed) == [("tx-a", 0)]
    assert result.confirmed[0].block == replacement
    assert not resumed.poll()


def test_a_retired_address_in_the_query_does_not_count_as_watched():
    chain = ScriptedChain()
    watcher = DepositWatcher(chain, ["addr-1", "addr-2"], policy=2, reorg_depth=4)
    chain.mine(pay("tx-a", address="addr-2"))

    assert not watcher.poll()
    assert watcher.unwatch("addr-2") == frozenset({"addr-1"})

    chain.mine()
    result = watcher.poll()

    assert chain.last_query[0] == ("addr-1", "addr-2")
    assert keys(result.confirmed) == [("tx-a", 0)]

    with pytest.raises(ValueError):
        watcher.unwatch("addr-1")

    assert watcher.addresses == frozenset({"addr-1"})


def test_a_re_mined_key_on_a_retired_address_is_followed_to_its_new_block():
    chain = ScriptedChain()
    watcher = DepositWatcher(chain, ["addr-1", "addr-2"], policy=1, reorg_depth=6)
    original = chain.mine(pay("tx-a", address="addr-2"))
    assert keys(watcher.poll().confirmed) == [("tx-a", 0)]

    snapshot = json.loads(json.dumps(watcher.state.to_dict()))
    resumed = DepositWatcher(
        chain,
        ["addr-1"],
        policy=1,
        reorg_depth=6,
        state=WatcherState.from_dict(snapshot),
    )

    chain.fork(1, pay("tx-a", address="addr-2"), length=2)
    reorg = resumed.poll()

    assert chain.last_query[0] == ("addr-1", "addr-2")
    assert keys(reorg.reverted) == [("tx-a", 0)]
    assert reorg.reverted[0].block == original
    assert reorg.confirmed == ()
    assert keys(resumed.pending) == [("tx-a", 0)]

    credit = resumed.poll()

    assert credit.reverted == ()
    assert keys(credit.confirmed) == [("tx-a", 0)]
    assert credit.confirmed[0].block == chain.block_at(1)
    assert credit.confirmed[0].address == "addr-2"


def test_a_retired_address_drops_out_once_its_pending_entry_vanishes():
    chain = ScriptedChain()
    watcher = DepositWatcher(chain, ["addr-1", "addr-2"], policy=3, reorg_depth=3)
    chain.mine(pay("tx-a", address="addr-2"))
    assert not watcher.poll()
    assert keys(watcher.pending) == [("tx-a", 0)]

    snapshot = json.loads(json.dumps(watcher.state.to_dict()))
    resumed = DepositWatcher(
        chain,
        ["addr-1"],
        policy=3,
        reorg_depth=3,
        state=WatcherState.from_dict(snapshot),
    )

    chain.fork(1)

    assert not resumed.poll()
    assert chain.last_query[0] == ("addr-1", "addr-2")
    assert resumed.pending == ()

    chain.mine(count=2)

    assert not resumed.poll()
    assert chain.last_query[0] == ("addr-1",)


def test_a_last_tip_above_the_current_tip_does_not_push_the_read_up():
    chain = ScriptedChain()
    chain.mine(count=4)
    block = chain.mine(pay("tx-a"))
    watcher = DepositWatcher(
        chain,
        ["addr-1"],
        policy=1,
        reorg_depth=3,
        state=WatcherState(last_tip=99),
    )

    result = watcher.poll()

    assert chain.last_query == (("addr-1",), 3)
    assert watcher.last_since_height == 3
    assert keys(result.confirmed) == [("tx-a", 0)]
    assert result.confirmed[0].block == block
    assert watcher.last_tip == 5


def test_a_remembered_tip_of_zero_is_not_an_unpolled_watcher():
    chain = ScriptedChain()
    data = json.loads(json.dumps(WatcherState(last_tip=0).to_dict()))

    assert data["last_tip"] == 0
    assert WatcherState.from_dict(data) == WatcherState(last_tip=0)

    chain.mine(count=4)
    block = chain.mine(pay("tx-a"))
    watcher = DepositWatcher(
        chain,
        ["addr-1"],
        policy=1,
        reorg_depth=2,
        state=WatcherState.from_dict(data),
    )

    result = watcher.poll()

    assert chain.last_query == (("addr-1",), 1)
    assert watcher.last_since_height == 1
    assert keys(result.confirmed) == [("tx-a", 0)]
    assert result.confirmed[0].block == block

    fresh = DepositWatcher(
        chain, ["addr-1"], policy=1, reorg_depth=2, state=WatcherState()
    )
    fresh.poll()

    assert chain.last_query == (("addr-1",), 4)
    assert fresh.last_since_height == 4


def test_a_snapshot_floor_above_its_last_tip_still_bounds_the_read():
    chain = ScriptedChain()
    chain.mine(count=4)
    block = chain.mine(pay("tx-a"))
    watcher = DepositWatcher(
        chain,
        ["addr-1"],
        policy=1,
        reorg_depth=2,
        state=WatcherState(start_height=5, last_tip=2),
    )

    result = watcher.poll()

    assert chain.last_query == (("addr-1",), 5)
    assert watcher.last_since_height == 5
    assert keys(result.confirmed) == [("tx-a", 0)]
    assert result.confirmed[0].block == block


def test_a_pending_transfer_below_the_resumed_floor_is_dropped():
    chain = ScriptedChain()
    chain.mine(pay("tx-a"))
    stale = chain.transfers(addresses=["addr-1"], since_height=0)[0]
    chain.mine(count=3)

    watcher = DepositWatcher(
        chain,
        ["addr-1"],
        policy=2,
        reorg_depth=2,
        state=WatcherState(start_height=3, pending=(stale,), last_tip=4),
    )

    assert not watcher.poll()
    assert chain.last_query == (("addr-1",), 3)
    assert watcher.last_since_height == 3
    assert watcher.pending == ()
    assert watcher.settled == frozenset()


def test_a_snapshot_must_carry_a_readable_last_tip():
    state = WatcherState(start_height=1)
    data = state.to_dict()

    assert data["last_tip"] is None
    assert WatcherState.from_dict(data) == state

    with pytest.raises(InvalidState):
        WatcherState.from_dict({k: v for k, v in data.items() if k != "last_tip"})

    with pytest.raises(InvalidState):
        WatcherState.from_dict({**data, "last_tip": "3"})

    with pytest.raises(InvalidState):
        WatcherState.from_dict({**data, "last_tip": True})

    with pytest.raises(InvalidState):
        WatcherState.from_dict({**data, "version": 1})


def test_a_snapshot_holding_an_unusable_transfer_is_refused():
    chain = ScriptedChain()
    chain.mine(pay("tx-a"))
    transfer = chain.transfers(addresses=["addr-1"], since_height=0)[0]
    data = WatcherState(pending=(transfer,), last_tip=1).to_dict()

    assert WatcherState.from_dict(json.loads(json.dumps(data))).pending == (transfer,)

    impossible = json.loads(json.dumps(data))
    impossible["pending"][0]["amount"] = "0"
    with pytest.raises(InvalidState):
        WatcherState.from_dict(impossible)

    blockless = json.loads(json.dumps(data))
    del blockless["pending"][0]["block"]
    with pytest.raises(InvalidState):
        WatcherState.from_dict(blockless)

    with pytest.raises(InvalidState):
        WatcherState.from_dict({**data, "pending": {}})

    with pytest.raises(InvalidState):
        WatcherState.from_dict({**data, "settled": [["tx-a"]]})


def test_a_snapshot_with_a_key_both_pending_and_settled_is_refused():
    transfer = mined_transfer("tx-a")
    state = WatcherState(pending=(transfer,), settled=(transfer.key,))

    with pytest.raises(InvalidState, match="tx-a.*pending and settled"):
        WatcherState.from_dict(state.to_dict())


def test_a_snapshot_with_a_key_both_reported_and_settled_is_refused():
    transfer = mined_transfer("tx-a")
    deposit = Deposit(transfer=transfer, confirmations=1)
    state = WatcherState(reported=(deposit,), settled=(transfer.key,))

    with pytest.raises(InvalidState, match="tx-a.*reported and settled"):
        WatcherState.from_dict(state.to_dict())


def test_a_snapshot_with_a_key_both_pending_and_reported_is_refused():
    transfer = mined_transfer("tx-a")
    deposit = Deposit(transfer=transfer, confirmations=1)
    state = WatcherState(pending=(transfer,), reported=(deposit,))

    with pytest.raises(InvalidState, match="tx-a.*pending and reported"):
        WatcherState.from_dict(state.to_dict())


def test_a_snapshot_listing_a_settled_key_twice_is_refused():
    state = WatcherState(settled=(("tx-a", 0), ("tx-b", 0), ("tx-a", 0)))

    with pytest.raises(InvalidState, match="tx-a.*twice in settled"):
        WatcherState.from_dict(state.to_dict())


def test_a_snapshot_with_a_negative_height_is_refused():
    with pytest.raises(InvalidState, match="start_height"):
        WatcherState.from_dict(WatcherState(start_height=-1).to_dict())

    with pytest.raises(InvalidState, match="last_tip"):
        WatcherState.from_dict(WatcherState(last_tip=-1).to_dict())


def test_a_snapshot_holding_each_key_once_round_trips():
    state = WatcherState(
        start_height=1,
        pending=(mined_transfer("tx-a"),),
        reported=(Deposit(transfer=mined_transfer("tx-b"), confirmations=2),),
        settled=(("tx-c", 0), ("tx-c", 1)),
        last_tip=2,
    )

    assert WatcherState.from_dict(json.loads(json.dumps(state.to_dict()))) == state
