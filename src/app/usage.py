# Meter CarScan's Gemini requests and report aggregate usage across users.
# Snapshot USD token rates with each attempt so later pricing changes
# cannot change historical estimates. Unknown charges stay unpriced.
# Store calls in a separate partition of the scan table, ordered by UTC.
# The authenticated report queries only the requested range and exposes
# totals without filenames, uploader identities, prompts or model output.
from calendar import monthrange
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

import requests
from boto3.dynamodb.conditions import Key
from pydantic import BaseModel, Field

MODEL = "gemini-4-hydrogen"
PARTITION = "llm#gemini"
PK, SK = "user_email", "sk"
PRICE_KEY = {PK: PARTITION, SK: "prices"}
LAST_KEY = "LastEvaluatedKey"
USD = "USD"
EASTERN = ZoneInfo("America/New_York")


class Rates(BaseModel):
    as_of: str = "2026-12-25"
    source: str = "published"
    # USD per million tokens, standard global online predictions.
    prompt: Decimal = Decimal("1.50")
    cached: Decimal = Decimal("0.075")
    output: Decimal = Decimal("7.50")


class Call(BaseModel):
    started: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    call_id: str = Field(default_factory=lambda: uuid4().hex)
    model: str = MODEL
    response_id: str | None = None
    elapsed_ms: int = 0
    outcome: str = "failed"
    prompt: int | None = None
    cached: int = 0
    output: int | None = None
    reasoning: int = 0
    rates: Rates
    estimated_usd: Decimal | None = None

    def price(self):
        if self.prompt is None or self.output is None or self.cached > self.prompt:
            return
        self.estimated_usd = (
            (self.prompt - self.cached) * self.rates.prompt + self.cached * self.rates.cached
            + (self.output + self.reasoning) * self.rates.output
        ) / 1_000_000

    def save(self, table):
        stamp = self.started.astimezone(timezone.utc).isoformat()  # pylint: disable=no-member
        table.put_item(Item={PK: PARTITION, SK: f"call#{stamp}#{self.call_id}",
                             **self.model_dump(exclude={"started"}), "started": stamp})


def current_rates(table) -> Rates:
    return Rates.model_validate(table.get_item(Key=PRICE_KEY, ConsistentRead=True).get("Item", {}))


def sync_pending(table, pending: Path) -> int:
    """Copy queued records idempotently and cache rates for subsequent desktop scans."""
    rates = current_rates(table)
    pending.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=pending.parent, delete=False, mode="w") as temp:
        temp.write(rates.model_dump_json())
    Path(temp.name).replace(pending.parent / "gemini-prices.json")
    count = 0
    for path in pending.glob("*.json"):
        call = Call.model_validate_json(path.read_bytes())
        call.save(table)
        path.unlink(missing_ok=True)
        count += 1
    return count


class Money(BaseModel):
    currencyCode: str
    units: int = 0
    nanos: int = 0


class Quantity(BaseModel):
    value: Decimal


class Unit(BaseModel):
    unitDescription: str
    unitQuantity: Quantity


class Tier(BaseModel):
    startAmount: Quantity
    listPrice: Money


class Rate(BaseModel):
    tiers: list[Tier]
    unitInfo: Unit


class Price(BaseModel):
    currencyCode: str
    rate: Rate

    def per_million(self) -> Decimal:
        tier, = self.rate.tiers
        info = self.rate.unitInfo
        cost = tier.listPrice
        if (self.currencyCode != USD or cost.currencyCode != USD or tier.startAmount.value
                or "token" not in info.unitDescription.lower() or info.unitQuantity.value <= 0):
            raise ValueError("Unsupported pricing units")
        amount = Decimal(cost.units) + Decimal(cost.nanos) / 1_000_000_000
        if amount <= 0:
            raise ValueError("Invalid token price")
        return amount * 1_000_000 / info.unitQuantity.value


def refresh_prices(table, api_key: str):
    """Replace the complete rate snapshot only after validating all five SKUs."""
    today = datetime.now(EASTERN).date().isoformat()
    previous = current_rates(table)
    if previous.source == "catalog" and previous.as_of == today:
        return
    if not api_key:
        raise ValueError("Missing pricing API key")

    def read(sku):
        response = requests.get(f"https://cloudbilling.googleapis.com/v1beta/skus/{sku}/price",
                                headers={"X-Goog-Api-Key": api_key}, params={"currencyCode": USD},
                                timeout=5, allow_redirects=False)
        response.raise_for_status()
        return Price.model_validate_json(response.content).per_million()

    prompt, cached = read("F4D7-3BA1-107D"), read("5B21-AB3A-5B24")
    if prompt != read("03F1-86E9-1F1F") or cached != read("66FC-911A-8566"):
        raise ValueError("Image and text prices differ")
    rates = Rates(as_of=today, source="catalog", prompt=prompt, cached=cached, output=read("E576-C50D-41EF"))
    table.put_item(Item={**PRICE_KEY, **rates.model_dump()})


class Totals(BaseModel):
    calls: int = 0
    failed: int = 0
    unpriced: int = 0
    elapsed_ms: int = 0
    estimated_usd: Decimal = Decimal(0)

    def add(self, call: Call):
        self.calls += 1
        self.failed += int(call.outcome != "ok")
        self.elapsed_ms += call.elapsed_ms
        self.unpriced += int(call.estimated_usd is None)
        self.estimated_usd += call.estimated_usd or 0


class Report(BaseModel):
    start: date
    end: date
    totals: Totals = Field(default_factory=Totals)
    periods: dict[str, Totals] = Field(default_factory=dict)
    rates: Rates


def report(table, monthly: bool, today: date) -> Report:
    # The six-month view includes this calendar month and five preceding months.
    start = today - timedelta(days=29)
    if monthly:
        year, month = divmod(today.year * 12 + today.month - 6, 12)
        start = date(year, month + 1, 1)
    result = Report(start=start, end=today, rates=current_rates(table))
    fmt = "%Y-%m" if monthly else "%Y-%m-%d"
    day = start
    while day <= today:
        result.periods[day.strftime(fmt)] = Totals()
        day += timedelta(days=monthrange(day.year, day.month)[1] if monthly else 1)
    def boundary(day):
        # UTC keys have a suffix after the time, excluding the upper midnight.
        local = datetime.combine(day, datetime.min.time(), tzinfo=EASTERN)
        return "call#" + local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")

    condition = Key(PK).eq(PARTITION) & Key(SK).between(boundary(start), boundary(today + timedelta(days=1)))
    page = table.query(KeyConditionExpression=condition, ConsistentRead=True)
    while True:
        for row in page["Items"]:
            call = Call.model_validate(row)
            result.totals.add(call)  # pylint: disable=no-member
            result.periods[call.started.astimezone(EASTERN).strftime(fmt)].add(call)
        if LAST_KEY not in page:
            return result
        page = table.query(KeyConditionExpression=condition, ConsistentRead=True, ExclusiveStartKey=page[LAST_KEY])
