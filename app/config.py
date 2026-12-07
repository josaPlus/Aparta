from decimal import Decimal
from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Base de datos
    database_url: str = "postgresql+asyncpg://aparta:aparta@localhost:5432/aparta"

    # Pey
    pey_api_base: str = "https://api.pey.mx"
    pey_api_key: str = ""
    pey_webhook_secret: str = ""  # whsec_...
    pey_bank_account_id: str | None = None  # opcional; si no, usa la cuenta ligada a la API key
    # Solo desarrollo local: no llama a Pey y habilita /dev/simular-pago. NUNCA en la entrega.
    pey_dry_run: bool = False

    # Negocio
    business_name: str = "Barbería La Salle"
    service_name: str = "Corte de cabello"
    service_price: Decimal = Decimal("180.00")
    deposit_amount: Decimal = Decimal("0.01")  # anticipo real que se cobra por CoDi
    timezone: str = "America/Mexico_City"
    admin_key: str = "cambia-esta-clave"

    # Reglas de apartado
    hold_seconds: int = 600  # vigencia del cobro en Pey (mínimo 360)
    grace_seconds: int = 60  # margen extra por latencia bancaria antes de liberar el horario

    # Generación de horarios
    open_hour: int = 10
    close_hour: int = 19
    slot_minutes: int = 60
    seed_days: int = 7
    expire_interval_seconds: int = 15

    @field_validator("database_url")
    @classmethod
    def _asyncpg_url(cls, v: str) -> str:
        # Railway/Render entregan postgres:// o postgresql://
        if v.startswith("postgres://"):
            v = "postgresql://" + v[len("postgres://"):]
        if v.startswith("postgresql://"):
            v = "postgresql+asyncpg://" + v[len("postgresql://"):]
        return v

    @field_validator("hold_seconds")
    @classmethod
    def _min_hold(cls, v: int) -> int:
        if v < 360:
            raise ValueError("Pey exige una expiración mínima de 360 segundos")
        return v


@lru_cache
def get_settings() -> Settings:
    return Settings()
