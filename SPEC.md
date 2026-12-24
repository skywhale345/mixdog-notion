# mixdog-notion v1 확정 명세서

- **문서 상태**: 확정 (Mixdog v1.5.7 하네스 분석 + Advisor 2라운드 합의 + Notion API `2026-12-01` T1~T5 실측 완료)
- **현재 버전**: v0.2.0 — v1 도구 3개(스키마 `<= 2.5 KB`)에 첨부 파일 도구 `notion_file`(7.5절)을 추가해 4개(`<= 3,500 bytes`)로 확장
- **플러그인 ID**: `mixdog-notion` (폴더: `project/mixdog-notion/`)
- **대상 플랫폼**: Windows 우선 (DPAPI 암호화 기본; macOS는 추후 선택, Linux 지원 계획 없음)
- **런타임**: Python 3.11+ 표준 라이브러리 전용 (외부 `pip` 의존성 0)

---

## 1. 대원칙과 목표

**대원칙**: AI 에이전트가 Notion에서 작업할 때 쓰는 **효율적이고 편리한 도구**를 만든다.

1. **깨끗한 컨텍스트**: 1줄짜리 거대 JSON·래퍼 노이즈·대형 스키마(순정 `mcp__notion` 65개 도구, 단일 쓰기 스키마 ~10 KB)로 컨텍스트가 오염되지 않게 한다.
2. **입출력 토큰 및 턴 수 절감**: 대형 페이지의 아웃라인/섹션 부분 읽기, 서버 측 `old_str` 컴파일 기반의 간결한 부분 쓰기, 파일 내용을 채팅에 싣지 않는 첨부 처리, 4개 경량 도구(`총 스키마 <= 3,500 bytes`)로 턴과 토큰을 줄인다.
3. **실시간 동시 편집 안전성**: 사람·다른 에이전트가 같은 페이지를 동시에 편집해도 조용한 덮어쓰기 없이 안전하게 자동 머지하거나 충돌 지점만 정확히 보고한다.
4. **Mixdog 플러그인 통합**: MCP 서버 + `PostToolUse` 훅 + 토큰 관리 CLI를 단일 Mixdog 플러그인으로 패키징한다.
5. **안전하고 마찰 없는 토큰 관리**: 채팅·LLM 컨텍스트에 비밀키를 노출하지 않으면서, 환경변수 수동 등록이나 Mixdog 재시작 없이 토큰을 등록·검증·교체할 수 있게 한다.

### 범위 경계

- **포함 (v1)**: 페이지 본문 읽기/부분 편집/생성 MCP 3도구, `notion-fetch$` `PostToolUse` 훅, 크로스 프로세스 SQLite 스냅샷/락, 3-way 머지 + PATCH 컴파일러 + 로컬 NFM v2 린터, Windows DPAPI 토큰 관리 CLI(`scripts/auth.py`).
- **포함 (v0.2.0)**: 첨부 파일·HTML 임베드 다운로드/교체/삽입 도구 `notion_file`, 특수 작업용 `skills/mixdog-notion/SKILL.md`.
- **제외 (v1.1 벤치마크 후 검토)**: `PreToolUse` 가드, `receipt` 기반 `undo`, 외부 프로젝트 린터 연동, 멀티 워크스페이스 토큰 프로필, Linux/macOS 전용 키체인, 20 MiB 초과 multi-part 업로드, 임베드 블록 삭제.

---

## 2. 검증된 하네스 제약 및 T1~T5 실측 근거

### 2.1 Mixdog v1.5.7 하네스 확정 사실

| 항목 | 실측/소스 근거 | 설계 반영 |
|---|---|---|
| 프로세스 격리 | `plugin_servers.rs`가 플러그인 stdio 서버에 `_mixdogRootsFollowScope: true` 부여 → `hub.rs` `shares_process() == false` (세션·에이전트마다 별도 프로세스 기동) | 상태(`state.db`), 페이지 락(`locks/`), 429 쿨다운(`blocked_until`)을 모두 `MIXDOG_PLUGIN_DATA` 디스크에 공유 |
| 공유 데이터 경로 | `name`이 소문자 ASCII `[a-z0-9-]`이면 MCP 서버와 훅 모두 `~/.mixdog/data/plugins/data/<name>`로 동일 해석 | 플러그인 `name`을 `mixdog-notion`으로 고정 |
| Deferred MCP | 미로드 시 `<available-deferred-tools>`에 1줄만 노출, `load_tool` 시 스키마 로드 | 총 스키마 예산 v1 3도구 `<= 2.5 KB` → v0.2.0 4도구 `<= 3,500 bytes`, 서버 `instructions` 1줄 간결화 |
| 출력 캡 / 오프로드 | `result.rs` 멀티라인 50 KB / 2,000줄 캡, `offload.rs` 50,000 UTF-16 chars 초과 시 디스크 스필(512자 미리보기) | 모든 도구 응답 하드 실링 **45,000 UTF-16 chars** |
| 훅 실행 순서·정책 | `PostToolUse`(`updatedToolOutput`, 최대 10 MiB stdout, fail-open)는 `offload.rs` 이전에 실행. `PreToolUse`는 fail-closed | v1은 `PostToolUse`만 사용, `PreToolUse` 및 `Stop`/`SubagentStop` 훅 제외 |
| 도구 이름 길이 제한 | `mcp__<server>__<tool>` 최대 64자, 서버명 최대 32자 | 서버 키 `doc` → `plugin_mixdog-notion_doc` (24자), 최대 도구명 `mcp__plugin_mixdog-notion_doc__notion_create` (44자) |
| 파일 접근 권한 | `MIXDOG_PLUGIN_DATA` 하위 파일은 워크스페이스 승인 프롬프트 없이 Mixdog `read`/`edit` 가능 | `notion_read(file=true)` 체크아웃 파일을 `MIXDOG_PLUGIN_DATA/checkouts/`에 배치 |

### 2.2 Notion API `2026-12-01` T1~T5 실측 결과 (2026-12-19)

샌드박스 임시 하위 페이지(테스트 후 `in_trash: true` 정리) 기준 실측:

- **T1 (블록 ID 유지 — 통과)**: 부분 치환, 문단 전체 치환, 3문단 컨텍스트 `old_str`, `update_content` 삽입, `insert_content`(`after_content`), `<toggle heading="h2">` 내부 자식 수정 모두 기존 블록 ID 100% 유지.
  - *미검증*: 댓글 유지 여부는 테스트 토큰 권한 부족(`403 restricted_resource`)으로 미확인.
- **T2 (파일 Pre-signed URL & 파일 블록 — 통과 + 주의점 발견)**:
  - 업로드 이미지는 3줄 `<image source="...">\n캡션\n</image>`로 직렬화되며, S3 쿼리 뒤에 안정적 프래그먼트 `#notion_record=block.<block_id>.<space_id>`가 붙음.
  - 쿼리 12개 중 5개(`X-Amz-Credential`, `X-Amz-Date`, `X-Amz-Signature`, `X-Amz-Security-Token`, `x-notion-signing-id`)가 매 GET/PATCH마다 회전.
  - 만료/변조 서명 캡션 수정, `update_content` 2연산 블록 이동(`allow_deleting_content: false`), `notion-file-block://`를 사용한 REST PATCH 모두 블록 ID와 `image.type == "file"` 유지.
  - **발견된 제약 2건**: (1) `notion-file-block://`로 **이동 + 캡션 변경을 1회 `update_content`에 결합**하면 이동은 되지만 캡션 변경이 조용히 무시됨. (2) 닫는 `</image>` 없이 분할 편집 시 HTTP `400 validation_error`.
  - *범위 한계*: `<image>`만 실측. `<file>`·`<pdf>`·`<audio>`·`<video>`에 `#notion_record`가 없는 경우를 위해 경로 해시 fallback 유지.
