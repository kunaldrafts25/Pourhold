"""Historical planning inputs and fictional records for the expanded demo queue."""

import csv
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from backend.app.models import LoadRecord, LoadStatus, OrderRecord

ORDERS = Path(__file__).with_name("data") / "quebec_orders.csv"


@dataclass(frozen=True)
class Order:
    instance: str
    day_id: int
    quantity_m3: Decimal
    load_size_m3: Decimal
    interval_min: int

    @property
    def external_id(self) -> str:
        return f"{self.instance}-O{self.day_id:02}"

    def split_loads(self, default_size: Decimal = Decimal(0)) -> list[Decimal]:
        size = self.load_size_m3 or default_size
        if not size:
            return []
        remaining = self.quantity_m3
        volumes = []
        while remaining > 0:
            volume = min(remaining, size)
            volumes.append(volume)
            remaining -= volume
        return volumes

    @property
    def planned_load_volumes(self) -> list[Decimal]:
        return self.split_loads()


def read_orders() -> list[Order]:
    with ORDERS.open(newline="", encoding="utf-8") as source:
        return [Order(row["instance"], int(row["order_day_id"]), Decimal(row["ordered_quantity_m3"]),
                      Decimal(row["default_load_size_m3"]), int(row["load_interval_min"]))
                for row in csv.DictReader(source)]


def expanded_queue(now: datetime) -> tuple[list[OrderRecord], list[LoadRecord]]:
    rows = read_orders()
    # Start with a two-load Tower B order so a caller can safely demonstrate a correction.
    rows.sort(key=lambda row: row.external_id != "cdp_o5_06d-O02")
    sites = (("Tower B Annex", "TOWER_B_ANNEX"), ("Depot Block C", "DEPOT_C"),
             ("Market Podium", "MARKET_PODIUM"), ("Metro Pier D", "METRO_PIER_D"))
    grades = ("M40", "M30", "M35", "M25")
    orders, loads = [], []
    stamp = now.isoformat()
    for index, row in enumerate(rows):
        order_id = f"RMC-{420 + index}"
        site, site_code = ("Tower B", "TOWER_B") if index == 0 else sites[(index - 1) % len(sites)]
        grade = grades[index % len(grades)]
        orders.append(OrderRecord(
            order_id=order_id, org_id="demo-rmc", plant_id="PLANT-01", site_name=site,
            site_code=site_code, mix_grade=grade, total_volume_m3=float(row.quantity_m3),
            customer_name=f"Fictional demo · {site}", status="ACTIVE", created_at=stamp, updated_at=stamp,
        ))
        interval = row.interval_min or 30
        first_window = now.replace(hour=7, minute=0, second=0, microsecond=0) + timedelta(minutes=index * 25)
        for sequence, volume in enumerate(row.split_loads(Decimal("7.5")), start=1):
            status: LoadStatus = "QUEUED"
            if sequence == 1 and index % 4 == 0:
                status = "IN_TRANSIT"
            elif sequence == 1 and index % 4 == 1:
                status = "BATCHING"
            window_start = first_window + timedelta(minutes=(sequence - 1) * interval)
            window_end = window_start + timedelta(minutes=min(interval, 30))
            loads.append(LoadRecord(
                load_id=f"{order_id}-L{sequence}", order_id=order_id, org_id="demo-rmc", plant_id="PLANT-01",
                load_seq=sequence, volume_m3=float(volume), mix_grade=grade, status=status,
                batch_started_at=(now - timedelta(minutes=5)).isoformat() if status != "QUEUED" else None,
                scheduled_window=f"{window_start:%H:%M}-{window_end:%H:%M} UTC", version=1, updated_at=stamp,
            ))
    return orders, loads
