"""Prepared-portion inventory and its reversible consumption ledger."""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta

import clock
import db
import settings as app_settings
from errors import UserMessage

EPSILON = 0.000001


class PreparedConflict(UserMessage, RuntimeError):
    pass


def _now() -> str:
    """The current UTC instant as ISO text, from the household clock's
    patchable source, so a batch's prepared_at and its household date agree
    with clock.today()."""
    return clock._utcnow().isoformat()


def _today() -> str:
    return clock.today_iso()


def shelf_life_days(*, frozen: bool = False) -> int:
    """Days a batch keeps: `prepared_shelf_life_days` (fallback 4) or
    `frozen_shelf_life_days` (fallback 90)."""
    shelf_key = "frozen_shelf_life_days" if frozen else "prepared_shelf_life_days"
    fallback = 90 if frozen else 4
    return int(app_settings.kv_get(shelf_key) or fallback)


def _expiry(*, frozen: bool, prepared_at: str | None = None) -> str:
    days = shelf_life_days(frozen=frozen)
    # prepared_at is a UTC timestamp; the shelf life counts household days.
    base = clock.date_of(prepared_at) if prepared_at else clock.today()
    return (base + timedelta(days=days)).isoformat()


# --- dated lots ---------------------------------------------------------------
#
# The planner and the shopping list both ask "are there prepared portions
# of this recipe on day x?". Portions are counted in lots that share their
# dates, never as one undated total, so an expired portion is never planned
# and shopping never counts on one.
#
# * A real lot is an active prepared batch (list_active). Its portions exist
#   now: usable from the household's today until its expires_on.
# * A virtual lot is the surplus of a fresh cook planned on day d (yield
#   minus the servings eaten): usable from d + 1, expiring on
#   d + prepared_shelf_life_days, the rule _expiry applies to a real batch.
# * A lot is usable on day x when usable_from <= x <= expires_on (no
#   expires_on: no expiry recorded, never expires, as in available()).
# * Portions are drawn in the order consume() takes them from real batches:
#   chilled before frozen, then earliest expiry (no expiry last), then
#   oldest. One order for the planner, shopping and the cook, so what they
#   count on is what a cook will find. All or nothing: a meal either eats
#   prepared portions or is cooked fresh (meal_service.patch_slot).
# * A virtual lot (the planner) is usable from d + 1. Shopping makes the
#   surplus usable from d itself, so a later meal the same day is served
#   from the same batch, as a cook would.


@dataclass
class Lot:
    portions: float
    made_on: date
    expires_on: date | None
    usable_from: date
    batch_id: int | None = None     # None: virtual (planned, not cooked)
    frozen: bool = False

    def usable_on(self, day: date) -> bool:
        return (
            self.portions > EPSILON
            and self.usable_from <= day
            and (self.expires_on is None or day <= self.expires_on)
        )


class Lots:
    """The dated lots of one recipe."""

    def __init__(self, lots: list[Lot] | None = None):
        self.lots: list[Lot] = list(lots or [])

    def available_on(self, day: date) -> float:
        return sum(lot.portions for lot in self.lots if lot.usable_on(day))

    def covers(self, day: date, portions: float) -> bool:
        return self.available_on(day) + EPSILON >= portions

    def draw(self, day: date, portions: float) -> list[tuple[Lot, float]]:
        """Take `portions` from the lots usable on `day` in consume()'s
        order: chilled before frozen, then earliest expiry (no expiry last),
        then oldest. All or nothing: raises ValueError, taking nothing,
        unless covers(day, portions)."""
        if not self.covers(day, portions):
            raise ValueError("not enough usable prepared portions")
        usable = sorted(
            (lot for lot in self.lots if lot.usable_on(day)),
            # Stable: real lots arrive in list_active()'s order, which is
            # consume()'s ORDER BY (frozen, expiry, prepared_at).
            key=lambda lot: (
                lot.frozen, lot.expires_on is None,
                lot.expires_on or date.max, lot.made_on,
            ),
        )
        taken: list[tuple[Lot, float]] = []
        remaining = float(portions)
        for lot in usable:
            if remaining <= EPSILON:
                break
            take = min(lot.portions, remaining)
            lot.portions -= take
            remaining -= take
            taken.append((lot, take))
        return taken

    def add_fresh(self, made_on: date, portions: float, *,
                  shelf_life: int, usable_from: date | None = None
                  ) -> Lot | None:
        """The virtual lot of a fresh cook planned on `made_on`: usable from
        `usable_from` (default made_on + 1, the planner's rule), expiring on
        made_on + shelf_life."""
        if portions <= EPSILON:
            return None
        lot = Lot(
            portions=float(portions),
            made_on=made_on,
            expires_on=made_on + timedelta(days=shelf_life),
            usable_from=(
                made_on + timedelta(days=1)
                if usable_from is None else usable_from
            ),
        )
        self.lots.append(lot)
        return lot


