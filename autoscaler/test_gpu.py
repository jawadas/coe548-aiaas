"""Tests for the scaling decision. Run: python -m pytest autoscaler/test_gpu.py"""

from __future__ import annotations

import gpu
from gpu import Observation, Pod, State, decide

T0 = 1_000_000.0


def ready_pod(pod_id: str, since: float = T0) -> Pod:
    return Pod(id=pod_id, created=since - 600, ready_since=since, last_answer=since)


def state(*pods: Pod, mode: str = "on") -> State:
    return State(mode=mode, pods={pod.id: pod for pod in pods})


def seen(now: float, load: float = 0.0, **answering: bool) -> Observation:
    return Observation(now=now, answering=answering, load=load)


def test_off_drops_every_pod_and_creates_none() -> None:
    s = state(ready_pod("a"), ready_pod("b"), mode="off")
    assert decide(s, seen(T0, a=True, b=True)) == [("drop", "a"), ("drop", "b")]
    assert decide(State(mode="off"), seen(T0)) == []


def test_on_with_no_pod_creates_one() -> None:
    assert decide(state(), seen(T0)) == [("create", "")]


def test_a_booting_pod_is_registered_when_it_answers() -> None:
    s = state(Pod(id="a", created=T0 - 300))
    assert decide(s, seen(T0, a=False)) == []
    assert decide(s, seen(T0 + 15, a=True)) == [("register", "a")]
    assert s.pods["a"].ready_since == T0 + 15
    assert decide(s, seen(T0 + 30, a=True)) == []


def test_only_one_pod_boots_at_a_time() -> None:
    s = state(Pod(id="a", created=T0))
    assert decide(s, seen(T0 + 60, a=False)) == []


def test_a_pod_that_never_boots_is_dropped_and_replaced_later() -> None:
    s = state(Pod(id="a", created=T0))
    actions = decide(s, seen(T0 + gpu.BOOT_TIMEOUT + 1, a=False))
    assert actions == [("drop", "a"), ("create", "")]


def test_failover_replaces_a_dead_replica() -> None:
    s = state(ready_pod("a"))
    assert decide(s, seen(T0 + 30, a=False)) == []  # a short blip is tolerated
    actions = decide(s, seen(T0 + gpu.DEAD_AFTER + 1, a=False))
    assert actions == [("drop", "a"), ("create", "")]


def test_with_two_replicas_a_dead_one_is_replaced_only_down_to_the_minimum() -> None:
    s = state(ready_pod("a"), ready_pod("b"))
    s.busy_since = T0  # still scaled up for load
    actions = decide(s, seen(T0 + gpu.DEAD_AFTER + 1, load=10, a=True, b=False))
    assert ("drop", "b") in actions


def test_sustained_load_adds_a_second_replica() -> None:
    s = state(ready_pod("a"))
    assert decide(s, seen(T0, load=6, a=True)) == []
    assert decide(s, seen(T0 + gpu.SCALE_UP_AFTER - 1, load=6, a=True)) == []
    assert decide(s, seen(T0 + gpu.SCALE_UP_AFTER, load=6, a=True)) == [("create", "")]


def test_a_short_spike_does_not_scale_up() -> None:
    s = state(ready_pod("a"))
    decide(s, seen(T0, load=6, a=True))
    decide(s, seen(T0 + 15, load=1, a=True))
    assert decide(s, seen(T0 + gpu.SCALE_UP_AFTER + 1, load=6, a=True)) == []


def test_never_more_than_the_maximum() -> None:
    s = state(ready_pod("a"), ready_pod("b"))
    s.busy_since = T0
    assert decide(s, seen(T0 + 3600, load=50, a=True, b=True)) == []


def test_scales_back_down_after_a_long_idle_period() -> None:
    s = state(ready_pod("a", since=T0), ready_pod("b", since=T0 + 100))
    assert decide(s, seen(T0 + 200, load=0, a=True, b=True)) == []
    assert decide(s, seen(T0 + 200 + gpu.SCALE_DOWN_AFTER - 1, load=0, a=True, b=True)) == []
    actions = decide(s, seen(T0 + 200 + gpu.SCALE_DOWN_AFTER, load=0, a=True, b=True))
    assert actions == [("drop", "b")]  # the newest goes


def test_any_load_restarts_the_idle_timer() -> None:
    s = state(ready_pod("a"), ready_pod("b"))
    decide(s, seen(T0, load=0, a=True, b=True))
    decide(s, seen(T0 + 300, load=1, a=True, b=True))
    assert decide(s, seen(T0 + gpu.SCALE_DOWN_AFTER + 1, load=0, a=True, b=True)) == []


