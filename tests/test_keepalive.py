from arlomon.keepalive import CamTuner, KeepAlive


def _tuner(**kw):
    base = dict(cam_id="C", min_i=30, max_i=180, step=30, grow_after=3)
    base.update(kw)
    return CamTuner(**base)


def test_starts_at_min_interval():
    t = _tuner()
    assert t.interval == 30
    assert t.reachable is None


def test_grows_after_a_run_of_successes():
    t = _tuner()
    now = 0.0
    # 3 oks at 30s -> proven 30, grow to 60
    for _ in range(3):
        t.record(True, now)
        now = t.next_due
    assert t.proven == 30
    assert t.interval == 60
    # 3 more oks at 60 -> proven 60, grow to 90
    for _ in range(3):
        t.record(True, now)
        now = t.next_due
    assert t.proven == 60
    assert t.interval == 90


def test_backs_off_to_proven_on_drop():
    t = _tuner()
    now = 0.0
    for _ in range(6):             # climb to interval 90, proven 60
        t.record(True, now)
        now = t.next_due
    assert t.interval == 90 and t.proven == 60
    t.record(False, now)           # slept at 90 -> too long
    assert t.last_drop_interval == 90
    assert t.interval == 60        # fall back to proven-stable
    assert t.reachable is False


def test_caps_at_max_interval():
    t = _tuner(min_i=60, max_i=120, step=60, grow_after=1)
    now = 0.0
    for _ in range(10):
        t.record(True, now)
        now = t.next_due
    assert t.interval == 120       # never exceeds max


def test_probes_at_floor_while_asleep():
    t = _tuner()
    t.record(True, 0.0)            # reachable, next_due = 30
    t.record(False, 30.0)          # drop -> next_due = now + min_i
    assert t.next_due == 60.0
    t.record(False, 60.0)          # still asleep, keep probing at floor
    assert t.next_due == 90.0


def test_recovers_after_motion_wake():
    t = _tuner()
    for _ in range(6):
        t.record(True, t.next_due if t.last_poke_ts else 0.0)
    t.record(False, t.next_due)    # sleeps
    assert t.reachable is False
    prev_proven = t.proven
    t.record(True, t.next_due)     # motion wakes it
    assert t.reachable is True
    assert t.proven == prev_proven  # keeps what it learned


def test_policy_gating():
    k = KeepAlive(policy="charging")
    assert k.applies(True) is True
    assert k.applies(False) is False
    assert k.applies(None) is False
    k.set_params(policy="all")
    assert k.applies(False) is True
    k.set_params(policy="off")
    assert k.applies(True) is False


def test_set_params_repushes_bounds():
    k = KeepAlive(min_interval=45, max_interval=300)
    t = k.tuner("A")
    assert t.interval == 45
    k.set_params(min_interval=60)
    assert t.min_i == 60
    assert t.interval >= 60


def test_due_scheduling():
    k = KeepAlive(min_interval=30)
    assert k.due("A", 0.0) is True          # next_due starts at 0
    k.record("A", True, 0.0)
    assert k.due("A", 10.0) is False        # next_due now 30
    assert k.due("A", 30.0) is True
