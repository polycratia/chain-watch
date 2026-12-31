"""Follow a set of addresses and report every deposit exactly once."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from .models import (
    Deposit,
    DepositKey,
    InvalidTransfer,
    Transfer,
    confirmations_for,
)
from .policy import ConfirmationPolicy, DepthSpec
from .source import ChainSource
from .state import WatcherState

__all__ = ["DepositWatcher", "PollResult"]


@dataclass(frozen=True, slots=True)
class PollResult:
    """What one poll changed: deposits that matured and deposits that died."""

    confirmed: tuple[Deposit, ...] = ()
    reverted: tuple[Deposit, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.confirmed or self.reverted)


def _clean(addresses: Iterable[str]) -> set[str]:
    cleaned = {address.strip() for address in addresses}
    cleaned.discard("")
    return cleaned


class DepositWatcher:
    """Turn raw transfers from a chain source into deposits.

    Each :meth:`poll` re-reads the bottom of the chain from the source and
    holds every transfer it finds until it reaches the depth the policy
    requires for its asset. The transition from seen to confirmed happens once:
    a transfer that was already reported is never reported again, even if the
    source keeps returning it.

    The read starts at the lowest of the reorg window floor, the block after
    the last tip this watcher polled, and the block of the oldest pending
    transfer, so a poller that slept through more than ``reorg_depth`` blocks
    still sees what was mined while it was away, and a transfer waiting for a
    depth deeper than the window is re-read rather than matured from memory.
    That height is kept as :attr:`last_since_height`, so a caller can see how
    far back a poll actually reached rather than deriving it from the window.
    The query carries the watched addresses plus every address still holding a
    pending or revertible entry, so an address dropped from the watched set —
    by :meth:`unwatch` or by resuming with a shorter list — is followed until
    its entries settle instead of losing them to an answer that was never
    asked about it. Payments arriving on such an address are not credited;
    only the entries already held are followed.

    A chain can also take blocks back. While a deposit is still inside the
    reorg window, its block is checked against what the source reports now; if
    the block is gone, or the transfer moved elsewhere, the deposit comes back
    as ``reverted`` and the caller can withdraw the credit. A transfer that is
    mined again is held from scratch and confirms a second time, but never in
    the poll that reverted it: credits and withdrawals of one key strictly
    alternate across polls. Below the window a deposit is final: never
    reverted, never reported twice.

    Identity is the transfer's ``DepositKey``, the ``(tx_id, output_index)``
    pair, so duplicated blocks and sources that replay ranges they already
    served change nothing. Memory alone would lose that across a restart, so
    the bookkeeping is available as :attr:`state` and can be handed back to the
    constructor to resume where the previous process stopped.
    """

    def __init__(
        self,
        source: ChainSource,
        addresses: Iterable[str],
        *,
        policy: DepthSpec = 1,
        start_height: int = 0,
        reorg_depth: int | None = None,
        state: WatcherState | None = None,
    ) -> None:
        """Watch ``addresses`` on ``source``, resuming from ``state`` if given.

        ``start_height`` and ``state`` are mutually exclusive, but zero is the
        default: a ``start_height=0`` passed beside a state cannot be told
        apart from one that was never passed, so it is not refused and the
        snapshot's own ``start_height`` is adopted. Treating it as an explicit
        floor instead would drop the floor of a resumed watcher to zero and
        widen every read below the height the snapshot was taken from.
        """
        watched = _clean(addresses)
        if not watched:
            raise ValueError("at least one address is required")
        if state is not None:
            if start_height:
                raise ValueError("pass either start_height or state, not both")
            start_height = state.start_height
        if start_height < 0:
            raise ValueError(f"start_height must not be negative: {start_height}")

        self._policy = ConfirmationPolicy.coerce(policy)
        if reorg_depth is None:
            reorg_depth = self._policy.max_depth
        elif reorg_depth < 1:
            raise ValueError(f"reorg_depth must be at least 1: {reorg_depth}")

        self._source = source
        self._addresses = watched
        self._reorg_depth = reorg_depth
        self._start_height = start_height
        self._last_tip: int | None = None
        self._last_since_height: int | None = None
        self._pending: dict[DepositKey, Transfer] = {}
        self._reported: dict[DepositKey, Deposit] = {}
        self._settled: set[DepositKey] = set()
        if state is not None:
            self._last_tip = state.last_tip
            self._pending.update((t.key, t) for t in state.pending)
            self._reported.update((d.key, d) for d in state.reported)
            self._settled.update(state.settled)

    @property
    def addresses(self) -> frozenset[str]:
        return frozenset(self._addresses)

    def watch(self, *addresses: str) -> frozenset[str]:
        """Add ``addresses`` to the watched set and return the new set.

        A newly watched address is read from the same floor as every other, so
        the next poll sees it from the range it was going to read anyway, not
        from the start of the chain. Nothing already held changes.
        """
        self._addresses |= _clean(addresses)
        return self.addresses

    def unwatch(self, *addresses: str) -> frozenset[str]:
        """Drop ``addresses`` from the watched set and return the new set.

        Entries already held on a dropped address are followed until they
        confirm, revert or settle, the way they are for a watcher resumed with
        a shorter list. New payments arriving on it are not credited.

        Retiring the last address is refused, as an empty set is at
        construction: a watcher with nothing to watch would drop whatever it
        still holds.
        """
        remaining = self._addresses - _clean(addresses)
        if not remaining:
            raise ValueError("at least one address is required")
        self._addresses = remaining
        return self.addresses

    @property
    def policy(self) -> ConfirmationPolicy:
        return self._policy

    @property
    def reorg_depth(self) -> int:
        """How many blocks below the tip stay revertible."""
        return self._reorg_depth

    @property
    def last_tip(self) -> int | None:
        """Height of the tip the last poll saw, or ``None`` before the first."""
        return self._last_tip

    @property
    def last_since_height(self) -> int | None:
        """Height the last poll read from, or ``None`` before the first.

        ``None`` says this process has not polled yet, not that a poll read
        without a floor. It is a property of the watcher object rather than of
        the bookkeeping, so a watcher resumed from a snapshot reports ``None``
        until it polls, however far the chain it resumes on has moved; the
        first poll then reports a real height like any other.
        """
        return self._last_since_height

    @property
    def pending(self) -> tuple[Transfer, ...]:
        """Seen transfers that are not deep enough to be reported yet."""
        return tuple(sorted(self._pending.values(), key=_transfer_order))

    @property
    def revertible(self) -> tuple[Deposit, ...]:
        """Reported deposits still shallow enough to be taken back."""
        return tuple(
            sorted(
                self._reported.values(),
                key=lambda deposit: _transfer_order(deposit.transfer),
            )
        )

    @property
    def settled(self) -> frozenset[DepositKey]:
        """Keys that were notified and are now below the reorg window."""
        return frozenset(self._settled)

    @property
    def state(self) -> WatcherState:
        """A snapshot that resumes the watcher without notifying twice."""
        return WatcherState(
            start_height=self._start_height,
            pending=self.pending,
            reported=self.revertible,
            settled=tuple(sorted(self._settled)),
            last_tip=self._last_tip,
        )

    def _read_floor(self, floor: int) -> int:
        since = floor
        if self._last_tip is not None:
            since = min(since, self._last_tip + 1)
        for transfer in self._pending.values():
            since = min(since, transfer.block.height)
        return max(self._start_height, since)

    def _query_addresses(self) -> list[str]:
        # An entry on an address no longer watched would be reverted by the
        # silence of a source that was never asked about it.
        asked = set(self._addresses)
        asked.update(transfer.address for transfer in self._pending.values())
        asked.update(deposit.address for deposit in self._reported.values())
        return sorted(asked)

    def poll(self) -> PollResult:
        """Fetch from the source and report what confirmed and what vanished.

        Raises :class:`InvalidTransfer`, leaving :attr:`state` as it was, if
        the answer gives one key two different transfers.
        """
        tip = self._source.tip()
        floor = max(self._start_height, tip.height - self._reorg_depth + 1)
        since_height = self._read_floor(floor)
        self._last_since_height = since_height
        held_keys = set(self._pending) | set(self._reported)

        seen: dict[DepositKey, Transfer] = {}
        for transfer in self._source.transfers(
            addresses=self._query_addresses(), since_height=since_height
        ):
            # Checked before the address filter, which would otherwise hide a
            # copy that differs by naming an address nobody watches.
            first = seen.get(transfer.key)
            if first is not None and first != transfer:
                raise InvalidTransfer(
                    f"source gave two different transfers for {transfer.key!r}"
                )
            if transfer.address not in self._addresses and transfer.key not in held_keys:
                continue
            seen[transfer.key] = transfer

        # The read reaches below every pending block and covers every address
        # holding one, so a key the answer no longer holds is a key the chain
        # dropped.
        for key in [key for key in self._pending if key not in seen]:
            del self._pending[key]

        reverted: list[Deposit] = []
        for key, deposit in list(self._reported.items()):
            if deposit.block.height < floor:
                continue
            current = seen.get(key)
            if current is not None and current.block == deposit.block:
                continue
            del self._reported[key]
            reverted.append(deposit)

        for key, transfer in seen.items():
            if key not in self._reported and key not in self._settled:
                self._pending[key] = transfer

        # A key reverted here waits in pending until the next poll: a
        # withdrawal and the credit that replaces it must never arrive
        # together, or a caller applying the result in order would end up
        # crediting a key it is about to take back.
        held = {deposit.key for deposit in reverted}

        confirmed: list[Deposit] = []
        for key, transfer in list(self._pending.items()):
            if key in held:
                continue
            confirmations = confirmations_for(transfer.block, tip)
            if not self._policy.is_confirmed(transfer.asset, confirmations):
                continue
            del self._pending[key]
            deposit = Deposit(transfer=transfer, confirmations=confirmations)
            self._reported[key] = deposit
            confirmed.append(deposit)

        for key, deposit in list(self._reported.items()):
            if deposit.block.height < floor:
                del self._reported[key]
                self._settled.add(key)

        self._last_tip = tip.height
        confirmed.sort(key=lambda deposit: _transfer_order(deposit.transfer))
        reverted.sort(key=lambda deposit: _transfer_order(deposit.transfer))
        return PollResult(tuple(confirmed), tuple(reverted))


def _transfer_order(transfer: Transfer) -> tuple[int, str, int]:
    return (transfer.block.height, transfer.tx_id, transfer.output_index)
