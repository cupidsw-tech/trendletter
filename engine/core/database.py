from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, Session

from .config import settings

# Neon(무료)은 유휴 시 scale-to-zero로 멈춘다. 타임아웃이 없으면 멈춘 DB로의
# 커넥션/쿼리가 '무한 대기'가 돼, 매분 스케줄러 _tick 이 영영 끝나지 않고
# max_instances=1 에 걸려 전체 발송이 멈춘 2026-12 사고가 재발한다.
#  - connect_timeout: TCP 연결 10초 내 실패 처리(멈춘 DB면 빨리 에러 → 다음 주기 재시도)
#  - statement_timeout: 쿼리 30초 상한(서버측 강제 종료)
#  - pool_recycle: 죽은 커넥션 재사용 방지
engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    pool_recycle=300,
    connect_args={
        "connect_timeout": 10,
        "options": "-c statement_timeout=30000",
    },
)
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)


def get_db() -> Session:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
