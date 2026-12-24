# mixdog-notion

AI 에이전트가 Notion 페이지와 첨부 파일을 적은 토큰과 안전한 동시성 제어로 읽고·편집하고·생성하고·첨부할 수 있게 만든 [Mixdog](https://github.com/tribgames/mixdog) 플러그인입니다.

- **외부 의존성 0**: Python 3.11+ 표준 라이브러리 전용 (`pip install` 불필요)
- **대상 플랫폼**: Windows (DPAPI 암호화 기본)
- **Notion API 버전**: `2026-12-01` (Notion-flavored Markdown v2, File Upload API)

---

## 주요 기능

1. **초경량 MCP 서버 (`plugin-mixdog-notion-doc`, 4도구 · 스키마 3.5 KB 이하)**
   - `notion_read`: 소형 페이지 인라인 반환, 24,000자 초과 대형 페이지는 **블록/토글 아웃라인 + 미리보기** 반환. `rev` 고정 오프라인 슬라이스(`at` 섹션·제목·줄 범위·블록·미로드 `uN`), 문서 내 검색(`find`), 이전 `rev` 대비 unified diff(`since`), 분할 읽기(`full` + `cursor`), 로컬 편집용 체크아웃 파일(`file: true`), 제목 블록 ID TSV 조회(`headings: true`) 지원.
   - `notion_edit`: `rev` 기반 부분 편집(`ops` 5종 또는 체크아웃 `file` 푸시, `title` 변경). `preview: true`로 원격 대조·3-way 머지·unified diff·편집 개수를 먼저 확인하고 반영.
   - `notion_create`: 로컬 린트 검증 후 부모 페이지 아래 일반 자식 페이지 생성.
   - `notion_file`: 페이지 첨부 파일과 HTML 임베드 블록을 다룹니다.
     - `download`: 첨부를 로컬 디스크에 바로 저장하고 경로 목록만 반환합니다(파일당 최대 100 MiB). 파일 내용은 채팅에 출력하지 않습니다. 같은 경로에 내용이 다른 파일이 있으면 덮어쓰지 않고 `FILE_EXISTS`로 중단합니다. `dest`를 생략하면 플러그인 데이터의 `downloads/`에 저장되며 7일 뒤 정리됩니다.
     - `replace`: 블록 ID·유형·캡션을 유지한 채 파일만 교체합니다. 여러 블록을 한 번에 교체할 수 있고, 중간에 실패하면 이미 바꾼 블록의 롤백을 시도합니다.
     - `insert`: 확장자로 블록 유형을 정해(`.html`/`.htm`은 `embed`) 페이지 처음·끝 또는 지정한 블록 뒤에 삽입합니다. 기준 블록은 페이지의 직속 자식이어야 하며, 토글 안에 중첩된 블록은 지정할 수 없습니다.
     - `replace`·`insert`는 `preview: true`를 지원하고, 페이지가 `rev` 이후 바뀌었으면 블록을 쓰기 전에 `STALE_REV`로 중단합니다(업로드 전과 업로드 직후에 확인). 업로드는 파일당 최대 20 MiB입니다(무료 워크스페이스는 Notion 제한에 따라 5 MiB).
2. **동시 편집 안전성 & 크로스 프로세스 공유**
   - 페이지별 OS 배타 파일 락(`locks/<page_id>.lock`), SQLite WAL 공유 스냅샷, 프로세스 간 429 쿨다운(`blocked_until`) 공유.
   - 블록 단위(대형 `<toggle>`·`<callout>` 내부는 라인 단위) **3-way 자동 머지** 및 겹침 충돌 시 쓰기 중단 + 충돌 원문·최신 `rev` 반환.
   - 업로드 이미지/임베드의 회전 S3 서명 URL을 통합 핸들(`⟨file:8hex:name⟩`)로 보호하고, 이동+캡션 동시 변경 시 2단계 PATCH로 자동 분리.
3. **`PostToolUse` 훅 (`notion-fetch$`)**
   - 순정 `mcp__notion__notion-fetch` 결과를 자동 언래핑해 동일 `rev`의 스냅샷으로 저장하고, 대형 페이지는 아웃라인으로 축약해 거대 JSON 스필을 방지합니다.
4. **안전한 토큰 관리 CLI (`scripts/auth.py`)**
   - 채팅·LLM 컨텍스트에 토큰을 노출하지 않고 터미널 숨김 입력(`getpass`) → `GET /v1/users/me` 즉시 검증 → Windows DPAPI 암호화 저장.
   - `mtime` 자동 리로드로 토큰 등록·교체 후 Mixdog 재시작 없이 바로 반영됩니다.

### 순정 `mcp__notion`과의 역할 분담

| 작업                                                          | 사용 도구                                                               |
| ----------------------------------------------------------- | ------------------------------------------------------------------- |
| 페이지 본문 읽기 · 부분 편집 · 일반 자식 페이지 생성                            | **`mixdog-notion` (`notion_read`, `notion_edit`, `notion_create`)** |
| 첨부 파일·HTML 임베드 다운로드(100 MiB 이하) · 교체 · 삽입(업로드 20 MiB 이하)  | **`mixdog-notion` (`notion_file`)**                                 |
| 검색 · 백링크 · 데이터베이스/행 · 댓글 · 페이지 속성/이동/삭제                     | **순정 `mcp__notion`**                                                |
| 임베드 블록 삭제 · 블록 ID를 보존하는 `<toggle>` 접기 · 20 MiB 초과 파일 업로드   | **순정 `mcp__notion`**                                                |
| REST로 접근할 수 없는 페이지(`403`/`404`)의 읽기 · 편집 · 파일 작업             | **순정 `mcp__notion`** (폴백)                                           |

---

## 설치

1. **요구 사항**: Windows, Python 3.11+ (`python`이 `PATH`에 있어야 함), Mixdog v1.5.7+.
2. **Mixdog에 플러그인 등록**:
   Mixdog 설정 → **Plugins** → **Add plugin**에서 이 저장소의 `owner/repo`(또는 Git URL, 로컬 폴더 경로)를 입력합니다.
   등록되면 `plugin-mixdog-notion-doc` MCP 서버(4도구)와 `PostToolUse` 훅이 자동으로 연결됩니다.

---

## 토큰 설정

플러그인은 Notion REST API 토큰(**Personal Access Token(PAT)** 또는 Read/Update/Insert content 권한이 켜진 **Internal Integration** 토큰)을 사용합니다.

터미널(또는 Mixdog 사이드 `terminal`)에서 아래 명령으로 등록합니다.

```powershell
python "<플러그인 폴더>/scripts/auth.py" set
python "<플러그인 폴더>/scripts/auth.py" status
python "<플러그인 폴더>/scripts/auth.py" clear
```

- `set`: 숨김 입력으로 토큰을 받아 유효성을 확인한 뒤 플러그인 데이터 폴더(`~/.mixdog/data/plugins/data/<plugin-id>/token.dpapi`)에 Windows DPAPI로 암호화해 저장합니다.
- **토큰 로딩 우선순위**:
  1. `NOTION_TOKEN_FILE` 환경변수(DPAPI 또는 평문 파일 경로)
  2. 플러그인 기본 저장소 `token.dpapi`
  3. `NOTION_TOKEN` 환경변수

---

## 테스트 실행

```powershell
$env:PYTHONPATH = "."
python -X dev -m unittest discover -s tests -p "test_*.py" -v
```

---

## 디렉토리 구조

```text
mixdog-notion/
├── plugin.json               # Mixdog 플러그인 매니페스트 및 stdio MCP 선언
├── hooks/hooks.json          # PostToolUse (notion-fetch$) 훅 선언
├── skills/mixdog-notion/     # 파일·임베드 작업, 토글 접기, mcp__notion 폴백·토큰 스킬
│   └── SKILL.md
├── scripts/
│   ├── auth.py               # DPAPI 토큰 등록·확인·삭제 CLI
│   └── hook_post_fetch.py    # notion-fetch 언래핑·아웃라인 훅
├── server/
│   ├── mcp_server.py         # stdio JSON-RPC 2.0 MCP 서버
│   ├── tools.py              # notion_read / notion_edit / notion_create / notion_file
│   ├── auth.py               # Windows DPAPI 복호화·자동 리로드
│   ├── client.py             # Notion REST 2026-12-01 클라이언트 + 429 제어
│   ├── store.py              # SQLite WAL 스냅샷/체크아웃/영수증 저장소 + downloads/ 포함 지연 GC
│   ├── locks.py              # 크로스 프로세스 페이지 배타 락
│   ├── handles.py            # REST/Native 통합 파일 핸들 및 rev 정규화
│   ├── parser.py             # NFM v2 블록·토글 섹션 파서 및 아웃라인/슬라이서
│   ├── lint.py               # 로컬 NFM v2·파일 핸들·삭제 가드 린터
│   ├── merge.py              # ops 해석, unified 라인 diff, 3-way 머지
│   └── compiler.py           # 최소 고유 PATCH 컴파일러 (이동+캡션 2단계 분리)
└── tests/                    # 단위·DPAPI·멀티프로세스 락·MCP·훅 자동화 테스트
```
