"""Only the configured private chat may issue commands or interact with cards."""
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

import pytest

from src.bot.client import BotClient


def client_for(chat):
    client = BotClient(app_id="test", app_secret="test", chat_id=chat, message_handler=Mock())
    client._card_action_handler = Mock()
    client._main_loop = Mock()
    return client


@pytest.mark.parametrize("bound,incoming", [("oc_home", "oc_other"), ("oc_home", None), (None, None)])
def test_reject_other_or_missing_chat(bound, incoming):
    client = client_for(bound)
    message = NS(chat_id=incoming, chat_type="p2p", message_type="text", content='{"text":"/ping"}', message_id="m")
    card = NS(action=NS(value={}), context=NS(open_chat_id=incoming, open_message_id="m"), operator=None)
    with patch("src.bot.client.asyncio.run_coroutine_threadsafe") as submit:
        client._on_message_receive(NS(event=NS(message=message)))
        assert client._on_card_action_trigger(NS(event=card))["toast"]["type"] == "error"
        submit.assert_not_called()
    assert client._chat_id == bound


def test_only_private_messages_pass():
    client = client_for("oc_home")
    message = NS(chat_id="oc_home", chat_type="group", message_type="text", content='{"text":"/ping"}', message_id="m")
    with patch("src.bot.client.asyncio.run_coroutine_threadsafe", side_effect=lambda coro, loop: coro.close()) as submit:
        client._on_message_receive(NS(event=NS(message=message)))
        submit.assert_not_called()
        message.chat_type = "p2p"
        client._on_message_receive(NS(event=NS(message=message)))
        submit.assert_called_once()
