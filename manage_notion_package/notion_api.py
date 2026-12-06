import random
import time
import requests
from .init import *
from .util import get_today_week_name
from .logger import logger
from .Myerror import NotionApiError

ACHEVEMENT_RATE = 0

## 재시도 정책 상수 (AWS Full Jitter + Notion Retry-After 공식 가이드 기반)
REQUEST_TIMEOUT: tuple[int, int] = (10, 30)   # (연결, 읽기) 초 - 미지정 시 무한 대기 방지
MAX_RETRIES: int = 3                          # 재시도 3회 = 총 4회 시도
BACKOFF_BASE: float = 1.0                     # 지수 백오프 베이스 (초)
BACKOFF_CAP: float = 30.0                     # 백오프 상한 (초)
RETRY_AFTER_CAP: float = 60.0                 # Notion per-connection Retry-After 상한 (초)
RATE_LIMIT_STATUS: frozenset[int] = frozenset({429, 529})          # 항상 재시도
SERVER_ERROR_STATUS: frozenset[int] = frozenset({500, 502, 503, 504})  # 멱등 요청만 재시도


def _full_jitter_delay(attempt: int) -> float:
    """AWS 'Full Jitter' 지수 백오프: 0 ~ min(cap, base*2^attempt) 균등 랜덤.

    tenacity의 wait_random_exponential와 동일식 (표준 접근).
    """
    return random.uniform(0, min(BACKOFF_CAP, BACKOFF_BASE * (2 ** attempt)))


def _error_detail(response: requests.Response) -> str:
    """Notion 에러 응답_body에서 code/message를 추출한다 (형식: object/status/code/message)."""
    try:
        body = response.json()
        code = body.get("code", "unknown")
        message = str(body.get("message", ""))[:200]
        return f"{code}: {message}"
    except Exception:
        return str(response.text)[:200]


def _retry_after_seconds(response: requests.Response, attempt: int) -> float:
    """429/529 대기 시간: Retry-After 헤더 > body additional_data.retry_after > Full Jitter.

    Notion 공식 가이드: "use the returned value rather than a fixed wait".
    """
    header = response.headers.get("Retry-After")
    if header and header.strip().isdigit():
        return min(float(header), RETRY_AFTER_CAP)
    try:
        body_value = response.json().get("additional_data", {}).get("retry_after")
        if body_value is not None:
            return min(float(body_value), RETRY_AFTER_CAP)
    except Exception:
        pass
    return _full_jitter_delay(attempt)


def _request_with_retry(
    method: str,
    url: str,
    payload: dict,
    *,
    is_idempotent: bool,
    desc: str,
) -> requests.Response:
    """timeout + 재시도 공통 계층 (AWS Full Jitter + Notion/urllib3 멱등성 가이드).

    재시도 정책:
    - 429/529: 항상 재시도 (서버가 요청을 처리하지 않았음이 보장됨)
    - 연결 실패(전송 전): 서버에 도달하지 않았으므로 비멱등(POST)도 재시도
    - 500/502/503/504, 읽기 타임아웃: 멱등 요청(query/PATCH)만 재시도
    - 그 외 4xx: 재시도 무의미 → 즉시 실패
    재시도 소진 시 NotionApiError 발생 (호출부에서 로그+알림 후 중단).
    """
    last_error: Exception = NotionApiError(f"{desc} 알 수 없는 오류")

    for attempt in range(MAX_RETRIES + 1):
        try:
            response = requests.request(
                method, url, json=payload, headers=headers, timeout=REQUEST_TIMEOUT,
            )
        except requests.exceptions.ConnectionError as e:
            # 전송 전 실패 (연결 거부/DNS/연결 타임아웃) - 비멱등도 안전
            last_error = e
            if attempt >= MAX_RETRIES:
                break
            delay = _full_jitter_delay(attempt)
            logger.warning(
                f"{desc} 연결 실패 (시도 {attempt + 1}/{MAX_RETRIES + 1}) - {delay:.1f}초 후 재시도: {e}"
            )
            time.sleep(delay)
            continue
        except requests.exceptions.RequestException as e:
            # 읽기 타임아웃 등 - 요청 처리 여부 불명확하므로 멱등만 재시도
            last_error = e
            if not is_idempotent or attempt >= MAX_RETRIES:
                break
            delay = _full_jitter_delay(attempt)
            logger.warning(
                f"{desc} 요청 실패 (시도 {attempt + 1}/{MAX_RETRIES + 1}) - {delay:.1f}초 후 재시도: {e}"
            )
            time.sleep(delay)
            continue

        if response.status_code == 200:
            return response

        detail = _error_detail(response)
        last_error = NotionApiError(
            f"{desc} HTTP {response.status_code} - {detail}", response.status_code,
        )

        if attempt >= MAX_RETRIES:
            break

        if response.status_code in RATE_LIMIT_STATUS:
            delay = _retry_after_seconds(response, attempt)
            logger.warning(
                f"{desc} rate limited {response.status_code} "
                f"(시도 {attempt + 1}/{MAX_RETRIES + 1}) - {delay:.1f}초 후 재시도"
            )
            time.sleep(delay)
            continue

        if response.status_code in SERVER_ERROR_STATUS and is_idempotent:
            delay = _full_jitter_delay(attempt)
            logger.warning(
                f"{desc} 서버 오류 {response.status_code} "
                f"(시도 {attempt + 1}/{MAX_RETRIES + 1}) - {delay:.1f}초 후 재시도"
            )
            time.sleep(delay)
            continue

        break  # 400/401/403/404 등 - 재시도로 해결되지 않음

    logger.error(f"{desc} 재시도 {MAX_RETRIES}회 소진 - 최종 실패: {last_error}")
    raise last_error