- **T3 (직렬화 결정성 — 통과)**: S3 쿼리 문자열만 제거(`#notion_record` 보존)하면 연속 GET 및 `PATCH` 응답 vs 직후 `GET` 모두 0-diff 100% 일치. 서버가 `python` 펜스를 `py`로, 밑줄 `_`을 `\_`로 정규화하므로 `PATCH` 응답의 `markdown`을 정규화해 바로 최신 스냅샷으로 저장.
- **T4 (`last_edited_time` & `Date` — 통과)**: `last_edited_time`은 분 단위 버림(`:00.000Z`), `Date`는 초 단위. 같은 분 10.5초 간격 2회 수정 시 `last_edited_time` 불변. 다음 분 `<toggle>` 내부 자식 수정 시 페이지 `last_edited_time` 정상 갱신. → `server_Date >= last_edited_time + 62s` 읽기 캐시 fast-path 유효, 쓰기에는 `last_edited_time` 미사용.
- **T5 (Native `notion-fetch` vs REST v2 일치도 — 통과)**: Native `<content>` 래퍼 제거 후 비교 시 `<image source="...">` 1줄을 제외하고 바이트 단위 100% 동일. 게다가 Native의 `notion-file-block://<block_id>/<file_id>?space_id=<space_id>&name=<name>`과 REST S3 URL이 동일한 4개 식별자(`space_id`, `file_id`, `block_id`, `name`)를 공유.

---

## 3. 시스템 아키텍처 & 역할 분담

### 3.1 Architecture A: REST-first + 순정 커넥터 공존

| 영역 | 담당 | 비고 |
|---|---|---|
| 페이지 본문 읽기·부분 조회·검색·diff·제목 블록 ID 조회 | **`mixdog-notion` MCP (`notion_read`)** | REST `GET /v1/pages/{id}/markdown` + `GET /v1/blocks/{id}/children` + 스냅샷 캐시 |
| 페이지 본문 부분 편집·동시성 머지 | **`mixdog-notion` MCP (`notion_edit`)** | OS 락 + 신선 GET + 3-way 머지 + `PATCH /markdown` |
| 일반 페이지 생성 (본문 포함) | **`mixdog-notion` MCP (`notion_create`)** | 로컬 린트 + `POST /v1/pages` |
| 첨부 파일·HTML 임베드 다운로드(파일당 100 MiB 이하)·교체·삽입(업로드 파일당 20 MiB 이하) | **`mixdog-notion` MCP (`notion_file`)** | 쓰기는 OS 락 + 신선 GET + `rev` 대조 + File Upload API + 블록 PATCH |
| 검색, DB 쿼리/행 생성, 댓글, 이동/삭제, 버전 이력 | **순정 `mcp__notion`** | OAuth 커넥터 유지 (기존 65개 도구 영역) |
| 임베드 블록 삭제, 블록 ID를 보존하는 `<toggle>` 접기, 20 MiB 초과 파일 업로드, REST 미공유(`403`/`404`) 페이지 폴백 | **순정 `mcp__notion`** | 절차는 `skills/mixdog-notion/SKILL.md` |
| 순정 `notion-fetch` 페이지 출력 정리 | **`mixdog-notion` `PostToolUse` 훅** | `<content>` 언래핑 + `source="native"` 스냅샷 저장 + 대형 아웃라인 |
| 토큰 등록·상태 진단·삭제 | **`scripts/auth.py` CLI** | MCP 도구 수 증가 없음, 사이드 `terminal` 숨김 입력 지원 |

### 3.2 플러그인 디렉토리 구조

```text
project/mixdog-notion/
├── SPEC.md                     # 본 확정 명세서
├── plugin.json                 # Mixdog 매니페스트 + inline mcpServers 선언
├── hooks/
│   └── hooks.json              # PostToolUse (notion-fetch$) 선언
├── skills/mixdog-notion/
│   └── SKILL.md                # 파일·임베드 작업, 토글 접기, 순정 폴백, 토큰 관리 절차
├── scripts/
│   ├── auth.py                 # 토큰 관리 CLI (set / status / clear)
│   └── hook_post_fetch.py      # PostToolUse 핸들러
├── server/
│   ├── __init__.py
│   ├── mcp_server.py           # stdio JSON-RPC 2.0 MCP 엔트리포인트
│   ├── auth.py                 # DPAPI 복호화 + 우선순위 로더 + mtime 자동 리로드
│   ├── client.py               # Notion REST 2026-12-01 HTTP 클라이언트 + 429/5xx 제어
│   ├── store.py                # SQLite WAL 스냅샷/체크아웃/영수증/메타 저장소 + 지연 GC
│   ├── locks.py                # Windows 파일 락 (locks/<page_id>.lock)
│   ├── handles.py              # URL 정규화 + REST/Native 통합 파일 핸들 치환/복원
│   ├── parser.py               # NFM v2 블록 파서 + 아웃라인/섹션/줄 슬라이서
│   ├── lint.py                 # 로컬 NFM v2 + 파일 핸들 + 삭제 안전 린터
│   ├── merge.py                # 블록 단위 3-way 머지 엔진
│   ├── compiler.py             # R -> M 최소 고유 content_updates / insert_content 컴파일러
│   └── tools.py                # notion_read / notion_edit / notion_create / notion_file 오케스트레이션
└── tests/
    ├── test_handles.py
    ├── test_parser.py
    ├── test_merge_compiler.py
    ├── test_store_locks.py
    ├── test_auth_dpapi.py
    ├── test_hook_post_fetch.py
    └── test_live_e2e.py        # 선택적 실 Notion 샌드박스 통합 테스트
```

---

## 4. 인증 & 토큰 관리 (`scripts/auth.py` + `server/auth.py`)

### 4.1 보안 불변 규칙

- 토큰 원문은 **채팅, MCP 도구 인자, 오류 메시지, 로그, SQLite, 임시 파일** 어디에도 기록·출력하지 않는다.
- `scripts/auth.py`만 사용자와 직접 상호작용해 토큰을 입력받으며, 입력 시 반드시 **no-echo**(`getpass.getpass`)를 사용한다.
- 채팅에서 사용자가 토큰 등록·교체를 요청하면 에이전트는 Mixdog 사이드 `terminal`로 `python <plugin_root>/scripts/auth.py set`을 실행하고 사용자가 직접 `View` 창에 붙여넣게 안내한다.

### 4.2 토큰 로딩 우선순위 및 자동 리로드

플러그인 데이터 디렉토리(`<plugin_data_dir>`) 해석 규칙 (`scripts/auth.py`를 일반 터미널에서 직접 실행해 `MIXDOG_PLUGIN_DATA`가 비어 있을 때도 MCP 서버·훅과 동일한 경로를 쓰기 위함):
1. `MIXDOG_PLUGIN_DATA` 환경변수
2. `<MIXDOG_DATA_DIR 또는 <MIXDOG_HOME 또는 ~/.mixdog>/data>/plugins/data/mixdog-notion`

토큰 로딩 우선순위:
1. `NOTION_TOKEN_FILE` 환경변수가 가리키는 파일 (명시 오버라이드)
2. `<plugin_data_dir>/token.dpapi` (플러그인 기본 저장소)
3. `NOTION_TOKEN` 환경변수 값 (최후 fallback)

