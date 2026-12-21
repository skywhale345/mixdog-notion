# `mixdog-notion` 오류 복구 · 토큰 CLI · 순정 `mcp__notion` 작업

오류 코드 대응, 토큰 관리, 파일 업로드·임베드 교체/삭제, `<toggle>` 접기, 순정 `mcp__notion` 비본문·폴백 작업 시 읽는다.

## 1. `mixdog-notion` 오류 코드와 대응

| 코드 | 뜻 | 할 일 |
| --- | --- | --- |
| `CONFLICT` | 같은 블록·줄이 원격에서 동시에 바뀜(쓰기 중단) | 응답의 최신 `rev`로 충돌 절을 확인해 편집 재적용 |
| `DELETE_GUARD` | 하위 `<page>`/`<database>` 삭제 또는 30% 초과 삭제 차단 | 하위 페이지는 삭제하지 않음; 의도적 대량 삭제만 사용자 확인 뒤 `allow_delete: true` |
| `NOT_FOUND_OR_UNSHARED` | 페이지가 없거나 토큰 연결에 공유되지 않음(404) | 사용자에게 페이지 통합 연결·PAT 전환을 요청하거나 순정 `mcp__notion` 폴백 |
| `AUTH_ERROR` | 토큰 누락·만료(401) | 사용자가 사이드 `terminal`에서 플러그인의 `auth.py set` 실행 |
| `TOO_MANY_UPDATES` | 단일 호출 편집 100개 초과 | 편집을 나눠 여러 번 호출 |
| `PATCH_UNCERTAIN` / `RACE_RETRY_FAILED` | 전송 중 타임아웃 또는 연속 레이스(맹목적 재전송 금지) | 응답의 최신 `rev`로 `notion_read(since=...)` 확인 후 재시도 |
| `RATE_LIMITED` | 429 쿨다운 초과(프로세스 간 공유) | 오류의 `retry_after` 초만큼 기다린 뒤 재시도 |
| `LOCK_TIMEOUT` | 다른 세션·프로세스가 30초 이상 페이지 락 점유 | 잠시 뒤 재시도(`.lock` 파일 임의 삭제 금지) |
| `UNKNOWN_HANDLE` | 파일·임베드 핸들(`⟨file:…⟩`) 손상 또는 원격 삭제 | 페이지를 다시 읽어 최신 핸들로 재적용(핸들 임의 조작 금지) |
| `DB_PARENT_USE_NATIVE` | 부모가 데이터베이스·데이터소스 | 순정 `mcp__notion__notion-create-pages` 사용 |

## 2. 토큰 관리 (`auth.py`)

사용자가 토큰 등록·교체·확인·삭제를 요청할 때만 안내한다. `set`은 채팅에 토큰이 남지 않도록 사용자가 직접 입력하는 사이드 `terminal`에서 실행한다(숨김 입력 → `GET /v1/users/me` 검증 → Windows DPAPI 암호화 저장, Mixdog 재시작 불필요).

```powershell
python "${MIXDOG_SKILL_DIR}/../../scripts/auth.py" set
python "${MIXDOG_SKILL_DIR}/../../scripts/auth.py" status
python "${MIXDOG_SKILL_DIR}/../../scripts/auth.py" clear
```

- 로딩 우선순위: `NOTION_TOKEN_FILE` → 플러그인 데이터 폴더 `token.dpapi` → `NOTION_TOKEN`(읽기 전용 폴백; 토큰 원문을 환경변수·채팅·프로젝트 파일에 직접 넣지 않는다).
- 토큰 파일 내용은 직접 열거나 출력하지 않는다.

## 3. 순정 `mcp__notion` 파일 업로드 및 `<embed>` 삽입·교체·삭제

파일 업로드와 `<embed>` 블록 삽입·교체·삭제는 모두 순정 `mcp__notion` 경로로 처리하며, 반영 전 사용자 명시 승인을 받는다.

1. **기존 첨부 다운로드 (수정 시):** `notion-fetch` 본문의 `notion-file-block://` 참조를 `notion-get-file-download-urls` 또는 `notion-get-file-content`에 넘겨 내려받는다.
2. **승인 뒤 업로드:** 반영 직전에 `notion-create-file-upload`로 받은 `upload_url`에 `curl.exe`로 올린다(응답의 모든 `upload_headers` 포함, 상태 `uploaded` 확인, 약 10분 안에 삽입; 압축 파일 업로드 금지).
   ```text
   curl.exe -sS -X POST "<upload_url>" -H "authorization: <upload_headers의 값>" -F "file=@<파일 경로>;type=text/html;filename=<파일 이름>"
   ```
   - 셸 업로드를 못 쓸 때만 `notion-create-attachment`(`filename`, `content`; 200 KiB 이하 UTF-8, 1시간 유효)를 대안으로 쓴다.
3. **삽입:** 업로드 직후 `notion-update-page`(`update_content`)로 `<embed source="file-upload://<file_upload_id>" />`를 넣는다.
4. **교체·삭제 (`file://%7B...%7D` 변환 필수):** `notion-fetch`가 돌려주는 첫째 형태를 그대로 `old_str`에 넣으면 `no_match`가 난다. 같은 `<block id>`·`<file id>`·`<space id>`·`<file name>`으로 둘째 형태를 만들어 `old_str`로 쓰고, `new_str`에는 새 `file-upload://` 임베드(교체) 또는 빈 문자열(삭제)을 넣는다.
   ```text
   <embed source="notion-file-block://<block id>/<file id>?space_id=<space id>&name=<file name>" />
   <embed source="file://%7B%22source%22%3A%22attachment%3A<file id>%3A<file name>%22%2C%22permissionRecord%22%3A%7B%22table%22%3A%22block%22%2C%22id%22%3A%22<block id>%22%2C%22spaceId%22%3A%22<space id>%22%7D%7D" />
   ```

## 4. 순정 `mcp__notion` 비본문 작업 · 폴백 · 편집 함정

| 작업 | 도구와 방법 |
| --- | --- |
| 검색·백링크 | `notion-search`, 들어오는 링크는 `notion-list-page-backlinks` |
| 페이지 속성·전체 너비 | `notion-update-page` + `update_properties` (`full_width`, 아이콘·커버) |
| DB 행 생성 | `notion-create-pages` (데이터베이스·데이터소스 부모 지정) |
| 토큰 미공유(`403`/`404`) 본문 폴백 | `notion-fetch` → 반영 직전 `page_last_edited_at` 재확인 → `notion-update-page`(`update_content`, `old_str`은 fetch 본문 기준 최소 고유 문자열). `replace_content`의 `allow_deleting_content`는 사용자 확인 없이 켜지 않는다 |

- **중첩 토글 접기(블록 ID 보존):** 제목 토글은 `<toggle heading="h2">`, 다음 줄에 제목, 빈 줄 뒤 내용, 끝에 `</toggle>`(일반 토글은 `<toggle>`)을 쓴다. 기존 절을 토글로 접을 때 페이지를 통째로 다시 쓰지 않고 `update_content` 한 번에 각 절 제목을 여는 줄로 바꾸고 묶음 끝에 닫는 줄을 넣으면, 안쪽으로 이동한 블록(HTML 그래프 포함)의 블록 ID가 유지된다.
- **연산 순서 비보장:** 한 `update_content` 호출 안의 여러 연산은 적용 순서가 보장되지 않는다. `replace_all_matches`가 같은 호출 안의 다른 연산 결과까지 건드릴 수 있으면 호출을 나눠 순서대로 보낸다.
- `no_match`와 모든 `warning`은 반영되지 않은 변경이므로 보고서에 그대로 적는다.
