import logging
from unittest.mock import Mock, call
from urllib.parse import parse_qs

import pytest
import requests

from exceptions import PracticumAPIError


class PollingStopped(BaseException):
    """Останавливает цикл опроса после заданного числа итераций."""


@pytest.fixture
def configured_bot(homework_module, monkeypatch):
    monkeypatch.setattr(homework_module, 'PRACTICUM_TOKEN', 'test-token')
    monkeypatch.setattr(homework_module, 'VK_TOKEN', 'test-vk-token')
    monkeypatch.setattr(homework_module, 'VK_USER_ID', '12345')
    return homework_module


def api_response(timestamp, *homeworks):
    return {'current_date': timestamp, 'homeworks': list(homeworks)}


def run_polling(bot, monkeypatch, responses, send_results):
    fetch = Mock(side_effect=responses)
    send = Mock(side_effect=send_results)
    sleep = Mock(
        side_effect=[None] * (len(responses) - 1) + [PollingStopped()]
    )
    monkeypatch.setattr(bot.vk_api, 'VkApi', Mock())
    monkeypatch.setattr(bot.time, 'time', lambda: 100)
    monkeypatch.setattr(bot.time, 'sleep', sleep)
    monkeypatch.setattr(bot, 'get_api_answer', fetch)
    monkeypatch.setattr(bot, 'send_message', send)

    with pytest.raises(PollingStopped):
        bot.main()

    assert sleep.call_args_list == [call(bot.RETRY_PERIOD)] * len(responses)
    return fetch, [request.args[1] for request in send.call_args_list]


def test_malformed_homework_does_not_block_valid_statuses(
    configured_bot, monkeypatch, caplog,
):
    bot = configured_bot
    invalid = {'id': 1, 'homework_name': 'first', 'status': 'unknown'}
    valid = {'id': 2, 'homework_name': 'second', 'status': 'approved'}
    corrected = {**invalid, 'status': 'reviewing'}
    responses = [
        api_response(200, invalid, valid),
        api_response(200, invalid, valid),
        api_response(300, corrected, valid),
        api_response(400),
    ]

    with caplog.at_level(logging.ERROR):
        fetch, messages = run_polling(
            bot, monkeypatch, responses, [True, True, True]
        )

    assert fetch.call_args_list == [
        call(100), call(100), call(100), call(300),
    ]
    assert messages == [
        'Сбой в работе программы: Неизвестный статус домашней работы: '
        "'unknown'",
        bot.parse_status(valid),
        bot.parse_status(corrected),
    ]
    assert len([record for record in caplog.records
                if record.levelno == logging.ERROR]) == 2


def test_partial_delivery_retries_unsent_statuses(configured_bot, monkeypatch):
    bot = configured_bot
    first = {'id': 1, 'homework_name': 'first', 'status': 'approved'}
    second = {'id': 2, 'homework_name': 'second', 'status': 'rejected'}
    batch = api_response(200, first, second)

    fetch, messages = run_polling(
        bot, monkeypatch, [batch, batch, api_response(300)],
        [True, False, True],
    )

    assert fetch.call_args_list == [call(100), call(100), call(200)]
    assert messages == [
        bot.parse_status(first), bot.parse_status(second),
        bot.parse_status(second),
    ]


def test_status_deduplication_is_per_homework(configured_bot, monkeypatch):
    bot = configured_bot
    first = {'id': 1, 'homework_name': 'same', 'status': 'reviewing'}
    second = {**first, 'id': 2}
    updated = {**first, 'status': 'approved'}

    fetch, messages = run_polling(
        bot, monkeypatch,
        [api_response(200, first, second), api_response(300, first, second),
         api_response(400, updated, second), api_response(500, first, second)],
        [True, True, True, True],
    )

    assert fetch.call_args_list == [
        call(100), call(200), call(300), call(400),
    ]
    assert messages == [
        bot.parse_status(first), bot.parse_status(second),
        bot.parse_status(updated), bot.parse_status(first),
    ]


def test_error_notifications_retry_and_reset_after_recovery(
    configured_bot, monkeypatch, caplog,
):
    bot = configured_bot
    offline = PracticumAPIError('Соединение недоступно')
    unavailable = PracticumAPIError('HTTP 503')

    with caplog.at_level(logging.ERROR):
        fetch, messages = run_polling(
            bot, monkeypatch,
            [offline, offline, offline, unavailable, offline,
             api_response(200), offline],
            [False, True, True, True],
        )

    assert fetch.call_args_list == [call(100)] * 6 + [call(200)]
    assert messages == [
        'Сбой в работе программы: Соединение недоступно',
        'Сбой в работе программы: Соединение недоступно',
        'Сбой в работе программы: HTTP 503',
        'Сбой в работе программы: Соединение недоступно',
    ]
    assert len([record for record in caplog.records
                if record.levelno == logging.ERROR]) == 6


@pytest.mark.parametrize('user_id', ['abc', '0', '-1', '1.5', ' '])
def test_invalid_vk_user_id_stops_before_api_initialization(
    configured_bot, monkeypatch, caplog, user_id,
):
    bot = configured_bot
    create_session = Mock()
    monkeypatch.setattr(bot, 'VK_USER_ID', user_id)
    monkeypatch.setattr(bot.vk_api, 'VkApi', create_session)

    with caplog.at_level(logging.CRITICAL), pytest.raises(SystemExit) as error:
        bot.main()

    assert error.value.code == 1
    assert 'VK_USER_ID должен быть положительным целым числом' in caplog.text
    create_session.assert_not_called()


def test_vk_http_timeout_and_retry(configured_bot, monkeypatch, caplog):
    bot = configured_bot
    homework = {'id': 1, 'homework_name': 'project', 'status': 'approved'}
    fetch = Mock(return_value=api_response(200, homework))
    response = Mock(ok=True)
    response.json.return_value = {'response': 1}
    transport = Mock(side_effect=[requests.Timeout('timeout'), response])
    monkeypatch.setattr(bot.TimeoutSession, 'send', transport)
    monkeypatch.setattr(bot, 'get_api_answer', fetch)
    monkeypatch.setattr(bot.time, 'time', lambda: 100)
    monkeypatch.setattr(
        bot.time, 'sleep', Mock(side_effect=[None, PollingStopped()])
    )

    with caplog.at_level(logging.DEBUG), pytest.raises(PollingStopped):
        bot.main()

    assert fetch.call_args_list == [call(100), call(100)]
    assert transport.call_count == 2
    for request in transport.call_args_list:
        prepared = request.args[0]
        assert prepared.url.endswith('/method/messages.send')
        assert request.kwargs['timeout'] == bot.REQUEST_TIMEOUT
        payload = parse_qs(prepared.body)
        assert payload['user_id'] == ['12345']
        assert payload['message'] == [bot.parse_status(homework)]
        assert -(2**31) <= int(payload['random_id'][0]) <= 2**31 - 1
    assert 'Сбой при отправке сообщения в VK: Timeout' in caplog.text
    assert 'Отправлено сообщение в VK' in caplog.text


def test_keyboard_interrupt_does_not_wait_for_the_next_poll(
    configured_bot, monkeypatch,
):
    bot = configured_bot
    sleep = Mock()
    monkeypatch.setattr(bot.vk_api, 'VkApi', Mock())
    monkeypatch.setattr(
        bot, 'get_api_answer', Mock(side_effect=KeyboardInterrupt)
    )
    monkeypatch.setattr(bot.time, 'sleep', sleep)

    with pytest.raises(KeyboardInterrupt):
        bot.main()

    sleep.assert_not_called()
