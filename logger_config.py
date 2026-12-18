import logging
import sys
from collections import deque
from datetime import datetime, timezone, timedelta

LOG_BUFFER = deque(maxlen=1000)
IST = timezone(timedelta(hours=5, minutes=30))

class ISTFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        dt = datetime.fromtimestamp(record.created, tz=IST)
        return dt.strftime("%Y-%m-%d %H:%M:%S IST")

class WebLogHandler(logging.Handler):
    def emit(self, record):
        LOG_BUFFER.append(self.format(record))

def get_logger(name):
    formatter = ISTFormatter("%(asctime)s [%(levelname)s] [%(name)s] %(message)s")
    
    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    
    web_handler = WebLogHandler()
    web_handler.setFormatter(formatter)

    logging.basicConfig(
        level=logging.INFO,
        handlers=[stream_handler, web_handler],
        force=True
    )

    logging.getLogger("yfinance").setLevel(logging.CRITICAL)
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    return logging.getLogger(name)
    
