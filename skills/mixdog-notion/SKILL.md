---
name: mixdog-notion
description: Notion 첨부 파일·HTML 임베드 다운로드·교체·삽입, 토글 접기, 순정 MCP 폴백 편집, mixdog-notion 토큰 관리를 처리한다.
when_to_use: 'Notion files/embeds, toggle fold, mcp__notion fallback, token CLI; not text edits.'
---

# mixdog-notion 특수 작업 · 순정 `mcp__notion` 운영 가이드

첨부 파일·HTML 임베드 작업(`notion_file` 우선), 블록 ID를 보존하는 `<toggle>` 접기, 순정 `mcp__notion` 폴백, `auth.py` 토큰 관리를 처리한다. 결과물은 충돌·블록 손실 없이 반영된 Notion 페이지, 로컬에 받은 첨부 파일, 또는 갱신된 토큰 상태다. 일반적인 `notion_read`·`notion_edit`·`notion_create` 본문 작업과 문서 내용·서식 규칙은 다루지 않는다.

## 경계와 선택

- **일반 본문 읽기·편집·생성:** `plugin-mixdog-notion-doc`의 스키마와 자체 오류 응답을 그대로 따른다(이 스킬 불필요).
- **파일·HTML 임베드 다운로드·교체(여러 블록 동시 교체 포함)·삽입:** `plugin-mixdog-notion-doc`의 `notion_file`을 먼저 쓴다(절차 1).
- **순정 파일 절차(절차 2)는 폴백 전용:** REST로 접근할 수 없는 페이지(`403`/`404`), 기존 임베드 블록 삭제, 20 MiB 초과 파일 **업로드**에만 쓴다. 20 MiB는 `replace`·`insert`의 파일당 한도(무료 워크스페이스는 5 MiB)이고, `download`는 파일당 100 MiB까지 받는다.
- **`<toggle>` 접기, 본문 폴백 편집(`403`/`404`·트랜스크립트·미지원 블록):** 절차 3을 따른다.
- **토큰 등록·교체·확인·삭제 요청:** 절차 4를 따른다.

## 준비

- `notion_file`과 순정 `mcp__notion` 도구는 필요 시 `load_tool`로 스키마를 불러온다.
- **승인 게이트:** 모든 원격 쓰기(`notion_file`의 `replace`·`insert`, `notion-update-page`, `notion-create-pages`, 파일 업로드 반영)와 삭제는 변경 요약·diff(`notion_file`은 `preview=true` 결과)를 보인 뒤 사용자 명시 승인을 받고 실행한다.
- **토큰 안전:** 어떤 토큰 파일·시크릿 값도 열거나 출력·로그·복사·채팅에 남기지 않으며, 환경변수·프로젝트 파일에 넣지 않는다.

## 절차

1. **파일·HTML 임베드 다운로드·교체·삽입 (`notion_file`).**
   - **다운로드:** `notion_file(page, action="download", targets?, dest?)`. 파일을 로컬 디스크에 바로 저장하고 `rev`와 `핸들·블록 ID·바이트·절대 경로` TSV만 돌려준다. HTML·파일 내용을 채팅에 쏟지 말고, 받은 경로의 로컬 파일을 필요한 부분만 읽고 고친다. 기본 저장 폴더는 7일 뒤 정리되므로 보관할 파일은 `dest`를 지정한다.
   - **`FILE_EXISTS`:** 같은 경로에 내용이 다른 파일이 있으면 덮어쓰지 않는다. 새 `dest`를 쓰거나 수정한 파일을 먼저 옮기거나 이름을 바꾼다(특히 `STALE_REV` 뒤 다시 받을 때).
   - **교체:** `action="replace"`, `rev`, `files=[{target, path, name?}]`. 블록 ID·유형·캡션을 유지한 채 파일만 바뀐다. 맵과 모듈처럼 함께 맞아야 하는 HTML 블록들은 한 호출의 `files`에 모두 넣는다.
   - **삽입:** `action="insert"`, `rev`, `files=[{path, type?, after?, name?}]`. `type`을 생략하면 확장자로 정한다(`.html`/`.htm` → `embed`). `after`는 `"end"`(기본)·`"start"`·페이지의 **직속 자식 블록** ID다(토글 안에 중첩된 제목 등은 불가).
   - **쓰기 순서:** `preview=true`로 대상·파일을 확인 → 사용자 승인 → 같은 `rev`와 같은 `files`로 `preview` 없이 실행한다.
   - **`STALE_REV`:** 블록을 쓰기 전에 중단된 상태다(업로드 중에 페이지가 바뀐 경우 포함). 함께 온 diff를 확인하고, 교체할 첨부가 바뀌었으면 다시 내려받아 수정한 뒤 새 `rev`로 `preview`와 승인을 다시 거친다. `rev`만 바꿔 곧바로 재시도하지 않는다.
   - **`PARTIAL_REPLACE_ROLLED_BACK` / `PARTIAL_INSERT_ROLLED_BACK`:** 원상태로 복구됐으므로 원인을 해결한 뒤 다시 시도한다. **`PATCH_UNCERTAIN` / `PARTIAL_REPLACE_FAILED` / `PARTIAL_INSERT_FAILED`:** 일부 블록이 바뀌었거나 뒤늦게 바뀔 수 있으므로(시간 초과된 쓰기는 최대 60초 뒤에 반영될 수 있음) 재시도 전에 페이지 상태를 확인해 보고한다.
   - 결과: 다운로드는 로컬 경로 목록, 쓰기는 새 `rev`를 받는다.

