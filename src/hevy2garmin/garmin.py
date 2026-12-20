"""Garmin Connect upload — FIT files, activity renaming, descriptions.

Uses garmin-auth for authentication.
"""

from __future__ import annotations

import io
import logging
import time
from pathlib import Path
from hevy2garmin._isotime import parse_iso

from garminconnect import Garmin
from garmin_auth import GarminAuth, RateLimiter

logger = logging.getLogger("hevy2garmin")

_limiter = RateLimiter(delay=1.0, max_retries=3, base_wait=30)


class GarminUploadRejected(RuntimeError):
    """Garmin definitively rejected an import without accepting an activity."""


def get_client(
    email: str | None = None,
    password: str | None = None,
    token_dir: str = "~/.garminconnect",
) -> Garmin:
    """Get an authenticated Garmin client.

    Uses DBTokenStore when DATABASE_URL is set (cloud/Vercel),
    falls back to file-based tokens (local/Docker).
    """
    auth = GarminAuth(**auth_kwargs(email, password, token_dir))
    return auth.login()


def auth_kwargs(
    email: str | None = None,
    password: str | None = None,
    token_dir: str = "~/.garminconnect",
) -> dict:
    """Build the GarminAuth kwargs selecting the right token store.

    Every path that authenticates with Garmin must agree on where tokens
    live, or one writes a store the other never reads and the account looks
    permanently un-authenticated. Shared by get_client and the dashboard's
    direct login so the choice is made in exactly one place.
    """
    from hevy2garmin.db import get_database_url
    database_url = get_database_url()

    kwargs: dict = {"email": email, "password": password}
    if database_url:
        from garmin_auth.storage import DBTokenStore
        kwargs["store"] = DBTokenStore(database_url)
        # Use /tmp for garth token files on read-only filesystems (Vercel)
        kwargs["token_dir"] = "/tmp/.garminconnect"
    else:
        kwargs["token_dir"] = token_dir
    return kwargs


def _sanitize_activity_id(raw: object) -> int | None:
    """Normalize an activity ID returned by the Garmin upload API.

    Garmin occasionally returns ``internalId`` as a string wrapped in quote
    characters (e.g. ``"'23126363872'"``). Stored verbatim, the literal quotes
    make every later Garmin API call 404, so rename silently fails and the
    activity stays named "Strength Training" (#153). Strip surrounding quotes
    and coerce to int; return None if it cannot be parsed.

    Diagnosed by @frankzotynia10 (#143).
    """
    if raw is None:
        return None
    if isinstance(raw, int):
        return raw
    cleaned = str(raw).strip().strip("'\"").strip()
    try:
        return int(cleaned)
    except (ValueError, TypeError):
        return None


