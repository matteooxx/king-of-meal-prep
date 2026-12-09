"""Quantity-aware pantry use for the planner (B1 step 9, Decision 5).

A VirtualPantry is the planner's copy of the pantry for one proposal (or
one Swap request). It is built once from the active pantry rows and then
depleted, in this order:

1. by the week's kept future rows (preserved, manual, locked, not yet
   cooked, today and later), in date and slot order;
2. by each fresh pick as plan_week makes it, repeats included.

Picks served from prepared portions draw nothing (cooking already did).
Past rows draw nothing either: what was cooked already left the real
pantry, and a past row that was not cooked never will be.

Overlap of a recipe on day d is the share of its non-optional lines whose
batch quantity is covered by stock usable on d that no earlier claim took.
The batch is what cooking draws (pantry_dao.batch_needs, the same function
consume_for_recipe uses), and a line is covered when every bit of its
canonical need is there; stock is drawn in consume_for_recipe's order,
earliest expiry first. Lines that share a canonical key and dimension are
summed into one need, as cooking sums them, and that need counts for each
of its lines.

Fallback: a line whose dimension has no usable stock row of its key in
that dimension (rice in grams, stock counted in pieces), or whose quantity
is not positive ("salt to taste"), is covered when the key is present: some
usable row of that key still holds stock. It claims nothing, since nothing
can be converted.

Expiry bonus: the share of a row's quantity (as at plan time) the batch
would draw from that row, summed over the rows that expire within the
planned week on or after d, capped at 1. A row that expired before d still
counts toward coverage (until B3) but gives no bonus. Once a claim has
taken a row's stock, a later batch draws nothing from it and gets no bonus
for it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Iterable, Optional

from pantry import dao as pantry_dao

# As consume_for_recipe: an amount at or under this is nothing.
EPSILON = 0.000001

WEEKDAY_NAMES = (
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday",
    "Sunday",
)


def _parse_date(value) -> Optional[date]:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


@dataclass
class StockRow:
    """One active pantry row, as the planner sees it."""
    id: int
    key: str
    name: str
    # None when the row has no canonical amount: it then counts only for
    # key presence (consume_for_recipe never draws such a row either).
    dimension: Optional[str]
    quantity: float              # canonical, as at plan time
    remaining: float             # after the virtual claims so far
    expires_raw: Optional[str]   # as stored, for consume_for_recipe's order
    expires_on: Optional[date]

    @property
    def measurable(self) -> bool:
        return self.dimension is not None


@dataclass(frozen=True)
class RecipeNeeds:
    """One batch of one recipe, as needs on the pantry."""
    lines: int                                   # non-optional lines
    needs: tuple[tuple[str, str, float, int], ...]  # (key, dim, qty, lines)
    unquantified: tuple[str, ...]                # keys of lines with no qty


NO_NEEDS = RecipeNeeds(lines=0, needs=(), unquantified=())


@dataclass(frozen=True)
class PantryFit:
    """How one batch of one recipe meets the virtual pantry on one day."""
    covered: int = 0          # lines covered (by quantity or by fallback)
    lines: int = 0            # non-optional lines
    expiry_share: float = 0.0  # 0..1, the expiry bonus before its weight
    expiry_name: Optional[str] = None
    expiry_on: Optional[date] = None

    @property
    def overlap(self) -> float:
        return self.covered / self.lines if self.lines else 0.0

    @property
    def expiry_reason(self) -> Optional[str]:
        if self.expiry_share <= 0 or self.expiry_on is None:
            return None
        weekday = WEEKDAY_NAMES[self.expiry_on.weekday()]
        return f"uses {self.expiry_name} before {weekday}"


NO_FIT = PantryFit()


@dataclass
class VirtualPantry:
    rows: list[StockRow]
    _by_need: dict = field(default_factory=dict, repr=False)
    _by_key: dict = field(default_factory=dict, repr=False)
    _needs_cache: dict = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        # consume_for_recipe's order: ORDER BY (expires_on IS NULL),
        # expires_on; the row id breaks ties so two runs agree.
        self.rows.sort(key=lambda r: (
            r.expires_raw is None, r.expires_raw or "", r.id,
        ))
        for row in self.rows:
            self._by_key.setdefault(row.key, []).append(row)
            if row.measurable:
                self._by_need.setdefault((row.key, row.dimension), []).append(row)

    @classmethod
    def from_items(cls, items: Iterable[dict]) -> "VirtualPantry":
        rows = []
        for item in items:
            quantity = item.get("canonical_quantity")
            dimension = item.get("dimension")
            measurable = quantity is not None and dimension is not None
            amount = max(0.0, float(quantity)) if measurable else 0.0
            rows.append(StockRow(
                id=int(item["id"]),
                key=item["ingredient_key"],
                name=item.get("display_name") or item["ingredient_key"],
                dimension=dimension if measurable else None,
                quantity=amount,
                remaining=amount,
                expires_raw=item.get("expires_on") or None,
                expires_on=_parse_date(item.get("expires_on")),
            ))
        return cls(rows=rows)

    @classmethod
    def from_pantry(cls) -> "VirtualPantry":
        """Every active pantry row (pantry_dao.list_active)."""
        return cls.from_items(pantry_dao.list_active())

    # --- what is usable on a day ------------------------------------------

    def usable(self, rows: list[StockRow], day: date) -> list[StockRow]:
        """The rows usable on `day`, in draw order.

        B1: every active row, whatever its expiry date (a past-dated row
        still covers; it only gets no expiry bonus).
        B3 seam (B3 step 8): exclude the rows whose *entered* expiry date
        is before `day`; estimated and unknown dates stay usable. The
        filter goes here and only here, so coverage, presence and claims
        all follow it.
        """
        return rows

    def _present(self, key: str, day: date) -> bool:
        return any(
            not row.measurable or row.remaining > EPSILON
            for row in self.usable(self._by_key.get(key, []), day)
        )

    # --- one recipe's batch ------------------------------------------------

    def needs_for(self, recipe_id: int, lines: list, batch_scale: float) -> RecipeNeeds:
        """The batch needs of a recipe at batch_scale, cached per recipe and scale.

        lines: the recipe's non-optional ingredient lines (ingredient_key,
        display_name, quantity, unit).
        """
        cache_key = (recipe_id, batch_scale)
        cached = self._needs_cache.get(cache_key)
        if cached is not None:
            return cached
        try:
            needs, unquantified = pantry_dao.batch_needs(lines, batch_scale)
        except ValueError:
            # A non-finite quantity: cooking would refuse it too. The recipe
            # gets no pantry credit rather than failing the whole plan.
            result = RecipeNeeds(lines=len(lines), needs=(), unquantified=())
        else:
            result = RecipeNeeds(
                lines=len(lines),
                needs=tuple(
                    (key, dim, float(need["qty"]), int(need["lines"]))
                    for (key, dim), need in needs.items()
                ),
                unquantified=tuple(unquantified),
            )
        self._needs_cache[cache_key] = result
        return result

    def _draws(self, key: str, dim: str, qty: float, day: date):
        """(rows usable on `day` for this need, [(row, take)], left over),
        in consume_for_recipe's order. Changes nothing."""
        rows = self.usable(self._by_need.get((key, dim), []), day)
        draws = []
        left = qty
        for row in rows:
            if left <= EPSILON:
                break
            take = min(row.remaining, left)
            if take <= 0:
                continue
            draws.append((row, take))
            left -= take
        return rows, draws, left

    def assess(self, needs: RecipeNeeds, day: date, *,
               bonus_until: Optional[date] = None) -> PantryFit:
        """Coverage and expiry bonus of one batch on `day`. Changes nothing.

        bonus_until: the first day after the planned week; None gives no
        expiry bonus (a pick served from prepared portions draws nothing).
        """
        if not needs.lines:
            return NO_FIT
        covered = 0
        share = 0.0
        best = None   # (share of one row, row)
        for key, dim, qty, lines in needs.needs:
            rows, draws, left = self._draws(key, dim, qty, day)
            if not rows:
                # No usable stock row of this key in this dimension.
                if self._present(key, day):
                    covered += lines
                continue
            if left <= EPSILON:
                covered += lines
            if bonus_until is None:
                continue
            for row, take in draws:
                if (
                    row.expires_on is not None
                    and day <= row.expires_on < bonus_until
                    and row.quantity > EPSILON
                ):
                    row_share = take / row.quantity
                    share += row_share
                    if best is None or (
                        row_share, -row.expires_on.toordinal(), -row.id,
                    ) > (best[0], -best[1].expires_on.toordinal(), -best[1].id):
                        best = (row_share, row)
        for key in needs.unquantified:
            if self._present(key, day):
                covered += 1
        return PantryFit(
            covered=covered,
            lines=needs.lines,
            expiry_share=min(1.0, share),
            expiry_name=best[1].name if best else None,
            expiry_on=best[1].expires_on if best else None,
        )

    def claim(self, needs: RecipeNeeds, day: date) -> None:
        """Take one batch's stock out of the virtual pantry, as cooking on
        `day` would: earliest expiry first, as much as there is. Lines that
        fell back to key presence take nothing."""
        for key, dim, qty, _lines in needs.needs:
            _rows, draws, _left = self._draws(key, dim, qty, day)
            for row, take in draws:
                row.remaining = max(0.0, row.remaining - take)
