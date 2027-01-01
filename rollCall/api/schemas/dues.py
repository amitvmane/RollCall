"""Schemas for Dues & Treasury API endpoints."""
from typing import Annotated, List, Literal, Optional, Union
from pydantic import BaseModel, Field


# ── Request bodies ────────────────────────────────────────────────────────────

class DuesCloseGameRequest(BaseModel):
    id_token: str = Field(..., description="Signed identity token of the admin", max_length=4096)
    subsidy: int = Field(0, ge=0, description="Amount to subsidise from the group fund (group currency, smallest unit — see currency)")
    rc_number: int = Field(0, ge=0, description="Which active rollcall to close: 0 = first, 1 = second, … (for groups with multiple simultaneous rollcalls)")
    rollcall_id: Optional[int] = Field(None, description="Settle exactly this ended game (from GET dues/unsettled). Preferred: rc_number ends an open rollcall.")
    per_head: Optional[int] = Field(None, ge=0, description="The share shown to the admin; 409 if it is no longer that")


class DuesMarkPenaltyRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    tier_name: str = Field(..., description="Penalty tier name (e.g. 'ditch', 'late_short')", max_length=100)
    member_name: str = Field(..., description="First name, @username, or proxy name", max_length=100)


class DuesMarkPaidRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    user_id: Optional[int] = Field(None, description="The member's user id from the balances list — skips name lookup")
    proxy_name: Optional[str] = Field(None, description="A guest's name from the balances list (when user_id is null)", max_length=100)
    member_name: str = Field(..., description="First name, @username, or proxy name", max_length=100)
    amount: Optional[int] = Field(None, gt=0, description="Amount paid (group currency, smallest unit — see currency); omit to use full outstanding balance")
    receiver: Optional[Union[int, Literal["fund"], Annotated[str, Field(pattern=r"^x[0-9a-f]{10}$")]]] = Field(
        None, description="Who got the money: a payee's `receiver_uid` or \"fund\"; omit for whoever they owe")
    game: Optional[int] = Field(None, ge=0, description="The rollcall id this payment is for (0: dues of no game in particular), from /dues/by-game; needs shown")
    shown: Optional[int] = Field(None, gt=0, description="With game: what the page said they owe for it. 409, and nothing recorded, if that changed or amount is above it")
    allow_extra: bool = Field(False, description="Record more than they owe (money given in advance). Otherwise that is refused with 409: usually it is the same payment entered twice")


class DuesPayBackRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    user_id: Optional[int] = Field(None, description="The member's user id from the balances list")
    proxy_name: Optional[str] = Field(None, description="A guest's name from the balances list (when user_id is null)", max_length=100)
    amount: Optional[int] = Field(None, gt=0, description="How much was given back (smallest unit); omit for the whole credit")


class DuesWaiveRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    user_id: Optional[int] = Field(None, description="The member's user id from the balances list — skips name lookup")
    proxy_name: Optional[str] = Field(None, description="A guest's name from the balances list (when user_id is null)", max_length=100)
    member_name: str = Field(..., max_length=100)
    amount: int = Field(..., gt=0, description="Amount to waive (group currency, smallest unit — see currency)")
    reason: str = Field("", description="Reason for the waiver (shown in ledger)", max_length=500)


class DuesReimburseRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    user_id: Optional[int] = Field(None, description="The member's user id from the balances list — skips name lookup")
    proxy_name: Optional[str] = Field(None, description="A guest's name from the balances list (when user_id is null)", max_length=100)
    member_name: str = Field(..., max_length=100)
    amount: int = Field(..., gt=0, description="Reimbursement amount (group currency, smallest unit — see currency)")
    reason: str = Field('', max_length=500)


class DuesAddAdhocRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    member_name: str = Field(..., description="Player who joined after the game was closed", max_length=100)
    rollcall_id: Optional[int] = Field(None, description="The settled game to add them to; omit for the latest")
    user_id: Optional[int] = Field(None, description="Exactly this member (from GET dues/game/{id}/addable)")
    proxy_name: Optional[str] = Field(None, max_length=100, description="Exactly this guest (when user_id is null)")
    new_name: Optional[str] = Field(None, max_length=100, description="Someone the group doesn't know yet")


class DuesGamePlayerRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    user_id: Optional[int] = Field(None, description="A member who played without voting")
    proxy_name: Optional[str] = Field(None, max_length=100, description="A guest the group knows")
    new_name: Optional[str] = Field(None, max_length=100, description="Someone the group doesn't know yet, or a member's @username")


class DuesGamePlayerRemoveRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    key: str = Field(..., max_length=200, description="`came` of that player in GET dues/game/{id}")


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
    late_minutes_threshold: Optional[int] = Field(None, ge=1, le=1440, description="Applies from this many minutes late; omit to keep")
    is_ditch: bool = Field(False, description="This is the no-show penalty (one per group)")


class DuesSelfPaidRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    amount: Optional[int] = Field(None, gt=0, description="Amount paid (group currency, smallest unit — see currency); omit to use full outstanding balance")
    game: Optional[int] = Field(None, ge=0, description="The game it is for (rollcall id; 0 = owed for no game): that part is paid first, and the amount defaults to it")


class DuesSettingsPatchRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    upi_vpa: Optional[str] = Field(None, description="Where to pay: a UPI VPA (name@bank) for INR groups, any payment handle otherwise", max_length=120)
    upi_settled_too: bool = Field(False, description="With upi_vpa: games already settled on the group's address move to it too (/set_upi <id> all)")
    dues_round_step: Optional[int] = Field(None, gt=0, description="Rounding step for per-head calculation (group currency, smallest unit — see currency)")
    currency: Optional[str] = Field(None, description="ISO code (money.CURRENCIES); only while the group has no money on record", max_length=8)
    dues_self_paid_mode: Optional[str] = Field(None, description="'auto' or 'off'", max_length=16)
    treasury_upi: Optional[str] = Field(None, description="Where penalties and fund money go; empty = the group's address", max_length=120)
    weekly_nudge: Optional[bool] = Field(None, description="Sunday reminder to everyone who owes")
    weekly_report: Optional[bool] = Field(None, description="Sunday post of all balances")
    dues_record: Optional[bool] = Field(None, description="Keep the dues record file in the group's chat")
    dues_record_email: Optional[bool] = Field(None, description="Email it to me (the caller's linked address) every Sunday")
    collector_rotation: Optional[bool] = Field(None, description="Pick the next IN member as collector at settle")


class DuesImportRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    text: str = Field(..., max_length=20000, description="One '<name> <amount> [reason]' per line")
    preview: bool = Field(True, description="Show what it does to each balance without writing anything")
    pay_to: Optional[str] = Field(None, max_length=100, description="Who everyone in the list is to pay: a member (name or @username), or a name and UPI ID; omit for the group")
    check: Optional[str] = Field(None, max_length=32, description="The preview's `check`: 409 and nothing saved if that isn't what would happen any more")


class DuesNewSeasonRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    zero_fund: bool = Field(..., description="False carries the fund forward, true empties it")


class DuesAdjustRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    member_name: str = Field(..., max_length=100)
    user_id: Optional[int] = Field(None)
    proxy_name: Optional[str] = Field(None, max_length=100)
    amount: int = Field(..., description="Signed: positive = owes more, negative = credit (smallest unit)")
    reason: str = Field("", max_length=500)


class DuesGameFeeRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    fee: str = Field(..., min_length=1, max_length=120, description="Ground cost as typed, e.g. 1200 or ₹1,200")


class DuesGamePenaltyRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    tier_name: str = Field(..., max_length=100)
    user_id: Optional[int] = Field(None, description="An IN player's user id")
    proxy_name: Optional[str] = Field(None, max_length=100, description="An IN guest's name")


class DuesPenaltyPick(BaseModel):
    user_id: Optional[int] = None
    proxy_name: Optional[str] = Field(None, max_length=100)
    tier_name: Optional[str] = Field(None, max_length=100, description="The penalty they should have; null = none")


class DuesGamePenaltiesRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    people: list[DuesPenaltyPick] = Field(..., min_length=1, max_length=200)


class DuesGameCollectorRequest(BaseModel):
    id_token: str = Field(..., max_length=4096)
    user_id: int = Field(..., description="An IN player's user id (guests can't collect)")
    paid_ground: bool = Field(False, description="True if they fronted the ground cost")
    upi: Optional[str] = Field(None, max_length=120, description="Where this game's cost is paid; \"\" = the "
                               "group's address, omitted = keep it (a new collector: the one they last used)")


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
    game: Optional[str] = Field(None, description="The game it is for, with its day")

    model_config = {"extra": "ignore"}


class DuesMyResponse(BaseModel):
    balance: int
    why: Optional[str] = Field(None, description="When in credit: what put them there")
    entries: List[DuesEntry]
    upi_vpa: Optional[str] = None
    collector_name: Optional[str] = None   # upi_vpa is this collector's (latest game they played)
    game_title: Optional[str] = None
    treasury_upi: Optional[str] = None     # penalties/fund, when different
    payees: List[dict] = Field(default_factory=list, description="What they owe by who gets it: amount, upi, receiver_name, parts. Adds up to the balance")
    games: List[dict] = Field(default_factory=list, description="What they owe game by game, newest first: rollcall_id (0 = no game), on (title and day), share, fines, amount, payees. Adds up to the balance")
    dues_self_paid_mode: str = "auto"
    currency: Optional[dict] = None      # money.meta: how to show the amounts


class DuesMemberBalance(BaseModel):
    member_name: str
    balance: int
    user_id: Optional[int] = None
    label: Optional[str] = Field(None, description="Name to show: two people with one name told apart, e.g. \"Amit (amit_k)\". member_name stays the key.")
    why: Optional[str] = Field(None, description="For someone in credit: what put them there")

    model_config = {"extra": "ignore"}


class DuesSummaryResponse(BaseModel):
    balances: List[DuesMemberBalance]
    fund_balance: int
    games: List[dict] = Field(default_factory=list, description="Who still owes, game by game (as /dues/by-game): the same money as the balances above zero")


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
    last_month: str = Field("", description="Last month's statement as text, as posted in the group; empty if nothing moved")


class PenaltyTier(BaseModel):
    name: str
    amount: int
    description: Optional[str] = None
    late_minutes_threshold: Optional[int] = None
    is_ditch: bool = False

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
    treasury_upi: Optional[str] = None
    weekly_nudge: bool = False
    weekly_report: bool = False
    dues_record: bool = True
    dues_record_email: Optional[bool] = None     # the caller's own choice; None: no email here, or none linked
    collector_rotation: bool = False
    dues_self_paid_mode: str = "auto"