- **지원 파일 포맷**:
  - Windows DPAPI 16진수 문자열 (PowerShell `ConvertFrom-SecureString`과 100% 동일한 `CryptProtectData` UTF-16LE hex 포맷). 순수 Python `ctypes`(`crypt32.dll` `CryptProtectData` / `CryptUnprotectData` + `kernel32.dll` `LocalFree`)로 복호화해 PowerShell 기동 오버헤드 제거.
  - 평문 파일(`ntn_` 또는 `secret_`로 시작하는 단일 행)도 읽기 시 허용(단, `auth.py set`은 Windows에서 항상 DPAPI 암호화로만 저장).
- **무재시작 리로드**: 프로세스 내 토큰 캐시에 `(source_path, mtime_ns)`를 보관한다. 호출 시 파일 `mtime_ns`가 바뀌었거나 API가 `401`을 반환하면 디스크에서 1회 재로딩 후 재시도한다. 토큰 교체 후 **Mixdog 재시작이 필요 없다.**

### 4.3 `scripts/auth.py` CLI 인터페이스

| 명령 | 동작 | 출력 (시크릿 없음) |
|---|---|---|
| `python scripts/auth.py set` | 숨김 프롬프트로 토큰 입력 → 공백 제거 및 기본 접두사(`ntn_` / `secret_`) 경고 검사 → `GET /v1/users/me`로 즉시 유효성 검증 → 임시파일 + `os.replace`로 `<plugin_data_dir>/token.dpapi` 저장 | 저장 경로, 검증 결과, 토큰 유형(`bot` Internal Integration vs `person` PAT), 이름/워크스페이스명 |
| `python scripts/auth.py status` | 우선순위대로 활성 토큰 탐색 → `GET /v1/users/me` 검증 | 활성 출처(`plugin-store` / `NOTION_TOKEN_FILE` / `NOTION_TOKEN`), 경로, 유효 여부, 유형(`bot` / `person`), 이름 |
| `python scripts/auth.py clear` | `<plugin_data_dir>/token.dpapi`만 삭제 (외부 환경변수 파일은 건드리지 않음) | 삭제 완료 여부 + 남아 있는 fallback 환경변수 존재 시 안내 |

### 4.4 인증/권한 오류 진단 포맷

MCP 도구 실행 중 토큰 오류 발생 시, 장황한 설명 대신 **실행 가능한 1줄 진단**을 돌려준다.

- 토큰 없음/만료(`401`): `AUTH_ERROR: Notion API token missing or invalid (source=<source>). Run 'python <plugin_root>/scripts/auth.py set' in terminal.`
- 페이지 미공유(`404` on bot token): `NOT_FOUND_OR_UNSHARED: Page <id> not accessible by bot "<bot_name>". Share the page with the integration, switch to a Notion PAT via auth.py set, or read via mcp__notion__notion-fetch.`

---

## 5. 저장소, 동시성 락 & 크로스 프로세스 제어

모든 공유 상태는 `${MIXDOG_PLUGIN_DATA}`(`~/.mixdog/data/plugins/data/mixdog-notion/`) 하위에 둔다.

```text
${MIXDOG_PLUGIN_DATA}/
├── token.dpapi                 # DPAPI 암호화 토큰 (선택)
├── state.db                    # SQLite WAL 공유 상태 DB
├── locks/
│   └── <page_id_32hex>.lock    # 페이지별 OS 배타 락 파일
├── checkouts/
│   └── <checkout_id>.md        # notion_read(file=true) 체크아웃 파일
└── downloads/
    └── <page_id>/<rev>/        # notion_file(action="download") 기본 저장 위치
```

### 5.1 SQLite 스키마 (`state.db`)

연결 옵션: `PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000; PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON;`

- `meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)`
  - `schema_version`: `"1"`
  - `blocked_until`: epoch float (429 수신 시 전 프로세스 공유 쿨다운 시각)
  - `last_gc_at`: 마지막 지연 GC 시각
- `pages(page_id TEXT PRIMARY KEY, title TEXT, url TEXT, last_edited_time TEXT, server_date TEXT, rest_access TEXT, latest_rev TEXT, updated_at REAL)`
  - `page_id`: 하이픈 제거 소문자 32-hex 정규화 ID
  - `rest_access`: `'unknown' | 'read' | 'write' | 'denied'`
- `snapshots(page_id TEXT NOT NULL, rev TEXT NOT NULL, source TEXT NOT NULL, canonical_md TEXT NOT NULL, handles_json TEXT NOT NULL, outline_json TEXT NOT NULL, unknown_ids_json TEXT NOT NULL, truncated INTEGER NOT NULL, has_transcript INTEGER NOT NULL, char_len INTEGER NOT NULL, created_at REAL NOT NULL, PRIMARY KEY (page_id, rev))`
  - 복합 키 `(page_id, rev)`로 동일 내용의 다른 페이지 간 충돌 방지.
  - `source`: `'rest' | 'native'` (동일 `(page_id, rev)`에 대해 `'rest'` 저장 시 기존 `'native'` 행을 업그레이드하되, 나중의 `'native'` 저장이 기존 `'rest'` 행의 신선한 S3 `handles_json`을 덮어쓰지 않음)
  - `handles_json`: `{handle -> {"raw_url": "...", "block_id": "...", "file_id": "...", "space_id": "...", "name": "..."}}`
  - `has_transcript`: `1`이면 `<meeting-notes-section-transcript>` 포함(쓰기 base 불가)
- `checkouts(checkout_id TEXT PRIMARY KEY, page_id TEXT NOT NULL, base_rev TEXT NOT NULL, file_path TEXT NOT NULL, created_at REAL NOT NULL, pushed_at REAL)`
- `receipts(receipt_id TEXT PRIMARY KEY, page_id TEXT NOT NULL, base_rev TEXT NOT NULL, after_rev TEXT NOT NULL, ops_summary_json TEXT NOT NULL, auto_merged_json TEXT NOT NULL, created_at REAL NOT NULL)`

### 5.2 지연 GC (Lazy Garbage Collection)

- 별도 종료 훅(`Stop`/`SubagentStop`)이나 상주 데몬 없이, MCP 요청 또는 훅 진입 시 `now - last_gc_at > 3600`이면 1회 실행(상한 50ms).
- 규칙:
  - 페이지당 최신 **5개** 스냅샷과 **7일 이내** 스냅샷은 유지.
  - `pushed_at IS NULL`인 미푸시 `checkouts` 파일과 그 `base_rev` 스냅샷은 **절대 삭제하지 않음**.
  - 7일 경과 + 푸시 완료된 `checkouts` 파일과 30일 경과 `receipts` 정리.
  - 7일 경과한 `downloads/` 하위 파일 정리(v0.2.0). 사용자가 `dest`로 지정한 폴더는 GC 대상이 아님.

### 5.3 크로스 프로세스 페이지 락 & 429 제어

- **페이지 락 (`locks/<page_id>.lock`)**:
  - `notion_edit`의 전체 쓰기 트랜잭션(신선 `R` GET → 머지 → PATCH → 스냅샷 저장)과 `notion_file`의 `replace`/`insert` 트랜잭션(신선 GET → `rev` 대조 → 업로드 → `rev` 재대조 → 블록 쓰기 → 스냅샷 저장)을 보호.
  - Windows `msvcrt.locking(fd, LK_NBLCK, 1)`(또는 Win32 `LockFileEx`) 폴링(50~200ms 지터), **30초 타임아웃** 초과 시 `LOCK_TIMEOUT` 반환.
