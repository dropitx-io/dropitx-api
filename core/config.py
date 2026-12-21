import sys

from pydantic import ValidationError, field_validator, model_validator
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

    # --- Anonymous upload limits (F-2) ---
    # Days an upload without an account stays readable. Written at upload
    # time only, so rows that existed before the deploy keep whatever they
    # carry: nothing old is backdated and nothing old is deleted.
    anon_share_expiry_days: int = 30
    # 1 GB a day per address (calendar days in UTC) for uploads without an
    # account. The count lives in the database, keyed by an HMAC of the
    # address, so it survives a restart and counts across pods.
    anon_daily_quota_enabled: bool = True
    anon_daily_quota_bytes: int = 1073741824
    # HMAC-SHA256 key under which an address is counted. The address itself
    # is never stored, and the quota is active only while this key is set.
    anon_quota_ip_hmac_key: str = ""

    # --- Disk alarm (F-2) ---
    # The alarm holds while the watched filesystem has less than this percent
    # free; /health then carries the free space and the log carries one ERROR
    # per interval. Between 0 and 100 only: the endpoints make 0 or 100
    # meaningless.
    disk_free_alarm_percent: float = 15.0
    # At most one alarm ERROR per this many seconds, however many requests
    # arrive.
    disk_alarm_log_interval_secs: int = 60
    # The filesystem watched. Empty means the directory the process writes
    # its temporary files in (where an in-flight upload spools).
    disk_watch_path: str = ""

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

    # The webhook ceiling has the same guard: a value below 1 started the app and
    # then answered 503 webhook_busy to almost every webhook, with nothing in the
    # log but access lines (security review Low-2).
    @field_validator("paypal_webhook_posts_per_minute")
    @classmethod
    def _webhook_ceiling_is_at_least_one(cls, value):
        if value < 1:
            raise ValueError(f"PAYPAL_WEBHOOK_POSTS_PER_MINUTE must be 1 or more, not {value}")
        if value > 2147483647:
            # Past the signed 32-bit ceiling the rate-limit RPC fails on every
            # post and the setting fails open (an operator typo, silently off).
            raise ValueError(f"PAYPAL_WEBHOOK_POSTS_PER_MINUTE must be at most 2147483647, not {value}")
        return value

    @field_validator("anon_share_expiry_days")
    @classmethod
    def _anon_expiry_is_at_least_one_day(cls, value):
        if value < 1:
            raise ValueError(f"ANON_SHARE_EXPIRY_DAYS must be 1 or more, not {value}")
        return value

    @field_validator("anon_daily_quota_bytes")
    @classmethod
    def _anon_quota_bytes_range(cls, value):
        if value < 1:
            # A ceiling of zero would refuse every anonymous upload with a
            # 429 and no word of why.
            raise ValueError(f"ANON_DAILY_QUOTA_BYTES must be 1 or more, not {value}")
        if value > 9223372036854775807:
            # Past the signed 64-bit ceiling the quota RPC's bigint arg fails
            # on every claim and the quota fails open (an operator typo,
            # silently off).
            raise ValueError(
                f"ANON_DAILY_QUOTA_BYTES must be at most 9223372036854775807, not {value}"
            )
        return value

    @field_validator("disk_alarm_log_interval_secs")
    @classmethod
    def _disk_interval_is_at_least_one(cls, value):
        if value < 1:
            raise ValueError(
                f"DISK_ALARM_LOG_INTERVAL_SECS must be 1 or more, not {value}"
            )
        return value

    @field_validator("disk_free_alarm_percent")
    @classmethod
    def _disk_percent_is_a_share(cls, value):
        if not (0.0 < value < 100.0):
            raise ValueError(
                f"DISK_FREE_ALARM_PERCENT must be between 0 and 100 (exclusive), not {value}"
            )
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


try:
    settings = Settings()
except ValidationError as refused:
    # A refusal prints the messages only. Pydantic's own output shows part of its
    # input, and for a check on the whole settings object that is every setting
    # given: with live keys the client secret is the last one, and its last
    # characters reached the console, here and in the setup command (QA m2,
    # security review Low-4).
    for error in refused.errors():
        name = ".".join(str(part) for part in error["loc"])
        print(f"{name}: {error['msg']}" if name else error["msg"], file=sys.stderr)
    raise SystemExit(1) from None
