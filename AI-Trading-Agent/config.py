from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ROOT = Path(__file__).resolve().parent
IST = ZoneInfo("Asia/Kolkata")
OHLCV = ["open", "high", "low", "close", "volume"]
INTERVALS = {"1m": 1, "5m": 5, "15m": 15, "D": 375}
HOLIDAYS_2026 = {
    "01-26", "03-03", "03-26", "03-31", "04-03", "04-14", "05-01", "05-28",
    "06-26", "09-14", "10-02", "10-20", "11-10", "11-24", "12-25",
}


def ist(ts):
    return datetime.fromtimestamp(ts, IST)


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, validate_default=True)
    watchlist: list[str] = Field(default_factory=lambda: ["SBIN", "ITC", "WIPRO", "NTPC", "TATASTEEL"], min_length=1, max_length=30)
    account: int = Field(1, ge=1)
    horizon: int = Field(15)
    risk_fraction: float = Field(0.005, gt=0, le=0.03)
    daily_loss: float = Field(200, gt=0, le=100000)
    exposure_fraction: float = Field(0.60, gt=0, le=1)
    max_positions: int = Field(3, ge=1, le=15)
    fee_bps: float = Field(12, ge=0, le=100)
    fee_fixed: float = Field(0, ge=0, le=100)
    spread_bps: float = Field(6, gt=0, le=100)
    slippage_bps: float = Field(5, ge=0, le=100)
    stale_seconds: int = Field(15, ge=3, le=60)
    entry_start: time = time(9, 25)
    square_off: time = time(15, 15)
    ema: tuple[int, int, int, int] = (9, 21, 50, 200)
    sma: int = Field(20, ge=2, le=100)
    rsi: int = Field(14, ge=2, le=50)
    atr: int = Field(14, ge=2, le=50)
    bands: int = Field(20, ge=2, le=100)
    opening_minutes: int = Field(15, ge=5, le=60, multiple_of=5)
    swing_window: int = Field(12, ge=5, le=50)
    pattern_tolerance: float = Field(0.003, gt=0, le=0.03)
    retrain: bool = True

    @field_validator("watchlist")
    @classmethod
    def symbols(cls, values):
        import re
        clean = list(dict.fromkeys(value.strip().upper() for value in values))
        if any(not re.fullmatch(r"[A-Z0-9][A-Z0-9&-]{0,29}", value) for value in clean):
            raise ValueError("Enter valid NSE cash symbols")
        return clean

    @model_validator(mode="after")
    def consistent(self):
        if self.horizon not in (5, 15, 30):
            raise ValueError("Supported horizons are 5, 15 and 30 minutes")
        if not 2 <= self.ema[0] < self.ema[1] < self.ema[2] < self.ema[3] <= 300:
            raise ValueError("EMA periods must be strictly increasing between 2 and 300")
        if not time(9, 15) <= self.entry_start < self.square_off <= time(15, 25):
            raise ValueError("Trading hours must be inside the normal NSE session")
        return self


def standard_day(day):
    return day.year == 2026 and day.weekday() < 5 and day.strftime("%m-%d") not in HOLIDAYS_2026
