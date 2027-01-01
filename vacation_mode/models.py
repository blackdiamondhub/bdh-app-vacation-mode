from django.db import models


class LightsConfig(models.Model):
    """The evening lights' settings (one row): whether they run, and the slots
    (see :mod:`vacation_mode.lights.plan`). Edits apply from the next evening."""

    enabled = models.BooleanField(default=False)
    slots = models.JSONField(default=list)
    updated_at = models.DateTimeField(auto_now=True)

    @classmethod
    def get(cls):
        from .lights import plan
        obj, _ = cls.objects.get_or_create(pk=1, defaults={"slots": plan.default_slots()})
        return obj


class NightPlan(models.Model):
    """One evening's plan (noon to noon, lodge time), fixed when it's made."""

    evening = models.DateField(unique=True)
    zone = models.CharField(max_length=64)
    slots = models.JSONField(default=list)  # the slots it was made from
    start_cutoff = models.DateTimeField()   # 01:00 the morning after: no starts after it
    off_cutoff = models.DateTimeField()     # 02:00: last try to turn off what it still controls
    # Occupancy as last seen ("away", "preheat", "home", "paused", "builtin")
    # and when it last changed; "" until the first reading.
    occupancy = models.CharField(max_length=16, blank=True, default="")
    occupancy_since = models.DateTimeField(null=True, blank=True)
    # Lights that changed outside the routine tonight: entity id ->
    # {"at": iso time, "slot": slot id}. Left alone for the rest of the evening.
    relinquished = models.JSONField(default=dict)
    ha_down_since = models.DateTimeField(null=True, blank=True)
    finished = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-evening"]


class PlanAction(models.Model):
    """Turning one light on at a slot's start, or off at its end."""

    ON, OFF = "on", "off"

    # States. "on" actions: planned -> attempting -> owned | unconfirmed, or
    # one of the outcomes that never wrote (skipped, left_alone, cancelled,
    # expired, failed). Ownership may end in released or relinquished.
    # "off" actions: planned -> (attempting ->) done | retry -> ... |
    # not_needed, released, relinquished, blocked, unconfirmed.
    PLANNED = "planned"
    ATTEMPTING = "attempting"
    OWNED = "owned"
    UNCONFIRMED = "unconfirmed"
    SKIPPED = "skipped"
    LEFT_ALONE = "left_alone"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    FAILED = "failed"
    RELEASED = "released"
    RELINQUISHED = "relinquished"
    DONE = "done"
    RETRY = "retry"
    NOT_NEEDED = "not_needed"
    BLOCKED = "blocked"

    PENDING = (PLANNED, RETRY)

    night = models.ForeignKey(NightPlan, on_delete=models.CASCADE, related_name="actions")
    action_id = models.CharField(max_length=300)  # "<slot>:<on|off>:<entity>", stable
    slot = models.CharField(max_length=40)
    slot_name = models.CharField(max_length=80)
    entity_id = models.CharField(max_length=255)
    kind = models.CharField(max_length=3)
    pct = models.PositiveSmallIntegerField(null=True, blank=True)
    pair = models.OneToOneField("self", null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="partner")  # an "off" action's "on"
    due = models.DateTimeField()
    expires = models.DateTimeField()
    state = models.CharField(max_length=16, default=PLANNED)
    reason = models.CharField(max_length=40, blank=True, default="")
    next_try = models.DateTimeField(null=True, blank=True)
    tries = models.PositiveSmallIntegerField(default=0)
    last_error = models.CharField(max_length=200, blank=True, default="")
    attempted_at = models.DateTimeField(null=True, blank=True)
    done_at = models.DateTimeField(null=True, blank=True)
    # The light as read back after this routine turned it on: only an "on"
    # action that owns its light has one.
    fingerprint = models.JSONField(null=True, blank=True)

    class Meta:
        ordering = ["due", "kind", "id"]
        constraints = [models.UniqueConstraint(fields=["night", "action_id"], name="vm_action_unique")]

    @property
    def owned(self):
        return self.kind == self.ON and self.state == self.OWNED
