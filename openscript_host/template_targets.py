"""Confirmed-bar exit coordination for an explicitly template-managed sandbox run."""

import json
import math
import os
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

SUPPORTED_UNITS = ("Points", "Ticks", "Percentage", "Currency (INR)")


def positive(value, *, zero=False, whole=False):
    if type(value) not in (int, float) or not 0 <= value <= 100_000_000:
        raise ValueError("Template quantities and distances must be finite non-negative numbers")
    if (not zero and not value) or (whole and int(value) != value):
        raise ValueError("Template requires positive distances and whole quantities")
    return int(value) if whole else float(value)


def snapshot(template_id, name, script, config):
    """Copy only validated parameters that this execution path understands."""
    if script != "buysell_template.oscript" or config.get("entryStrategy") != script:
        raise ValueError("Managed templates require the linked buysell_template.oscript strategy")
    if config.get("tif") != "DAY" or config.get("units") not in SUPPORTED_UNITS:
        raise ValueError("Managed templates require DAY and a supported parameter unit")
    more = config.get("more") or {}
    if more.get("shadow", "none") != "none" or any(
        value for key, value in more.items() if key != "shadow"
    ):
        raise ValueError("The selected More settings are unsupported by managed templates")
    qty = positive(config.get("quantity"), whole=True)
    raw = config.get("targets")
    if not isinstance(raw, list) or not 1 <= len(raw) <= 30:
        raise ValueError("Configure one to thirty targets")
    rows = []
    for row in raw:
        units = positive(row.get("quantity"), whole=True)
        loss = positive(row.get("loss"))
        profit = positive(row.get("profit"))
        selection = row.get("selection")
        saved = row.get("stop")
        if selection == "default":
            raise ValueError("Choose a specific stop strategy or None for this target")
        if selection != "none" and not isinstance(saved, dict):
            raise ValueError("The target is missing its saved stop strategy configuration")
        stop = None
        if selection != "none":
            unit = saved.get("units")
            if unit not in SUPPORTED_UNITS or saved.get("enabled"):
                raise ValueError("Unsupported stop units or simulated stop")
            trigger = positive(saved.get("trigger"), zero=True)
            plus = positive(saved.get("plus"), zero=True)
            if plus and plus >= trigger:
                raise ValueError("Breakeven Plus must be smaller than its trigger")
            steps = saved.get("steps")
            if not isinstance(steps, list) or len(steps) > 3:
                raise ValueError("Choose up to three trailing steps")
            valid_steps = []
            threshold = 0
            for step in steps:
                clean = {key: positive(step.get(key)) for key in ("loss", "trigger", "frequency")}
                if clean["trigger"] <= threshold:
                    raise ValueError("Trailing triggers must increase")
                threshold = clean["trigger"]
                valid_steps.append(clean)
            stop = {"units": unit, "trigger": trigger, "plus": plus, "steps": valid_steps}
        rows.append(
            {
                "id": uuid4().hex,
                "quantity": units,
                "loss": loss,
                "profit": profit,
                "selection": selection,
                "stop": stop,
            }
        )
    if sum(row["quantity"] for row in rows) != qty:
        raise ValueError("Target quantities must add up to the template order quantity")
    return {
        "id": template_id,
        "name": name,
        "script": script,
        "quantity": qty,
        "units": config["units"],
        "tif": "DAY",
        "targets": rows,
        "more": more,
    }


@dataclass
class Target:
    spec: dict
    allocated: int = 0
    exited: int = 0
    reserved: int = 0
    entry: float = 0
    initial_stop: float = 0
    stop: float = 0
    profit: float = 0
    extreme: float = 0
    anchor: float = 0
    breakeven: bool = False
    step: int = 0
    order_id: str | None = None
    status: str = "unallocated"

    @property
    def remaining(self):
        return self.allocated - self.exited


