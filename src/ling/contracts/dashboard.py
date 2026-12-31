"""Closed dashboard response shapes for both split layouts and the original full read."""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, StrictBool, StrictFloat, StrictInt

from ling.contracts.v1 import FallbackNotice, IntentTeaserOut, StrictModel, TodayOutlineOut


class Activity(StrictModel):
    activity_id: str
    kind: str
    state: str
    place_id: str | None
    origin: str
    started_at: AwareDatetime | None


class Affect(StrictModel):
    emotion: str
    intensity: StrictFloat
    cause: str | None
    tone_hint: str
    updated_at: AwareDatetime | None


class Scene(StrictModel):
    state: str
    expired: StrictBool
    origin: str
    note: str
    simulation_name: str | None = None
    valid_until: AwareDatetime | None = None


class Presence(StrictModel):
    availability: Literal["available", "low"]
    sleep_summary: str | None = None
    social_load: StrictInt
    scene: Scene
    fallback: FallbackNotice
    describe: str
    describe_note: str


class DeliveryGate(StrictModel):
    delivery_enabled: StrictBool
    gate_reason: str


class Opportunity(StrictModel):
    opportunity_id: str
    kind: str
    reason: str
    state: str
    draft_text: str | None
    output_modality: str
    expires_at: AwareDatetime


class Proactive(DeliveryGate):
    pending_count: StrictInt = Field(gt=0)
    top: Opportunity


class Appointment(StrictModel):
    plan_id: str
    title: str
    start_at: AwareDatetime
    end_at: AwareDatetime


class Plan(Appointment):
    commitment_level: str
    state: str


class Commitment(StrictModel):
    commitment_id: str
    text: str
    due_at: AwareDatetime
    duration_minutes: int | None = None
    state: str


class Goal(StrictModel):
    goal_id: str
    title: str
    state: str


class Agenda(StrictModel):
    appointments: list[Appointment]
    plans: list[Plan]
    commitments: list[Commitment]
    goals: list[Goal]


class Memory(StrictModel):
    memory_id: str
    kind: str
    text: str
    origin: str
    confidence: StrictFloat


class Experience(StrictModel):
    experience_id: str
    kind: str
    summary: str
    origin: str
    occurred_at: AwareDatetime


class Recent[T](StrictModel):
    items: list[T] = Field(min_length=1)


class Relationship(StrictModel):
    familiarity: StrictFloat
    trust: StrictFloat
    boundaries: list[str]
    last_interaction_at: AwareDatetime | None


class Channel(StrictModel):
    channel: str
    configured: StrictBool
    reason: str
    proactive_ready: StrictBool
    proactive_reason: str
    degraded: StrictBool = False


class Connectivity(StrictModel):
    channels: list[Channel]
    bound_model_roles: list[str]
    degraded: StrictBool = False


class DeviceExpectation(StrictModel):
    available: StrictBool | None
    in_use: StrictBool | None
    notices: StrictBool | None


class PhonePlan(StrictModel):
    expected_devices: dict[Literal["phone", "computer"], DeviceExpectation] | None = None
    fallback: FallbackNotice


class Phone(PhonePlan):
    last_device: Literal["phone", "computer"] | None = None
    state: str
    watching_app: str | None
    watching_since: AwareDatetime | None
    last_looked_at: AwareDatetime | None
    next_look_at: AwareDatetime | None
    last_result: str | None


class Media(StrictModel):
    kind: str
    started_at: AwareDatetime | None


class OwnMedia(Media):
    in_my_session: Literal[True]
    activity_id: str | None


class OtherMedia(Media):
    in_my_session: Literal[False]


class NoMedia(StrictModel):
    """The original empty media payload is an empty object."""


class Available[T](StrictModel):
    status: Literal["ok"]
    as_of: AwareDatetime
    data: T


class Empty[T](StrictModel):
    status: Literal["empty"]
    as_of: AwareDatetime
    data: T


class Unavailable(StrictModel):
    status: Literal["unavailable"]
    as_of: AwareDatetime
    data: None
    # Legacy readers already handle "unavailable". Only an explicit denial adds a reason.
    reason: Literal["forbidden"] | None = None


type Panel[T, E] = Annotated[Available[T] | Empty[E] | Unavailable, Field(discriminator="status")]


class CurrentPanels(StrictModel):
    activity: Panel[Activity, None]
    affect: Available[Affect] | Unavailable
    presence: Available[Presence] | Unavailable
    media: Panel[OwnMedia | OtherMedia, NoMedia]


class SchedulePanels(StrictModel):
    today_outline: Panel[TodayOutlineOut, TodayOutlineOut]
    phone: Panel[Phone, PhonePlan]
    agenda: Panel[Agenda, None]
    intent_teaser: Panel[IntentTeaserOut, IntentTeaserOut]


class RecentPanels(StrictModel):
    proactive: Panel[Proactive, DeliveryGate]
    timeline: Panel[Recent[Experience], None]


class OtherPanels(StrictModel):
    memories: Panel[Recent[Memory], None]
    relationship: Panel[Relationship, None]
    connectivity: Available[Connectivity] | Unavailable


class CoreSections(CurrentPanels, SchedulePanels):
    pass


class DetailSections(RecentPanels, OtherPanels):
    pass


class OverviewSections(CurrentPanels, RecentPanels):
    pass


class RemainingSections(SchedulePanels, OtherPanels):
    pass


class FullSections(CoreSections, DetailSections):
    pass


class Snapshot(StrictModel):
    schema_version: Literal["v1"]
    generated_at: AwareDatetime
    timezone: str
    timezone_source: Literal["preference", "env", "default"]


class FullDashboard(Snapshot):
    sections: FullSections


class CoreDashboard(Snapshot):
    scope: Literal["core"]
    sections: CoreSections


class DetailDashboard(Snapshot):
    scope: Literal["details"]
    sections: DetailSections


class OverviewDashboard(Snapshot):
    scope: Literal["core"]
    layout: Literal["overview"]
    sections: OverviewSections


class RemainingDashboard(Snapshot):
    scope: Literal["details"]
    layout: Literal["overview"]
    sections: RemainingSections


DashboardResponse = FullDashboard | CoreDashboard | DetailDashboard | OverviewDashboard | RemainingDashboard
