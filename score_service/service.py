import unicodedata
import uuid
import zlib
from datetime import datetime, timedelta, timezone

from score_service.ddb import TtlCache, delete, put, retryable, update
from score_service.settings import (
    ABANDONED_TTL_DAYS,
    CACHE_SECONDS,
    MAX_SCORE_VALUE,
    MAX_STREAK,
    NORM_SCALE,
    RETRY_LIMIT,
    STAGE_TTL_DAYS,
    WATCH_SHARDS,
)


class ScoreError(Exception):
    def __init__(self, status, detail):
        self.status = status
        self.detail = detail
        super().__init__(detail)


class Done:
    def __init__(self, status, body):
        self.status = status
        self.body = body


class Tx:
    def __init__(self, status, body):
        self.status = status
        self.body = body
        self.items = []

    def add(self, item):
        self.items.append(item)
        return self


class ScoreService:
    def __init__(self, store):
        self.store = store
        self.cache = TtlCache(CACHE_SECONDS)

    def start(self, user_id, calendar_id, game_id, occurrence_id, attempt_id):
        def build():
            user = self._user(user_id)
            game = self._game(calendar_id, game_id)
            occurrence = self._occurrence(calendar_id, game_id, occurrence_id)
            sequence_no = int(occurrence["sequence_no"])
            existing = self._attempt_by_id(user_id, attempt_id)
            if existing:
                if existing["calendar_id"] != calendar_id or existing["game_id"] != game_id or existing["occurrence_id"] != occurrence_id:
                    raise ScoreError(409, "attempt_id is already used")
                return Done(200, attempt_body(existing, created=False))
            now = utc_now()
            if not (parse_time(occurrence["start_at"]) <= now <= parse_time(occurrence["end_at"])):
                raise ScoreError(400, "occurrence window is closed")
            result = self._result(user_id, calendar_id, game_id, occurrence_id)
            if result:
                raise ScoreError(409, "occurrence already completed")
            marker = self._marker(user_id, calendar_id, game_id, occurrence_id)
            if marker:
                open_attempt = self._attempt_by_id(user_id, marker["attempt_id"])
                if open_attempt and open_attempt["status"] == "IN_PROGRESS" and parse_time(open_attempt["expires_at"]) > now:
                    return Done(200, attempt_body(open_attempt, created=False))
            started_at = iso(now)
            expires_at = iso(now + timedelta(seconds=int(game["max_attempt_duration_sec"])))
            attempt = {
                "user_id": user_id,
                "sk": attempt_sk(calendar_id, game_id, occurrence_id, attempt_id),
                "attempt_id": attempt_id,
                "calendar_id": calendar_id,
                "game_id": game_id,
                "occurrence_id": occurrence_id,
                "sequence_no": sequence_no,
                "status": "IN_PROGRESS",
                "started_at": started_at,
                "expires_at": expires_at,
                "version": 1,
                "ttl": epoch(expires_at) + ABANDONED_TTL_DAYS * 86400,
            }
            marker_item = {
                "user_id": user_id,
                "sk": marker_sk(calendar_id, game_id, occurrence_id),
                "attempt_id": attempt_id,
                "calendar_id": calendar_id,
                "game_id": game_id,
                "occurrence_id": occurrence_id,
                "status": "IN_PROGRESS",
            }
            previous_marker_id = marker["attempt_id"] if marker else None
            marker_condition = "attribute_not_exists(user_id) OR attempt_id = :previous"
            marker_values = {":previous": previous_marker_id or attempt_id}
            if previous_marker_id is None:
                marker_condition = "attribute_not_exists(user_id)"
                marker_values = None
            tx = Tx(201, attempt_body(attempt, created=True))
            tx.add(put("game_attempt_data", attempt, "attribute_not_exists(sk)"))
            tx.add(put("game_attempt_data", marker_item, marker_condition, marker_values))
            game_row = self._game_aggregate(user_id, calendar_id, game_id)
            if game_row and game_row.get("last_credited_occurrence_id") == occurrence_id:
                return tx
            new_streak, watch_pk = next_streak(game_row, sequence_no, calendar_id, game_id, user_id)
            tx.body["streak_count"] = new_streak
            if game_row:
                tx.add(
                    update(
                        "game_aggregate",
                        {"user_id": user_id, "sk": game_sk(calendar_id, game_id)},
                        "SET streak_count = :streak, last_started_sequence = :sequence, last_credited_occurrence_id = :occurrence, watch_pk = :watch, version = :next",
                        "version = :current",
                        {
                            ":streak": new_streak,
                            ":sequence": sequence_no,
                            ":occurrence": occurrence_id,
                            ":watch": watch_pk,
                            ":next": int(game_row["version"]) + 1,
                            ":current": int(game_row["version"]),
                        },
                    )
                )
            else:
                tx.add(
                    put(
                        "game_aggregate",
                        game_aggregate_item(user, calendar_id, game_id, new_streak, sequence_no, occurrence_id, started_at, watch_pk),
                        "attribute_not_exists(sk)",
                    )
                )
            if not game["counts_toward_unified"]:
                return tx
            user_row = self._user_aggregate(user_id, calendar_id)
            old_streak = int(game_row["streak_count"]) if game_row else 0
            unified_streak = (int(user_row["streak_count"]) if user_row else 0) - old_streak + new_streak
            if user_row:
                tx.add(
                    update(
                        "user_aggregate",
                        {"user_id": user_id, "sk": calendar_id},
                        "SET streak_count = :streak, version = :next",
                        "version = :current",
                        {
                            ":streak": unified_streak,
                            ":next": int(user_row["version"]) + 1,
                            ":current": int(user_row["version"]),
                        },
                    )
                )
            else:
                tx.add(
                    put(
                        "user_aggregate",
                        user_aggregate_item(user, calendar_id, started_at, streak_count=unified_streak),
                        "attribute_not_exists(sk)",
                    )
                )
            tx.body["unified_streak"] = unified_streak
            return tx

        return self._commit(build)

    def submit_stage(self, user_id, calendar_id, attempt_id, stage_id, score):
        def build():
            self._user(user_id)
            attempt = self._require_attempt(user_id, calendar_id, attempt_id)
            game = self._game(calendar_id, attempt["game_id"])
            if stage_id not in list(game["required_stage_ids"]):
                raise ScoreError(400, "stage is not part of this game")
            stage_max = int(dict(game["stage_max"])[stage_id])
            if score > stage_max:
                raise ScoreError(400, "score exceeds the stage maximum")
            current = self.store.get("stage_score", {"user_id": user_id, "sk": stage_sk(attempt_id, stage_id)})
            if current:
                if int(current["score"]) != score:
                    raise ScoreError(409, "stage score conflicts with the stored score")
                return Done(200, stage_body(attempt, stage_id, score, replay=True))
            if attempt["status"] != "IN_PROGRESS" or parse_time(attempt["expires_at"]) <= utc_now():
                raise ScoreError(409, "attempt is not open")
            submitted_at = iso(utc_now())
            version = int(attempt["version"])
            stage = {
                "user_id": user_id,
                "sk": stage_sk(attempt_id, stage_id),
                "attempt_id": attempt_id,
                "stage_id": stage_id,
                "calendar_id": calendar_id,
                "game_id": attempt["game_id"],
                "occurrence_id": attempt["occurrence_id"],
                "score": score,
                "submitted_at": submitted_at,
                "ttl": epoch(attempt["expires_at"]) + ABANDONED_TTL_DAYS * 86400,
            }
            tx = Tx(200, stage_body(attempt, stage_id, score, replay=False, version=version + 1))
            tx.add(put("stage_score", stage, "attribute_not_exists(sk)"))
            tx.add(
                update(
                    "game_attempt_data",
                    {"user_id": user_id, "sk": attempt["sk"]},
                    "SET version = :next",
                    "#status = :open AND version = :current AND expires_at > :now",
                    {":next": version + 1, ":open": "IN_PROGRESS", ":current": version, ":now": iso(utc_now())},
                )
            )
            tx.items[-1]["Update"]["ExpressionAttributeNames"] = {"#status": "status"}
            return tx

        return self._commit(build)

    def complete(self, user_id, calendar_id, attempt_id):
        def build():
            self._user(user_id)
            attempt = self._require_attempt(user_id, calendar_id, attempt_id)
            game = self._game(calendar_id, attempt["game_id"])
            result = self._result(user_id, calendar_id, attempt["game_id"], attempt["occurrence_id"])
            if attempt["status"] == "COMPLETED" or result:
                if not result:
                    raise ScoreError(409, "completion is missing its result")
                return Done(200, result_body(result, attempt))
            if attempt["status"] != "IN_PROGRESS" or parse_time(attempt["expires_at"]) <= utc_now():
                raise ScoreError(409, "attempt is not open")
            stages = self._stages(user_id, attempt_id)
            occurrence_score = score_stages(stages, list(game["required_stage_ids"]), int(game["max_score"]))
            completed_at = iso(utc_now())
            version = int(attempt["version"])
            result_item = {
                "user_id": user_id,
                "sk": result_sk(calendar_id, attempt["game_id"], attempt["occurrence_id"]),
                "attempt_id": attempt_id,
                "calendar_id": calendar_id,
                "game_id": attempt["game_id"],
                "occurrence_id": attempt["occurrence_id"],
                "score": occurrence_score,
                "completed_at": completed_at,
                "ttl": self._result_ttl(calendar_id, completed_at),
            }
            game_row = self._game_aggregate(user_id, calendar_id, attempt["game_id"])
            user_row = self._user_aggregate(user_id, calendar_id)
            if not game_row or (game["counts_toward_unified"] and not user_row):
                raise ScoreError(409, "attempt has no aggregate to complete")
            new_game_total = int(game_row["total_score"]) + occurrence_score
            self._guard_score(new_game_total)
            new_contribution = contribution(new_game_total, game) if game["counts_toward_unified"] else 0
            old_contribution = int(game_row.get("unified_contribution") or 0)
            new_unified_total = int(user_row["total_score"]) + new_contribution - old_contribution if user_row else new_contribution
            self._guard_score(new_unified_total)
            body = result_body(result_item, attempt)
            body["game_total"] = new_game_total if occurrence_score or new_game_total != int(game_row["total_score"]) else int(game_row["total_score"])
            body["unified_total"] = new_unified_total if user_row else 0
            write_game = occurrence_score != 0 or new_game_total != int(game_row["total_score"])
            write_user = bool(user_row) and new_unified_total != int(user_row["total_score"])
            if not write_game:
                body["game_total"] = int(game_row["total_score"])
            if user_row and not write_user:
                body["unified_total"] = int(user_row["total_score"])
            tx = Tx(200, body)
            tx.add(
                update(
                    "game_attempt_data",
                    {"user_id": user_id, "sk": attempt["sk"]},
                    "SET #status = :completed, version = :next REMOVE #ttl",
                    "#status = :open AND version = :current AND expires_at > :now",
                    {
                        ":completed": "COMPLETED",
                        ":next": version + 1,
                        ":open": "IN_PROGRESS",
                        ":current": version,
                        ":now": iso(utc_now()),
                    },
                )
            )
            tx.items[-1]["Update"]["ExpressionAttributeNames"] = {"#status": "status", "#ttl": "ttl"}
            tx.add(
                delete(
                    "game_attempt_data",
                    {"user_id": user_id, "sk": marker_sk(calendar_id, attempt["game_id"], attempt["occurrence_id"])},
                    "attribute_not_exists(attempt_id) OR attempt_id = :attempt_id",
                    {":attempt_id": attempt_id},
                )
            )
            tx.add(put("game_result", result_item, "attribute_not_exists(sk)"))
            if write_game:
                values = {
                    ":score": new_game_total,
                    ":contribution": new_contribution,
                    ":next": int(game_row["version"]) + 1,
                    ":current": int(game_row["version"]),
                }
                expression = "SET total_score = :score, unified_contribution = :contribution, version = :next"
                if new_game_total != int(game_row["total_score"]):
                    expression += ", achievement_at = :achieved"
                    values[":achieved"] = completed_at
                tx.add(
                    update(
                        "game_aggregate",
                        {"user_id": user_id, "sk": game_row["sk"]},
                        expression,
                        "version = :current",
                        values,
                    )
                )
            if write_user:
                values = {
                    ":score": new_unified_total,
                    ":next": int(user_row["version"]) + 1,
                    ":current": int(user_row["version"]),
                }
                expression = "SET total_score = :score, version = :next"
                if new_unified_total != int(user_row["total_score"]):
                    expression += ", achievement_at = :achieved"
                    values[":achieved"] = completed_at
                tx.add(
                    update(
                        "user_aggregate",
                        {"user_id": user_id, "sk": user_row["sk"]},
                        expression,
                        "version = :current",
                        values,
                    )
                )
            stage_ttl = epoch(completed_at) + STAGE_TTL_DAYS * 86400
            for stage in stages:
                tx.add(
                    update(
                        "stage_score",
                        {"user_id": user_id, "sk": stage["sk"]},
                        "SET #ttl = :ttl",
                        "attribute_exists(sk)",
                        {":ttl": stage_ttl},
                    )
                )
                tx.items[-1]["Update"]["ExpressionAttributeNames"] = {"#ttl": "ttl"}
            return tx

        return self._commit(build)

    def correct_score(self, actor, calendar_id, user_id, game_id, total_score):
        def build():
            self._user(user_id)
            game = self._game(calendar_id, game_id)
            game_row = self._game_aggregate(user_id, calendar_id, game_id)
            if not game_row:
                raise ScoreError(404, "game aggregate not found")
            self._guard_score(total_score)
            new_contribution = contribution(total_score, game) if game["counts_toward_unified"] else 0
            old_contribution = int(game_row.get("unified_contribution") or 0)
            user_row = self._user_aggregate(user_id, calendar_id)
            if game["counts_toward_unified"] and not user_row:
                raise ScoreError(409, "unified aggregate not found")
            new_unified = int(user_row["total_score"]) + new_contribution - old_contribution if user_row else 0
            self._guard_score(new_unified)
            changed_game = total_score != int(game_row["total_score"]) or new_contribution != old_contribution
            changed_user = bool(user_row) and new_unified != int(user_row["total_score"])
            body = {
                "user_id": user_id,
                "game_id": game_id,
                "total_score": total_score if changed_game else int(game_row["total_score"]),
                "unified_total": new_unified if changed_user else (int(user_row["total_score"]) if user_row else 0),
            }
            if not changed_game and not changed_user:
                return Done(200, body)
            achieved = iso(utc_now())
            tx = Tx(200, body)
            values = {
                ":score": total_score,
                ":contribution": new_contribution,
                ":next": int(game_row["version"]) + 1,
                ":current": int(game_row["version"]),
            }
            expression = "SET total_score = :score, unified_contribution = :contribution, version = :next"
            if total_score != int(game_row["total_score"]):
                expression += ", achievement_at = :achieved"
                values[":achieved"] = achieved
            tx.add(update("game_aggregate", {"user_id": user_id, "sk": game_row["sk"]}, expression, "version = :current", values))
            if changed_user:
                values = {
                    ":score": new_unified,
                    ":next": int(user_row["version"]) + 1,
                    ":current": int(user_row["version"]),
                    ":achieved": achieved,
                }
                tx.add(
                    update(
                        "user_aggregate",
                        {"user_id": user_id, "sk": user_row["sk"]},
                        "SET total_score = :score, achievement_at = :achieved, version = :next",
                        "version = :current",
                        values,
                    )
                )
            tx.add(self._audit(actor, user_id, calendar_id, "score_correction", {"game_id": game_id, "total_score": int(game_row["total_score"])}, {"game_id": game_id, "total_score": total_score}))
            return tx

        return self._commit(build)

    def disqualify(self, actor, calendar_id, user_id, removed):
        action = "remove" if removed else "disqualify"

        def build():
            user = self._user(user_id)
            rows = self._game_aggregates(user_id, calendar_id)
            user_row = self._user_aggregate(user_id, calendar_id)
            contributing = []
            for row in rows:
                game = self._game(calendar_id, row["game_id"])
                if game["counts_toward_unified"]:
                    contributing.append(row)
            streak_delta = sum(int(row["streak_count"]) for row in contributing)
            score_delta = sum(int(row.get("unified_contribution") or 0) for row in contributing)
            pending = [row for row in rows if not self._cleared(row, removed)]
            user_pending = bool(user_row) and not self._user_cleared(user_row, removed, streak_delta, score_delta)
            body = {"user_id": user_id, "disqualified": True, "removed": removed}
            if not pending and not user_pending:
                return Done(200, body)
            tx = Tx(200, body)
            for row in pending:
                expression = "SET streak_count = :zero, unified_contribution = :zero, disqualified = :yes, version = :next"
                if removed:
                    expression += ", removed = :removed"
                expression += " REMOVE watch_pk"
                values = {
                    ":zero": 0,
                    ":yes": True,
                    ":next": int(row["version"]) + 1,
                    ":current": int(row["version"]),
                }
                if removed:
                    values[":removed"] = True
                tx.add(update("game_aggregate", {"user_id": user_id, "sk": row["sk"]}, expression, "version = :current", values))
            if user_row:
                new_streak = int(user_row["streak_count"]) - streak_delta
                new_total = int(user_row["total_score"]) - score_delta
                expression = "SET streak_count = :streak, total_score = :score, disqualified = :yes, version = :next"
                values = {
                    ":streak": new_streak,
                    ":score": new_total,
                    ":yes": True,
                    ":next": int(user_row["version"]) + 1,
                    ":current": int(user_row["version"]),
                }
                if removed:
                    expression += ", removed = :removed"
                    values[":removed"] = True
                tx.add(update("user_aggregate", {"user_id": user_id, "sk": user_row["sk"]}, expression, "version = :current", values))
            elif rows:
                tx.add(put("user_aggregate", user_aggregate_item(user, calendar_id, iso(utc_now()), streak_count=0, total_score=0, disqualified=True, removed=removed), "attribute_not_exists(sk)"))
            tx.add(self._audit(actor, user_id, calendar_id, action, {"disqualified": False, "removed": False}, {"disqualified": True, "removed": removed}))
            return tx

        return self._commit(build)

    def _commit(self, build):
        last = None
        for _ in range(RETRY_LIMIT):
            built = build()
            if isinstance(built, Done):
                return built
            reasons = self.store.transact(built.items)
            if reasons is None:
                return Done(built.status, built.body)
            last = reasons
            if not retryable(reasons):
                break
        detail = "write conflicted, retry the request"
        if last:
            codes = [reason.get("Code") for reason in last if reason.get("Code") not in {None, "None"}]
            if codes:
                detail = f"{detail} ({codes[0]})"
        raise ScoreError(409, detail)

    def _user(self, user_id):
        user = self.store.get("user_data", {"user_id": user_id})
        if not user:
            raise ScoreError(404, "user not found")
        return user

    def _game(self, calendar_id, game_id):
        key = ("game", calendar_id, game_id)
        cached = self.cache.get(key)
        if cached:
            return cached
        calendar = self.store.get("calendar_data", {"calendar_id": calendar_id})
        if not calendar:
            raise ScoreError(404, "calendar not found")
        game = self.store.get("game_configuration", {"calendar_id": calendar_id, "game_id": game_id})
        if not game:
            raise ScoreError(404, "game not found")
        game["counts_toward_unified"] = bool(game["counts_toward_unified"])
        game["archive_at"] = calendar.get("archive_at")
        self.cache.set(key, game)
        return game

    def _occurrence(self, calendar_id, game_id, occurrence_id):
        key = ("calendar", calendar_id, game_id)
        rows = self.cache.get(key)
        if rows is None:
            rows = self.store.query(
                "game_calendar",
                "calendar_game_id = :pk",
                {":pk": f"{calendar_id}#{game_id}"},
            )
            self.cache.set(key, rows)
        for row in rows:
            if row["occurrence_id"] == occurrence_id:
                return row
        raise ScoreError(404, "occurrence not found")

    def _attempt_by_id(self, user_id, attempt_id):
        rows = self.store.query(
            "game_attempt_data",
            "user_id = :user AND begins_with(sk, :prefix)",
            {":user": user_id, ":prefix": "ATTEMPT#"},
        )
        for row in rows:
            if row.get("attempt_id") == attempt_id:
                return row
        return None

    def _require_attempt(self, user_id, calendar_id, attempt_id):
        attempt = self._attempt_by_id(user_id, attempt_id)
        if not attempt or attempt["calendar_id"] != calendar_id:
            raise ScoreError(404, "attempt not found")
        return attempt

    def _marker(self, user_id, calendar_id, game_id, occurrence_id):
        return self.store.get(
            "game_attempt_data",
            {"user_id": user_id, "sk": marker_sk(calendar_id, game_id, occurrence_id)},
        )

    def _result(self, user_id, calendar_id, game_id, occurrence_id):
        return self.store.get(
            "game_result",
            {"user_id": user_id, "sk": result_sk(calendar_id, game_id, occurrence_id)},
        )

    def _game_aggregate(self, user_id, calendar_id, game_id):
        return self.store.get("game_aggregate", {"user_id": user_id, "sk": game_sk(calendar_id, game_id)})

    def _user_aggregate(self, user_id, calendar_id):
        return self.store.get("user_aggregate", {"user_id": user_id, "sk": calendar_id})

    def _game_aggregates(self, user_id, calendar_id):
        return self.store.query(
            "game_aggregate",
            "user_id = :user AND begins_with(sk, :prefix)",
            {":user": user_id, ":prefix": f"{calendar_id}#"},
        )

    def _stages(self, user_id, attempt_id):
        return self.store.query(
            "stage_score",
            "user_id = :user AND begins_with(sk, :prefix)",
            {":user": user_id, ":prefix": f"{attempt_id}#"},
        )

    def _result_ttl(self, calendar_id, completed_at):
        calendar = self.store.get("calendar_data", {"calendar_id": calendar_id})
        if calendar and calendar.get("archive_at"):
            return epoch(calendar["archive_at"])
        return epoch(completed_at) + 180 * 86400

    def _audit(self, actor, user_id, calendar_id, action, before, after):
        stamp = iso(utc_now())
        return put(
            "admin_audit",
            {
                "user_id": user_id,
                "sk": f"{calendar_id}#{stamp}#{uuid.uuid4()}",
                "calendar_id": calendar_id,
                "action": action,
                "actor": actor,
                "before": before,
                "after": after,
                "ttl": epoch(stamp) + 365 * 86400,
            },
        )

    def _guard_score(self, score):
        if score < 0 or score > MAX_SCORE_VALUE:
            raise ScoreError(400, "score is outside the supported range")

    def _cleared(self, row, removed):
        cleared = int(row["streak_count"]) == 0 and int(row.get("unified_contribution") or 0) == 0 and bool(row.get("disqualified")) and not row.get("watch_pk")
        if removed:
            return cleared and bool(row.get("removed"))
        return cleared

    def _user_cleared(self, row, removed, streak_delta, score_delta):
        cleared = streak_delta == 0 and score_delta == 0 and bool(row.get("disqualified"))
        if removed:
            return cleared and bool(row.get("removed"))
        return cleared


