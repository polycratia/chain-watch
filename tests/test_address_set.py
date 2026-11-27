"""The watched set moves while the watcher runs.

Deposit addresses are derived as customers appear and retired when they are
done, so the set a watcher follows is not the one it was constructed with.
Adding one credits payments to it from the next poll; retiring one stops new
credits while the entries already held on it are still followed to their end.
"""

import pytest

from chain_watch import DepositWatcher
from scripted_chain import ScriptedChain, pay


def keys(deposits):
    return [deposit.key for deposit in deposits]


def test_a_newly_watched_address_is_credited_from_the_next_poll():
    chain = ScriptedChain()
    watcher = DepositWatcher(chain, ["addr-1"], policy=1, reorg_depth=4)
    chain.mine(pay("tx-a", address="addr-2"))

    assert not watcher.poll()
    assert chain.last_query[0] == ("addr-1",)

    assert watcher.watch(" addr-2 ") == frozenset({"addr-1", "addr-2"})

    chain.mine()
    result = watcher.poll()

    assert chain.last_query[0] == ("addr-1", "addr-2")
    assert keys(result.confirmed) == [("tx-a", 0)]
    assert result.confirmed[0].address == "addr-2"
    assert result.confirmed[0].block == chain.block_at(1)


def test_a_retired_address_matures_what_it_holds_and_takes_nothing_new():
    chain = ScriptedChain()
    watcher = DepositWatcher(chain, ["addr-1", "addr-2"], policy=3, reorg_depth=3)
    block = chain.mine(pay("tx-a", address="addr-2"))

    assert not watcher.poll()
    assert keys(watcher.pending) == [("tx-a", 0)]

    assert watcher.unwatch("addr-2") == frozenset({"addr-1"})

    chain.mine(pay("tx-b", address="addr-2"))
    chain.mine()
    result = watcher.poll()

    assert chain.last_query[0] == ("addr-1", "addr-2")
    assert keys(result.confirmed) == [("tx-a", 0)]
    assert result.confirmed[0].block == block
    assert result.confirmed[0].confirmations == 3
    assert watcher.pending == ()


def test_a_payment_skipped_while_unwatched_is_picked_up_once_it_is_watched():
    chain = ScriptedChain()
    watcher = DepositWatcher(chain, ["addr-1", "addr-2"], policy=1, reorg_depth=6)
    assert not watcher.poll()

    watcher.unwatch("addr-2")
    chain.mine(pay("tx-a", address="addr-2"))

    assert not watcher.poll()
    assert watcher.pending == ()

    watcher.watch("addr-2")
    chain.mine()
    result = watcher.poll()

    assert keys(result.confirmed) == [("tx-a", 0)]
    assert result.confirmed[0].confirmations == 2


def test_a_watcher_cannot_retire_its_last_address():
    chain = ScriptedChain()
    watcher = DepositWatcher(chain, ["addr-1", "addr-2"], policy=1)

    with pytest.raises(ValueError):
        watcher.unwatch("addr-1", "addr-2")

    assert watcher.addresses == frozenset({"addr-1", "addr-2"})

    watcher.unwatch("addr-2")

    with pytest.raises(ValueError):
        watcher.unwatch("addr-1")

    assert watcher.addresses == frozenset({"addr-1"})


def test_blanks_and_unknown_addresses_leave_the_set_alone():
    chain = ScriptedChain()
    watcher = DepositWatcher(chain, ["addr-1"], policy=1)

    assert watcher.watch("  ", "") == frozenset({"addr-1"})
    assert watcher.watch() == frozenset({"addr-1"})
    assert watcher.unwatch("addr-9", " ") == frozenset({"addr-1"})


def test_the_watched_set_is_not_part_of_the_snapshot():
    chain = ScriptedChain()
    watcher = DepositWatcher(chain, ["addr-1"], policy=1, reorg_depth=3)
    chain.mine(count=2)
    assert not watcher.poll()
    before = watcher.state

    watcher.watch("addr-2")

    assert watcher.state == before
