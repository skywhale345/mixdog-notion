---
name: mixdog-notion
description: mixdog-notion MCP와 순정 Notion MCP로 페이지를 읽고·편집하고, 임베드 교체·토큰·오류 복구를 수행한다.
when_to_use: 'Read, edit, create Notion pages, upload/replace embeds, or handle Notion MCP/token errors.'
dependencies:
  tools:
    - type: mcp
      value: plugin-mixdog-notion-doc
---

# mixdog-notion 입출력 운영 가이드

`mixdog-notion` MCP(`plugin-mixdog-notion-doc`)와 순정 `mcp__notion`을 역할별로 나눠 Notion 페이지를 안전하게 읽고·편집·생성하고, 파일·임베드 교체와 토큰·오류 복구를 처리한다. 결과물은 사용자 승인을 거쳐 충돌·손실 없이 반영된 Notion 페이지와 검증 보고다. 문서 내용·서식 규칙(예: `wannyan-wiki`)이나 로컬 Markdown 파일 편집은 다루지 않는다.

## 역할 분담

| 작업 | 사용 도구 |
| --- | --- |
| 본문 읽기(아웃라인·절 슬라이스·검색·체크아웃)·제목 블록 ID 조회 | `plugin-mixdog-notion-doc` (`notion_read`) |
| `rev` 기반 본문 부분 편집·3-way 머지·미리보기 | `plugin-mixdog-notion-doc` (`notion_edit`) |
| 부모 페이지 아래 일반 자식 페이지 생성 | `plugin-mixdog-notion-doc` (`notion_create`) |
| 검색·백링크·페이지 속성(`full_width` 등)·DB 행·파일 업로드·임베드 교체·토큰 미공유(`403`/`404`) 폴백 | 순정 `mcp__notion` (`references/mcp-operations.md`) |

## 준비

- **도구:** 본문 작업은 `plugin-mixdog-notion-doc`을 우선 사용하고, 비본문·폴백 작업은 필요 시 `mcp__notion`을 `load_tool`로 불러온다.
- **토큰 안전:** 토큰 파일이나 시크릿 값은 어떤 경우에도 열거나 출력·로그·복사·채팅에 남기지 않으며, 토큰 원문을 환경변수·채팅·프로젝트 파일에 넣지 않는다. 토큰 생성·교체·폐기·페이지 공유 변경은 사용자 몫이며, 등록·교체·삭제 요청 시에만 사이드 `terminal`에서 플러그인 루트의 `../../scripts/auth.py` 실행을 안내한다.
- **승인 게이트:** `notion_edit(preview=False)`, `notion_create`, 순정 `mcp__notion`의 쓰기·업로드 반영, 페이지 이동·개명·삭제는 변경 미리보기(diff 또는 변경 요약)를 보여 사용자 명시 승인을 받은 뒤에만 실행한다.

## 절차

1. **읽기와 `rev` 확보.** `notion_read(page=<ID 또는 URL>)`로 본문(대형 페이지는 아웃라인)과 `rev`를 받는다. 대형 페이지는 `rev`를 고정해 필요한 절(`at`·`find`)만 조회하고, 대규모 수정이나 외부 Markdown 린터 실행이 필요하면 `notion_read(page=<ID>, rev=<rev>, file=True)`로 체크아웃 파일을 내려받는다. 순정 `mcp__notion__notion-fetch`로 읽었더라도 플러그인 `PostToolUse` 훅이 같은 `rev`의 스냅샷을 저장하므로 이어서 `notion_read(rev=...)`·`notion_edit(rev=...)`로 넘길 수 있다.
   - 결과: 기준 `rev`와 편집 대상 원문이 확보된다.
