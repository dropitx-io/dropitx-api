from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # --- Firebase Auth (ID token verification) ---
    firebase_project_id: str = ""

    # --- Local PostgreSQL ---
    database_url: str = "postgresql://dropitx:dropitx_local_dev@localhost:5432/dropitx"

    # --- Local MinIO/S3 ---
    s3_endpoint: str = "http://localhost:9000"
    s3_access_key: str = "dropitx"
    s3_secret_key: str = "dropitx_local_dev"
    # Browser-facing base URL of the object store, used to build URLs of public assets.
    storage_public_url: str = "http://localhost:9000"

    # --- App ---
    allowed_origins: str = "http://localhost:3000"
    frontend_url: str = "http://localhost:3000"
    # Root log level of the app's own logging (uvicorn.access stays INFO).
    log_level: str = "INFO"

    # --- PayPal billing (Pro subscriptions). Empty values: billing is off. ---
    paypal_env: str = "sandbox"
    paypal_client_id: str = ""
    # Read from the environment only: never logged, never returned.
    paypal_client_secret: str = ""
    paypal_webhook_id: str = ""
    paypal_product_id: str = ""
    paypal_plan_monthly_id: str = ""
    paypal_plan_yearly_id: str = ""
    # The live lock: PAYPAL_ENV=live starts only when this is exactly `true`.
    paypal_allow_live: str = ""
    # A full refund, or a reversal, of the current period ends Pro. `true` or
    # `false` only, and unset is `true`: any other value refuses to start.
    paypal_full_refund_ends_pro: str = "true"
    # PayPal webhook posts from all addresses together in a minute. The address of a
    # post can be picked by the caller when the origin answers without the proxy, so
    # the limit per address is no ceiling.
    paypal_webhook_posts_per_minute: int = 600

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}

    @model_validator(mode="after")
    def _paypal_environment_is_unlocked(self):
        # An empty variable (a manifest's placeholder) means the default.
        if self.paypal_env == "":
            self.paypal_env = "sandbox"
        if self.paypal_env not in ("sandbox", "live"):
            raise ValueError("PAYPAL_ENV must be 'sandbox' or 'live'")
        if self.paypal_env == "live" and self.paypal_allow_live != "true":
            raise ValueError("PAYPAL_ENV=live needs PAYPAL_ALLOW_LIVE=true")
        return self

    # The refund rule is checked like the live lock, and on its field alone: an empty
    # variable (a manifest's placeholder) means the default, and anything else used to
    # start the app with the rule off, and nobody learned of it. A check on the field
    # makes the start-up error show that value only, never the other settings.
    @field_validator("paypal_full_refund_ends_pro", mode="before")
    @classmethod
    def _refund_rule_unset_is_on(cls, value):
        return "true" if value == "" else value

    @field_validator("paypal_full_refund_ends_pro")
    @classmethod
    def _refund_rule_is_true_or_false(cls, value):
        if value not in ("true", "false"):
            raise ValueError(f"PAYPAL_FULL_REFUND_ENDS_PRO must be 'true' or 'false', not {value!r}")
        return value

    @property
    def full_refund_ends_pro(self) -> bool:
        """PAYPAL_FULL_REFUND_ENDS_PRO: on, unless it is exactly `false` (an empty value is unset, and unset is on)."""
        return self.paypal_full_refund_ends_pro != "false"

    @property
    def cors_origins(self) -> list[str]:
        if self.allowed_origins == "*":
            return ["*"]
        return [o.strip() for o in self.allowed_origins.split(",") if o.strip()]


settings = Settings()
