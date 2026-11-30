"""Вступление в каналы из списка при запуске: python -m pytest tests"""
import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon import errors
from telethon.tl import functions, types

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402


class FakeClient:
    """Отвечает на запросы Telegram, которые делает _resolve_channel, и запоминает их."""

    def __init__(self, left=False, invite=None, join_error=None):
        self.left, self.invite, self.join_error = left, invite, join_error
        self.requests = []
        self.channel = SimpleNamespace(id=1, username="chan", title="Канал", left=left)

    async def __call__(self, req):
        self.requests.append(req)
        if isinstance(req, functions.messages.CheckChatInviteRequest):
            return self.invite
        if isinstance(req, (functions.channels.JoinChannelRequest, functions.messages.ImportChatInviteRequest)):
            if self.join_error:
                raise self.join_error
            chan = types.Channel(id=5, title="Закрытый", photo=types.ChatPhotoEmpty(), date=None)
            return SimpleNamespace(chats=[chan])
        return True

    async def get_entity(self, name):
        return self.channel

    async def get_input_entity(self, ent):
        return types.InputPeerChannel(1, 2)

    def kinds(self):
        return [type(r).__name__ for r in self.requests]


@pytest.fixture
def engine(monkeypatch):
    monkeypatch.setattr(core, "JOIN_PAUSE", 0)
    e = core.Engine({"id": "pytest_join", "name": "Тест"})
    yield e
    e.loop.call_soon_threadsafe(e.loop.stop)


def run(engine, coro):
    return asyncio.run_coroutine_threadsafe(coro, engine.loop).result(timeout=5)


def mute_of(client):
    return next(r for r in client.requests if isinstance(r, functions.account.UpdateNotifySettingsRequest))


def test_public_not_member_joins_and_mutes(engine):
    c = engine.client = FakeClient(left=True)
    assert run(engine, engine._resolve_channel("chan", join=True)) is c.channel
    assert c.kinds() == ["JoinChannelRequest", "UpdateNotifySettingsRequest"]
    assert mute_of(c).settings.mute_until == core.MUTE_FOREVER


def test_public_member_untouched(engine):
    """Уже подписан — ни вступления, ни смены уведомлений (их настраивал человек)."""
    c = engine.client = FakeClient(left=False)
    run(engine, engine._resolve_channel("chan", join=True))
    assert c.requests == []


def test_link_post_does_not_join(engine):
    """Пост по ссылке / последний пост — канал только читаем, не вступаем."""
    c = engine.client = FakeClient(left=True)
    run(engine, engine._resolve_channel("chan"))
    assert c.requests == []


def test_invite_link_joins_and_mutes(engine):
    c = engine.client = FakeClient(invite=types.ChatInvite(title="Закрытый", photo=types.PhotoEmpty(0),
                                                           participants_count=10, color=0))
    ent = run(engine, engine._resolve_channel("t.me/+abc", join=True))
    assert ent.title == "Закрытый"
    assert c.kinds() == ["CheckChatInviteRequest", "ImportChatInviteRequest", "UpdateNotifySettingsRequest"]
    assert c.requests[1].hash == "abc"


def test_invite_link_without_join_explains(engine):
    engine.client = FakeClient(invite=types.ChatInvite(title="Закрытый", photo=types.PhotoEmpty(0),
                                                       participants_count=10, color=0))
    with pytest.raises(ValueError, match="не состоит"):
        run(engine, engine._resolve_channel("t.me/+abc"))


def test_join_request_sent(engine):
    c = engine.client = FakeClient(left=True, join_error=errors.InviteRequestSentError(request=None))
    with pytest.raises(ValueError, match="по заявке"):
        run(engine, engine._resolve_channel("chan", join=True))
    assert "UpdateNotifySettingsRequest" not in c.kinds()


def test_join_flood_wait(engine):
    engine.client = FakeClient(left=True, join_error=errors.FloodWaitError(request=None, capture=300))
    with pytest.raises(ValueError, match="подождать 5 мин"):
        run(engine, engine._resolve_channel("chan", join=True))