- **429 / 5xx 제어 (`server/client.py`)**:
  - 매 요청 전 `meta.blocked_until` 확인; 아직 미래이고 남은 시간이 `<= 15s`이면 대기 후 진행, `> 15s`이면 즉시 `RATE_LIMITED(retry_after=...)` 반환. 단, `notion_file` 롤백은 Notion의 60초 쿨다운을 넘길 수 있게 최대 65초까지 대기한다.
  - `429` 응답 시 `Retry-After` 헤더(기본 2s, 지수 백오프)로 `meta.blocked_until`을 갱신(`max(existing, now + wait)`).
  - `GET` / `POST` 미전송 오류는 최대 2회 재시도. **`PATCH` 전송 후 소켓 타임아웃/연결 끊김 시에는 맹목적 재전송 금지** — 신선 GET으로 반영 여부를 확인해 중복 적용을 방지한다.

---

## 6. URL 정규화, 파일 핸들 & NFM v2 파서

### 6.1 통합 파일 핸들 (`server/handles.py`, T2·T3·T5 반영)

1. **대상 URL 판별**:
   - **REST Pre-signed URL**: `urllib.parse.urlsplit(url)`의 `query`에 `X-Amz-Signature`, `X-Amz-Credential`, 또는 (`Expires` & `Signature`)가 포함된 `https://` URL.
   - **Native 파일 블록 URL**: `notion-file-block://<block_id>/<file_id>?space_id=<space_id>&name=<name>`.
   - **비대상(원문 보존)**: Notion 페이지/DB/사용자/날짜 멘션 URL 및 일반 외부 HTTP(S) URL은 절대 치환하지 않는다.

2. **동일 핸들 키잉 규칙 (REST ↔ Native 완전 일치)**:
   - REST Pre-signed URL에서:
     - `fragment`가 `notion_record=block.<block_id>.<space_id>` 형태이고 `path`가 `/<space_id>/<file_id>/<filename>` 형태이면:
       `key = sha256(f"{space_id}/{file_id}/{block_id}".encode()).hexdigest()[:8]`
       `basename = sanitize_name(unquote(filename))[:40]`
     - 그 외 (`#notion_record`가 없는 기타 파일 타입 fallback):
       `key = sha256(path.encode()).hexdigest()[:8]`
       `basename = sanitize_name(unquote(path.rsplit('/', 1)[-1]))[:40]`
   - Native `notion-file-block://<block_id>/<file_id>?space_id=<space_id>&name=<name>`에서:
     - **완전히 동일한 공식** `key = sha256(f"{space_id}/{file_id}/{block_id}".encode()).hexdigest()[:8]`
     - `basename = sanitize_name(name)[:40]`
   - **핸들 문자열**: `⟨file:<key>:<basename>⟩`
   - **원문 복원 맵 (`handles_json`)**: 스냅샷 저장 시 `handle -> raw_url`을 함께 기록하되, **`PATCH` 전송 시에는 항상 최신 원격 `R`의 `handles_json`에서 신선한 S3 URL(`#notion_record` 포함)을 꺼내 복원**한다.

3. **`rev` 해시 계산**:
   - 개행을 `\n`으로 통일하고 파일 URL을 통합 핸들로 치환한 `canonical_md`에 대해:
     `rev = sha256(canonical_md.encode("utf-8")).hexdigest()[:12]`
   - T3·T5 실측에 따라 동일 페이지 상태에서는 연속 REST GET, `PATCH` 응답, Native `notion-fetch` 모두 동일한 `rev`를 생성한다.

### 6.2 NFM v2 블록 파서 (`server/parser.py`)

마크다운을 **최상위 블록 배열**과 **섹션 트리**로 파싱한다.

- **인식 블록 유형**:
  - `heading`: `#`, `##`, `###` (섹션 경계 생성, ID `s1`, `s1.1`, `s2` 부여)
  - `toggle`: `<toggle ...>...</toggle>` (속성 `heading="h2"`, `color="..."` 등 임의 속성 허용, 중첩 깊이 추적)
  - `callout`: `<callout ...>...</callout>`
  - `media_atomic`: `<image ...>...</image>`, `<file ...>...</file>`, `<pdf ...>...</pdf>`, `<audio ...>...</audio>`, `<video ...>...</video>`, `<embed ...>...</embed>`(v0.2.0에서 `MEDIA_TAGS`에 추가) — **반드시 시작~종료 태그 전체를 단일 원자 블록으로 묶음** (T2c `400` 방지)
  - `transcript`: `<meeting-notes-section-transcript>...</meeting-notes-section-transcript>` (읽기 전용 마킹)
  - `code`: ` ```...``` ` 펜스 블록
  - `table`: `<table>...</table>` 또는 연속 GFM 파이프 테이블
  - `list`: 연속 글머리/번호/체크리스트 그룹
  - `paragraph`: 일반 문단 및 기타 단일 블록
- **블록 메타데이터**: `block_idx`, `section_id`, `kind`, `start_line`, `end_line` (1-based inclusive), `est_tokens` (`ceil(utf16_len / 3.5)` 근사), `file_handles: list[str]`.
- **아웃라인 제한**: 최대 120개 섹션/블록 요약(초과 시 깊은 하위 항목 접기 + 총 개수 표시). `unknown_block_ids`가 있으면 아웃라인 말미에 `u1..uN` 인덱스로 나열해 지연 조회(`at="u1"`)를 지원한다.

---

## 7. MCP 도구 상세 명세 (4도구, 총 스키마 `<= 3,500 bytes`)

### 7.1 공통 규약

- **하드 출력 실링**: 모든 도구 응답은 **45,000 UTF-16 code units** 이하로 강제한다. 초과 시 안전한 경계(블록/줄 단위)에서 자르고 이어 읽기 `cursor` 또는 섹션 `at` 가이드를 붙인다.
- **`page` 식별자 해석**:
  - 32-hex / UUID / Notion URL(`https://www.notion.so/...`, `https://app.notion.com/p/...`)에서 마지막 32-hex 페이지 ID 추출.
  - `title:<텍스트>` 입력 시 `pages` 캐시에서 부분/정확 일치 검색(단일 일치 시 사용, 복수 일치 시 후보 ID 목록 반환, 미일치 시 `mcp__notion__notion-search` 안내).
- **응답 포맷**: JSON 이스케이프 없이 사람이/모델이 바로 읽는 컴팩트 텍스트 헤더 + 본문.
  ```text
  page: a1b2c3d4e5f640008000000000000001 | title: 설계 문서 | rev: a1b2c3d4e5f6 | lines: 1-84/84 | edited: 2026-12-19T16:48:00.000Z
  ---
  <본문 또는 아웃라인>
  ```

### 7.2 `notion_read`

```json
{
  "name": "notion_read",
  "description": "Read a Notion page (or list of pages) as clean Markdown: inline for small pages, outline+preview for large pages, or targeted section/find/since/checkout/headings.",
  "inputSchema": {
    "type": "object",
    "required": ["page"],
    "properties": {
      "page": { "oneOf": [{ "type": "string" }, { "type": "array", "items": { "type": "string" } }] },
      "rev": { "type": "string", "description": "Pin read to cached snapshot rev (no network)." },
      "at": { "type": "string", "description": "Section id (s2), heading text, line range (40-120), or unknown block (u1)." },
      "find": { "type": "string", "description": "Search text/regex inside page; returns matching lines with context." },
      "since": { "type": "string", "description": "Previous rev; returns block-level diff up to current state." },
      "full": { "type": "boolean", "description": "Return full body in paginated chunks (use cursor for next chunk)." },
      "cursor": { "type": "string", "description": "Pagination token from a previous full/truncated read." },
      "lines": { "type": "boolean", "description": "Prefix each line with 1-based N<TAB>." },
      "file": { "type": "boolean", "description": "Write editable checkout file under plugin data and return its path." },
      "headings": { "type": "boolean", "description": "List heading block IDs as TSV (32hex, heading_type, plain_text)." }
    }
  }
}
```