def next_streak(game_row, sequence_no, calendar_id, game_id, user_id):
    previous = int(game_row["last_started_sequence"]) if game_row and game_row.get("last_started_sequence") is not None else None
    current = int(game_row["streak_count"]) if game_row else 0
    streak = current + 1 if previous is not None and previous == sequence_no - 1 else 1
    streak = min(streak, MAX_STREAK)
    shard = zlib.crc32(user_id.encode("utf-8")) % WATCH_SHARDS
    watch_pk = f"{calendar_id}#{game_id}#{sequence_no + 1:06d}#{shard}"
    return streak, watch_pk


def contribution(game_total, game):
    return (game_total * int(game["weight"]) * NORM_SCALE) // int(game["max_score"])


def score_stages(stages, required_ids, max_score):
    required = set(required_ids)
    found = {}
    for stage in stages:
        stage_id = stage["stage_id"]
        if stage_id not in required:
            raise ScoreError(409, "unknown stage on attempt")
        found[stage_id] = int(stage["score"])
    missing = [stage_id for stage_id in required_ids if stage_id not in found]
    if missing:
        raise ScoreError(409, "required stages are missing")
    total = sum(found[stage_id] for stage_id in required_ids)
    if total > max_score:
        raise ScoreError(409, "occurrence score exceeds max_score")
    return total


