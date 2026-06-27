"""Chat proxy + conversation persistence."""
from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any

import httpx
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from sqlmodel import Session, select

from app.auth import require_user
from app.config import settings
from app.database import get_session, engine
from app.models import ChatConversation, ChatMessage, User

router = APIRouter(prefix="/api/chat", tags=["chat"])

_models_cache: tuple[float, list[str]] = (0.0, [])
_MODELS_TTL = 300.0


def _base() -> str:
    return settings.monica_proxy_base_url.rstrip("/")


def _upstream_headers() -> dict[str, str]:
    tok = settings.monica_proxy_token
    h = {"Content-Type": "application/json"}
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    return h


# === Models ===

@router.get("/models")
async def list_models(user: User = Depends(require_user)):
    global _models_cache
    now = time.time()
    if _models_cache[0] and (now - _models_cache[0]) < _MODELS_TTL:
        return {"data": _models_cache[1]}
    try:
        async with httpx.AsyncClient(timeout=10.0) as c:
            r = await c.get(f"{_base()}/v1/models", headers=_upstream_headers())
            r.raise_for_status()
            ids = [m.get("id", "") for m in r.json().get("data", [])]
            ids = [i for i in ids if i]
            _models_cache = (now, ids)
            return {"data": ids}
    except httpx.ConnectError:
        raise HTTPException(503, "monica-proxy not running")
    except httpx.HTTPStatusError as e:
        raise HTTPException(e.response.status_code, "monica-proxy error")
    except Exception as e:
        raise HTTPException(500, f"models failed: {e}")


# === Conversation CRUD ===

def _conv_to_dict(c: ChatConversation) -> dict:
    return {
        "id": c.id, "title": c.title, "model": c.model,
        "pinned": c.pinned, "preview": c.preview,
        "message_count": c.message_count,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
    }


@router.get("/conversations")
async def list_conversations(user: User = Depends(require_user),
                             session: Session = Depends(get_session)):
    rows = session.exec(
        select(ChatConversation)
        .where(ChatConversation.user_id == user.id)
        .where(ChatConversation.deleted_at.is_(None))
        .order_by(ChatConversation.pinned.desc(),
                  ChatConversation.updated_at.desc())
    ).all()
    return {"data": [_conv_to_dict(c) for c in rows]}


@router.post("/conversations")
async def create_conversation(payload: dict[str, Any],
                              user: User = Depends(require_user),
                              session: Session = Depends(get_session)):
    title = (payload.get("title") or "").strip() or "新对话"
    model = (payload.get("model") or "").strip() or "gpt-5.4"
    conv = ChatConversation(user_id=user.id, title=title[:200], model=model[:100])
    session.add(conv)
    session.commit()
    session.refresh(conv)
    return _conv_to_dict(conv)


@router.get("/conversations/{conv_id}/messages")
async def get_messages(conv_id: int, user: User = Depends(require_user),
                       session: Session = Depends(get_session)):
    conv = session.get(ChatConversation, conv_id)
    if not conv or conv.user_id != user.id or conv.deleted_at:
        raise HTTPException(404, "conversation not found")
    msgs = session.exec(
        select(ChatMessage).where(ChatMessage.conversation_id == conv_id)
        .order_by(ChatMessage.id.asc())
    ).all()
    return {"data": [
        {"id": m.id, "role": m.role, "content": m.content,
         "model": m.model, "elapsed_ms": m.elapsed_ms,
         "created_at": m.created_at.isoformat() if m.created_at else None}
        for m in msgs
    ]}


@router.patch("/conversations/{conv_id}")
async def update_conversation(conv_id: int, payload: dict[str, Any],
                              user: User = Depends(require_user),
                              session: Session = Depends(get_session)):
    conv = session.get(ChatConversation, conv_id)
    if not conv or conv.user_id != user.id or conv.deleted_at:
        raise HTTPException(404, "conversation not found")
    if "title" in payload:
        conv.title = (payload["title"] or "新对话").strip()[:200]
    if "pinned" in payload:
        conv.pinned = bool(payload["pinned"])
    if "model" in payload:
        conv.model = (payload["model"] or "gpt-5.4")[:100]
    conv.updated_at = datetime.utcnow()
    session.add(conv)
    session.commit()
    return _conv_to_dict(conv)


@router.delete("/conversations/{conv_id}")
async def delete_conversation(conv_id: int, user: User = Depends(require_user),
                              session: Session = Depends(get_session)):
    conv = session.get(ChatConversation, conv_id)
    if not conv or conv.user_id != user.id:
        raise HTTPException(404, "conversation not found")
    conv.deleted_at = datetime.utcnow()
    session.add(conv)
    session.commit()
    return {"ok": True}


# === Chat (persisted) ===

def _build_payload(conv, msgs_in, stream):
    history = [
        {"role": m["role"], "content": m["content"]}
        for m in msgs_in
        if m.get("content") and not m["content"].startswith("[ERROR]")
    ]
    return {"model": conv.model or "gpt-5.4", "messages": history, "stream": stream}