def upload_fit(
    client: Garmin,
    fit_path: str | Path,
    workout_start: str | None = None,
    exclude_activity_ids: list[int | str] | set[int | str] | None = None,
) -> dict:
    """Upload a FIT file to Garmin Connect.

    Args:
        client: Authenticated Garmin client.
        fit_path: Path to the .fit file.
        workout_start: ISO-8601 start time for matching the uploaded activity.
        exclude_activity_ids: Activities that existed before the upload. These
            must not be mistaken for the newly imported activity — not even
            when Garmin names one of them in the import result itself.

    Returns dict with upload_id and activity_id (if found).
    """
    fit_path = Path(fit_path)
    if not fit_path.exists():
        raise FileNotFoundError(f"FIT file not found: {fit_path}")

    try:
        resp = _limiter.call(client.upload_activity, str(fit_path))
    except Exception as e:
        # Extract response body from exception chain for debugging
        response = getattr(e, 'response', None)
        if response is None and e.__cause__:
            response = getattr(e.__cause__, 'response', None)
        if response is None and e.__context__:
            response = getattr(e.__context__, 'response', None)
        if response is not None:
            body = response.text[:2000] if hasattr(response, 'text') else str(response)
            logger.error("Upload rejected — status=%s body=%s", getattr(response, 'status_code', '?'), body)
            raise RuntimeError(f"Garmin upload failed ({getattr(response, 'status_code', '?')}): {body}") from e
        logger.error("Upload failed (no response): %s", str(e)[:300])
        raise
    upload_id = None
    activity_id = None

    logger.info("  Upload response type=%s", type(resp).__name__)
    if isinstance(resp, dict):
        detail = resp.get("detailedImportResult", {})
        upload_id = detail.get("uploadId")
        successes = detail.get("successes", [])
        if successes and isinstance(successes, list):
            # internalId may come back as a quoted string ("'123'") — sanitize
            # so the stored ID is a clean int, otherwise rename 404s (#153).
            activity_id = _sanitize_activity_id(successes[0].get("internalId"))
        failures = detail.get("failures", [])
        if failures:
            logger.warning("  Upload failures: %s", failures)
            if not activity_id and not successes:
                raise GarminUploadRejected(f"Garmin rejected upload: {failures}")
        logger.info("  Upload result: upload_id=%s activity_id=%s", upload_id, activity_id)
    else:
        logger.info("  Upload response: %s", str(resp)[:200])

    # A pre-existing activity must never be taken for the new one, even when
    # Garmin reports it as the import "success". Under the "replace" strategy
    # the watch copy shares the workout's start time, so Garmin can answer the
    # import with that id instead of creating a new activity — the caller then
    # deletes the watch copy and renames an activity that is already gone
    # (404). Drop the echoed id and fall through to the start-time lookup.
    if activity_id is not None and exclude_activity_ids:
        excluded = {str(x) for x in exclude_activity_ids}
        if str(activity_id) in excluded:
            logger.warning(
                "  Import result returned excluded activity %s (pre-existing duplicate); "
                "resolving the new activity by start time instead",
                activity_id,
            )
            activity_id = None

    # Find the activity ID for renaming (retry with backoff if needed).
    # Only match by start time — never grab "most recent activity" because
    # that can pick up an unrelated run/ride and rename the wrong thing.
    if not activity_id and workout_start:
        for attempt, wait in enumerate([3, 5, 10], 1):
            time.sleep(wait)
            activity_id = find_activity_by_start_time(
                client,
                workout_start,
                exclude_activity_ids=exclude_activity_ids,
            )
            if activity_id:
                break
            logger.info("  Activity not found yet (attempt %d/%d), retrying...", attempt, 3)

    if activity_id:
        logger.info("  Found activity %s", activity_id)
    else:
        logger.warning("  Could not find activity ID after upload. Workout will appear as 'Strength Training' on Garmin.")

    return {"upload_id": upload_id, "activity_id": activity_id}


def activities_for_workout(client: Garmin, workout: dict) -> list[dict]:
    """Fetch all Garmin activities in the workout's conservative date window."""
    from datetime import timedelta

    start_raw = workout.get("start_time") or workout.get("startTime", "")
    end_raw = workout.get("end_time") or workout.get("endTime", "") or start_raw
    try:
        start = parse_iso(start_raw)
        end = parse_iso(end_raw)
    except (ValueError, TypeError):
        raise ValueError("workout has no valid time window")
    date_from = (start - timedelta(days=1)).date().isoformat()
    date_to = (end + timedelta(days=1)).date().isoformat()
    activities = _limiter.call(client.get_activities_by_date, date_from, date_to)
    return list(activities or [])


def activity_matches_start_time(
    activity: dict,
    target_start: str,
    window_minutes: int = 10,
) -> bool:
    """Return whether an activity starts within ``window_minutes`` of a target."""
    try:
        target = parse_iso(target_start)
    except (AttributeError, ValueError, TypeError):
        return False

    target_naive = target.replace(tzinfo=None) if target.tzinfo else target
    act_start_str = activity.get("startTimeGMT") or activity.get("startTimeLocal", "")
    try:
        act_start = parse_iso(act_start_str)
        act_naive = act_start.replace(tzinfo=None) if act_start.tzinfo else act_start
    except (AttributeError, ValueError, TypeError):
        return False
    return abs((act_naive - target_naive).total_seconds()) < window_minutes * 60