2. **순정 `mcp__notion` 파일 절차 (폴백 전용: `403`/`404`·임베드 삭제·20 MiB 초과 업로드).**
   - **기존 첨부 다운로드:** `notion-fetch` 본문의 `notion-file-block://` 참조를 `notion-get-file-download-urls`에 넘겨 URL을 받고 `curl.exe -o`로 디스크에 저장한다.
   - **승인 뒤 업로드:** 반영 직전에 `notion-create-file-upload`로 받은 `upload_url`에 `curl.exe`로 올린다(응답의 모든 `upload_headers` 포함, 상태 `uploaded` 확인, 약 10분 내 삽입; 압축 파일 금지; 셸 업로드 불가 시만 `notion-create-attachment`, 200 KiB 이하 UTF-8, 1시간 유효).
     ```text
     curl.exe -sS -X POST "<upload_url>" -H "authorization: <upload_headers의 값>" -F "file=@<파일 경로>;type=text/html;filename=<파일 이름>"
     ```
   - **삽입:** 업로드 직후 `notion-update-page`(`update_content`)로 `<embed source="file-upload://<file_upload_id>" />`를 넣는다.
   - **교체·삭제 (`file://%7B...%7D` 변환 필수):** `notion-fetch`가 돌려주는 첫째 형태를 그대로 `old_str`에 넣으면 `no_match`가 난다. 같은 `<block id>`·`<file id>`·`<space id>`·`<file name>`으로 둘째 형태를 만들어 `old_str`로 쓰고, `new_str`에는 새 `file-upload://` 임베드(교체) 또는 빈 문자열(삭제)을 넣는다.
     ```text
     <embed source="notion-file-block://<block id>/<file id>?space_id=<space id>&name=<file name>" />
     <embed source="file://%7B%22source%22%3A%22attachment%3A<file id>%3A<file name>%22%2C%22permissionRecord%22%3A%7B%22table%22%3A%22block%22%2C%22id%22%3A%22<block id>%22%2C%22spaceId%22%3A%22<space id>%22%7D%7D" />
     ```
   - 결과: 임베드가 `no_match`·경고 없이 반영되고 주변 블록이 손실되지 않는다.

3. **순정 `mcp__notion` 폴백 편집 및 `<toggle>` 접기.**
   - `notion-fetch`로 읽는다(`mixdog-notion` `PostToolUse` 훅이 같은 `rev` 스냅샷을 저장하므로, REST 접근이 가능한 페이지라면 읽기 후 `notion_edit(rev=...)`로 이어서 편집할 수 있다).
   - `notion-update-page`(`update_content`) 반영 직전에는 `page_last_edited_at` 변경 여부를 재확인하고, `old_str`은 fetch 본문 기준 최소 고유 문자열로 지정한다.
   - **중첩 토글 접기(블록 ID 보존):** 제목 토글은 `<toggle heading="h2">`, 다음 줄에 제목, 빈 줄 뒤 내용, 끝에 `</toggle>`(일반 토글은 `<toggle>`)을 쓴다. 기존 절을 토글로 접을 때 페이지를 통째로 다시 쓰지 않고 `update_content` 한 번에 각 절 제목을 여는 줄로 바꾸고 묶음 끝에 닫는 줄을 넣으면, 안쪽으로 이동한 블록(HTML 그래프 포함)의 블록 ID가 유지된다.
   - 결과: 원격 덮어쓰기·블록 ID 손실·`no_match` 없이 반영 완료.

4. **토큰 관리 (`auth.py`).**
   - 사용자가 토큰 등록·교체·확인·삭제를 요청할 때만 안내한다. `set`은 채팅에 토큰이 남지 않도록 사용자가 직접 입력하는 사이드 `terminal`에서 실행한다(숨김 입력 → 검증 → Windows DPAPI 암호화 저장, Mixdog 재시작 불필요).
     ```powershell
     python "${MIXDOG_SKILL_DIR}/../../scripts/auth.py" set
     python "${MIXDOG_SKILL_DIR}/../../scripts/auth.py" status
     python "${MIXDOG_SKILL_DIR}/../../scripts/auth.py" clear
     ```
   - 로딩 우선순위: `NOTION_TOKEN_FILE` → 플러그인 데이터 폴더 `token.dpapi` → `NOTION_TOKEN`.
   - 결과: `status`로 토큰 등록·유효성이 확인된다.

## 함정

- **`update_content` 연산 순서 비보장:** 한 호출 안의 여러 연산은 적용 순서가 보장되지 않는다. `replace_all_matches`가 같은 호출 안의 다른 연산 결과까지 건드릴 수 있으면 호출을 나눠 순서대로 보낸다.
- **순정 MCP 삭제 가드 부재:** `replace_content`의 `allow_deleting_content`는 사용자 명시 확인 없이 켜지 않는다.
- **제목 블록 ID 조회 실패:** 앵커 링크용 블록 ID를 얻지 못하면 해당 링크를 비워 두고, ID를 얻으려고 페이지에 임시 블록이나 주석을 넣지 않는다.

## 검증

- `notion_file` 쓰기는 응답의 새 `rev`와 블록별 결과로 확인하고, 오류 코드가 오면 완료로 보고하지 않는다.
- 순정 `mcp__notion` 반영 응답에 `no_match`·`warning`이 없는지 확인하고, 발생하면 미반영 변경으로 보고서에 남긴다.
- 순정 경로의 임베드 교체·삭제, `<toggle>` 구조 변경, 경고 발생 시 반영 뒤 페이지를 다시 읽어 최종 블록 상태를 확인한다.
