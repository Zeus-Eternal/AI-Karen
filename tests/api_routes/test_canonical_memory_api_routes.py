"""Regression tests for D2: canonical MemoryRuntimeManager HTTP ingress recovery."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from ai_karen_engine.api_routes.memory import memory as memory_routes


@dataclass
class _StubRuntime:
    available: bool
    service: Any
    reason: str = "ok"


class _FakeCanonicalMemoryManager:
    """Implements ONLY the canonical MemoryRuntimeManager surface (no .query/.commit)."""

    def __init__(self) -> None:
        self.records: dict[tuple[str, str, str], dict[str, Any]] = {}
        self.counter = 0
        self.degraded = False

    async def operational_readiness(self) -> dict[str, Any]:
        return {
            "ready": not self.degraded,
            "scope": "memory_infrastructure_only",
            "checks": {
                "components": True,
                "ledger_schema": True,
                "stm_connection": not self.degraded,
            },
            "reason": "memory_stm_connection_unavailable" if self.degraded else None,
        }

    async def commit_explicit_memory(
        self,
        *,
        tenant_id: str,
        user_id: str,
        text: str,
        tags=None,
        importance: int = 5,
        decay: str = "short",
        **kwargs: Any,
    ) -> dict[str, Any]:
        # Deduplicate identical active text in same tenant/user scope
        for (tid, uid, mid), rec in self.records.items():
            if tid == tenant_id and uid == user_id and rec["active"] and rec["text"] == text:
                return {
                    "id": mid,
                    "success": True,
                    "persisted": True,
                    "deduplicated": True,
                    "message": "Memory already persisted (deduplicated)",
                }
        self.counter += 1
        mid = f"00000000-0000-0000-0000-{self.counter:012d}"
        self.records[(tenant_id, user_id, mid)] = {
            "id": mid,
            "text": text,
            "tags": list(tags or []),
            "importance": importance,
            "decay": decay,
            "active": True,
        }
        return {
            "id": mid,
            "success": True,
            "persisted": True,
            "deduplicated": False,
            "message": "Memory committed successfully",
        }

    async def recall_context(
        self,
        *,
        user_id: str,
        tenant_id: str,
        query: str,
        top_k: int = 10,
        **kwargs: Any,
    ) -> dict[str, Any]:
        terms = [t.lower() for t in query.split() if t.strip()]
        hits = []
        for (tid, uid, mid), rec in self.records.items():
            if tid != tenant_id or uid != user_id or not rec["active"]:
                continue
            if any(term in rec["text"].lower() for term in terms):
                hits.append(
                    {
                        "id": mid,
                        "content": rec["text"],
                        "similarity_score": 0.9,
                        "memory_type": "semantic",
                        "timestamp": 1700000000.0,
                        "metadata": {
                            "tags": rec["tags"],
                            "importance": rec["importance"],
                            "custom": {"decay_tier": rec["decay"]},
                        },
                    }
                )
        return {
            "results": hits[:top_k],
            "status": "degraded" if self.degraded else "success",
            "count": len(hits[:top_k]),
            "source": "neuro_recall",
            "degraded": self.degraded,
            "degradation_reason": "retriever_timeout" if self.degraded else None,
        }

    async def update_memory(
        self,
        memory_id: str,
        *,
        tenant_id: str,
        user_id: str,
        text: str | None = None,
        tags=None,
        importance: int | None = None,
        decay: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        key = (tenant_id, user_id, memory_id)
        rec = self.records.get(key)
        if not rec or not rec["active"]:
            return {"success": False, "found": False, "memory_id": memory_id}
        rec["active"] = False
        created = await self.commit_explicit_memory(
            tenant_id=tenant_id,
            user_id=user_id,
            text=text if text is not None else rec["text"],
            tags=tags if tags is not None else rec["tags"],
            importance=importance if importance is not None else rec["importance"],
            decay=decay if decay is not None else rec["decay"],
        )
        return {
            "success": True,
            "found": True,
            "memory_id": created["id"],
            "superseded_memory_id": memory_id,
            "message": f"Memory {memory_id} updated successfully",
        }

    async def delete_memory(
        self,
        memory_id: str,
        *,
        tenant_id: str,
        user_id: str,
        hard_delete: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        key = (tenant_id, user_id, memory_id)
        rec = self.records.get(key)
        if not rec or not rec["active"]:
            return {"success": False, "found": False, "memory_id": memory_id}
        if hard_delete:
            del self.records[key]
        else:
            rec["active"] = False
        return {"success": True, "found": True, "tombstoned": not hard_delete, "memory_id": memory_id}


def _make_client(monkeypatch, manager: _FakeCanonicalMemoryManager, principal: dict[str, str]):
    app = FastAPI()

    @app.middleware("http")
    async def inject_user(request: Request, call_next):
        request.state.user = principal
        return await call_next(request)

    app.include_router(memory_routes.router)

    async def _allow(*_args, **_kwargs):
        return True

    async def _resolve():
        return _StubRuntime(available=True, service=manager)

    monkeypatch.setattr(memory_routes, "check_rbac_scope", _allow)
    monkeypatch.setattr(memory_routes, "resolve_memory_runtime", _resolve)
    monkeypatch.setattr(memory_routes, "_memory_write_is_shadowed", lambda *_a, **_kw: False)
    return TestClient(app)


def test_canonical_memory_crud_lifecycle_and_tenant_isolation(monkeypatch):
    manager = _FakeCanonicalMemoryManager()
    tenant_a = "57cb36a9-28c0-4531-bc86-c4b5540cfe56"
    user_a = "189b2e9f-0eaf-463c-8acc-913cac38fe0a"
    tenant_b = "b7e5147c-5c86-4990-ad89-423ddaa98470"
    user_b = "a0da417f-5eae-4c73-b3e8-546df7665c12"

    client_a = _make_client(monkeypatch, manager, {"user_id": user_a, "tenant_id": tenant_a})
    client_b = _make_client(monkeypatch, manager, {"user_id": user_b, "tenant_id": tenant_b})

    # 1. Commit + duplicate handling
    c1 = client_a.post(
        "/memory/commit",
        json={
            "user_id": user_a,
            "org_id": tenant_a,
            "text": "Staging cluster region is us-central-test-99.",
            "tags": ["staging"],
            "importance": 8,
            "decay": "long",
        },
    )
    assert c1.status_code == 200
    mid = c1.json()["id"]
    assert mid

    c_dup = client_a.post(
        "/memory/commit",
        json={
            "user_id": user_a,
            "org_id": tenant_a,
            "text": "Staging cluster region is us-central-test-99.",
            "tags": ["staging"],
            "importance": 8,
            "decay": "long",
        },
    )
    assert c_dup.status_code == 200
    assert c_dup.json()["id"] == mid

    # 2. Authorized search succeeds with provenance
    s_a = client_a.post(
        "/memory/search",
        json={"user_id": user_a, "org_id": tenant_a, "query": "staging cluster", "top_k": 5},
    )
    assert s_a.status_code == 200
    body_a = s_a.json()
    assert body_a["total_found"] == 1
    assert body_a["hits"][0]["id"] == mid
    assert body_a["hits"][0]["meta"]["source"] == "neuro_recall"

    # 3. Cross-tenant search returns 0 hits and spoofing tenant/user returns 403
    s_b = client_b.post(
        "/memory/search",
        json={"user_id": user_b, "org_id": tenant_b, "query": "staging cluster", "top_k": 5},
    )
    assert s_b.status_code == 200
    assert s_b.json()["total_found"] == 0

    spoof_org = client_b.post(
        "/memory/search",
        json={"user_id": user_b, "org_id": tenant_a, "query": "staging cluster", "top_k": 5},
    )
    assert spoof_org.status_code == 403

    # 4. Cross-tenant PUT / DELETE returns 404 (not found in Tenant B scope)
    assert client_b.put(f"/memory/{mid}", json={"text": "tampered"}).status_code == 404
    assert client_b.delete(f"/memory/{mid}").status_code == 404

    # 5. Owner update supersedes old value (old value must not reappear)
    upd = client_a.put(
        f"/memory/{mid}",
        json={"text": "Staging cluster region is us-east-test-42.", "importance": 9, "decay": "long"},
    )
    assert upd.status_code == 200
    assert upd.json()["success"] is True

    s_after_upd = client_a.post(
        "/memory/search",
        json={"user_id": user_a, "org_id": tenant_a, "query": "staging cluster", "top_k": 5},
    )
    assert s_after_upd.status_code == 200
    texts = [h["text"] for h in s_after_upd.json()["hits"]]
    assert any("us-east-test-42" in t for t in texts)
    assert not any("us-central-test-99" in t for t in texts)
    new_mid = s_after_upd.json()["hits"][0]["id"]

    # 6. Owner hard delete removes memory permanently
    dele = client_a.delete(f"/memory/{new_mid}?hard_delete=true")
    assert dele.status_code == 200
    assert dele.json()["success"] is True

    s_after_del = client_a.post(
        "/memory/search",
        json={"user_id": user_a, "org_id": tenant_a, "query": "staging cluster", "top_k": 5},
    )
    assert s_after_del.status_code == 200
    assert s_after_del.json()["total_found"] == 0


def test_memory_health_reflects_live_operational_readiness(monkeypatch):
    manager = _FakeCanonicalMemoryManager()
    client = _make_client(
        monkeypatch,
        manager,
        {"user_id": "189b2e9f-0eaf-463c-8acc-913cac38fe0a", "tenant_id": "57cb36a9-28c0-4531-bc86-c4b5540cfe56"},
    )
    ok = client.get("/memory/health")
    assert ok.status_code == 200
    assert ok.json()["status"] == "healthy"
    assert ok.json()["dependencies"]["memory_service"] is True

    manager.degraded = True
    deg = client.get("/memory/health")
    assert deg.status_code == 200
    assert deg.json()["status"] == "degraded"
    assert deg.json()["dependencies"]["memory_service"] is False