def find_activity_by_start_time(
    client: Garmin,
    target_start: str,
    window_minutes: int = 10,
    exclude_activity_ids: list[int | str] | set[int | str] | None = None,
) -> int | None:
    """Find a Garmin activity matching a start time within a window.

    Searches by date range so old uploaded workouts are found regardless of
    how many newer activities exist on the account.
    """
    from datetime import timedelta

    try:
        target = parse_iso(target_start)
    except (AttributeError, ValueError, TypeError):
        return None

    # Search the workout's date ±1 day to handle timezone edge cases
    target_naive = target.replace(tzinfo=None) if target.tzinfo else target
    date_from = (target_naive - timedelta(days=1)).date().isoformat()
    date_to = (target_naive + timedelta(days=1)).date().isoformat()

    try:
        activities = _limiter.call(client.get_activities_by_date, date_from, date_to)
    except Exception:
        return None

    excluded = {str(activity_id) for activity_id in (exclude_activity_ids or [])}
    for act in activities:
        activity_id = act.get("activityId")
        if str(activity_id) in excluded:
            continue
        # Only match strength training activities — skip runs, bikes, yoga, etc.
        act_type = act.get("activityType", {}).get("typeKey", "")
        if act_type and act_type not in ("strength_training", "other"):
            continue

        if activity_matches_start_time(act, target_start, window_minutes):
            return activity_id
    return None


def rename_activity(client: Garmin, activity_id: int, name: str) -> None:
    """Rename a Garmin activity."""
    _limiter.call(client.set_activity_name, activity_id, name)
    logger.info("  Renamed activity %s to '%s'", activity_id, name)


def set_description(client: Garmin, activity_id: int, description: str) -> None:
    """Set description for a Garmin activity."""
    url = f"/activity-service/activity/{activity_id}"
    payload = {"activityId": activity_id, "description": description}
    client.client.request("PUT", "connectapi", url, json=payload)
    time.sleep(1.0)
    logger.info("  Description set (%d chars)", len(description))


def delete_activity(client: Garmin, activity_id: int) -> None:
    """Delete a Garmin activity.

    Used to remove a watch-recorded activity after uploading a named
    replacement, so the workout appears exactly once on Garmin (#159).
    """
    _limiter.call(client.delete_activity, activity_id)
    logger.info("  Deleted activity %s", activity_id)