def name_sort_key(display_name):
    return unicodedata.normalize("NFKC", display_name).casefold()


def game_aggregate_item(user, calendar_id, game_id, streak, sequence_no, occurrence_id, started_at, watch_pk):
    return {
        "user_id": user["user_id"],
        "sk": game_sk(calendar_id, game_id),
        "calendar_id": calendar_id,
        "game_id": game_id,
        "total_score": 0,
        "unified_contribution": 0,
        "streak_count": streak,
        "last_started_sequence": sequence_no,
        "last_credited_occurrence_id": occurrence_id,
        "achievement_at": started_at,
        "name_sort_key": name_sort_key(user["display_name"]),
        "display_name": user["display_name"],
        "version": 1,
        "disqualified": False,
        "removed": False,
        "watch_pk": watch_pk,
    }


def user_aggregate_item(user, calendar_id, started_at, streak_count, total_score=0, disqualified=False, removed=False):
    return {
        "user_id": user["user_id"],
        "sk": calendar_id,
        "calendar_id": calendar_id,
        "total_score": total_score,
        "streak_count": streak_count,
        "achievement_at": started_at,
        "name_sort_key": name_sort_key(user["display_name"]),
        "display_name": user["display_name"],
        "version": 1,
        "disqualified": disqualified,
        "removed": removed,
    }