def real_lots() -> dict[int, Lots]:
    """recipe id -> the Lots of its active batches, dated by the household
    clock. Already-expired batches are kept: they are usable on no day."""
    today = clock.today()
    tz = clock.zone()
    out: dict[int, Lots] = {}
    for item in list_active():
        made_on = (
            clock.date_of(item["prepared_at"], tz)
            if item.get("prepared_at") else today
        )
        out.setdefault(int(item["recipe_id"]), Lots()).lots.append(Lot(
            portions=float(item["portions_remaining"]),
            made_on=made_on,
            expires_on=(
                date.fromisoformat(item["expires_on"])
                if item["expires_on"] else None
            ),
            usable_from=today,
            batch_id=int(item["id"]),
            frozen=bool(item["frozen"]),
        ))
    return out


def batches_to_cook(rows, lots: Lots, *, recipe_yield: float,
                    shelf_life: int) -> int:
    """Whole batches to buy for one recipe's planned rows.

    rows: (date, servings) in plan order (date, then slot). A row eats
    prepared portions when the lots usable on its date cover it; otherwise it
    is cooked fresh, as meal_service cooks: max(yield, servings) servings,
    i.e. max(yield, servings) / yield of a batch, scaled exactly. Its surplus
    (max(0, yield - servings)) becomes a virtual lot, usable from that same
    day by the later meals. The fractions of the fresh rows are summed and
    rounded up once, to whole batches to buy. `lots` is consumed.
    """
    recipe_yield = max(float(recipe_yield or 1), 0.1)
    batches = 0.0
    for day, servings in rows:
        servings = float(servings or 0)
        if servings <= EPSILON:
            continue
        if lots.covers(day, servings):
            lots.draw(day, servings)
            continue
        batches += max(recipe_yield, servings) / recipe_yield
        lots.add_fresh(
            day, max(0.0, recipe_yield - servings), shelf_life=shelf_life,
            usable_from=day,
        )
    return max(0, math.ceil(batches - EPSILON))


def available(recipe_id: int, *, conn=None) -> float:
    c = conn or db._conn()
    row = c.execute(
        "SELECT COALESCE(SUM(portions_remaining), 0) AS total "
        "FROM prepared_batches WHERE recipe_id = ? AND discarded_at IS NULL "
        "AND portions_remaining > ? "
        "AND (expires_on IS NULL OR expires_on >= ?)",
        (recipe_id, EPSILON, _today()),
    ).fetchone()
    return float(row["total"] or 0)


def list_active(recipe_id: int | None = None) -> list[dict]:
    where = (
        "WHERE pb.discarded_at IS NULL AND pb.portions_remaining > ?"
    )
    params: list[object] = [EPSILON]
    if recipe_id is not None:
        where += " AND pb.recipe_id = ?"
        params.append(recipe_id)
    rows = db._conn().execute(
        "SELECT pb.*, r.name AS recipe_name, r.kcal, r.protein_g "
        "FROM prepared_batches pb JOIN recipes r ON r.id = pb.recipe_id "
        f"{where} "
        "ORDER BY pb.frozen, (pb.expires_on IS NULL), pb.expires_on, pb.prepared_at",
        params,
    ).fetchall()
    today = _today()
    items = []
    for row in rows:
        item = dict(row)
        item["expired"] = bool(
            item["expires_on"] and item["expires_on"] < today
        )
        items.append(item)
    return items


def create_batch(
    c,
    *,
    recipe_id: int,
    source_cook_event_id: int,
    portions_total: float,
    portions_remaining: float,
    frozen: bool = False,
    expires_on: str | None = None,
) -> dict | None:
    if portions_remaining <= EPSILON:
        return None
    prepared_at = _now()
    if not expires_on:
        expires_on = _expiry(frozen=frozen, prepared_at=prepared_at)
    cur = c.execute(
        "INSERT INTO prepared_batches "
        "(recipe_id, source_cook_event_id, portions_total, portions_remaining, "
        " prepared_at, expires_on, frozen) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            recipe_id,
            source_cook_event_id,
            portions_total,
            portions_remaining,
            prepared_at,
            expires_on,
            1 if frozen else 0,
        ),
    )
    row = c.execute(
        "SELECT * FROM prepared_batches WHERE id = ?", (cur.lastrowid,)
    ).fetchone()
    return dict(row)


