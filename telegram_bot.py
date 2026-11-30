"""Credential-safe Telegram delivery. No automatic HTTP retries on sends."""
import os
from pathlib import Path
import requests
from dotenv import load_dotenv


class TelegramError(RuntimeError):
    def __init__(self, code, *, uncertain=False):
        self.code = code
        self.uncertain = uncertain
        super().__init__(f'Telegram operation failed ({code})')


def _credentials():
    load_dotenv(Path(__file__).parent / '.env')
    token = os.getenv('TELEGRAM_BOT_TOKEN', '').strip()
    chat = os.getenv('TELEGRAM_CHAT_ID', '').strip()
    if not token or not chat:
        raise TelegramError('MissingConfiguration')
    return token, chat


def validate_destination():
    token, chat = _credentials()
    try:
        response = requests.post(f'https://api.telegram.org/bot{token}/getChat',
                                 json={'chat_id': chat}, timeout=20)
        data = response.json()
        if not isinstance(data, dict):
            raise TelegramError('DestinationUnavailable')
        if not response.ok or data.get('ok') is not True:
            raise TelegramError('DestinationRejected')
    except (requests.RequestException, ValueError):
        raise TelegramError('DestinationUnavailable') from None


def send_message(text):
    token, chat = _credentials()
    if not isinstance(text, str) or not text or len(text) > 4096:
        raise TelegramError('InvalidMessage')
    try:
        r = requests.post(f'https://api.telegram.org/bot{token}/sendMessage',
                          json={'chat_id':chat,'text':text},timeout=20)
        if not r.ok:
            raise TelegramError(f'HTTP{r.status_code}', uncertain=r.status_code >= 500)
        data = r.json()
        if not isinstance(data, dict):
            raise TelegramError('UnrecognizedAcknowledgement', uncertain=True)
        if data.get('ok') is False:
            raise TelegramError('Rejected')
        if data.get('ok') is not True or not isinstance(data.get('result'), dict):
            raise TelegramError('UnrecognizedAcknowledgement', uncertain=True)
        message_id = data['result'].get('message_id')
        if type(message_id) is not int:
            raise TelegramError('UnrecognizedAcknowledgement', uncertain=True)
        return message_id
    except (requests.RequestException, ValueError):
        # The server may have accepted a send even if the response was lost.
        raise TelegramError('ResponseUnavailable', uncertain=True) from None

if __name__ == '__main__':
    try:
        send_message('Metric tracker: Telegram connectivity test only. No financial data.')
        print('Telegram accepted message')
    except RuntimeError as e:
        print(e)
        raise SystemExit(1) from None
