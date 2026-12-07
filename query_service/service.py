import hashlib
import json
import re
import time
from datetime import datetime, timezone

from redis.exceptions import RedisError

from query_service.boards import read_page, read_rank
from query_service.settings import CACHE_TTL_SECONDS, ID_PATTERN, PAGE_SIZE, SNAPSHOT_PAGES


class QueryError(Exception):
    def __init__(self, status, detail):
        self.status = status
        self.detail = detail
        super().__init__(detail)


class PageResult:
    def __init__(self, status, body=None, etag=None, stale=False):
        self.status = status
        self.body = body
        self.etag = etag
        self.stale = stale


class QueryService:
    def __init__(self, store, boards):
        self.store = store
        self.boards = boards
        self._generations = {}

    def page(self, calendar_id, board, page, if_none_match):
        self._check_id(calendar_id, "calendar_id")
        self._check_id(board, "board")
        if page < 1:
            raise QueryError(400, "page must be an integer greater than or equal to 1")
        generation = self._generation(calendar_id, board)
        keys = board_keys(calendar_id, board, generation, page)
        try:
            reader = self._reader(board, keys["etag"])
            etag, cached = reader.mget(keys["etag"], keys["page"])
            if etag and cached and header_matches(if_none_match, etag):
                return PageResult(304, etag=etag)
            if cached:
                return PageResult(200, json.loads(cached), etag)
            return self._rebuild(calendar_id, board, page, keys, reader)
        except RedisError:
            return self._snapshot(calendar_id, board, page, if_none_match)

    def user(self, calendar_id, user_id):
        self._check_id(calendar_id, "calendar_id")
        self._check_id(user_id, "user_id")
        profile = self.store.get("user_data", {"user_id": user_id})
        if not profile:
            raise QueryError(404, "user not found")
        unified = self.store.get("user_aggregate", {"user_id": user_id, "sk": calendar_id}) or {}
        games = self.store.query_prefix("game_aggregate", user_id, f"{calendar_id}#")
        return {
            "user_id": user_id,
            "display_name": profile.get("display_name"),
            "unified": self._summary(calendar_id, "unified", user_id, unified),
            "games": [
                self._summary(calendar_id, row["game_id"], user_id, row)
                for row in sorted(games, key=lambda row: row["game_id"])
            ],
        }

    def _rebuild(self, calendar_id, board, page, keys, reader):
        writer = self._writer(board, keys["lock"])
        if not writer.set(keys["lock"], "1", nx=True, px=1000):
            cached = self._wait_for_cache(reader, keys)
            if cached:
                return cached
            if not writer.set(keys["lock"], "1", nx=True, px=1000):
                raise RedisError("leaderboard page rebuild is already in progress")
        start = (page - 1) * PAGE_SIZE
        stop = start + PAGE_SIZE - 1
        total, user_ids, rows = read_page(reader, keys["rank"], keys["rows"], start, stop)
        users = []
        for index, user_id in enumerate(user_ids):
            entry = {"user_id": user_id, "rank": start + index + 1}
            raw = rows[index] if index < len(rows) else None
            if raw:
                entry.update(display_row(raw))
            users.append(entry)
        body = {
            "calendar_id": calendar_id,
            "board_id": board,
            "page": page,
            "page_size": PAGE_SIZE,
            "total": total,
            "users": users,
        }
        payload = json.dumps(body, separators=(",", ":"), sort_keys=True)
        etag = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        writer.set(keys["page"], payload, ex=CACHE_TTL_SECONDS)
        writer.set(keys["etag"], etag, ex=CACHE_TTL_SECONDS)
        if page <= SNAPSHOT_PAGES:
            self.store.put_snapshot(
                f"{calendar_id}#{board}",
                page,
                payload,
                etag,
                datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            )
        return PageResult(200, body, etag)

    def _wait_for_cache(self, reader, keys):
        for _ in range(20):
            time.sleep(0.05)
            etag, cached = reader.mget(keys["etag"], keys["page"])
            if cached:
                return PageResult(200, json.loads(cached), etag)
        return None

    def _snapshot(self, calendar_id, board, page, if_none_match):
        if page > SNAPSHOT_PAGES:
            raise QueryError(503, "leaderboard page is unavailable")
        item = self.store.get("leaderboard_snapshot", {"board_key": f"{calendar_id}#{board}", "page": str(page)})
        if not item:
            raise QueryError(503, "leaderboard page is unavailable")
        if header_matches(if_none_match, item["etag"]):
            return PageResult(304, etag=item["etag"], stale=True)
        return PageResult(200, json.loads(item["body"]), item["etag"], stale=True)

    def _summary(self, calendar_id, board, user_id, row):
        summary = {
            "total_score": int(row.get("total_score") or 0),
            "streak_count": int(row.get("streak_count") or 0),
            "achievement_at": row.get("achievement_at"),
            "disqualified": bool(row.get("disqualified") or False),
            "rank": None,
            "rank_available": True,
        }
        if board != "unified":
            summary["game_id"] = board
        try:
            generation = self._generation(calendar_id, board)
            keys = board_keys(calendar_id, board, generation, 1)
            reader = self._reader(board, keys["members"])
            summary["rank"] = read_rank(reader, keys["members"], keys["rank"], user_id)
        except RedisError:
            summary["rank_available"] = False
        return summary

    def _reader(self, board, key):
        if board == "unified":
            return self.boards.unified_reader()
        return self.boards.game_reader(key)

    def _writer(self, board, key):
        if board == "unified":
            return self.boards.unified_writer()
        return self.boards.game_writer(key)

    def _generation(self, calendar_id, board):
        cache_key = f"{calendar_id}#{board}"
        found = self._generations.get(cache_key)
        now = time.monotonic()
        if found and found[0] > now:
            return found[1]
        item = self.store.get("projection_config", {"board_key": cache_key})
        generation = str(item.get("active_gen") or "1") if item else "1"
        self._generations[cache_key] = (now + 5, generation)
        return generation

    def _check_id(self, value, label):
        if not re.fullmatch(ID_PATTERN, value):
            raise QueryError(400, f"{label} contains unsupported characters")


def board_keys(calendar_id, board, generation, page):
    prefix = f"lb:{{{calendar_id}:{board}}}:g{generation}"
    return {
        "rank": f"{prefix}:rank",
        "rows": f"{prefix}:rows",
        "members": f"{prefix}:members",
        "page": f"{prefix}:page:{page}",
        "etag": f"{prefix}:etag:{page}",
        "lock": f"{prefix}:lock:{page}",
    }


def display_row(raw):
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {"row": raw}
    if isinstance(parsed, dict):
        parsed.pop("user_id", None)
        parsed.pop("rank", None)
        return parsed
    return {"row": parsed}


def header_matches(header, etag):
    if not header or not etag:
        return False
    for part in header.split(","):
        token = part.strip()
        if token.startswith("W/"):
            token = token[2:].strip()
        if token.strip('"') == etag or token == "*":
            return True
    return False
