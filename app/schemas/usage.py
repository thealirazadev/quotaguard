"""Usage report response schemas."""

from pydantic import BaseModel, Field, computed_field


class UsageMonth(BaseModel):
    """Usage data for a single month."""

    month: str = Field(description="YYYY-MM format")
    used: int = Field(description="Units used in this month")
    quota: int = Field(description="Monthly quota limit at the time of this data")
    soft_threshold_crossed: bool = Field(description="Soft threshold was reached in this month")
    source: str = Field(description="live or rollup")

    # Derived here rather than by each caller, so the HTTP report and the CLI agree. Usage
    # can sit above the quota once an override or plan change lowers the quota below what the
    # month has already counted; the check path then denies with remaining 0, and the report
    # says the same thing instead of a negative budget.
    @computed_field(description="Units still available this month; never below 0")
    @property
    def remaining(self) -> int:
        return max(self.quota - self.used, 0)

    @computed_field(
        description=(
            "Units used beyond the quota; non-zero only when the quota was lowered below "
            "usage already counted this month"
        )
    )
    @property
    def over_quota(self) -> int:
        return max(self.used - self.quota, 0)


class UsageReport(BaseModel):
    """Full usage history for a key."""

    key_id: str = Field(description="Key identifier")
    name: str = Field(description="Key name")
    plan: str = Field(description="Plan slug")
    degraded: bool = Field(
        default=False,
        description=(
            "Redis could not be reached: the current month, if present, comes from its last "
            "rollup and may be behind"
        ),
    )
    months: list[UsageMonth] = Field(
        description="Months in order (current live month first, then prior rollups)"
    )