def _save_msg(session, conv, role, content, model=None, elapsed_ms=None):
    m = ChatMessage(conversation_id=conv.id, role=role, content=content,
                    model=model, elapsed_ms=elapsed_ms)
    session.add(m)
    conv.message_count = (conv.message_count or 0) + 1
    conv.updated_at = datetime.utcnow()
    if role == "user":
        conv.preview = content.strip()[:200]
        if conv.title == "新对话":
            conv.title = content.strip()[:60] or "新对话"
    session.add(conv)
    session.commit()
    session.refresh(m)
    return m


@router.post("/conversations/{conv_id}/chat")
async def chat_nonstream(conv_id: int, payload: dict[str, Any],
                         user: User = Depends(require_user),
                         session: Session = Depends(get_session)):
    conv = session.get(ChatConversation, conv_id)
    if not conv or conv.user_id != user.id or conv.deleted_at:
        raise HTTPException(404, "conversation not found")
    content = (payload.get("content") or "").strip()
    if not content:
        raise HTTPException(400, "empty content")

    existing = session.exec(
        select(ChatMessage).where(ChatMessage.conversation_id == conv_id)
        .order_by(ChatMessage.id.asc())
    ).all()
    msgs_in = [{"role": m.role, "content": m.content} for m in existing]
    msgs_in.append({"role": "user", "content": content})
    _save_msg(session, conv, "user", content)

    upstream = _build_payload(conv, msgs_in, stream=False)
    t0 = time.time()
    try:
        async with httpx.AsyncClient(timeout=180.0) as c:
            r = await c.post(f"{_base()}/v1/chat/completions",
                             headers=_upstream_headers(), json=upstream)
            r.raise_for_status()
            d = r.json()
    except httpx.ConnectError:
        raise HTTPException(503, "monica-proxy not running")
    except httpx.HTTPStatusError as e:
        raise HTTPException(e.response.status_code, "upstream error")

    elapsed_ms = int((time.time() - t0) * 1000)
    reply = ((d.get("choices") or [{}])[0].get("message", {}).get("content")) or "(empty)"
    _save_msg(session, conv, "assistant", reply, model=conv.model, elapsed_ms=elapsed_ms)
    return {"role": "assistant", "content": reply, "model": conv.model,
            "elapsed_ms": elapsed_ms, "conversation": _conv_to_dict(conv)}


@router.post("/conversations/{conv_id}/stream")
async def chat_stream(conv_id: int, payload: dict[str, Any],
                      user: User = Depends(require_user),
                      session: Session = Depends(get_session)):
    conv = session.get(ChatConversation, conv_id)
    if not conv or conv.user_id != user.id or conv.deleted_at:
        raise HTTPException(404, "conversation not found")
    content = (payload.get("content") or "").strip()
    if not content:
        raise HTTPException(400, "empty content")

    existing = session.exec(
        select(ChatMessage).where(ChatMessage.conversation_id == conv_id)
        .order_by(ChatMessage.id.asc())
    ).all()
    msgs_in = [{"role": m.role, "content": m.content} for m in existing]
    msgs_in.append({"role": "user", "content": content})
    _save_msg(session, conv, "user", content)

    upstream = _build_payload(conv, msgs_in, stream=True)
    conv_id_local, model_local = conv.id, conv.model

    async def iter_sse():
        full = ""
        t0 = time.time()
        try:
            timeout = httpx.Timeout(connect=10.0, read=600.0, write=10.0, pool=10.0)
            async with httpx.AsyncClient(timeout=timeout) as c:
                async with c.stream("POST", f"{_base()}/v1/chat/completions",
                                    headers=_upstream_headers(), json=upstream) as r:
                    if r.status_code >= 400:
                        body = await r.aread()
                        yield b"data: " + body + b"\n\n"
                        yield b"data: [DONE]\n\n"
                        return
                    async for chunk in r.aiter_bytes():
                        if chunk:
                            try:
                                txt = chunk.decode("utf-8", errors="replace")
                                for line in txt.split("\n"):
                                    if line.startswith("data:"):
                                        data = line[5:].strip()
                                        if data == "[DONE]":
                                            continue
                                        try:
                                            j = json.loads(data)
                                            delta = (j.get("choices") or [{}])[0].get("delta", {})
                                            if delta.get("content"):
                                                full += delta["content"]
                                        except Exception:
                                            pass
                            except Exception:
                                pass
                            yield chunk
        except httpx.ConnectError:
            yield 'data: {"error":"monica-proxy not running"}\n\n'.encode("utf-8")
            yield b"data: [DONE]\n\n"
        except Exception as e:
            yield f'data: {{"error":"{str(e)[:200]}"}}\n\n'.encode("utf-8")
            yield b"data: [DONE]\n\n"
        finally:
            from sqlmodel import Session as _Session
            try:
                with _Session(engine) as s2:
                    c2 = s2.get(ChatConversation, conv_id_local)
                    if c2:
                        elapsed_ms = int((time.time() - t0) * 1000)
                        reply = full or "(empty)"
                        m = ChatMessage(conversation_id=conv_id_local, role="assistant",
                                        content=reply, model=model_local, elapsed_ms=elapsed_ms)
                        s2.add(m)
                        c2.message_count = (c2.message_count or 0) + 1
                        c2.updated_at = datetime.utcnow()
                        s2.add(c2)
                        s2.commit()
            except Exception:
                pass

    return StreamingResponse(iter_sse(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})
