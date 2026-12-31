"""Presence lighting pages: the status card on the Vacation Mode page, its
switch, the settings page and the slot editor. Admin only, like the rest of
the app. The settings pages only assign lights the admin already allowed on
the hub's Manage page; they can't grant anything."""
from urllib.parse import urlencode

from bdh_sdk.rpc import PermissionDenied
from django.db import transaction
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from .lights import engine, house, plan, ui
from .models import LightsConfig
from .views import admin_required


def _occupancy_now():
    """The lodge mode right now ('away', 'home', ...), or None if it can't be read."""
    try:
        return house.occupancy(house.read(engine.BASE_IDS))
    except (house.HADown, PermissionDenied):
        return None


def _card(request, status=200):
    return render(request, "vacation_mode/_lights_card.html", {"li": ui.card()}, status=status)


@admin_required
@require_GET
def card_view(request):
    """The card's inner HTML, polled by the Vacation Mode page."""
    return _card(request)


@admin_required
@require_POST
def toggle_view(request):
    """Turn presence lighting on or off (``enabled=1|0``); answers with the card."""
    want = request.POST.get("enabled") == "1"
    if want:
        ok, why = ui.can_enable()
        if not ok:
            return JsonResponse({"error": f"Can’t turn on: {why}"}, status=409)
    occ = _occupancy_now() if want else None  # read before the transaction
    with transaction.atomic():
        cfg = LightsConfig.get()
        if cfg.enabled != want:
            cfg.enabled = want
            cfg.save(update_fields=["enabled", "updated_at"])
        if not want:
            # Lights it has on still go off on time.
            engine.cancel_starts("turned_off")
        else:
            # Back on: tonight's slots whose time is still to come run again, if
            # the lodge is still away and nothing ended the night while it was off.
            engine.revive_starts(occupancy=occ)
    return _card(request)


@admin_required
@require_GET
def settings_view(request):
    removed = request.GET.get("removed")
    saved = request.GET.get("saved") == "1"
    text = f"Removed {removed[:60]}." if removed else ui.saved_text()
    return render(request, "vacation_mode/lights_settings.html",
                  {"page": ui.settings_page(), "saved": saved, "saved_text": text, **ui.WORDS})


def _slots():
    cfg = LightsConfig.get()
    return cfg, (cfg.slots if isinstance(cfg.slots, list) else [])


def _mine(problems, sid):
    """The problems to show in slot ``sid``'s editor: its own and the plan's. An
    overlap or loop is reported on both slots, so this one has its own copy;
    anything else (which a saved plan can't have) is shown as it is."""
    # A name clash is reported on whichever slot comes later; it's this edit's to fix.
    problems = [dict(p, slot=sid) if p.get("code") == "duplicate" else p for p in problems]
    mine = [p for p in problems if p.get("slot") in (sid, None)]
    return mine if mine or not problems else [dict(p, field="slots") for p in problems]


@admin_required
def slot_view(request, sid=None):
    """Add (``sid`` None) or edit one slot. A save with problems shows them and keeps the edits."""
    cfg, slots = _slots()
    is_new = sid is None
    current = None if is_new else next((s for s in slots if s.get("id") == sid), None)
    if not is_new and current is None:
        raise Http404("No such slot")
    if request.method == "POST":
        new_id = ui.new_slot_id(request.POST.get("name"), slots) if is_new else sid
        opts = ui.light_options()
        slot = ui.keep_allowed(ui.slot_from_form(request.POST, new_id), current, opts=opts)
        draft = ui.with_slot(slots, slot)
        problems = plan.validate(draft)
        if not problems:
            with transaction.atomic():
                cfg = LightsConfig.objects.select_for_update().get(pk=cfg.pk)
                cfg.slots = draft
                cfg.save(update_fields=["slots", "updated_at"])
            return redirect(reverse("vacation_mode_lights") + "?saved=1")
        ctx = ui.editor(slot, slots, is_new, problems=_mine(problems, new_id), opts=opts)
        return render(request, "vacation_mode/lights_slot.html", {"ed": ctx, "failed": True, **ui.WORDS}, status=400)
    slot = ui.blank_slot(slots) if is_new else current
    return render(request, "vacation_mode/lights_slot.html",
                  {"ed": ui.editor(slot, slots, is_new, problems=[]), "failed": False, **ui.WORDS})


@admin_required
@require_POST
def check_view(request):
    """Live checks while editing: the draft's problems and its "Usually about" line."""
    _, slots = _slots()
    sid = request.POST.get("sid") or ""
    is_new = not any(s.get("id") == sid for s in slots)
    if is_new:
        sid = ui.new_slot_id(request.POST.get("name"), slots)
    slot = ui.slot_from_form(request.POST, sid)
    draft = ui.with_slot(slots, slot)
    problems = _mine(plan.validate(draft), sid)
    names = {}
    out = []
    for p in problems:
        out.append({"field": p["field"], "code": p["code"], "light": p.get("light"),
                    "slot": p.get("slot"), "mine": p.get("slot") in (sid, None),
                    "message": ui.problem_text(p, names, draft)})
    return JsonResponse({"problems": out, "count": len(out), "usually": ui.usually(draft, sid)})


@admin_required
@require_POST
def remove_view(request, sid):
    """Remove a slot (the hold button). Refused while another slot starts after it."""
    with transaction.atomic():
        cfg = LightsConfig.objects.select_for_update().get(pk=LightsConfig.get().pk)
        slots = cfg.slots if isinstance(cfg.slots, list) else []
        slot = next((s for s in slots if s.get("id") == sid), None)
        if slot is None:
            return JsonResponse({"error": "That slot is already gone."}, status=404)
        deps = plan.dependents(slots, sid)
        if deps:
            names = ui.join_names(s.get("name") or s["id"] for s in deps)
            return JsonResponse({"error": f"{names} starts after {slot.get('name')}. Change that first."},
                                status=409)
        cfg.slots = [s for s in slots if s.get("id") != sid]
        cfg.save(update_fields=["slots", "updated_at"])
    return JsonResponse({"ok": True, "name": slot.get("name") or "",
                         "next": reverse("vacation_mode_lights") + "?" +
                         urlencode({"saved": 1, "removed": slot.get("name") or ""})})