- **캐시 및 신선도 동작 (T4 반영)**:
  - `rev`가 지정된 경우: `snapshots` 테이블에서 해당 `rev`(`source="rest"` 또는 `source="native"`)를 네트워크 호출 없이 조회. (REST `403`/`404` 페이지를 순정 `notion-fetch`로 읽은 뒤에도 루프 없이 부분 슬라이스 조회 가능.)
  - `rev` 미지정 + 최신 캐시 존재: `GET /v1/pages/{id}`로 메타데이터 조회 → `now_Date >= parse(last_edited_time) + 62s` **AND** 캐시 저장 시점의 `cached_server_date >= parse(last_edited_time) + 62s`(편집 분이 이미 닫힌 뒤에 받은 스냅샷) **AND** `last_edited_time == cached.last_edited_time`이면 캐시 히트. 그 외에는 `GET /v1/pages/{id}/markdown?markdown_version=v2` 호출 후 정규화·저장.
- **인라인 vs 아웃라인 임계치**:
  - `at`/`find`/`since`/`full`/`file`/`headings`이 없는 기본 호출:
    - `char_len <= 24,000` (약 6,500~7,500 토큰): 정규화 본문 전체 인라인 반환.
    - `char_len > 24,000`: **블록 아웃라인**(섹션 ID, 제목, 줄 범위, 추정 토큰, `u1..uN`) + 첫 ~2,000자 도입부 반환.
- **`at="uN"` 지연 확장**: 해당 `unknown_block_ids[N-1]`에 대해 `GET /v1/pages/{block_id}/markdown?markdown_version=v2` 호출(`404` 시 접근 불가 안내).
- **배치 읽기 (`page`가 배열)**: 최대 5개 페이지; 45,000 UTF-16 chars 예산을 페이지별로 균등 배분(초과 페이지는 자동 아웃라인 모드).
- **체크아웃 (`file: true`)**:
  - `MIXDOG_PLUGIN_DATA/checkouts/<checkout_id>.md`에 파일 생성.
  - 파일 상단에 1줄 주석 헤더 `<!-- mixdog-notion checkout_id=<id> page=<page_id> base_rev=<rev> -->` + `canonical_md` 기록.
  - `checkouts` 테이블에 등록 후 경로와 `base_rev` 반환. 에이전트는 Mixdog 기본 `read`/`edit`로 대량 편집 뒤 `notion_edit(page, file=path)`로 푸시.
- **제목 블록 ID 조회 (`headings: true`)**:
  - 단일 페이지 단독 호출 전용(`at`·`find`·`since`·`full`·`cursor`·`file`·`rev`·`lines: true` 및 `page` 배열과 조합 시 `INVALID_ARGS`).
  - `GET /v1/blocks/{id}/children?page_size=100`(`has_more`/`next_cursor` 페이지네이션 포함)을 문서 순서대로 재귀 순회하며 `heading_*`(`heading_1`~`heading_4`) 블록을 수집한다. `has_children`이 참이고 유형이 `child_page`·`child_database`가 아닌 블록(토글·토글 제목 등)으로 재귀하며, 정규화 ID `visited` 집합으로 중복·순환을 방지한다. 루트 페이지 404는 `NOT_FOUND_OR_UNSHARED`로 매핑한다.
  - 출력: `page: <page_id> | title: <cached_title or -> | mode: headings | count: <N>\n---\n` 아래 `<block_id_32hex>\t<heading_type>\t<plain_text>`(하이픈 없는 소문자 32-hex, 텍스트 내 `\r`/`\n`/`\t`는 공백으로 축약; 0건이면 `(no headings)`). 전체 응답은 45,000 UTF-16 chars 이하로 제한되며, 블록 링크는 `https://app.notion.com/p/<PAGEID>#<BLOCKID>`로 조합한다.

### 7.3 `notion_edit`

```json
{
  "name": "notion_edit",
  "description": "Edit a Notion page with optimistic concurrency, block-level 3-way auto-merge, local lint, and minimal server-compiled PATCH.",
  "inputSchema": {
    "type": "object",
    "required": ["page"],
    "properties": {
      "page": { "type": "string" },
      "rev": { "type": "string", "description": "Base snapshot rev (required with ops; auto-read from checkout header with file)." },
      "ops": {
        "type": "array",
        "items": {
          "type": "object",
          "properties": {
            "find": { "type": "string" },
            "from": { "type": "string" },
            "to": { "type": "string" },
            "at": { "type": "string" },
            "after": { "type": "string" },
            "before": { "type": "string" },
            "lines": { "type": "array", "items": { "type": "integer" }, "minItems": 2, "maxItems": 2 },
            "text": { "type": "string" },
            "append": { "type": "string" },
            "prepend": { "type": "string" },
            "delete": { "type": "boolean" },
            "all": { "type": "boolean" }
          }
        }
      },
      "file": { "type": "string", "description": "Edited checkout file path from notion_read(file=true)." },
      "title": { "type": "string", "description": "Optional new page title." },
      "allow_delete": { "type": "boolean", "description": "Allow deleting child pages/databases or >30% content." },
      "preview": { "type": "boolean", "description": "Dry-run merge, lint, and diff without writing to Notion." }
    }
  }
}
```

#### `ops` 해석 규칙
- `ops`와 `file`은 배타적(하나만 지정; 단 `title` 단독 변경은 허용).
- 지원하는 op 형태 5종:
  1. `{find, text, at?, all?}`: 문자열 치환 (`all` 미지정 시 범위 내 정확히 1건 일치 필수).
  2. `{from, to, text, at?}`: `from` 시작점~`to` 종료점 포함 구간 치환 (구분자 문법 없이 2필드 분리해 본문 `…`/`...` 충돌 방지).
  3. `{at, text | append | prepend | delete}`: 섹션/블록 대상 전체 교체·끝 추가·앞 추가·삭제.
  4. `{after | before, text, at?}`: 앵커 직후/직전 블록 삽입.
  5. `{lines: [start, end], text}`: 1-based inclusive 줄 범위 교체 (`text: ""`는 삭제).
- **동일 base & 비겹침 규칙**: 한 호출 안의 모든 `ops`는 **동일한 `base` 스냅샷의 오프셋**으로 동시에 해석한다. 두 op의 대상 오프셋/블록이 겹치면 즉시 `OVERLAPPING_OPS`로 거절한다.

#### 쓰기 실행 파이프라인 (8단계)

1. **락 획득**: `locks/<page_id>.lock` 배타 락 획득 (30초 타임아웃; `preview: true`일 때는 락 생략).
2. **`base` 로드**: `snapshots`에서 `rev` 조회 (`source="rest"` 및 `source="native"` 모두 base로 허용).
   - `base.has_transcript == 1`이거나 op이 `<meeting-notes-section-transcript>` 영역을 건드리면 즉시 거절(`TRANSCRIPT_READONLY`).
   - `file` 입력 시 상단 헤더에서 `checkout_id`·`page_id`·`base_rev` 검증 후 본문 추출.
3. **로컬 적용 (`base → L`) & 선행 린트 (`server/lint.py`)**:
   - `ops` 적용(또는 `file` 본문 사용)으로 `L` 생성.
   - **린트 & 안전 가드**:
     - 미닫힌 태그(`<toggle>`, `<callout>`, `<image>`, `<file>`, `<embed>` 등 `MEDIA_TAGS`, 코드펜스) 차단.
     - 파일 핸들 규칙: 동일 파일 핸들 **중복 배치 차단**; 핸들 문자열 손상 차단; `<image>...</image>` 등 미디어 블록 부분 분할 차단.
     - 삭제 가드: `allow_delete=false`일 때 `<page>`/`<database>` 자식 링크 삭제 또는 전체 길이 30% 초과 삭제 시 차단(`DELETE_GUARD`).
     - 알 수 없는 핸들(`base`에도 없고 유효 URL도 아닌 `⟨file:...⟩`) 차단.
