"""Schemas for Dues & Treasury API endpoints."""
from typing import List, Optional
from pydantic import BaseModel, Field


# ── Request bodies ────────────────────────────────────────────────────────────

class DuesCloseGameRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the admin", max_length=4096)
    subsidy: int = Field(0, ge=0, description="Amount to subsidise from the group fund (group currency, smallest unit — see currency)")
    rc_number: int = Field(0, ge=0, description="Which active rollcall to close: 0 = first, 1 = second, … (for groups with multiple simultaneous rollcalls)")


class DuesMarkPenaltyRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    tier_name: str = Field(..., description="Penalty tier name (e.g. 'ditch', 'late_short')", max_length=100)
    member_name: str = Field(..., description="First name, @username, or proxy name", max_length=100)


class DuesMarkPaidRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    member_name: str = Field(..., description="First name, @username, or proxy name", max_length=100)
    amount: Optional[int] = Field(None, gt=0, description="Amount paid (group currency, smallest unit — see currency); omit to use full outstanding balance")


class DuesWaiveRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    member_name: str = Field(..., max_length=100)
    amount: int = Field(..., gt=0, description="Amount to waive (group currency, smallest unit — see currency)")
    reason: str = Field("", description="Reason for the waiver (shown in ledger)", max_length=500)


class DuesReimburseRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    member_name: str = Field(..., max_length=100)
    amount: int = Field(..., gt=0, description="Reimbursement amount (group currency, smallest unit — see currency)")
    reason: str = Field('', max_length=500)


class DuesAddAdhocRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    member_name: str = Field(..., description="Player who joined after the game was closed", max_length=100)


class DuesCancelGameRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    n_index: int = Field(
        0, ge=0,
        description="Which closure to cancel: 0 = latest, 1 = second-most-recent, … "
                    "Ignored when rollcall_id is given.",
    )
    rollcall_id: Optional[int] = Field(
        None,
        description="Cancel exactly this game. Preferred over n_index: positions "
                    "shift after every cancel, so a retried n_index request reverses "
                    "a different game, while a retried rollcall_id is refused.",
    )


class DuesFundExpenseRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    amount: int = Field(..., gt=0, description="Expense amount (group currency, smallest unit — see currency)")
    description: str = Field(..., min_length=1, description="What the money was spent on", max_length=500)


class DuesFundTopupRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    amount: int = Field(..., gt=0, description="Amount added to fund (group currency, smallest unit — see currency)")
    description: str = Field("", description="Reason for the top-up", max_length=500)


class DuesSetCollectorRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    member_name: str = Field(..., description="Collector's first name or @username", max_length=100)
    paid_ground: bool = Field(False, description="True if the collector fronted the ground cost")


class DuesUpsertTierRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    amount: int = Field(..., gt=0, description="Penalty amount, group currency's smallest unit (see currency)")
    description: str = Field("", description="Human-readable description of when this tier applies", max_length=500)


class DuesSelfPaidRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    amount: Optional[int] = Field(None, gt=0, description="Amount paid (group currency, smallest unit — see currency); omit to use full outstanding balance")


class DuesSettingsPatchRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    upi_vpa: Optional[str] = Field(None, description="Where to pay: a UPI VPA (name@bank) for INR groups, any payment handle otherwise", max_length=120)
    dues_round_step: Optional[int] = Field(None, gt=0, description="Rounding step for per-head calculation (group currency, smallest unit — see currency)")
    currency: Optional[str] = Field(None, description="ISO code (money.CURRENCIES); only while the group has no money on record", max_length=8)
    dues_self_paid_mode: Optional[str] = Field(None, description="'auto' or 'off'", max_length=16)


class DuesEnableRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)


# ── Response models ───────────────────────────────────────────────────────────

class DuesEntry(BaseModel):
    entry_type: str
    amount: int
    memo: Optional[str] = None
    member_name: str
    created_at: Optional[str] = None
    created_by_name: Optional[str] = None

    model_config = {"extra": "ignore"}


class DuesMyResponse(BaseModel):
    balance: int
    entries: List[DuesEntry]
    upi_vpa: Optional[str] = None
    dues_self_paid_mode: str = "auto"
    currency: Optional[dict] = None      # money.meta: how to show the amounts


class DuesMemberBalance(BaseModel):
    member_name: str
    balance: int

    model_config = {"extra": "ignore"}


class DuesSummaryResponse(BaseModel):
    balances: List[DuesMemberBalance]
    fund_balance: int


class DuesFundResponse(BaseModel):
    fund_balance: int


class FundTransaction(BaseModel):
    txn_type: str
    amount: int
    description: Optional[str] = None
    created_at: Optional[str] = None
    created_by_name: Optional[str] = None
    rollcall_id: Optional[int] = None

    model_config = {"extra": "ignore"}


class DuesFundHistoryResponse(BaseModel):
    transactions: List[FundTransaction]
    total: int
    limit: int
    offset: int
    fund_balance: int


class PenaltyTier(BaseModel):
    name: str
    amount: int
    description: Optional[str] = None

    model_config = {"extra": "ignore"}


class DuesTiersResponse(BaseModel):
    tiers: List[PenaltyTier]


class DuesClosePreviewResponse(BaseModel):
    title: str = ""
    ground_cost: int = 0
    in_count: int = 0
    per_head: int = 0
    remainder: int = 0
    fund_balance: int = 0
    has_active: bool = False
    available: bool = True


class DuesSettingsResponse(BaseModel):
    upi_vpa: Optional[str] = None
    currency: Optional[dict] = None      # money.meta: {code, symbol, decimals}
    currencies: List[str] = Field(default_factory=list)   # codes /currency accepts
    dues_round_step: int
    dues_enabled: bool
    dues_self_paid_mode: str = "auto"
