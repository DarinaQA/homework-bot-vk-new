import logging
import os
import sys
import time
from http import HTTPStatus

import requests
import vk_api
from dotenv import load_dotenv
from vk_api.utils import get_random_id

from exceptions import PracticumAPIError

load_dotenv()


PRACTICUM_TOKEN = os.getenv('PRACTICUM_TOKEN')
VK_TOKEN = os.getenv('VK_TOKEN')
VK_USER_ID = os.getenv('VK_USER_ID')

RETRY_PERIOD = 600
REQUEST_TIMEOUT = 10
ENDPOINT = 'https://practicum.yandex.ru/api/user_api/homework_statuses/'
HEADERS = {'Authorization': f'OAuth {PRACTICUM_TOKEN}'}


HOMEWORK_VERDICTS = {
    'approved': 'Работа проверена: ревьюеру всё понравилось. Ура!',
    'reviewing': 'Работа взята на проверку ревьюером.',
    'rejected': 'Работа проверена: у ревьюера есть замечания.'
}

logger = logging.getLogger(__name__)


class TimeoutSession(requests.Session):
    """HTTP-сессия VK с ограниченным временем ожидания ответа."""

    def request(self, method, url, **kwargs):
        """Добавляет таймаут к запросу, если он не указан явно."""
        if kwargs.get('timeout') is None:
            kwargs['timeout'] = REQUEST_TIMEOUT
        return super().request(method, url, **kwargs)


def check_tokens():
    """Проверяет наличие обязательных переменных окружения."""
    tokens = {
        'PRACTICUM_TOKEN': PRACTICUM_TOKEN,
        'VK_TOKEN': VK_TOKEN,
        'VK_USER_ID': VK_USER_ID,
    }
    missing = [name for name, value in tokens.items() if not value]
    if missing:
        logger.critical(
            'Отсутствуют обязательные переменные окружения: %s',
            ', '.join(missing),
        )
        return False

    try:
        user_id = int(VK_USER_ID)
    except (TypeError, ValueError):
        user_id = 0
    if user_id <= 0:
        logger.critical('VK_USER_ID должен быть положительным целым числом')
        return False
    return True


def send_message(vk, message):
    """Отправляет сообщение в VK и сообщает о результате отправки."""
    try:
        vk.messages.send(
            user_id=int(VK_USER_ID),
            message=message,
            random_id=get_random_id(),
        )
    except Exception as error:
        logger.error(
            'Сбой при отправке сообщения в VK: %s (код: %s)',
            type(error).__name__,
            getattr(error, 'code', 'не указан'),
        )
        return False
    logger.debug('Отправлено сообщение в VK: %s', message)
    return True


def get_api_answer(timestamp):
    """Получает обновления статусов из API Практикума."""
    try:
        response = requests.get(
            ENDPOINT,
            headers=HEADERS,
            params={'from_date': timestamp},
            timeout=REQUEST_TIMEOUT,
        )
    except requests.RequestException as error:
        raise PracticumAPIError(
            f'Эндпоинт {ENDPOINT} недоступен: {type(error).__name__}'
        ) from error

    if response.status_code != HTTPStatus.OK:
        raise PracticumAPIError(
            f'Эндпоинт {ENDPOINT} вернул HTTP {response.status_code}'
        )

    try:
        return response.json()
    except ValueError as error:
        raise PracticumAPIError(
            'Ответ API не является корректным JSON'
        ) from error


def check_response(response):
    """Проверяет структуру ответа и возвращает список домашних работ."""
    if not isinstance(response, dict):
        raise TypeError('Ответ API должен быть словарём')

    for key in ('homeworks', 'current_date'):
        if key not in response:
            raise KeyError(f'В ответе API отсутствует ключ {key}')

    if not isinstance(response['homeworks'], list):
        raise TypeError('Значение homeworks должно быть списком')
    if type(response['current_date']) is not int:
        raise TypeError('Значение current_date должно быть целым числом')

    return response['homeworks']


def parse_status(homework):
    """Формирует сообщение о статусе конкретной домашней работы."""
    if not isinstance(homework, dict):
        raise TypeError('Данные домашней работы должны быть словарём')

    for key in ('homework_name', 'status'):
        if key not in homework:
            raise KeyError(f'В данных домашней работы отсутствует ключ {key}')

    homework_name = homework['homework_name']
    status = homework['status']
    if not isinstance(homework_name, str) or not homework_name:
        raise ValueError('Некорректное название домашней работы')
    if not isinstance(status, str) or status not in HOMEWORK_VERDICTS:
        raise ValueError(f'Неизвестный статус домашней работы: {status!r}')

    verdict = HOMEWORK_VERDICTS[status]
    return f'Изменился статус проверки работы "{homework_name}". {verdict}'


def report_error(vk, error, reported_errors):
    """Логирует сбой и отправляет уведомление о новой ошибке."""
    message = f'Сбой в работе программы: {error}'
    logger.error('%s', message)
    if message not in reported_errors and send_message(vk, message):
        reported_errors.add(message)


def process_homeworks(vk, homeworks, sent_messages, reported_errors):
    """Обрабатывает все доступные статусы и сохраняет успешные отправки."""
    if not homeworks:
        logger.debug('Нет изменений статусов домашних работ')
        return True

    all_processed = True
    for homework in homeworks:
        try:
            message = parse_status(homework)
            homework_id = homework.get('id') or homework['homework_name']
            already_sent = sent_messages.get(homework_id) == message
        except (KeyError, TypeError, ValueError) as error:
            report_error(vk, error, reported_errors)
            all_processed = False
            continue

        if already_sent:
            continue
        if not send_message(vk, message):
            return False
        sent_messages[homework_id] = message

    return all_processed


def main():
    """Управляет опросом API и отправкой уведомлений."""
    if not check_tokens():
        sys.exit(1)

    with TimeoutSession() as http_session:
        vk_session = vk_api.VkApi(token=VK_TOKEN)
        vk_session.http = http_session
        vk = vk_session.get_api()
        logger.info('Бот запущен')

        timestamp = int(time.time())
        sent_messages = {}
        reported_errors = set()

        while True:
            try:
                response = get_api_answer(timestamp)
                homeworks = check_response(response)
                if process_homeworks(
                    vk, homeworks, sent_messages, reported_errors
                ):
                    timestamp = response['current_date']
                    reported_errors.clear()
            except Exception as error:
                report_error(vk, error, reported_errors)

            time.sleep(RETRY_PERIOD)


if __name__ == '__main__':
    logging.basicConfig(
        level=logging.DEBUG,
        format='%(asctime)s [%(levelname)s] %(message)s',
        handlers=[logging.StreamHandler(sys.stdout)],
    )
    main()