class TargetCoordinator:
    """One working order across entry, target exits and whole-position exits.

    All decisions run on the child runner's order thread. The paper endpoint
    separately checks the actual account position and working orders under the
    sandbox position lock before accepting any new order.
    """

    def __init__(self, config, instrument):
        self.config = config
        self.tick = instrument.get("tickSize")
        self.lot = instrument.get("lotSize")
        self.multiplier = instrument.get("pointValue")
        if not self.tick or not self.lot:
            raise ValueError("Managed targets require verified instrument lot and tick sizes")
        self.targets = [Target(row) for row in config["targets"]]
        if any(row.spec["quantity"] % self.lot for row in self.targets):
            raise ValueError("Each target quantity must match the instrument lot size")
        units = {
            config["units"],
            *(row.spec["stop"]["units"] for row in self.targets if row.spec["stop"]),
        }
        if "Currency (INR)" in units and not self.multiplier:
            raise ValueError("Currency targets require a verified instrument contract multiplier")
        self.side = 0
        self.pending = None
        self.close_requested = False
        self.halted = False
        self.uncertain = False
        self.journal = None

    def persist(self):
        if self.journal is None:
            return
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.journal.with_suffix(".tmp")
        state = {
            "template": self.config["id"],
            "side": self.side,
            "close_requested": self.close_requested,
            "halted": self.halted,
            "uncertain": self.uncertain,
            "pending": self.pending,
            "targets": [{**asdict(row), "remaining": row.remaining} for row in self.targets],
        }
        with temporary.open("w", encoding="utf-8") as stream:
            json.dump(state, stream, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(self.journal)

    def set_journal(self, deployment):
        from services.openscript_deployment import is_deployment_id

        if not is_deployment_id(deployment):
            raise ValueError("Invalid managed deployment identity")
        self.journal = Path("log") / "strategies" / "openscript-targets" / f"{deployment}.json"
        if self.journal.exists():
            previous = json.loads(self.journal.read_text(encoding="utf-8"))
            if not isinstance(previous, dict) or previous.get("uncertain"):
                raise ValueError(
                    "This deployment has an uncertain prior submission in its target journal"
                )

    @property
    def quantity(self):
        return sum(row.remaining for row in self.targets)

    def reset(self, side):
        self.targets = [Target(row) for row in self.config["targets"]]
        self.side = side

    def distance(self, row, value, units):
        if units == "Ticks":
            return value * self.tick
        if units == "Percentage":
            return value * row.entry / 100
        if units == "Currency (INR)":
            return value / (row.allocated * self.multiplier)
        return value

    def tick_price(self, value):
        # Round toward the more protective or more demanding price.
        scaled = value / self.tick
        ticks = math.ceil(scaled - 1e-9) if self.side > 0 else math.floor(scaled + 1e-9)
        return ticks * self.tick

    def entry_fill(self, size, price):
        for row in self.targets:
            used = min(size, row.spec["quantity"] - row.allocated)
            if not used:
                continue
            old = row.allocated
            row.allocated += used
            row.entry = (row.entry * old + price * used) / row.allocated
            row.initial_stop = self.tick_price(
                row.entry - self.side * self.distance(row, row.spec["loss"], self.config["units"])
            )
            row.profit = self.tick_price(
                row.entry + self.side * self.distance(row, row.spec["profit"], self.config["units"])
            )
            if (
                min(row.initial_stop, row.profit) <= 0
                or self.side * (row.entry - row.initial_stop) <= 0
            ):
                raise ValueError("The fill produced an invalid target or protective stop price")
            row.stop = row.initial_stop
            row.extreme = row.anchor = row.entry
            row.status = "active"
            size -= used
        if size:
            raise ValueError("Confirmed entry exceeds the configured targets")

    def update(self, row, price):
        best = max if self.side > 0 else min
        row.extreme = best(row.extreme, price)
        stop = row.spec["stop"]
        if not stop:
            return
        gain = self.side * (row.extreme - row.entry)

        def distance(value):
            return self.distance(row, value, stop["units"])

        if not row.breakeven and stop["trigger"] and gain >= distance(stop["trigger"]):
            row.breakeven = True
            candidate = self.tick_price(row.entry + self.side * distance(stop["plus"]))
            row.stop = best(row.stop, candidate)
        step = max(
            (i for i, item in enumerate(stop["steps"], 1) if gain >= distance(item["trigger"])),
            default=0,
        )
        if step:
            rule = stop["steps"][step - 1]
            if step > row.step or self.side * (row.extreme - row.anchor) >= distance(
                rule["frequency"]
            ):
                candidate = self.tick_price(row.extreme - self.side * distance(rule["loss"]))
                row.stop = best(row.stop, candidate)
                row.step, row.anchor = step, row.extreme

    def triggered(self, price):
        if self.halted or self.pending or self.close_requested:
            return None
        hit = None
        for index, row in enumerate(self.targets):
            if not row.remaining:
                continue
            # Test the already effective stop before tightening it with this close.
            if self.side * (price - row.stop) <= 0 or self.side * (price - row.profit) >= 0:
                if hit is None:
                    hit = index
            else:
                self.update(row, price)
        return hit

    def reserve(self, index):
        if self.pending:
            raise ValueError("An order already owns the available exit reservation")
        affected = self.targets if index is None else [self.targets[index]]
        for row in affected:
            row.reserved = row.remaining
            if row.reserved:
                row.status = "reserved"
        return sum(row.reserved for row in affected)

    def exit_fill(self, count):
        for row in self.targets:
            used = min(row.reserved, count)
            if not used:
                continue
            row.reserved -= used
            row.exited += used
            row.status = (
                "working" if row.reserved else ("closed" if not row.remaining else "active")
            )
            count -= used
        if count:
            raise ValueError("Exit fill exceeded its target reservation")

    def release(self, status):
        for row in self.targets:
            if row.reserved:
                row.reserved = 0
                row.status = status if row.remaining else "closed"
        self.pending = None


class SandboxTemplateClient:
    """Keep managed orders in the paper pipe independently of global toggles."""

    def __init__(self, client, deployment):
        self.client = client
        self.deployment = deployment
        self.expected = 0

    def __getattr__(self, name):
        return getattr(self.client, name)

    def request(self, operation, **data):
        return self.client._post(
            "openscript-template-order",
            {
                "apikey": self.client.api_key,
                "deployment": self.deployment,
                "operation": operation,
                **data,
            },
        )

    def placeorder(self, **order):
        if order.get("price_type") != "MARKET":
            return {"status": "error", "message": "Managed Sandbox supports market execution only"}
        return self.request(
            "place", expected=self.expected, side=order["action"], quantity=order["quantity"]
        )

    def orderstatus(self, *, order_id, strategy):
        return self.request("status", order_id=order_id)

    def cancelorder(self, *, order_id, strategy):
        return self.request("cancel", order_id=order_id)