## get_database_source
def get_pages(database_id, num_pages=None):
    """
    If num_pages is None, get all pages, otherwise just the defined number.
    조회 실패 시 빈 리스트가 아닌 예외를 발생시킨다 (잘못된 기록 방지).
    """
    if not database_id:
        logger.error("get_pages 호출 실패 - database_id가 비어있습니다")
        raise NotionApiError("get_pages 호출 실패 - database_id가 비어있습니다")

    get_all = num_pages is None
    page_size = 100 if get_all else num_pages
    desc = f"query(db:{database_id[:8]}...)"

    url = f"https://api.notion.com/v1/databases/{database_id}/query"
    payload = {"page_size": page_size}
    results = []

    while True:
        response = _request_with_retry(
            "POST", url, payload, is_idempotent=True, desc=desc,
        )
        try:
            data = response.json()
        except ValueError as e:
            raise NotionApiError(f"{desc} 응답 JSON 파싱 실패: {e}") from e

        ## 방어: 200인데 error 객체가 온 경우
        if data.get("object") == "error":
            raise NotionApiError(
                f"{desc} Notion 에러 응답: {data.get('code', '?')} - {str(data.get('message', ''))[:200]}"
            )

        results.extend(data["results"])
        if not (data.get("has_more") and get_all):
            break
        payload = {"page_size": page_size, "start_cursor": data["next_cursor"]}

    logger.info(f"get_pages 완료 - {len(results)}개 페이지 (db: {database_id[:8]}...)")
    return results

## Creating pages in a Notion database
def create_page(data_dict, database_id):
    create_url = "https://api.notion.com/v1/pages"
    data_dict["parent"] = { "database_id": database_id }
    ## POST는 비멱등 - 429/529와 연결 실패(전송 전)만 재시도 (중복 생성 방지)
    return _request_with_retry(
        "POST", create_url, data_dict, is_idempotent=False, desc="create_page",
    )

## Updating pages in a Notion databse
def update_page(page_id: str, data: dict):
    url = f"https://api.notion.com/v1/pages/{page_id}"
    ## PATCH 체크박스 해제는 멱등 - 5xx/타임아웃도 재시도
    return _request_with_retry(
        "PATCH", url, {"properties": data}, is_idempotent=True,
        desc=f"update_page({page_id[:8]}...)",
    )

## Deleting pages in a Notion database
def delete_page(page_id: str):
    url = f"https://api.notion.com/v1/pages/{page_id}"
    ## PATCH archived=true는 멱등 - 5xx/타임아웃도 재시도
    return _request_with_retry(
        "PATCH", url, {"archived": True}, is_idempotent=True,
        desc=f"delete_page({page_id[:8]}...)",
    )



## Notion이 계산하는 읽기 전용 속성 - 새 페이지에 값을 쓸 수 없음
READ_ONLY_PROPERTY_TYPES = frozenset({
    "formula", "rollup", "created_time", "created_by",
    "last_edited_time", "last_edited_by", "unique_id", "verification", "button",
})


## 데이터베이스 속성 목록 조회 {속성 이름: 타입}
def get_database_properties(database_id: str) -> dict:
    url = f"https://api.notion.com/v1/databases/{database_id}"
    desc = f"retrieve(db:{database_id[:8]}...)"
    response = _request_with_retry("GET", url, None, is_idempotent=True, desc=desc)
    try:
        data = response.json()
    except ValueError as e:
        raise NotionApiError(f"{desc} 응답 JSON 파싱 실패: {e}") from e
    properties = data.get("properties")
    if not isinstance(properties, dict):
        raise NotionApiError(f"{desc} 응답에 properties가 없습니다")
    return {name: prop.get("type") for name, prop in properties.items()}