def attempt_body(attempt, created):
    body = {
        "attempt_id": attempt["attempt_id"],
        "calendar_id": attempt["calendar_id"],
        "game_id": attempt["game_id"],
        "occurrence_id": attempt["occurrence_id"],
        "sequence_no": int(attempt["sequence_no"]),
        "status": attempt["status"],
        "started_at": attempt["started_at"],
        "expires_at": attempt["expires_at"],
        "version": int(attempt["version"]),
        "created": created,
    }
    return body


def stage_body(attempt, stage_id, score, replay, version=None):
    return {
        "attempt_id": attempt["attempt_id"],
        "stage_id": stage_id,
        "score": score,
        "version": int(version if version is not None else attempt["version"]),
        "idempotent_replay": replay,
    }


def result_body(result, attempt):
    return {
        "attempt_id": result["attempt_id"],
        "calendar_id": attempt["calendar_id"],
        "game_id": attempt["game_id"],
        "occurrence_id": attempt["occurrence_id"],
        "score": int(result["score"]),
        "completed_at": result["completed_at"],
    }


def attempt_sk(calendar_id, game_id, occurrence_id, attempt_id):
    return f"ATTEMPT#{calendar_id}#{game_id}#{occurrence_id}#{attempt_id}"


def marker_sk(calendar_id, game_id, occurrence_id):
    return f"OPEN#{calendar_id}#{game_id}#{occurrence_id}"


def stage_sk(attempt_id, stage_id):
    return f"{attempt_id}#{stage_id}"


def result_sk(calendar_id, game_id, occurrence_id):
    return f"{calendar_id}#{game_id}#{occurrence_id}"


def game_sk(calendar_id, game_id):
    return f"{calendar_id}#{game_id}"


def utc_now():
    return datetime.now(timezone.utc)


def iso(value):
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def epoch(value):
    return int(parse_time(value).timestamp())
