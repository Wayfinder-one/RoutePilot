from router.routing.affinity import SessionAffinity


def put(affinity, session="s", model="a", target="target-a", revision="t", ttl=10):
    return affinity.put_if_absent(
        session, model, target_id=target,
        tree_revision=revision, ttl_seconds=ttl,
    )


def test_same_tree_revision_returns_first_target_and_model_without_path():
    affinity = SessionAffinity()
    assert put(affinity) is True
    entry = affinity.get("s", tree_revision="t")
    assert entry.model == "a"
    assert entry.target_id == "target-a"


def test_first_successful_write_wins_for_same_live_revision():
    affinity = SessionAffinity()
    assert put(affinity, model="a", target="target-a") is True
    assert put(affinity, model="b", target="target-b") is False
    entry = affinity.get("s", tree_revision="t")
    assert (entry.model, entry.target_id) == ("a", "target-a")


def test_put_if_absent_replaces_expired_or_old_revision_entry():
    clock = [0.0]
    affinity = SessionAffinity(clock=lambda: clock[0])
    put(affinity, revision="old")
    clock[0] = 11
    assert put(affinity, model="b", target="target-b", revision="new") is True
    assert affinity.get("s", tree_revision="new").model == "b"

    put(affinity, session="other", revision="old")
    assert put(affinity, session="other", revision="new") is True
    assert affinity.get("other", tree_revision="new").target_id == "target-a"


def test_ttl_is_sliding_and_expires():
    clock = [0.0]
    affinity = SessionAffinity(clock=lambda: clock[0])
    put(affinity)
    clock[0] = 8
    assert affinity.get("s", tree_revision="t").model == "a"
    clock[0] = 17
    assert affinity.get("s", tree_revision="t").model == "a"
    clock[0] = 28
    assert affinity.get("s", tree_revision="t") is None


def test_invalidate_only_removes_the_entry_that_was_read():
    clock = [0.0]
    affinity = SessionAffinity(clock=lambda: clock[0])
    put(affinity)
    stale = affinity.get("s", tree_revision="t", touch=False)
    clock[0] = 11
    assert put(affinity, model="new", target="target-new") is True
    current = affinity.get("s", tree_revision="t", touch=False)
    assert affinity.invalidate("s", expected=stale) is False
    assert affinity.get("s", tree_revision="t", touch=False) is current
    assert affinity.invalidate("s", expected=current) is True
    assert affinity.get("s", tree_revision="t", touch=False) is None


def test_untouched_read_has_no_expiry_lru_or_delete_side_effect():
    clock = [0.0]
    affinity = SessionAffinity(max_entries=2, clock=lambda: clock[0])
    put(affinity, session="one", ttl=10)
    put(affinity, session="two", ttl=10)
    first = affinity.get("one", tree_revision="t", touch=False)
    clock[0] = 5
    assert affinity.get("one", tree_revision="t", touch=False) is first
    assert first.expires_at == 10

    put(affinity, session="three", ttl=10)
    assert affinity.get("one", tree_revision="t", touch=False) is None
    assert affinity.get("two", tree_revision="t", touch=False) is not None

    clock[0] = 20
    assert affinity.get("two", tree_revision="t", touch=False) is None
    assert len(affinity) == 2


def test_lru_is_bounded_and_raw_session_is_not_a_cache_key():
    affinity = SessionAffinity(max_entries=2)
    for session in ("raw-one", "raw-two", "raw-three"):
        put(affinity, session=session, ttl=100)
    assert len(affinity) == 2
    assert affinity.get("raw-one", tree_revision="t", touch=False) is None
    assert all(session not in key for key in affinity._entries
               for session in ("raw-one", "raw-two", "raw-three"))


def test_missing_session_never_reads_or_writes():
    affinity = SessionAffinity()
    assert affinity.get("", tree_revision="t") is None
    assert put(affinity, session="") is False
    assert len(affinity) == 0
