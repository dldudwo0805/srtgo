try:
    from curl_cffi.requests.exceptions import ConnectionError
except ImportError:
    from requests.exceptions import ConnectionError

from datetime import datetime, timedelta
from json.decoder import JSONDecodeError
from random import gammavariate, randint
from termcolor import colored
from typing import Awaitable, Callable, List, Optional, Tuple, Union

import asyncio
import click
import inquirer
import keyring
import telegram
import time
import re
import logging

from datetime import datetime
from typing import Optional, Tuple, Union
import functools


from srtgo.ktx import (
    Korail,
    KorailError,
    ReserveOption,
    TrainType,
    AdultPassenger,
    ChildPassenger,
    SeniorPassenger,
    Disability1To3Passenger,
    Disability4To6Passenger,
)

from srtgo.srt import (
    SRT,
    SRTError,
    SRTNetFunnelError,
    SeatType,
    Adult,
    Child,
    Senior,
    Disability1To3,
    Disability4To6,
)

from srtgo.reserve_system import (
    _is_seat_available
    , _handle_error
)

RESERVE_INTERVAL_SHAPE = 4
RESERVE_INTERVAL_SCALE = 0.25
RESERVE_INTERVAL_MIN = 60


# zoneinfo 사용 (Python 3.9+). 없으면 naive datetime 사용.
try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None

TimeLike = Union[int, str]  # 23 or "23" or "23:00" or "23:00:00"


def _now_in_tz(tz_name: str = "Asia/Seoul") -> datetime:
    """tz-aware 현재 시각 반환(가능하면)."""
    if ZoneInfo is None:
        return datetime.now()
    return datetime.now(ZoneInfo(tz_name))


def _to_minutes_since_midnight(t: TimeLike) -> int:
    """
    입력을 분 단위 정수로 변환.
    허용 입력:
      - 정수 (0..23) -> 시간으로 간주 (예: 23 -> 23:00)
      - "HH" or "H" (문자열) -> 시간
      - "HH:MM" or "H:MM" -> 시:분
      - "HH:MM:SS" -> 초는 무시하고 분으로 변환
    """
    if isinstance(t, int):
        hour = t
        minute = 0
    else:
        s = str(t)
        parts = s.split(":")
        if len(parts) == 1:
            hour = int(parts[0])
            minute = 0
        elif len(parts) >= 2:
            hour = int(parts[0])
            minute = int(parts[1])
        else:
            raise ValueError(f"Unsupported time format: {t}")
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Invalid time: {hour}:{minute}")
    return hour * 60 + minute


def is_time_in_window(
    start: TimeLike,
    end: TimeLike,
    now: Optional[datetime] = None,
    tz_name: str = "Asia/Seoul",
) -> bool:
    """
    주어진 now(또는 현재시각)를 기준으로 start(포함)부터 end(제외)까지인지 검사.
    start, end는 정수(시간) 또는 "HH:MM" 문자열 모두 허용.
    날짜를 넘는 구간(예: "23:00" -> "05:00")도 지원합니다.
    """
    if now is None:
        now = _now_in_tz(tz_name)

    # now가 naive이고 zoneinfo 사용 가능하면 tz정보 붙이기
    if now.tzinfo is None and ZoneInfo is not None:
        now = now.replace(tzinfo=ZoneInfo(tz_name))

    cur_min = now.hour * 60 + now.minute
    start_min = _to_minutes_since_midnight(start)
    end_min = _to_minutes_since_midnight(end)

    # 같은 시각이면 24시간 허용으로 간주
    if start_min == end_min:
        return True

    # 일반적인 경우 (start < end): [start, end)
    if start_min < end_min:
        return start_min <= cur_min < end_min

    # 날짜를 넘는 경우 (예: 23:00 -> 05:00): cur >= start OR cur < end
    return cur_min >= start_min or cur_min < end_min



def _sleep():
    time.sleep(
        gammavariate(RESERVE_INTERVAL_SHAPE, RESERVE_INTERVAL_SCALE)
        + RESERVE_INTERVAL_MIN + randint(-5, 10)
    )
    
# sleep 1 hour
def _sleep_long():
    time.sleep(
        60 * 60
    )

