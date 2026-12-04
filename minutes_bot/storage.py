"""Meeting history in Azure Cosmos DB, or in memory for local development."""
from __future__ import annotations

import os

from .errors import PipelineError

TTL_SECONDS = 30 * 24 * 60 * 60
SUMMARY_FIELDS = ("id", "title", "meeting_date", "decision_count", "action_item_count", "notes")
MAX_QUERY = 100

# Fields read for the task list and reminders (not the transcript, to keep queries cheap).
TASK_FIELDS = ("id", "owner_id", "title", "meeting_date", "action_items")


def _summary(meeting: dict) -> dict:
    summary = {
        "meeting_id": meeting["id"],
        "title": meeting["title"],
        "meeting_date": meeting["meeting_date"],
        "decision_count": meeting["decision_count"],
        "action_item_count": meeting["action_item_count"],
    }
    if meeting.get("notes"):
        summary["has_notes"] = True
    return summary


def _matches(meeting: dict, query: str) -> bool:
    q = query.lower()
    fields = [meeting.get("title"), meeting.get("transcript"), meeting.get("notes")]
    for item in meeting.get("action_items", []):
        fields += [item.get("task"), item.get("owner")]
    fields += [d.get("text") for d in meeting.get("decisions", [])]
    fields += [t.get("speaker") for t in meeting.get("turns", [])]
    return any(q in (value or "").lower() for value in fields)


def _public(meeting: dict) -> dict:
    return {key: value for key, value in meeting.items() if not key.startswith("_")}


class MemoryStore:
    def __init__(self) -> None:
        self.meetings: dict[str, dict] = {}
        self.users: dict[str, dict] = {}

    def create_user(self, user: dict) -> bool:
        if user["id"] in self.users:
            return False
        self.users[user["id"]] = user
        return True

    def get_user(self, user_id: str) -> dict | None:
        user = self.users.get(user_id)
        return dict(user) if user else None

    def save_user(self, user: dict) -> None:
        self.users[user["id"]] = dict(user)

    def save(self, meeting: dict) -> None:
        self.meetings[meeting["id"]] = meeting

    def list(self, owner_id: str | None = None, query: str | None = None,
             date_from: str | None = None, date_to: str | None = None) -> list[dict]:
        owned = [m for m in self.meetings.values() if m.get("owner_id") == owner_id
                 and (not query or _matches(m, query))
                 and (not date_from or m["meeting_date"] >= date_from)
                 and (not date_to or m["meeting_date"] <= date_to)]
        ordered = sorted(owned, key=lambda m: m["meeting_date"], reverse=True)
        return [_summary(meeting) for meeting in ordered]

    def get(self, meeting_id: str) -> dict | None:
        return self.meetings.get(meeting_id)

    def delete(self, meeting_id: str) -> bool:
        return self.meetings.pop(meeting_id, None) is not None

    def meetings_with_items(self, owner_id: str | None = None) -> list[dict]:
        """Meetings with their action items; one owner's, or every account's when owner_id is None."""
        return [{key: m.get(key) for key in TASK_FIELDS} for m in self.meetings.values()
                if (m.get("owner_id") == owner_id if owner_id else m.get("owner_id"))]

    def full_meetings(self, owner_id: str) -> list[dict]:
        return [dict(m) for m in self.meetings.values() if m.get("owner_id") == owner_id]

    def delete_owner(self, owner_id: str) -> int:
        doomed = [key for key, m in self.meetings.items() if m.get("owner_id") == owner_id]
        for key in doomed:
            del self.meetings[key]
        return len(doomed)

    def delete_user(self, user_id: str) -> None:
        self.users.pop(user_id, None)


