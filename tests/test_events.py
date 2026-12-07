from edge.events import Detection, EventManager, snapshot_key

P = dict(conf_threshold=0.5, event_timeout_s=10.0, update_interval_s=10.0)


def person(track_id=1, conf=0.8):
    return Detection("person", conf, (10, 10, 100, 200), track_id)


def run(em, frames, watched=("person",)):
    """frames: list of (ts, [detections]) -> list of messages"""
    out = []
    for ts, dets in frames:
        out += em.process(ts, dets, watched, **P)
    return out


def types(msgs):
    return [m["type"] for m in msgs]


def test_one_minute_presence_is_one_event():
    em = EventManager("pi")
    frames = [(t / 15, [person()]) for t in range(0, 15 * 60)]  # 60 s at 15 fps
    frames += [(60 + 11, [])]  # gone for longer than the timeout
    msgs = run(em, frames)
    assert types(msgs).count("event_start") == 1
    assert types(msgs).count("event_end") == 1
    # throttled heartbeats: one every 10 s while present (t=10..50 plus the one at ~60)
    assert 4 <= types(msgs).count("event_update") <= 6
    start, end = msgs[0], msgs[-1]
    assert start["event_id"] == end["event_id"]
    assert start["snapshot_key"] == snapshot_key("pi", start["event_id"])
    assert end["duration_s"] > 59


def test_brief_disappearance_and_track_id_switch_stay_in_same_event():
    em = EventManager("pi")
    msgs = run(em, [(0, [person(1)]), (3, []), (5, [person(7)]), (6, [person(7)])])
    assert types(msgs) == ["event_start"]
    msgs = run(em, [(17, [])])
    assert types(msgs) == ["event_end"]
    assert msgs[0]["distinct_tracks"] == 2


def test_return_after_timeout_is_new_event():
    em = EventManager("pi")
    msgs = run(em, [(0, [person()]), (11, []), (20, [person()])])
    assert types(msgs) == ["event_start", "event_end", "event_start"]
    assert msgs[0]["event_id"] != msgs[2]["event_id"]


def test_unwatched_and_low_confidence_are_ignored():
    em = EventManager("pi")
    msgs = run(em, [(0, [Detection("dog", 0.9, (0, 0, 1, 1), 1), person(conf=0.3)])])
    assert msgs == []


def test_unwatching_a_class_closes_its_event():
    em = EventManager("pi")
    run(em, [(0, [person()])])
    msgs = em.process(1, [person()], ["dog"], **P)
    assert types(msgs) == ["event_end"]


def test_separate_classes_get_separate_events():
    em = EventManager("pi")
    dog = Detection("dog", 0.9, (0, 0, 1, 1), 2)
    msgs = run(em, [(0, [person(), dog])], watched=("person", "dog"))
    assert sorted(m["class"] for m in msgs) == ["dog", "person"]


def test_close_all():
    em = EventManager("pi")
    run(em, [(0, [person()])])
    msgs = em.close_all(5)
    assert types(msgs) == ["event_end"] and em.open_classes == []


def test_event_ids_sort_chronologically():
    from edge.events import make_event_id

    ids = [make_event_id("pi", "person", t) for t in (9.5, 100.0, 1_700_000_000.0)]
    assert ids == sorted(ids) and ids[0] == "0000000009500-person"