4. **신선 원격 `R` 조회**:
   - **항상** `GET /v1/pages/{id}/markdown?markdown_version=v2` 실행(`last_edited_time`만으로 스킵 금지, `source="native"`를 `R`로 사용 금지).
   - `R` 정규화 → `rev_R` 및 `handles_R` 확보.
5. **블록 단위 3-way 머지 (`server/merge.py`: `base`, `L`, `R → M`)**:
   - `rev_R == rev_base`: fast-forward (`M = L`).
   - `rev_R != rev_base`: 최상위 블록 리스트 기준 `SequenceMatcher`로 `(base → L)` 변경 영역과 `(base → R)` 변경 영역을 계산.
     - **비겹침**: 양쪽 변경을 합쳐 `M` 생성 + `auto_merged`에 원격이 바꾼 섹션/블록 요약 기록.
     - **겹침/충돌**: 네트워크 쓰기 중단. `R`을 최신 스냅샷으로 저장하고 `CONFLICT`와 함께 충돌 블록의 `R` 원문, 내 변경 요약, 새 `rev_R` 반환.
   - `preview: true`이면 여기서 린트·머지 결과·변경 diff만 반환하고 종료.
6. **PATCH 컴파일 (`server/compiler.py`: `R → M`)**:
   - 블록 diff로부터 최소 고유 `content_updates` 목록 생성 (최대 100개; 초과 시 `TOO_MANY_UPDATES`와 분할 가이드 반환 — `replace_content` 자동 폴백 금지).
   - **고유성 컨텍스트 (T1 반영)**: `old_str`이 `R` 내에서 유일하지 않으면 인접 문단/헤딩을 컨텍스트로 확장해 유일성 확보(T1에서 이웃 블록 ID 보존 확인됨). 단, **파일 핸들(S3 URL)이 포함된 줄은 컨텍스트 앵커에서 제외**.
   - **핸들 복원**: 모든 `⟨file:...⟩`를 최신 `handles_R`의 신선한 S3 URL(`#notion_record` 포함)로 치환.
   - **파일 이동 + 캡션 분리 규칙 (T2d 반영)**:
     - 동일 파일 핸들이 `R → M`에서 위치 이동과 캡션 변경을 동시에 겪은 경우, 단일 PATCH에 합치지 않고 **2단계 순차 PATCH**(1차: 기존 캡션 유지한 채 이동 → 응답 `R'` 기준 2차: 캡션 수정)로 자동 분할 실행한다.
   - 순수 삽입만 존재하고 기존 블록 수정이 없는 경우 `insert_content`(`start`/`end`/`before_content`/`after_content`) 사용 가능.
7. **동기 PATCH 전송 & 1회 레이스 복구**:
   - `PATCH /v1/pages/{id}/markdown` (`allow_async` 미전송 → 동기 응답 보장, `allow_deleting_content: allow_delete`).
   - `warnings`가 비어 있지 않거나 `old_str` 미매칭(400/409, GET→PATCH 사이 초단위 레이스) 발생 시:
     - 신선한 `R2`를 다시 GET해 **최대 1회만 3-way 재머지 → 재컴파일 → 재전송**.
     - 2차에도 충돌·경고 시 즉시 중단하고 최신 `rev`와 원인 보고.
   - `title` 지정 시 `PATCH /v1/pages/{id}`로 `title` 프로퍼티 업데이트.
8. **스냅샷·영수증 갱신 & 락 해제**:
   - 성공한 `PATCH` 응답의 `markdown`을 정규화해 **후속 GET 없이 바로 `snapshots`와 `pages.latest_rev`에 저장**(T3 검증 완료).
   - `receipts` 기록, `file` 푸시였다면 `checkouts.pushed_at` 갱신.
   - `finally`에서 락 해제 후 간결한 결과 반환(`rev`, 적용 op 수, `auto_merged` 목록, `warnings`, `receipt_id`).

### 7.4 `notion_create`

```json
{
  "name": "notion_create",
  "description": "Create a new Notion child page under a parent page with linted Markdown.",
  "inputSchema": {
    "type": "object",
    "required": ["parent", "title"],
    "properties": {
      "parent": { "type": "string", "description": "Parent page ID or URL." },
      "title": { "type": "string" },
      "markdown": { "type": "string" },
      "file": { "type": "string", "description": "Local Markdown file path to upload as body." }
    }
  }
}
```

- `markdown`과 `file`은 최대 하나 지정(둘 다 생략 시 빈 페이지 생성).
- 생성 전 로컬 NFM v2 린트 검사(미닫힌 태그·잘못된 `<image>` 구문 등 선차단).
- `parent`가 데이터베이스/데이터소스인 경우(또는 API가 DB parent 오류 반환 시) `DB_PARENT_USE_NATIVE`와 함께 `mcp__notion__notion-create-pages` 사용 안내 반환.
- 성공 시 `POST /v1/pages` 응답 또는 직후 `GET /markdown`으로 초기 스냅샷을 `state.db`에 저장하고 `page_id`, `url`, `rev` 반환.

### 7.5 `notion_file` (v0.2.0)

페이지에 첨부된 파일과 HTML 임베드 블록을 내려받고, 제자리에서 교체하고, 새로 삽입한다. 파일 바이트는 로컬 디스크와 Notion 사이에서만 오가며 도구 응답에는 싣지 않는다.

```json
{
  "name": "notion_file",
  "inputSchema": {
    "type": "object",
    "required": ["page", "action"],
    "properties": {
      "page": { "type": "string" },
      "action": { "type": "string", "enum": ["download", "replace", "insert"] },
      "targets": { "type": "array", "items": { "type": "string" } },
      "dest": { "type": "string" },
      "rev": { "type": "string" },
      "files": {
        "type": "array",
        "items": {
          "type": "object",
          "required": ["path"],
          "properties": {
            "path": { "type": "string" },
            "target": { "type": "string" },
            "type": { "type": "string" },
            "after": { "type": "string" },
            "name": { "type": "string" }
          }
        }
      },
      "preview": { "type": "boolean" }
    }
  }
}
```

위 JSON은 인자 구조만 보인다. 설명문을 포함한 실제 스키마는 `server/`의 `tools/list` 응답이 기준이다. `page`는 7.1의 식별자 규칙(ID, URL, `title:<텍스트>`)을 따른다.

| `action` | 필수 | 선택 |
|---|---|---|
| `download` | `page` | `targets`, `dest` |
| `replace` | `page`, `rev`, `files[{target, path}]` | `files[].name`, `preview` |
| `insert` | `page`, `rev`, `files[{path}]` | `files[].type`, `files[].after`, `files[].name`, `preview` |

#### `download`

- `targets`는 핸들(`⟨file:...⟩`), 8-hex 키, 블록 ID, 파일명을 받는다. 생략하면 페이지의 모든 첨부를 받는다.
- 캐시된 URL은 만료됐을 수 있으므로 쓰지 않고, 항상 새 pre-signed URL을 조회한다.
- 응답 본문을 디스크로 바로 스트리밍하며, S3 요청에는 Notion 인증 헤더를 보내지 않는다.
- 저장 위치는 `dest`, 생략 시 `${MIXDOG_PLUGIN_DATA}/downloads/<page_id>/<rev>/`(7일 경과 후 지연 GC, 5.2절). 파일당 `<= 100 MiB`.
- **로컬 파일 보호**: 저장할 경로에 이미 파일이 있을 때 바이트가 같으면 성공으로 처리하고(멱등), 다르면 덮어쓰지 않고 `FILE_EXISTS`로 거절한다.
- **파일 내용은 출력하지 않는다.** `rev`와 TSV `<handle>\t<block_id_32hex>\t<bytes>\t<abs_path>`만 반환한다. 목록이 45,000 UTF-16 chars를 넘으면 자르고 `[truncated: ...]` 표시를 붙인다.
- 페이지 Markdown이 잘린 상태(`truncated: true`)에서 전체를 받으면, 누락된 블록은 블록 ID를 `targets`로 직접 지정하라는 안내를 붙인다.
- 일부만 받고 실패하면 오류에 이미 저장한 경로를 나열한다.