def upload_image(client: Garmin, activity_id: int, image_bytes: bytes, filename: str = "image.png") -> None:
    """Upload an image to a Garmin activity."""
    files = {"file": (filename, io.BytesIO(image_bytes))}
    client.client.request(
        "POST", "connectapi",
        f"/activity-service/activity/{activity_id}/image",
        files=files,
    )
    time.sleep(1.0)
    logger.info("  Image uploaded (%dKB)", len(image_bytes) // 1024)


def sync_workout_images(client: Garmin, activity_id: int, workout: dict, store) -> None:
    """Best-effort photo transfer, strictly after the core workout is committed.

    Opt-in; only Hevy's observed media CDN is allowed. Never send API credentials
    to the CDN, follow redirects, retry an uncertain POST, or fail the workout.
    """
    import hashlib
    import os
    from urllib.parse import urlsplit

    import requests

    if os.environ.get("HEVY_SYNC_WORKOUT_IMAGES") != "1" or not activity_id:
        return
    try:
        media = workout.get("media") or []
        if not isinstance(media, list):
            return
        deadline = time.monotonic() + 15
        for item in media[:3]:
            if time.monotonic() >= deadline:
                break
            if not isinstance(item, dict) or item.get("type") != "image":
                continue
            try:
                url = item.get("url")
                if not isinstance(url, str):
                    continue
                parsed = urlsplit(url)
                if (parsed.scheme != "https" or parsed.netloc != "d2l9nsnmtah87f.cloudfront.net"
                        or parsed.username or parsed.password):
                    continue
                limit = 8 * 1024 * 1024
                with requests.get(url, stream=True, timeout=(3, 5), allow_redirects=False) as response:
                    if response.status_code != 200:
                        continue
                    data = bytearray()
                    for chunk in response.iter_content(chunk_size=65536):
                        data.extend(chunk)
                        if len(data) > limit or time.monotonic() >= deadline:
                            break
                if not data or len(data) > limit or time.monotonic() >= deadline:
                    continue
                if data.startswith(b"\xff\xd8\xff"):
                    extension = "jpg"
                elif data.startswith(b"\x89PNG\r\n\x1a\n"):
                    extension = "png"
                else:
                    continue
                digest = hashlib.sha256(data).hexdigest()
                key = f"hevy_photo_{activity_id}_{digest}"
                if store.get_app_config(key):
                    continue
                # Record the attempt before POST: a timeout may still have uploaded.
                store.set_app_config(key, {"attempted": True})
                upload_image(client, activity_id, bytes(data), f"hevy-workout.{extension}")
                store.set_app_config(key, {"attempted": True, "uploaded": True})
            except Exception:
                logger.warning("Hevy photo transfer failed; workout data is already synced")
    except Exception:
        logger.warning("Hevy photo transfer skipped; workout data is already synced")


def find_matching_garmin_activity(
    client: Garmin,
    hevy_workout: dict,
    overlap_threshold: float = 0.70,
    max_drift_minutes: int = 20,
    activity_types: set[str] | None = None,
) -> dict | None:
    """Find a user-recorded Garmin activity matching a Hevy workout.

    Searches for activities that overlap the Hevy workout's time window,
    then scores by temporal overlap and start-time proximity.

    Returns the best-matching activity dict, or None if nothing qualifies.
    Only matches completed activities whose ``activityType.typeKey`` is in
    ``activity_types`` (default: ``{"strength_training"}``). Pass additional
    types (e.g. ``"bouldering"``, ``"indoor_climbing"``) to also enhance
    non-strength watch activities with Hevy exercise data.
    """
    if activity_types is None:
        activity_types = {"strength_training"}
    from datetime import datetime, timedelta, timezone

    start_raw = hevy_workout.get("start_time") or hevy_workout.get("startTime", "")
    end_raw = hevy_workout.get("end_time") or hevy_workout.get("endTime", "")
    if not start_raw or not end_raw:
        return None

    try:
        hevy_start = parse_iso(start_raw)
        hevy_end = parse_iso(end_raw)
    except (ValueError, TypeError):
        return None

    hevy_duration = (hevy_end - hevy_start).total_seconds()
    if hevy_duration <= 0:
        return None

    # Query activities in a window around the workout
    search_start = (hevy_start - timedelta(hours=2)).date().isoformat()
    search_end = (hevy_end + timedelta(hours=2)).date().isoformat()
    try:
        activities = _limiter.call(client.get_activities_by_date, search_start, search_end)
    except Exception as e:
        logger.warning("Could not query Garmin activities for merge: %s", e)
        return None

    best_score = 0.0
    best: dict | None = None

    for act in (activities or []):
        # Hard filter: only configured activity types are eligible for merge
        act_type = act.get("activityType", {}).get("typeKey", "")
        if act_type not in activity_types:
            continue

        # Must be a completed activity (has duration)
        act_duration = act.get("duration", 0)
        if not act_duration or act_duration <= 0:
            continue

        # Parse start time
        act_start_str = act.get("startTimeGMT") or act.get("startTimeLocal", "")
        try:
            if "T" not in act_start_str:
                act_start_str = act_start_str.replace(" ", "T")
            act_start = parse_iso(act_start_str)
            if act_start.tzinfo is None:
                act_start = act_start.replace(tzinfo=timezone.utc)
        except (ValueError, TypeError):
            continue

        act_end = act_start + timedelta(seconds=act_duration)

        # Check: activity must be finished. Garmin only sets duration > 0
        # once the activity is saved/stopped. We also reject activities whose
        # end time is more than 5 minutes into the future (clock skew margin).
        if act_end > datetime.now(timezone.utc) + timedelta(minutes=5):
            continue

        # Compute temporal overlap
        overlap_start = max(hevy_start.replace(tzinfo=timezone.utc), act_start.replace(tzinfo=timezone.utc))
        overlap_end = min(hevy_end.replace(tzinfo=timezone.utc), act_end.replace(tzinfo=timezone.utc))
        overlap_s = max(0.0, (overlap_end - overlap_start).total_seconds())
        overlap_pct = overlap_s / hevy_duration

        if overlap_pct < overlap_threshold:
            continue

        # Check start drift
        drift_s = abs((act_start.replace(tzinfo=timezone.utc) - hevy_start.replace(tzinfo=timezone.utc)).total_seconds())
        drift_min = drift_s / 60
        if drift_min > max_drift_minutes:
            continue

        # Score: overlap dominates, drift is a small penalty
        score = (overlap_pct * 100) - (drift_min * 0.5)
        if score > best_score:
            best_score = score
            best = act

    if best:
        logger.info(
            "Merge match: Garmin activity %s (overlap %.0f%%, drift %.1fmin)",
            best.get("activityId"), best_score, 0,
        )
    return best


def get_activity_exercise_sets(client: Garmin, activity_id: int) -> dict:
    """GET exercise sets for a Garmin activity (for backup before merge)."""
    time.sleep(1.0)
    return client.get_activity_exercise_sets(activity_id)


def push_exercise_sets(client: Garmin, activity_id: int, payload: dict) -> None:
    """PUT exercise sets to an existing Garmin activity.

    Uses the undocumented /activity-service/activity/{id}/exerciseSets endpoint.
    Atomically replaces ALL exercise sets on the activity.

    Note: called directly (not through _limiter) because the endpoint returns
    204 No Content which the rate limiter misinterprets as an error.
    """
    url = f"/activity-service/activity/{activity_id}/exerciseSets"
    time.sleep(1.0)  # manual rate limit
    client.client.request("PUT", "connectapi", url, json=payload)
    logger.info("  Pushed %d exercise sets to activity %s", len(payload.get("exerciseSets", [])), activity_id)


def create_workout(client: Garmin, payload: dict) -> int | None:
    """Create a planned workout in the Garmin Connect Workouts library.

    POSTs to the undocumented /workout-service/workout endpoint — the same one
    the Garmin Connect web UI uses to save a workout. Unlike upload_fit(), this
    creates a *plan* (a reusable template shown under Training > Workouts), not a
    completed activity. Returns the new workoutId, or None if absent.

    Called directly (not through _limiter) so the JSON response body — which
    carries the workoutId — is returned verbatim; the limiter is tuned for the
    activity endpoints' 204s.
    """
    time.sleep(1.0)  # manual rate limit
    resp = client.client.request(
        "POST", "connectapi", "/workout-service/workout", json=payload
    )
    data = resp.json() if hasattr(resp, "json") else resp
    workout_id = data.get("workoutId") if isinstance(data, dict) else None
    logger.info("  Created Garmin workout %s ('%s')", workout_id, payload.get("workoutName"))
    return workout_id


def list_workouts(client: Garmin, limit: int = 100) -> list[dict]:
    """List the user's saved Garmin workouts (for idempotency / reconciliation).

    Raises on a non-list 2xx body (an error envelope or a shape drift) so callers
    treat it as "unknown" rather than an empty library. Reading an error-as-200 as
    ``[]`` would make routine reconciliation flag every synced routine as deleted on
    Garmin. Both callers wrap this in a best-effort try/except, so a raise degrades
    to the last-known DB state instead of acting on a false empty listing.
    """
    time.sleep(1.0)  # manual rate limit
    resp = client.client.request(
        "GET",
        "connectapi",
        f"/workout-service/workouts?start=1&limit={limit}&myWorkoutsOnly=true",
    )
    data = resp.json() if hasattr(resp, "json") else resp
    if not isinstance(data, list):
        raise RuntimeError(
            f"Garmin workout listing returned a {type(data).__name__}, not a list; "
            "treating as unknown rather than empty"
        )
    return data


def delete_workout(client: Garmin, workout_id: int | str) -> None:
    """Delete a saved Garmin workout (used to recreate one after a routine edit)."""
    time.sleep(1.0)  # manual rate limit
    client.client.request(
        "DELETE", "connectapi", f"/workout-service/workout/{workout_id}"
    )
    logger.info("  Deleted Garmin workout %s", workout_id)


def schedule_workout(client: Garmin, workout_id: int | str, date: str) -> int | None:
    """Schedule a saved Garmin workout onto the calendar for ``date`` (YYYY-MM-DD).

    Returns the ``workoutScheduleId`` Garmin assigns to the new calendar entry so
    the caller can track and later unschedule it (Garmin appends a fresh entry on
    every POST — it does not dedup server-side). Returns ``None`` if the response
    carries no parseable id, so scheduling still succeeds even if the shape drifts.
    """
    time.sleep(1.0)  # manual rate limit
    resp = client.client.request(
        "POST",
        "connectapi",
        f"/workout-service/schedule/{workout_id}",
        json={"date": date},
    )
    logger.info("  Scheduled Garmin workout %s for %s", workout_id, date)
    try:
        data = resp.json() if hasattr(resp, "json") else resp
        return data.get("workoutScheduleId") if isinstance(data, dict) else None
    except Exception:
        return None


def unschedule_workout(client: Garmin, scheduled_id: int | str) -> None:
    """Remove a calendar entry (``workoutScheduleId``) without deleting the workout."""
    time.sleep(1.0)  # manual rate limit
    client.client.request(
        "DELETE", "connectapi", f"/workout-service/schedule/{scheduled_id}"
    )
    logger.info("  Unscheduled Garmin calendar entry %s", scheduled_id)


def generate_description(workout: dict, calories: int | None = None, avg_hr: int | None = None) -> str:
    """Compact workout summary with actual set weights and repetitions."""
    title = workout.get("title", "Workout")
    header = [title]
    start = workout.get("start_time") or workout.get("startTime", "")
    end = workout.get("end_time") or workout.get("endTime", "")
    if start and end:
        try:
            duration_s = int((parse_iso(end) - parse_iso(start)).total_seconds())
            if duration_s > 0:
                header.append(f"{duration_s // 60} min")
        except (TypeError, ValueError):
            pass
    if calories:
        header.append(f"{calories} kcal")
    if avg_hr:
        header.append(f"avg {avg_hr} bpm")
    lines = [" · ".join(header)]
    for ex in workout.get("exercises", []):
        name = ex.get("title") or ex.get("name", "Unknown")
        all_sets = ex.get("sets", [])
        working = [s for s in all_sets if s.get("type") != "warmup"]
        warmup = [s for s in all_sets if s.get("type") == "warmup"]
        if not working:
            if warmup:
                label = "set" if len(warmup) == 1 else "sets"
                lines.append(f"{name}: {len(warmup)} warmup {label}")
            continue
        label = "set" if len(working) == 1 else "sets"
        parts = [f"{len(working)} {label}"]
        has_reps = any(s.get("reps") is not None for s in working)
        has_weight = any(s.get("weight_kg") or s.get("weight") for s in working)
        has_distance = any(s.get("distance_meters") for s in working)
        has_duration = any(s.get("duration_seconds") for s in working)
        if not has_reps and not has_weight and (has_distance or has_duration):
            dist = sum(s.get("distance_meters") or 0 for s in working)
            duration = sum(s.get("duration_seconds") or 0 for s in working)
            if dist:
                parts.append(f"{dist / 1000:.1f}km")
            if duration:
                minutes, seconds = divmod(int(duration), 60)
                parts.append(f"{minutes}min" + (f"{seconds}s" if seconds else ""))
        else:
            groups = []
            for s in working:
                w = s.get("weight_kg")
                if w is None:
                    w = s.get("weight")
                reps = s.get("reps")
                duration = s.get("duration_seconds")
                value = str(reps) if reps is not None else (f"{duration}s" if duration is not None else "—")
                kind = s.get("type") or "normal"
                suffix = {"failure": " (F)", "dropset": " (D)"}.get(kind, "")
                if groups and groups[-1][0] == w and groups[-1][1] == kind:
                    groups[-1][2].append(value)
                else:
                    groups.append((w, kind, [value], suffix))
            parts.append("; ".join(
                (f"{w:.1f}kg × " if w is not None else "") + "/".join(values) + suffix
                for w, _, values, suffix in groups
            ))
        rpe = [s.get("rpe") for s in working]
        valid_rpe = [f"{v:g}" if isinstance(v, (int, float)) and not isinstance(v, bool) and 6 <= v <= 10 else "—" for v in rpe]
        if any(v != "—" for v in valid_rpe):
            parts.append("RPE " + "/".join(valid_rpe))
        lines.append(f"{name}: {' · '.join(parts)}")
    return "\n".join(lines)
