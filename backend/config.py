"""Paper trading settings. No live order submission is supported."""

from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", allow_inf_nan=False)
    DATABASE_URL: str = "sqlite:///./tradingbot.db"
    INITIAL_BANKROLL: float = Field(10000, gt=0)
    SIMULATION_MODE: bool = True
    BTC_ENABLED: bool = False
    KALSHI_API_KEY_ID: str | None = None
    KALSHI_PRIVATE_KEY_PATH: str | None = None
    KALSHI_ENABLED: bool = True
    WEATHER_ENABLED: bool = True
    WEATHER_STRATEGY: Literal["noon", "intraday"] = "noon"
    WEATHER_SCAN_INTERVAL_SECONDS: int = Field(300, ge=30, le=300)
    WEATHER_SETTLEMENT_INTERVAL_SECONDS: int = Field(1800, ge=30)
    SETTLEMENT_INTERVAL_SECONDS: int = Field(120, ge=30)
    WEATHER_MIN_EDGE_THRESHOLD: float = Field(0.08, ge=0, lt=1)
    WEATHER_MAX_ENTRY_PRICE: float = Field(0.70, gt=0, lt=1)
    WEATHER_MAX_TRADE_SIZE: float = Field(100.0, gt=0)
    WEATHER_MAX_ALLOCATION: float = Field(500.0, gt=0)
    WEATHER_CITIES: str = "nyc,chicago,miami,los_angeles,denver"
    WEATHER_SLIPPAGE_CENTS: int = Field(1, ge=0, le=20)
    WEATHER_CONTRACTS: int = Field(10, ge=1)
    DAILY_LOSS_LIMIT: float = Field(300.0, gt=0)
    MAX_TOTAL_PENDING_TRADES: int = Field(20, ge=1)

    @model_validator(mode="after")
    def weather_only(self):
        if self.BTC_ENABLED or not self.SIMULATION_MODE:
            raise ValueError("Only simulated weather trades are supported")
        if self.WEATHER_STRATEGY == "intraday":
            # Respect explicit limits. A new trial gets its own paused paper account.
            if "DATABASE_URL" not in self.model_fields_set:
                self.DATABASE_URL = "sqlite:///./intraday.db"
            if "WEATHER_MIN_EDGE_THRESHOLD" not in self.model_fields_set:
                self.WEATHER_MIN_EDGE_THRESHOLD = 0.03
            if "WEATHER_MAX_ENTRY_PRICE" not in self.model_fields_set:
                self.WEATHER_MAX_ENTRY_PRICE = 0.80
            if "WEATHER_SCAN_INTERVAL_SECONDS" not in self.model_fields_set:
                self.WEATHER_SCAN_INTERVAL_SECONDS = 60
        return self


settings = Settings()
