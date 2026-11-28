# FesFind 통합 수정본

기존 GitHub 저장소 루트에 파일을 덮어씁니다. Render 시작 명령: `gunicorn server:app` / 빌드: `pip install -r requirements.txt`.

## Render 환경 변수
- DATABASE_URL: 기존 PostgreSQL 연결 주소 유지
- SECRET_KEY: 충분히 긴 무작위 문자열 (고정값, 공개 금지)
- ADMIN_USERNAME: 관리자 아이디
- ADMIN_PASSWORD_HASH: 아래 명령으로 생성한 해시 (비밀번호 자체가 아님)
- KCISA_PERF_KEY: 재발급한 공연 API 인증키 (전체 수집 작업용)

관리자 해시 생성: 의존성을 설치한 환경에서 `python -c "from werkzeug.security import generate_password_hash; import getpass; print(generate_password_hash(getpass.getpass()))"` 실행. 관리자 계정은 회원가입 없이 환경 변수로 로그인합니다.

## 공연 데이터
첨부 API 응답 10건을 performance_seed.json에 원본 그대로 보존하고 events.json에 기존 10건과 합쳤습니다. API 응답의 전체 건수는 2502건이지만 현재 확보된 원본은 10건입니다. 전체 수집은 인증키를 환경 변수로 설정한 후 `python sync_performances.py` 실행, 생성된 events.json을 GitHub에 다시 커밋합니다. API 실패 시 기존 파일은 유지됩니다. 등록일을 공연일로 사용하지 않습니다.

## 검증 및 제한
외부 AI 대신 로컬 키워드 검색을 사용합니다. 회원가입/로그인과 관리자 삭제 기능을 추가했으며 기존 게시물 수정·삭제 비밀번호도 유지합니다. 운영 DB의 미아 게시물 삭제는 DB 초기화 요청 시 실행됩니다. 백업은 별도 관리해야 합니다. 실제 Render 및 PostgreSQL, 브라우저, 외부 API 검증은 아직 필요합니다. 공개 운영 전 로그인 요청 제한, 세션 폐기, 개인정보 게시물 모니터링을 추가 검토하세요.