def get_telegram() -> Optional[Callable[[str], Awaitable[None]]]:
    token = "6216388783:AAFxeoDHK20zJ6-RtQyapsATYBN8kCi75lE"
    chat_id = "6509126214"
    API_URL = f"https://api.telegram.org/bot{token}"
    
    async def tgprintf(text):
        if token and chat_id:
            bot = telegram.Bot(token=token)
            async with bot:
                await bot.send_message(chat_id=chat_id, text=text)

    return tgprintf

def pay_card(rail, reservation, credit_card_info:dict) -> bool:
    return rail.pay_with_card(
        reservation,
        credit_card_info['number'],
        credit_card_info['password'],
        credit_card_info['birthday'],
        credit_card_info['expire'],
        0,
        "J" if len(credit_card_info['birthday']) == 6 else "S"
    )
    
    
def login(id:str, pw:str):
    return Korail(id, pw, auto_login=False)


def reserve(info:dict) -> bool:
    rail = login(info['Account']['id'], info['Account']['pw'])
    
    passenger_classes = {
        "adult": AdultPassenger,
        "child": ChildPassenger,
        "senior": SeniorPassenger,
        "disability1to3": Disability1To3Passenger,
        "disability4to6": Disability4To6Passenger,
    }
    
    passengers = []
    total_count = 0
    for key, cls in passenger_classes.items():
        if key in info['Passengers'] and info['Passengers'][key] > 0:
            passengers.append(cls(info['Passengers'][key]))
            total_count += info['Passengers'][key]
  
    params = {
        "dep": info['Train']["dep"],
        "arr": info['Train']["dst"],
        "date": info['Train']["date"],
        "time": info['Train']["time"],
        "passengers": [passenger_classes["adult"](total_count)],
        "include_no_seats": True,
        "train_type": [TrainType.KTX, TrainType.KTX_SANCHEON]
    }
    
    def train_decorator(train):
        msg = train.__repr__()
        return (
            msg.replace("예약가능", colored("가능", "green"))
            .replace("가능", colored("가능", "green"))
            .replace("신청하기", colored("가능", "green"))
        )
        
    # Reserve function
    def _reserve(train, pay=False):
        rail.login()
        reserve = rail.reserve(train, passengers=passengers)
        msg = f"{reserve}"
        if hasattr(reserve, "tickets") and reserve.tickets:
            msg += "\n" + "\n".join(map(str, reserve.tickets))

        print(colored(f"\n\n🎫 🎉 예매 성공!!! 🎉 🎫\n{msg}\n", "red", "on_green"))

        if pay \
            and not reserve.is_waiting \
            and "Payment" in info.keys() \
            and pay_card(rail, reserve, credit_card_info=info['Payment']):
            print(
                colored("\n\n💳 ✨ 결제 성공!!! ✨ 💳\n\n", "green", "on_red"), end=""
            )
            msg += "\n결제 완료"

        tgprintf = get_telegram()
        asyncio.run(tgprintf(msg))
    
    for _ in range(20):
        trains = rail.search_train(**params)
        for train in trains:
            logging.info(f"{train_decorator(train)}")
            if _is_seat_available(train, SeatType.GENERAL_FIRST, "KTX"):
                _reserve(train, True if train.has_seat() else False)
                return True   
        _sleep()
    
    return False
            
        
if __name__ == '__main__':
    import json, sys
    if len(sys.argv) == 1:
        print("Please enter the json file")
        sys.exit(1)
    with open(sys.argv[1], 'r', encoding='utf-8') as f:
        info = json.load(f)
    
    logging.basicConfig(
        filename=f"./{datetime.now().strftime('%Y-%m-%d_%H%M%S')}.log"
        , level=logging.INFO
        , format='%(asctime)s: %(message)s'
        , datefmt='%y%m%d-%H:%M:%S'
        , encoding='utf-8'
        , filemode='w'
    )
    
    for k, v in info.items():
        for kk, vv in v.items():
            logging.info(f"[{k}] : {kk} - {vv}")
    
    ret = False
    while ret is not True:
        if is_time_in_window(info['opt']['StartTime'], info['opt']['EndTime']) == False:
        # if is_time_in_window("01:00", "17:00") == False:
            logging.info("Sleep one hour")
            _sleep_long()
        else:
            ret = reserve(info)
        
    
    
    