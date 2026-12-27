"""Demo incidents with recorded replies and in-memory ports. No service is contacted."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta

import pytest

from conftest import at, series
from nightorders import Wake, check_request, standing_order
from nightorders.state import capture, load_ledger, new_document, restore
from nightorders.watch import Watch
from test_review_fixes_watch import CACHE_ON, NEW, PortError, Ports, reply
from test_standing_orders import rules


def _start(night, ports):
    # Keep the condition true through the entire reply window and beyond.
    metrics = series(night.oncall, NEW, "03:07", [0.079] * 25)
    watch = Watch(night, ports, rules())
    watch.tick(metrics, at(night.oncall, "03:12"))
    return watch, metrics


def _resume(watch, night, *, legacy=False):
    """Between ticks the relay reloads state from JSON and orders from a fresh source."""
    doc = new_document("2026-10-20")
    capture(watch, doc)
    if legacy:
        ask = doc["watch"]["incidents"][0]["ask"]
        doc["watch"]["incidents"][0]["ask"] = {key: ask[key] for key in ("eligible", "checks")}
    doc = json.loads(json.dumps(doc))
    again = Watch(replace(night, ledger=load_ledger(doc)), watch.ports, watch.rules, standing=watch.standing)
    restore(again, doc)
    return again


@pytest.mark.parametrize("change", ["replaced", "removed", "new_commit", "legacy"])
def test_an_old_order_number_cannot_move_a_reply_to_another_commit(make_night, orders_data, change):
    ports = Ports(reply=reply(order=1))
    watch, metrics = _start(make_night(), ports)
    if change == "replaced":
        orders_data["orders"][0]["do"] = CACHE_ON
    if change == "removed":
        orders_data["orders"].pop(0)
    current = make_night(orders_data)
    if change != "legacy":
        current = replace(current, signature=replace(current.signature, commit="new-signed-commit"))
    again = _resume(watch, current, legacy=change == "legacy")
    again.tick(metrics, at(current.oncall, "03:13"))
    again.tick(metrics, at(current.oncall, "03:14"))
    assert ports.tried == [] and len(ports.pages) == 1
    [page] = again.night.ledger.of("woke")
    assert "commit" in page.data["reasons"][0]
    assert not again.night.ledger.used(1)
    assert again.incidents[0].suggest is None


@pytest.mark.parametrize(("elapsed", "current_limit", "allowed"), [
    (timedelta(minutes=8) - timedelta(microseconds=1), 8, True),
    (timedelta(minutes=8), 8, False),
    (timedelta(minutes=9), 8, False),
    (timedelta(minutes=9), 20, False),  # a settings change cannot extend an outstanding request
    (timedelta(minutes=4), 4, False),  # the current, shorter limit still applies
])
def test_same_reply_and_metrics_across_the_deadline(make_night, elapsed, current_limit, allowed):
    ports = Ports(reply=reply(order=1))
    night = make_night()
    watch, metrics = _start(night, ports)
    again = _resume(watch, replace(night, oncall=replace(night.oncall, answer_timeout_minutes=current_limit)))
    again.tick(metrics, at(night.oncall, "03:12") + elapsed)
    if allowed:
        assert ports.applied == ["new_checkout off in production"] and not ports.pages
    else:
        assert not ports.tried and len(ports.pages) == 1
        assert f"{min(current_limit, 8)} minutes" in ports.pages[0][1][1]


def test_a_late_decline_cannot_put_a_stale_suggestion_on_the_page(make_night):
    night = make_night()
    watch, metrics = _start(night, Ports())
    incident = watch.incidents[0]
    note = reply(order=None, declined=(1, "Both paths fail."), page=("Wake up.",), suggest=CACHE_ON)
    result = check_request(note, incident.ask, incident.asked_at, incident.alerts, night, metrics,
                           at(night.oncall, "03:20"))
    assert isinstance(result, Wake) and result.suggest is None


def test_a_missing_order_or_incomplete_request_never_grants_permission(make_night):
    night = make_night()
    watch, metrics = _start(night, Ports())
    incident = watch.incidents[0]
    now = at(night.oncall, "03:13")
    for ask, reason in [
        (replace(incident.ask, eligible=(1, 3)), "requested orders"),
        (replace(incident.ask, signed_commit=None), "signed commit"),
        (replace(incident.ask, answer_timeout_minutes=None), "reply time limit"),
    ]:
        result = check_request(reply(), ask, incident.asked_at, incident.alerts, night, metrics, now)
        assert isinstance(result, Wake) and reason in result.reasons[0]
    with pytest.raises(ValueError, match="signed commit"):
        standing_order(replace(incident.ask, signed_commit=None), night)


def test_a_request_from_the_future_cannot_act(make_night):
    night = make_night()
    watch, metrics = _start(night, Ports())
    incident = watch.incidents[0]
    result = check_request(reply(), incident.ask, at(night.oncall, "03:14"), incident.alerts, night, metrics,
                           at(night.oncall, "03:13"))
    assert isinstance(result, Wake) and "future" in result.reasons[0]


def test_an_unavailable_note_reader_cannot_delay_the_timeout(make_night, monkeypatch):
    night, ports = make_night(), Ports()
    watch, metrics = _start(night, ports)
    monkeypatch.setattr(ports, "request_note", lambda *_: pytest.fail("the reply window has closed"))
    watch.tick(metrics, at(night.oncall, "03:20"))
    assert not ports.tried and len(ports.pages) == 1


@pytest.mark.parametrize("standing", [False, True])
def test_a_retry_cannot_pick_up_a_different_signed_file(make_night, standing):
    # A skipped send under the watch flow, or a failed write under standing orders.
    error = PortError("Demo tick ran out of time", sent=False)
    ports = Ports(apply_errors=[error]) if standing else Ports(flow_errors=[error])
    night = make_night()
    metrics = series(night.oncall, NEW, "03:07", [0.079] * 10)
    watch = Watch(night, ports, rules(), standing=standing)
    with pytest.raises(PortError):
        watch.tick(metrics, at(night.oncall, "03:12"))
    current = replace(night, signature=replace(night.signature, commit="new-signed-commit"))
    again = _resume(watch, current)
    again.tick(metrics, at(night.oncall, "03:13"))
    assert not ports.started and not ports.applied and len(ports.pages) == 1
    assert len(ports.tried) == int(standing)
