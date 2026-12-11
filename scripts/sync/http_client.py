"""Conservative retries for ordinary public HTML requests, without bypasses."""
import time
import requests


def get_html(url, *, headers):
    for attempt in range(3):
        try:
            response = requests.get(url, headers=headers, timeout=(10, 30))
            if (response.status_code == 429 or 500 <= response.status_code < 600) and attempt < 2:
                response.close()
                print(f'HTTP {response.status_code}，稍后重试（{attempt + 1}/2）')
                time.sleep(2 ** attempt)
                continue
            response.raise_for_status()
            return response
        except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as exc:
            if attempt == 2:
                raise
            print(f'请求暂时失败（{type(exc).__name__}），稍后重试（{attempt + 1}/2）')
            time.sleep(2 ** attempt)
    raise RuntimeError('HTTP request did not complete')