class CosmosStore:
    def __init__(self, endpoint: str, key: str) -> None:
        from azure.cosmos import CosmosClient, PartitionKey

        client = CosmosClient(endpoint, credential=key)
        database = client.create_database_if_not_exists(os.environ.get("COSMOS_DATABASE", "minutes"))
        self.container = database.create_container_if_not_exists(
            id=os.environ.get("COSMOS_CONTAINER", "meetings"),
            partition_key=PartitionKey(path="/id"),
            default_ttl=TTL_SECONDS,
            offer_throughput=400,
        )
        # Accounts have no default TTL, so they do not expire with the meetings.
        self.users = database.create_container_if_not_exists(
            id=os.environ.get("COSMOS_USERS_CONTAINER", "users"),
            partition_key=PartitionKey(path="/id"),
            offer_throughput=400,
        )

    def create_user(self, user: dict) -> bool:
        from azure.cosmos.exceptions import CosmosResourceExistsError

        try:
            self.users.create_item(user)
            return True
        except CosmosResourceExistsError:
            return False

    def get_user(self, user_id: str) -> dict | None:
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        try:
            return _public(self.users.read_item(user_id, partition_key=user_id))
        except CosmosResourceNotFoundError:
            return None

    def save_user(self, user: dict) -> None:
        self.users.upsert_item(user)

    def save(self, meeting: dict) -> None:
        self.container.upsert_item(meeting)

    def list(self, owner_id: str | None = None, query: str | None = None,
             date_from: str | None = None, date_to: str | None = None) -> list[dict]:
        owner_filter = "c.owner_id = @owner_id" if owner_id else "NOT IS_DEFINED(c.owner_id)"
        parameters = [{"name": "@owner_id", "value": owner_id}] if owner_id else []
        search = ""
        if query:
            # Parameterized, case-insensitive search over the meeting and its action items.
            search = (" AND (CONTAINS(c.title, @q, true) OR CONTAINS(c.transcript, @q, true)"
                      " OR CONTAINS(c.notes, @q, true)"
                      " OR EXISTS(SELECT VALUE d FROM d IN c.decisions WHERE CONTAINS(d.text, @q, true))"
                      " OR EXISTS(SELECT VALUE i FROM i IN c.action_items"
                      " WHERE CONTAINS(i.task, @q, true) OR CONTAINS(i.owner, @q, true))"
                      " OR EXISTS(SELECT VALUE t FROM t IN c.turns WHERE CONTAINS(t.speaker, @q, true)))")
            parameters.append({"name": "@q", "value": query})
        # Dates are stored as YYYY-MM-DD, so string comparison is date order.
        if date_from:
            search += " AND c.meeting_date >= @from"
            parameters.append({"name": "@from", "value": date_from})
        if date_to:
            search += " AND c.meeting_date <= @to"
            parameters.append({"name": "@to", "value": date_to})
        fields = ", ".join("c." + field for field in SUMMARY_FIELDS)
        sql = f"SELECT {fields} FROM c WHERE {owner_filter}{search} ORDER BY c.meeting_date DESC"
        items = self.container.query_items(sql, parameters=parameters, enable_cross_partition_query=True)
        return [_summary(item) for item in items]

    def get(self, meeting_id: str) -> dict | None:
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        try:
            return _public(self.container.read_item(meeting_id, partition_key=meeting_id))
        except CosmosResourceNotFoundError:
            return None

    def delete(self, meeting_id: str) -> bool:
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        try:
            self.container.delete_item(meeting_id, partition_key=meeting_id)
            return True
        except CosmosResourceNotFoundError:
            return False

    def meetings_with_items(self, owner_id: str | None = None) -> list[dict]:
        fields = ", ".join("c." + field for field in TASK_FIELDS)
        if owner_id:
            sql, parameters = f"SELECT {fields} FROM c WHERE c.owner_id = @owner_id", [
                {"name": "@owner_id", "value": owner_id}]
        else:  # reminders: every account's meetings that still have action items
            sql, parameters = (f"SELECT {fields} FROM c WHERE IS_DEFINED(c.owner_id)"
                               " AND ARRAY_LENGTH(c.action_items) > 0"), []
        return list(self.container.query_items(sql, parameters=parameters, enable_cross_partition_query=True))

    def full_meetings(self, owner_id: str) -> list[dict]:
        items = self.container.query_items("SELECT * FROM c WHERE c.owner_id = @owner_id",
                                           parameters=[{"name": "@owner_id", "value": owner_id}],
                                           enable_cross_partition_query=True)
        return [_public(item) for item in items]

    def delete_owner(self, owner_id: str) -> int:
        ids = [item["id"] for item in self.container.query_items(
            "SELECT c.id FROM c WHERE c.owner_id = @owner_id",
            parameters=[{"name": "@owner_id", "value": owner_id}], enable_cross_partition_query=True)]
        for meeting_id in ids:
            self.delete(meeting_id)
        return len(ids)

    def delete_user(self, user_id: str) -> None:
        from azure.cosmos.exceptions import CosmosResourceNotFoundError

        try:
            self.users.delete_item(user_id, partition_key=user_id)
        except CosmosResourceNotFoundError:
            pass


_store = None


def get_store():
    global _store
    if _store is None:
        endpoint, key = os.environ.get("COSMOS_ENDPOINT"), os.environ.get("COSMOS_KEY")
        try:
            _store = CosmosStore(endpoint, key) if endpoint and key else MemoryStore()
        except Exception as exc:
            raise PipelineError("Meeting history is unavailable.", 502) from exc
    return _store


def reset_store() -> None:
    global _store
    _store = None