#### `replace` / `insert` 공통 쓰기 절차

1. `PageLock`을 잡고 신선한 `GET /markdown`으로 현재 `rev`를 구한다.
2. 요청한 `rev`와 다르면 업로드·쓰기 전에 중단하고 `STALE_REV`와 diff, 현재 `rev`를 반환한다. `notion_edit`과 달리 자동 머지하지 않는다.
3. 미디어 형식과 블록 유형의 호환성을 검사하고, `insert`는 `after` 위치도 검사한다. `preview: true`이면 이 검사까지 마친 뒤 업로드·쓰기 없이 예정된 변경만 반환한다.
4. **모든 파일을 먼저 업로드**한다. 업로드가 하나라도 실패하면 페이지 블록은 바뀌지 않는다.
5. 업로드가 모두 끝나면 첫 블록 쓰기 직전에 **`rev`를 다시 대조**한다. 업로드 중에 페이지가 바뀌었으면 블록을 쓰지 않고 `STALE_REV`로 중단한다.
6. 블록을 쓴다(아래 동작별 규칙).
7. 스냅샷을 갱신하고 새 `rev`와 영수증을 반환한다.

공통 규칙:

- **업로드 MIME**: 내장 확장자 표로 정하고, 표에 없는 확장자는 `application/octet-stream`으로 보낸다. Windows 레지스트리를 참조하는 `mimetypes`는 쓰지 않는다.
- **롤백과 429**: 롤백 요청은 Notion의 60초 쿨다운이 끝날 때까지 최대 65초 대기한다(일반 요청은 15초, 5.3절).
- **불확실한 쓰기**: Notion은 느린 요청을 최대 60초 뒤에 반영할 수 있다. 쓰기가 시간 초과나 `5xx`로 끝나면(`WriteUncertainError`) 페이지를 다시 읽어 반영이 확인된 경우에만 적용된 것으로 본다. 새 파일이 아직 보이지 않아도 "변경 없음"으로 보고하지 않고 `PATCH_UNCERTAIN` 또는 `PARTIAL_REPLACE_FAILED`/`PARTIAL_INSERT_FAILED`를 반환한다.

#### `replace`

- 대상 블록을 제자리에서 갱신해 **블록 ID·유형·기존 캡션을 유지**한다. 지원 유형: `embed`(`.html`/`.htm` 대화형 HTML 블록 포함), `file`, `image`, `pdf`, `audio`, `video`.
- 여러 블록을 한 호출로 교체할 수 있다(예: 서로 연결된 맵·모듈 HTML 블록). PATCH 전에 원본 파일을 백업하고, 중간 블록이 실패하면 이미 바꾼 블록을 원본으로 되돌린다.
  - `PARTIAL_REPLACE_ROLLED_BACK`: 롤백 성공. 페이지에는 원래 파일이 남는다.
  - `PARTIAL_REPLACE_FAILED`: 롤백을 완료하지 못했거나 실패한 쓰기의 반영 여부가 불확실함. 일부 블록이 바뀐 채 남아 있을 수 있어 페이지 확인이 필요하다.

#### `insert`

- `type` 생략 시 확장자로 정한다: `.html`/`.htm` → `embed`, 이미지(`.avif`·`.ico`·`.apng` 등 포함) → `image`, `.pdf` → `pdf`, 오디오(`.opus`·`.oga`·`.weba`·`.mid`·`.wma`·`.flac` 등 포함) → `audio`, 비디오(`.m4v`·`.wmv`·`.mkv` 등 포함) → `video`, 그 외 → `file`.
- `after`: `"end"`(기본), `"start"`, 또는 **페이지의 직속 자식 블록 ID**. `PATCH /v1/blocks/{page_id}/children`이 중첩 블록 ID를 거부하므로, 토글 안의 제목 같은 블록은 업로드 전에(`preview` 포함) 거절한다.
- 여러 번의 API 호출로 나뉜 삽입이 중간에 실패하면 이미 만든 블록을 휴지통으로 보내 되돌린다(`PARTIAL_INSERT_ROLLED_BACK`). 되돌리지 못했거나 실패한 쓰기의 반영 여부가 불확실하면 `PARTIAL_INSERT_FAILED`를 반환한다.

#### Notion REST `2026-12-01` 계약

| 단계 | 요청 | 핵심 |
|---|---|---|
| 업로드 생성 | `POST /v1/file_uploads` | single-part, 파일당 `<= 20 MiB` |
| 업로드 전송 | `POST /v1/file_uploads/{id}/send` | `multipart/form-data`, 완료 시 `status: "uploaded"` |
| 교체 | `PATCH /v1/blocks/{block_id}` | `{"<type>": {"file_upload": {"id": "<id>"}}}` (`file`은 `name` 포함; 내부 `type` 키 금지, `caption` 생략 시 기존 값 유지) |
| 삽입 | `PATCH /v1/blocks/{page_id}/children` | `position`: `{"type": "start"}`, `{"type": "end"}`, `{"type": "after_block", "after_block": {"id": "<block_id>"}}` (`start`/`after_block` 응답에는 삽입 블록 뒤에 기존 후속 형제 블록이 이어서 반환되므로 앞 `N`건만 사용) |

