"""Regression checks for current workout counts, RPE and optional media."""
from unittest.mock import MagicMock, patch

from hevy2garmin.garmin import generate_description, sync_workout_images
from hevy2garmin.server import _cached_current_workout_counts


class Store:
    def __init__(self, config=None, states=None):
        self.config = config or {}
        self.states = states or {}

    def get_app_config(self, key):
        return self.config.get(key)

    def set_app_config(self, key, value):
        self.config[key] = value

    def get_workout_states(self, ids):
        return {wid: self.states[wid] for wid in ids if wid in self.states}


def test_current_counts_exclude_historical_and_distinguish_pending():
    store = Store({"hevy_workouts_page_1": {"page_count": 1, "workouts": [{"id": "a"}, {"id": "b"}, {"id": "c"}]}},
                  {"a": {"kind": "terminal", "status": "success"},
                   "b": {"kind": "terminal", "status": "manual"},
                   "old1": {"kind": "terminal", "status": "success"},
                   "old2": {"kind": "terminal", "status": "success"}})
    assert _cached_current_workout_counts(store, 3) == {"uploaded": 1, "manual": 1, "skipped": 0, "terminal": 2, "pending": 1}
    store.states["c"] = {"kind": "terminal", "status": "success"}
    assert _cached_current_workout_counts(store, 3)["pending"] == 0
    assert "old1" in store.states


def test_incomplete_or_duplicate_inventory_is_unknown():
    store = Store({"hevy_workouts_page_1": {"page_count": 2, "workouts": [{"id": str(n)} for n in range(10)]}})
    assert _cached_current_workout_counts(store, 11) is None
    store.config["hevy_workouts_page_2"] = {"page_count": 2, "workouts": [{"id": "9"}]}
    assert _cached_current_workout_counts(store, 11) is None


def test_description_preserves_recorded_set_rpe_only():
    workout = {"title": "Workout", "exercises": [{"title": "Leg Press", "sets": [
        {"type": "normal", "weight_kg": 80, "reps": 10, "rpe": 8},
        {"type": "normal", "weight_kg": 80, "reps": 9, "rpe": None},
        {"type": "normal", "weight_kg": 80, "reps": 8, "rpe": 9.5},
    ]}]}
    description = generate_description(workout)
    assert "80.0kg × 10/9/8" in description
    assert "RPE 8/—/9.5" in description
    for item in workout["exercises"][0]["sets"]:
        item["rpe"] = None
    assert "RPE" not in generate_description(workout)


def _photo_workout(url="https://d2l9nsnmtah87f.cloudfront.net/test.jpg"):
    return {"media": [{"url": url, "type": "image"}]}


def _photo_response():
    response = MagicMock()
    response.__enter__.return_value = response
    response.status_code = 200
    response.iter_content.return_value = [b"\xff\xd8\xfftest"]
    return response


def test_photo_sync_opt_in_and_no_duplicate(monkeypatch):
    store = Store()
    client = MagicMock()
    workout = _photo_workout()
    monkeypatch.delenv("HEVY_SYNC_WORKOUT_IMAGES", raising=False)
    with patch("requests.get", return_value=_photo_response()) as get, patch("hevy2garmin.garmin.upload_image") as upload:
        sync_workout_images(client, 42, workout, store)
        get.assert_not_called()
        monkeypatch.setenv("HEVY_SYNC_WORKOUT_IMAGES", "1")
        sync_workout_images(client, 42, workout, store)
        sync_workout_images(client, 42, workout, store)
        upload.assert_called_once_with(client, 42, b"\xff\xd8\xfftest", "hevy-workout.jpg")
        assert get.call_args.kwargs["allow_redirects"] is False


def test_photo_failure_isolated_and_unknown_host_never_requested(monkeypatch):
    monkeypatch.setenv("HEVY_SYNC_WORKOUT_IMAGES", "1")
    store = Store()
    client = MagicMock()
    with patch("requests.get", return_value=_photo_response()) as get, patch("hevy2garmin.garmin.upload_image", side_effect=RuntimeError("upload failed")) as upload:
        sync_workout_images(client, 42, _photo_workout("https://example.com/test.jpg"), store)
        get.assert_not_called()
        sync_workout_images(client, 42, _photo_workout(), store)
        sync_workout_images(client, 42, _photo_workout(), store)
        assert upload.call_count == 1
