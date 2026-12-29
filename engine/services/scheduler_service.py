"""APScheduler: 사용자별 '발송 시각'에만 실행 (Neon 무료 컴퓨트 절약형).

[변경 이유]
기존엔 매분(_tick) users 테이블을 조회 -> Neon 컴퓨트가 24시간 안 꺼지고
가동 -> 무료 월 컴퓨트 한도 소진(쿼터 초과로 DB 잠김). 발송은 하루 1번뿐인데
나머지 1,439분도 DB를 깨우는 게 원인이었음.

[변경 후]
시작 시 + 1시간마다(매시 30분) 스케줄을 읽어 각 사용자의 시:분에만 발송 잡을 건다.
평소엔 DB 무접속 -> Neon 자동 정지(scale-to-zero) -> 무료 유지.
발송 동작/시각/내용은 기존과 100% 동일 (run_batch_crawl 그대로 호출).
"""
import logging
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler

from core.database import SessionLocal
from core.models import User, Source
from services.crawl_service import run_batch_crawl

logger = logging.getLogger("trend-letter")

KST = ZoneInfo("Asia/Seoul")
scheduler = BackgroundScheduler(timezone="Asia/Seoul")


def _run_user(user_id: int):
    """사용자 1명: 활성 소스 크롤링 -> 요약 -> 발송. (기존 _tick 내부 동작과 동일)"""
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            logger.warning(f"[스케줄러] user_id={user_id} 없음 (스킵)")
            return

        sources = db.query(Source).filter(
            Source.user_id == user.id,
            Source.is_active == True,
        ).all()

        if not sources:
            logger.info(f"  [{user.email}] 활성 소스 없음")
            return

        source_list = [
            {
                "source_id": s.id,
                "url": s.url,
                "name": s.name,
                "category": s.category,
            }
            for s in sources
        ]

        logger.info(f"  [{user.email}] {len(source_list)}개 소스 크롤링")
        try:
            stats = run_batch_crawl(db, user.id, source_list)
            logger.info(f"  [{user.email}] 완료: {stats}")
        except Exception as e:
            logger.error(f"  [{user.email}] 크롤링 실패: {e}")

    except Exception as e:
        logger.error(f"[스케줄러] _run_user 오류(user_id={user_id}): {e}")
    finally:
        db.close()


def _reload_schedules():
    """사용자 스케줄을 읽어 각자 시:분에 발송 잡을 (재)등록.

    DB 접속은 여기서만(시작 시 + 매시 30분) 잠깐 발생 -> 평소 Neon 정지 가능.
    DB가 잠겨있어 실패하면 다음 주기에 자동 재시도 -> 쿼터 리셋되면 스스로 복구.
    """
    db = SessionLocal()
    try:
        users = db.query(User).all()
    except Exception as e:
        logger.error(f"[스케줄러] 스케줄 로드 실패(다음 주기 재시도): {e}")
        return
    finally:
        db.close()

    count = 0
    for user in users:
        try:
            scheduler.add_job(
                _run_user,
                trigger="cron",
                hour=int(user.schedule_hour),
                minute=int(user.schedule_minute),
                args=[user.id],
                id=f"send_user_{user.id}",
                name=f"발송: {user.email} ({int(user.schedule_hour):02d}:{int(user.schedule_minute):02d})",
                replace_existing=True,
                misfire_grace_time=3600,  # 컴퓨트 콜드스타트/지연 대비
            )
            count += 1
        except Exception as e:
            logger.error(f"[스케줄러] 잡 등록 실패 user={user.id}: {e}")

    logger.info(f"[스케줄러] 발송 스케줄 {count}건 등록/갱신")


def start_scheduler():
    """스케줄러 시작: 발송은 사용자별 시:분에만, 스케줄 갱신은 1시간마다."""
    # 매시 30분에 스케줄 재로딩 (정시 발송과 시각이 겹치지 않게 30분으로):
    #  - 프론트에서 발송 시각을 바꾸면 1시간 내 반영
    #  - 시작 시 DB가 잠겨 등록 실패했어도 매시간 재시도 -> 쿼터 리셋되면 자동 복구
    scheduler.add_job(
        _reload_schedules,
        trigger="cron",
        minute=30,
        id="reload_schedules",
        name="스케줄 재로딩(시간당 1회)",
        max_instances=1,
        replace_existing=True,
        misfire_grace_time=600,
    )
    scheduler.start()

    # 시작 시 1회 즉시 로딩 (실패해도 위 재로딩 잡이 매시간 재시도)
    try:
        _reload_schedules()
    except Exception as e:
        logger.error(f"[스케줄러] 초기 로딩 실패(매시간 재시도): {e}")

    logger.info("[스케줄러] 시작됨 — 발송 시각에만 실행 (Neon 무료 컴퓨트 절약형)")