def consume(c, *, recipe_id: int, portions: float, cook_event_id: int) -> list[dict]:
    remaining = float(portions)
    batches = c.execute(
        "SELECT * FROM prepared_batches "
        "WHERE recipe_id = ? AND discarded_at IS NULL AND portions_remaining > ? "
        "AND (expires_on IS NULL OR expires_on >= ?) "
        "ORDER BY frozen, (expires_on IS NULL), expires_on, prepared_at",
        (recipe_id, EPSILON, _today()),
    ).fetchall()
    if sum(float(batch["portions_remaining"]) for batch in batches) + EPSILON < remaining:
        raise PreparedConflict("not enough prepared portions")

    consumed: list[dict] = []
    for batch in batches:
        if remaining <= EPSILON:
            break
        take = min(float(batch["portions_remaining"]), remaining)
        updated = max(0.0, float(batch["portions_remaining"]) - take)
        c.execute(
            "UPDATE prepared_batches SET portions_remaining = ?, version = version + 1 "
            "WHERE id = ?",
            (updated, batch["id"]),
        )
        c.execute(
            "INSERT INTO prepared_movements "
            "(cook_event_id, batch_id, delta_portions, kind, created_at) "
            "VALUES (?, ?, ?, 'consume', ?)",
            (cook_event_id, batch["id"], -take, _now()),
        )
        consumed.append({
            "batch_id": batch["id"],
            "portions": take,
            "expires_on": batch["expires_on"],
            "frozen": bool(batch["frozen"]),
        })
        remaining -= take
    return consumed


def undo_event(c, event) -> dict:
    """Reverse prepared inventory effects before pantry restoration."""
    restored: list[dict] = []
    source = c.execute(
        "SELECT * FROM prepared_batches WHERE source_cook_event_id = ?",
        (event["id"],),
    ).fetchone()
    if source:
        expected = max(
            0.0,
            float(event["prepared_servings"] or 0) - float(event["servings"] or 0),
        )
        if (
            source["discarded_at"] is not None
            or abs(float(source["portions_remaining"]) - expected) > EPSILON
        ):
            raise PreparedConflict(
                "prepared portions from this cook were already used or edited"
            )
        c.execute(
            "UPDATE prepared_batches SET discarded_at = ?, portions_remaining = 0, "
            "version = version + 1 WHERE id = ?",
            (_now(), source["id"]),
        )

    movements = c.execute(
        "SELECT pm.*, pb.discarded_at, pb.portions_total, "
        "pb.portions_remaining FROM prepared_movements pm "
        "JOIN prepared_batches pb ON pb.id = pm.batch_id "
        "WHERE pm.cook_event_id = ? AND pm.kind = 'consume' ORDER BY pm.id",
        (event["id"],),
    ).fetchall()
    already_restored = c.execute(
        "SELECT 1 FROM prepared_movements "
        "WHERE cook_event_id = ? AND kind = 'restore' LIMIT 1",
        (event["id"],),
    ).fetchone()
    if movements and not already_restored:
        for movement in movements:
            if movement["discarded_at"] is not None:
                raise PreparedConflict("the prepared batch was discarded")
            amount = -float(movement["delta_portions"])
            if (
                float(movement["portions_remaining"]) + amount
                > float(movement["portions_total"]) + EPSILON
            ):
                raise PreparedConflict(
                    "the prepared batch was edited after this meal"
                )
            c.execute(
                "UPDATE prepared_batches SET portions_remaining = "
                "portions_remaining + ?, version = version + 1 WHERE id = ?",
                (amount, movement["batch_id"]),
            )
            c.execute(
                "INSERT INTO prepared_movements "
                "(cook_event_id, batch_id, delta_portions, kind, "
                " reverses_movement_id, created_at) "
                "VALUES (?, ?, ?, 'restore', ?, ?)",
                (
                    event["id"],
                    movement["batch_id"],
                    amount,
                    movement["id"],
                    _now(),
                ),
            )
            restored.append({
                "batch_id": movement["batch_id"],
                "portions": amount,
            })
    return {
        "restored": restored,
        "discarded_created_batch": bool(source),
    }


def update_batch(
    batch_id: int,
    *,
    portions_remaining: float | None = None,
    expires_on: str | None = None,
    frozen: bool | None = None,
    discard: bool = False,
) -> dict | None:
    with db.tx() as c:
        row = c.execute(
            "SELECT * FROM prepared_batches WHERE id = ? AND discarded_at IS NULL",
            (batch_id,),
        ).fetchone()
        if not row:
            return None
        remaining = (
            float(row["portions_remaining"])
            if portions_remaining is None
            else float(portions_remaining)
        )
        if remaining < 0 or remaining > float(row["portions_total"]) + EPSILON:
            raise ValueError("remaining portions are outside this batch")
        next_frozen = bool(row["frozen"]) if frozen is None else bool(frozen)
        next_expiry = row["expires_on"] if expires_on is None else expires_on
        if frozen is not None and frozen != bool(row["frozen"]) and expires_on is None:
            next_expiry = _expiry(frozen=next_frozen)
        discarded_at = _now() if discard or remaining <= EPSILON else None
        if discard:
            remaining = 0
        c.execute(
            "UPDATE prepared_batches SET portions_remaining = ?, expires_on = ?, "
            "frozen = ?, discarded_at = ?, version = version + 1 WHERE id = ?",
            (
                remaining,
                next_expiry,
                1 if next_frozen else 0,
                discarded_at,
                batch_id,
            ),
        )
        updated = c.execute(
            "SELECT * FROM prepared_batches WHERE id = ?", (batch_id,)
        ).fetchone()
    return dict(updated)