## 속성 하나를 create용 값으로 변환 (옮길 수 없으면 None)
def _convert_property_value(prop: dict):
    data_type = prop.get("type")
    value = prop.get(data_type)
    if data_type in READ_ONLY_PROPERTY_TYPES:
        return None
    if data_type == "title":
        content = "".join(
            part.get("plain_text") or part.get("text", {}).get("content", "")
            for part in (value or [])
        )
        return {"title": [{"text": {"content": content}}]}
    if data_type == "select":
        ## 다른 DB의 옵션 id는 쓸 수 없음 - 이름으로만 옮김(없으면 Notion이 만듦)
        return {"select": {"name": value["name"]} if value else None}
    if data_type == "multi_select":
        return {"multi_select": [{"name": option["name"]} for option in (value or [])]}
    if data_type == "relation":
        return {"relation": [{"id": item["id"]} for item in (value or [])]}
    return {data_type: value}


## 현재 페이지들을 대상 DB create용 데이터로 변환 - 대상 DB에 없는 속성·타입이 다른 속성은 건너뜀
def convert_pages_for_create(current_pages, target_properties: dict) -> list:
    total_convert_list = []
    skipped = set()
    for page in current_pages:
        convert_dict = {}
        for name, prop in page["properties"].items():
            source_type = prop.get("type")
            if source_type in READ_ONLY_PROPERTY_TYPES:
                continue
            if target_properties.get(name) != source_type:
                skipped.add(f"{name}({source_type})")
                continue
            converted = _convert_property_value(prop)
            if converted is not None:
                convert_dict[name] = converted
        total_convert_list.append({"properties": convert_dict})
    if skipped:
        logger.warning(f"과거 DB에 없거나 타입이 다른 속성은 옮기지 않음: {', '.join(sorted(skipped))}")
    return total_convert_list


## 현재 데이터를 past page의 과거 데이터로 이동
def move2pastdata(current_pages):
    target_properties = get_database_properties(PAST_DATABASE_ID)
    for data in convert_pages_for_create(current_pages, target_properties):
        create_page(data, PAST_DATABASE_ID)

## 데이터 베이스 내 모든 데이터 삭제
def delete_all_pages(past_pages):
    ## 페이지 내 모든 id 가져오기
    for page in past_pages:
        delete_page(page["id"])

## 달성률 db에 업데이트
## 달성률 구하기 ('완료 여부' 수식이 true인 루틴 비율)
def calc_achievement_rate(current_pages) -> float:
    count = 0
    for page in current_pages:
        check_completed = page['properties'].get("완료 여부", {}).get("formula", {}).get('boolean', False)
        if check_completed:
            count += 1
    if len(current_pages) > 0:
        return round(count / len(current_pages), 4)
    return 0


def update_achievement_rate(achievement_pages, current_pages, achievement_note: str | None = None):
    global ACHEVEMENT_RATE
    ACHEVEMENT_RATE = calc_achievement_rate(current_pages)

    ## 달성률 UPDATE
    achievement_rate_name =""
    title_name = ""

    if not achievement_pages:
        raise NotionApiError("달성률 DB 페이지가 0개입니다 - 스키마 확인용 페이지가 필요합니다")

    ##title 이름 가져오기
    for data in achievement_pages[0]['properties'].items():
        if data[1]['type'] == "title" or data[0] == "주차":
            title_name = data[0]
        elif data[1]['type'] == "number" or data[0] == "달성률":
            achievement_rate_name = data[0]

    ## properties dict로 변환
    convert_achi_dict = {
        "properties":{
            title_name : {
                "title":[{
                    "text":{
                        "content": get_today_week_name()
                    }
                }]
            },
            achievement_rate_name:{
            "number": ACHEVEMENT_RATE
        }
        }
    }

    if achievement_note:
        convert_achi_dict["properties"]["비고"] = {
            "rich_text": [{"text": {"content": achievement_note}}]
        }

    return create_page(convert_achi_dict, ACHIEVEMENT_DATABASE_ID)

## 데이터베이스 초기화(초기상태)
def reset_database(datelist,pages):
    ## 초기화용 properties 형식 만들기
    reset_properties = {}
    for date in datelist:
        reset_properties[date] = {"checkbox": False}

    ##현재 데이터 초기화
    for page in pages:
        page_id = page["id"]
        update_page(page_id,reset_properties)