def test_creation_waits_out_a_capacity_backoff() -> None:
    s = state()
    s.backoff_until = T0 + 100
    assert decide(s, seen(T0)) == []
    assert decide(s, seen(T0 + 100)) == [("create", "")]


def standby_pod(pod_id: str, answered: float | None = T0) -> Pod:
    return Pod(id=pod_id, created=T0 - 600, last_answer=answered, standby=True)


def with_standby(*pods: Pod) -> State:
    s = state(*pods)
    s.standby = True
    return s


def test_standby_on_creates_a_standby_next_to_the_serving_replica() -> None:
    assert decide(with_standby(ready_pod("a")), seen(T0, a=True)) == [("create_standby", "")]
    assert decide(with_standby(), seen(T0)) == [("create", "")]  # the serving one comes first


def test_a_standby_is_never_registered_while_idle() -> None:
    s = with_standby(ready_pod("a"), standby_pod("s", answered=None))
    assert decide(s, seen(T0, a=True, s=True)) == []
    assert s.pods["s"].standby and s.pods["s"].ready_since is None


def test_sustained_load_promotes_the_standby_instead_of_creating() -> None:
    s = with_standby(ready_pod("a"), standby_pod("s"))
    decide(s, seen(T0, load=12, a=True, s=True))
    assert decide(s, seen(T0 + gpu.SCALE_UP_AFTER, load=12, a=True, s=True)) == [("register", "s")]
    assert not s.pods["s"].standby and s.pods["s"].ready_since == T0 + gpu.SCALE_UP_AFTER
    assert decide(s, seen(T0 + gpu.SCALE_UP_AFTER + 15, load=12, a=True, s=True)) == []  # two serving, max


def test_a_standby_still_booting_is_waited_for() -> None:
    s = with_standby(ready_pod("a"), standby_pod("s", answered=None))
    s.busy_since = T0
    assert decide(s, seen(T0 + gpu.SCALE_UP_AFTER, load=12, a=True, s=False)) == []
    assert decide(s, seen(T0 + gpu.SCALE_UP_AFTER + 15, load=12, a=True, s=True)) == [("register", "s")]


def test_scaling_down_turns_the_newest_back_into_the_standby() -> None:
    s = with_standby(ready_pod("a", since=T0), ready_pod("b", since=T0 + 100))
    decide(s, seen(T0 + 200, a=True, b=True))
    actions = decide(s, seen(T0 + 200 + gpu.SCALE_DOWN_AFTER, a=True, b=True))
    assert actions == [("unregister", "b")]
    assert s.pods["b"].standby and s.pods["b"].ready_since is None


def test_a_dead_replica_is_replaced_by_the_standby_at_once() -> None:
    s = with_standby(ready_pod("a"), standby_pod("s"))
    actions = decide(s, seen(T0 + gpu.DEAD_AFTER + 1, a=False, s=True))
    assert actions == [("drop", "a"), ("register", "s")]


def test_a_dead_standby_is_dropped() -> None:
    s = with_standby(ready_pod("a"), standby_pod("s"))
    assert decide(s, seen(T0 + gpu.DEAD_AFTER + 1, a=True, s=False)) == [("drop", "s"), ("create_standby", "")]


def test_standby_off_drops_the_standby() -> None:
    s = state(ready_pod("a"), standby_pod("s"))
    assert decide(s, seen(T0, a=True, s=True)) == [("drop", "s")]


def test_standby_counts_toward_the_two_gpu_cap() -> None:
    s = with_standby(ready_pod("a"), ready_pod("b"))
    s.busy_since = T0
    assert decide(s, seen(T0 + 60, load=20, a=True, b=True)) == []


def test_state_survives_a_save_and_load(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(gpu, "STATE_FILE", str(tmp_path / "state.json"))
    s = state(ready_pod("a"))
    s.busy_since = T0
    s.save()
    loaded = State.load()
    assert loaded.mode == "on"
    assert loaded.pods["a"].ready_since == T0
    assert loaded.busy_since == T0


def test_metrics_parsing(monkeypatch) -> None:
    text = (
        '# TYPE vllm:num_requests_running gauge\n'
        'vllm:num_requests_running{engine="0",model_name="gpt-oss-20b"} 3.0\n'
        'vllm:num_requests_waiting{engine="0",model_name="gpt-oss-20b"} 2.0\n'
        'vllm:num_requests_swapped{model_name="gpt-oss-20b"} 9.0\n'
    )
    assert sum(float(v) for _, v in gpu._METRIC.findall(text)) == 5.0