- `.html`/`.htm` 업로드를 `embed.file_upload`로 붙이면 HTML 블록이 된다. 읽을 때는 항상 임시 서명된 `embed.url`로 돌아온다.
- 무료 워크스페이스는 Notion 자체 업로드 제한이 파일당 5 MiB다.
- 근거: Notion 공식 문서 [Block](https://developers.notion.com/reference/block), [Append block children](https://developers.notion.com/reference/patch-block-children), [Working with files and media](https://developers.notion.com/guides/data-apis/working-with-files-and-media) 및 2026-12-25 샌드박스 실측(`embed`·`file`·`image` 삽입/교체, `caption` 유지, `start`/`end`/`after_block` 응답 형태 확인).

---

## 8. `PostToolUse` 훅 명세 (`hooks/hooks.json` + `scripts/hook_post_fetch.py`)

### 8.1 등록 설정 (`hooks/hooks.json`)

```json
{
  "hooks": {
    "PostToolUse": [
      {
        "matcher": "notion-fetch$",
        "hooks": [
          {
            "type": "command",
            "command": "python",
            "args": ["${MIXDOG_PLUGIN_ROOT}/scripts/hook_post_fetch.py"],
            "timeout": 15
          }
        ]
      }
    ]
  }
}
```

### 8.2 동작 규칙

- **Fail-open**: 예외·파싱 실패·비페이지 응답(데이터베이스, 사용자, `notion://docs/...`, 에러 문자열) 시 아무 출력 없이 종료(`exit 0`)해 원본 도구 결과를 유지.
- **언래핑**: `mcp__notion__notion-fetch`의 JSON 응답(`text` 필드 안 `<page>...<content>...</content></page>`)에서 `title`, `url`, `page_id`, `page_last_edited_at`, `<content>` 본문 추출.
- **스냅샷 공유**:
  - `server/handles.py`의 동일 정규화기로 `notion-file-block://`를 통합 파일 핸들로 치환해 `canonical_md`와 `rev` 계산.
  - `state.db`의 `snapshots`에 `source="native"`로 저장 (`<meeting-notes-section-transcript>` 포함 시 `has_transcript=1`).
- **출력 치환 (`updatedToolOutput`)**:
  - `char_len <= 24,000`: 메타 1줄(`page`, `title`, `rev`, `source: native`, `edited`) + 언래핑된 `canonical_md` 반환.
  - `char_len > 24,000`: 메타 1줄 + 블록 아웃라인(섹션 ID, 줄 범위, 추정 토큰) + 도입부 미리보기 + `"Use notion_read(page='<id>', rev='<rev>', at='<section>') to read sections."` 안내 반환.
  - 결과 크기 항상 45,000 UTF-16 chars 이하 유지 → Mixdog `offload.rs`의 1줄짜리 탈출 JSON 스필 방지.

---

## 9. Mixdog 플러그인 매니페스트 (`plugin.json`)

```json
{
  "name": "mixdog-notion",
  "version": "0.2.0",
  "description": "Token-efficient, concurrency-safe Notion Markdown MCP server, fetch-unwrapping hook, and DPAPI token manager for AI agents.",
  "mcpServers": {
    "doc": {
      "type": "stdio",
      "command": "python",
      "args": ["${MIXDOG_PLUGIN_ROOT}/server/mcp_server.py"],
      "env": {
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "MIXDOG_PLUGIN_ROOT": "${MIXDOG_PLUGIN_ROOT}",
        "MIXDOG_PLUGIN_DATA": "${MIXDOG_PLUGIN_DATA}"
      }
    }
  }
}
```

- 서버 `instructions` (Deferred 목록 1줄 표시용, Mixdog ~96자 잘림 방지):
  `"Use first for Notion pages & files (read/edit/create/attach); search/DB -> mcp__notion."`
- 등록 절차:
  1. Mixdog `setup` `add_plugin`으로 `project/mixdog-notion` 등록 (`enable_plugin_mcp` 활성화).
  2. 새 토큰/PAT 등록 시 터미널에서 `python scripts/auth.py set` 실행 (또는 기존 DPAPI 파일 경로를 `NOTION_TOKEN_FILE`로 지정).

---

## 10. 검증 기준 (Acceptance Criteria)

### 10.1 자동화 검증 (Automated Checks)

1. **스키마 예산**: `tools/list` 응답의 4개 도구 JSON 직렬화 합계 `<= 3,500 bytes`.
2. **핸들 & 결정성 (T2·T3·T5 회귀 방지)**:
   - REST S3 pre-signed URL(`#notion_record` 포함)과 Native `notion-file-block://` URL이 동일한 `⟨file:8hex:name⟩`과 동일한 `rev`를 생성.
   - `#notion_record`가 없는 pre-signed URL fallback 정상 동작.
   - Notion 페이지/멘션/외부 URL은 원문 그대로 보존.
3. **파서 & 아웃라인**:
   - 속성 포함 `<toggle heading="h2" color="gray_background">`, `<callout>`, 파이프 테이블, 코드펜스, 3줄 `<image>`, `<meeting-notes-section-transcript>` 정확 파싱.
   - 24,000자 초과 문서는 아웃라인 + 도입부로 축약되고 45,000 UTF-16 chars 이하 보장.
4. **3-way 머지 & 컴파일러**:
   - 비겹침 동시 수정 자동 머지 + `auto_merged` 보고.
   - 겹침 동시 수정 시 PATCH 미전송 + 충돌 블록 `R` 원문 및 새 `rev` 반환.
   - 동일 호출 내 겹치는 `ops` 거절, 파일 핸들 중복 거절, `<image>` 분할 거절, 트랜스크립트 수정 거절.
   - 파일 블록 이동 + 캡션 동시 변경 시 2단계 순차 PATCH로 자동 분리.
   - `PATCH` 응답의 `warnings`/레이스 시 정확히 1회 재머지 후 중단.
5. **크로스 프로세스 동시성 & 429**:
   - 멀티 프로세스(2개 이상 Python 자식 프로세스)에서 동일 `page_id` 동시 쓰기 시 `locks/<page_id>.lock` 직렬화 및 SQLite WAL 무손실 검증.
   - 프로세스 A가 기록한 `meta.blocked_until`을 프로세스 B가 준수.
6. **인증 & DPAPI**:
   - Windows DPAPI 암호화/복호화 왕복 일치 + 기존 PowerShell `ConvertFrom-SecureString` 포맷 호환.
   - `token.dpapi` 갱신 시 프로세스 재시작 없이 다음 호출에 반영.
   - 모든 오류/상태 출력에 토큰 문자열 및 AWS 서명 쿼리 값이 포함되지 않음을 단언.
7. **PostToolUse 훅**:
   - 실제 `notion-fetch` 2줄 JSON(소형/대형/DB/오류) 입력에 대해 언래핑·`source="native"` DB 저장·아웃라인 변환·fail-open 통과.
8. **실 Notion 샌드박스 E2E (옵션)**:
   - 샌드박스 부모 페이지 아래 임시 페이지 1개 생성 → `notion_read` → `notion_edit`(일반·동시수정 자동머지·충돌·체크아웃 파일 푸시) → `in_trash: true` 정리.
9. **`notion_file` (v0.2.0)**:
   - `download`: 매번 새 pre-signed URL 조회, S3 요청에 Notion 인증 헤더 없음, 응답에 파일 내용 없음, TSV 4열 형식 준수. 기존 로컬 파일이 같으면 성공, 다르면 원본을 보존한 채 `FILE_EXISTS`. `truncated` 페이지 안내, 부분 실패 시 저장된 경로 나열, 45,000자 초과 목록의 `[truncated: ...]` 표시.
   - `replace`/`insert`: 호출 시점의 `rev` 불일치는 업로드·쓰기 요청 0건, 업로드 중 변경은 블록 쓰기 요청 0건으로 `STALE_REV` 반환. `preview: true` 시 업로드·쓰기 요청 0건이며 미디어/블록 유형 비호환을 거절. 표에 없는 확장자는 레지스트리와 무관하게 `application/octet-stream`.
   - `replace`/`insert` 실패 처리: 롤백은 429 쿨다운을 최대 65초 대기. 시간 초과·`5xx` 쓰기는 반영이 확인되지 않으면 `PATCH_UNCERTAIN`/`PARTIAL_*_FAILED`로 보고하고 "변경 없음"으로 보고하지 않음.
   - `replace`: 블록 ID·유형·캡션 유지, 다중 블록 중간 실패 시 롤백 및 `PARTIAL_REPLACE_ROLLED_BACK`/`PARTIAL_REPLACE_FAILED` 구분.
   - `insert`: 확장자별 유형 추론, `start`/`end`/직속 자식 블록 ID 위치 지정, 중첩 블록 ID는 업로드 전에 거절, 부분 실패 시 생성 블록 정리.
   - `<embed>`를 원자 미디어 블록으로 파싱하고, 7일 경과한 `downloads/` 파일을 정리.

### 10.2 사용자 확인 검증 (User-Verified Checks)

- [x] Mixdog에 `project/mixdog-notion` 등록·활성화 후 Deferred 도구 목록에 1줄로 정상 노출되는지 확인.
- [x] 사이드 `terminal`에서 `auth.py set`으로 토큰 입력 시 글자 숨김 + Mixdog 재시작 없이 즉시 동작하는지 확인.
- [x] 실제 작업 중인 대형 Notion 페이지에서 순정 `mcp__notion` 대비 턴 수·컨텍스트 길이 개선 체감 및 `PostToolUse` 훅 동작 확인.
