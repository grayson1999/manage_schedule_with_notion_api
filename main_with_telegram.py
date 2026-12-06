from manage_notion_package import notion_api,Myerror,telegram,util,init,achievement_tracker
from manage_notion_package.logger import logger
import traceback
import sys


def main(skip_achievement_record: bool = False):
    """주간 워크플로우.

    skip_achievement_record: 이번 주 달성률은 이미 기록됐는데 뒤 단계(백업·초기화)에서 멈춘 주를
    다시 돌릴 때 True — 달성률 행을 또 만들지 않고 리포트용 값만 다시 계산한다.
    """
    ##페이지 가져오기 (재시도 소진 시 예외 전파)
    try:
        past_pages = notion_api.get_pages(init.PAST_DATABASE_ID)
        pages = notion_api.get_pages(init.DATABASE_ID)
        achievement_pages = notion_api.get_pages(init.ACHIEVEMENT_DATABASE_ID)
        medicine_pages = notion_api.get_pages(init.MEDICINE_DATABASE_ID)
    except Exception:
        err = traceback.format_exc()
        logger.error(f"페이지 조회 중 오류가 발생했습니다.\n{err}")
        sys.exit(1)

    logger.info(f"페이지 조회 - 현재: {len(pages)}개, 약: {len(medicine_pages)}개")

    ##필수 DB 검증 - 비어있으면 중단 (잘못된 달성률 0% 기록/데이터 오염 방지)
    if not pages:
        logger.error(
            "루틴 페이지가 0개입니다. CURRENT_DATABASE_ID와 DB-연결 공유 상태를 확인하세요. "
            "데이터 오염 방지를 위해 중단합니다."
        )
        sys.exit(1)
    if not achievement_pages:
        logger.error(
            "달성률 DB 페이지가 0개입니다. ACHIEVEMENT_DATABASE_ID를 확인하세요. 중단합니다."
        )
        sys.exit(1)
    if not past_pages:
        logger.warning("과거 DB가 비어있습니다. 이번 주 데이터만 백업됩니다.")
    if not medicine_pages:
        logger.warning("약 페이지가 0개입니다. MEDICINE_DATABASE_ID를 확인하세요. 리포트에 반영되지 않습니다.")

    ## 개별 달성률 계산 (실패해도 달성률 기록은 진행 - graceful degradation)
    routine_items = []
    medicine_items = []
    achievement_note = None
    try:
        routine_items = achievement_tracker.calculate_per_item_achievement(
            pages, init.datelist, title_key="할일", target_key="달성 목표(횟수)",
        )
        medicine_items = achievement_tracker.calculate_per_item_achievement(medicine_pages, init.datelist)
        achievement_note = achievement_tracker.build_achievement_note(routine_items, medicine_items)
    except Exception:
        err = traceback.format_exc()
        logger.error(f"개별 달성률 계산 중 오류가 발생했습니다.\n{err}")

    if not routine_items:
        logger.warning("routine_items가 비어있습니다. 루틴 데이터를 확인하세요.")

    ## 달성률 업데이트 (재실행이면 기록은 건너뛰고 리포트용 값만 계산)
    try:
        if skip_achievement_record:
            notion_api.ACHEVEMENT_RATE = notion_api.calc_achievement_rate(pages)
            logger.info("달성률 기록 건너뜀 (이미 기록된 주 재실행)")
        else:
            res = notion_api.update_achievement_rate(achievement_pages, pages, achievement_note)
            if res.status_code != 200:
                raise Myerror.Achieve_update_error

    except Exception:
        err = traceback.format_exc()
        logger.error(f"달성률 업데이트 중 오류가 발생했습니다.\n{err}")
        sys.exit(1)


    ##과거 데이터 베이스 DB 초기화(내부 page 전체 삭제)
    try:
        notion_api.delete_all_pages(past_pages)
    except Exception:
        err = traceback.format_exc()
        logger.error(f"과거 데이터베이스 초기화 중 오류가 발생했습니다.\n{err}")
        sys.exit(1)


    ##현재 데이터 과거 데이터로 옮기기
    try:
        notion_api.move2pastdata(pages)

    except Exception:
        err = traceback.format_exc()
        logger.error(f"현재 데이터를 과거 데이터로 옮기는 중 오류가 발생했습니다.\n{err}")
        sys.exit(1)


    ##현재 데이터 초기화
    try:
        notion_api.reset_database(init.datelist, pages)
    except Exception:
        err = traceback.format_exc()
        logger.error(f"현재 데이터베이스 초기화 중 오류가 발생했습니다.\n{err}")
        sys.exit(1)

    ##약 루틴 초기화
    try:
        notion_api.reset_database(init.datelist, medicine_pages)
    except Exception:
        err = traceback.format_exc()
        logger.error(f"약 데이터베이스 초기화 중 오류가 발생했습니다.\n{err}")
        sys.exit(1)

    ##주간 리포트 생성 및 전송
    try:
        week_name = util.get_today_week_name()
        weekly_report = telegram.create_weekly_report(
            achievement_rate=notion_api.ACHEVEMENT_RATE,
            medicine_pages=medicine_pages,
            week_name=week_name,
            routine_items=routine_items,
        )
        telegram.send_message(weekly_report)
    except Exception:
        err = traceback.format_exc()
        logger.error(f"주간 리포트 생성/전송 중 오류가 발생했습니다.\n{err}")
        sys.exit(1)

    logger.info("주간 워크플로우 완료")


if __name__ == "__main__":
    main(skip_achievement_record="--skip-achievement-record" in sys.argv[1:])