2. **제목 블록 ID 조회 (링크 생성 필요 시).** 본문 Markdown에 노출되지 않는 제목 블록(`h4` 등)의 앵커 링크(`https://app.notion.com/p/<PAGEID>#<BLOCKID>`)가 필요하면 `notion_read(page=<ID 또는 URL>, headings=True)`를 **단독 호출**한다(`at`·`find`·`since`·`full`·`cursor`·`file`·`rev`·`lines` 및 `page` 배열과 함께 쓸 수 없다).
   - 결과: `<block_id_32hex>\t<heading_type>\t<plain_text>` 목록이 확보된다. 실패하면 오류를 보고하고 해당 앵커를 비워 두며, 블록 ID를 얻으려고 페이지에 임시 블록이나 주석을 넣지 않는다.
3. **편집 준비·미리보기·승인.** 소규모 수정은 `notion_edit(ops=...)`, 체크아웃 편집은 헤더 줄 아래 본문만 수정한 뒤 `notion_edit(file=..., preview=True)`로 원격 대조·3-way 머지·unified diff·편집 개수를 확인한다(순정 `mcp__notion` 경로는 반영 직전 원격 수정 시각을 재확인하고 변경 diff를 정리). 미리보기를 사용자에게 보여 명시 승인을 받는다.
   - 결과: 반영 대상 diff에 대한 사용자의 명시 승인.
4. **반영.** 승인된 편집만 `notion_edit(..., preview=False)` 또는 `notion_create`로 반영한다. 파일 업로드·임베드 삽입/교체/삭제·속성·DB·폴백 쓰기는 `references/mcp-operations.md` 절차를 따른다.
   - 결과: 새 `rev` 반환 및 경고 0(자동 머지가 있었으면 내역 확보).

## 함정

- **하위 페이지·임베드·대량 삭제 차단(`DELETE_GUARD`):** `allow_delete: true`(또는 순정 MCP `allow_deleting_content`)는 사용자 명시 확인 없이 켜지 않는다. 기존 `<embed>`·첨부 파일 블록은 본문 편집으로 지우지 않고 `references/mcp-operations.md`의 임베드 교체·삭제 절차를 쓴다.
- **잘린 페이지(`truncated: true`):** 미로드 블록(`u1..uN`)이나 `<unknown>` 영역은 임의로 수정하거나 덮어쓰지 않는다.
- **동시 편집 충돌·불확실한 반영:** `CONFLICT`는 응답의 최신 `rev`로 충돌 절만 확인해 재적용한다. `PATCH_UNCERTAIN`·`RACE_RETRY_FAILED`는 맹목적 재전송 없이 `notion_read(since=...)`로 실제 반영 여부를 먼저 확인한다.
- **순정 `mcp__notion` 임베드 교체 `no_match`:** `notion-fetch`의 `notion-file-block://` 문자열을 그대로 `old_str`에 넣으면 실패한다. 반드시 `references/mcp-operations.md`의 `file://%7B...%7D` 형식으로 변환해 사용한다.
- **순정 `mcp__notion` 토글 접기·연산 순서:** 기존 절을 `<toggle>`로 접을 때 블록 ID를 유지하는 방식과 `update_content` 내 `replace_all_matches` 호출 분리 규칙은 `references/mcp-operations.md`를 따른다.

## 검증

- `notion_edit`가 `warnings: 0`과 새 `rev`를 반환하면 확인용 재읽기를 생략한다(플러그인이 응답으로 최신 스냅샷을 즉시 갱신).
- 새 페이지 생성, 전체 구조 변경, 이 워크스페이스에서 검증하지 않은 블록 종류, `PATCH_UNCERTAIN`·`RACE_RETRY_FAILED`·`warning`·`no_match`가 난 편집은 반영 뒤 다시 읽어 최종 본문을 확인한다.
- 모든 `warning`·`no_match`와 자동 머지 내역은 보고서에 그대로 남긴다.

## 자료

- `references/mcp-operations.md`: `mixdog-notion` 오류 코드별 복구, 토큰 관리 CLI(`auth.py`), 순정 `mcp__notion` 파일 업로드·임베드 교체(`file://%7B...%7D`)·중첩 `<toggle>` 접기·연산 순서·폴백 절차가 필요할 때 읽는다.
