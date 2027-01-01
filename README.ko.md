# nightprune

**자는 동안 코딩 에이전트가 데드코드를 지웁니다. 지워도 되는지는 여러분의 테스트가 정합니다.**

nightprune은 지금 작업 중인 프로젝트를 정리하는 [Agent Skill](https://agentskills.io)입니다. 매일 밤 프로젝트마다 별도 브랜치를 만들어 쓰이지 않는 코드를 지우고, 남은 코드를 간결하게 다듬고, 단계마다 빌드와 테스트를 돌립니다. 아침에 작은 브랜치 하나를 살펴보고 합치거나 지우면 됩니다.

[English](README.md)

## 설치

git과 Python 3.8 이상만 있으면 됩니다.

```bash
git clone https://github.com/deximple/nightprune
python3 nightprune/install.py        # Windows: py -3 nightprune\install.py
```

스킬은 `~/.claude/skills`와 `~/.agents/skills` 두 곳에 설치되며, 지원하는 에이전트는 모두 여기서 스킬을 찾습니다. 다른 방법도 있습니다.

```bash
npx skills add deximple/nightprune -g                                   # Node.js 필요
claude plugin marketplace add deximple/nightprune && claude plugin install nightprune@nightprune
```

그다음 에이전트에게 말하세요.

> nightprune으로 이 프로젝트 데드코드 정리해줘

> 진행 중인 프로젝트에 nightprune을 매일 밤 돌게 해줘

## 코드를 망가뜨리지 않는 방법

에이전트는 파일만 고칩니다. 실수하면 안 되는 일은 모두 스크립트가 맡습니다.

| 위험 | nightprune의 대처 |
| --- | --- |
| 작업 중인 파일을 건드린다 | 별도 git worktree에서 작업하고 브랜치만 남깁니다. 자동 병합을 켜지 않는 한 작업 폴더와 main 브랜치는 그대로입니다 |
| 안 쓰는 것처럼 보이지만 작업 중인 코드가 쓴다 | 커밋하지 않은 변경, 새 파일, stash, 다른 worktree, 아직 병합하지 않은 최근 브랜치를 읽습니다. 거기서 쓰는 함수, 클래스, 파일을 지우면 거부합니다 |
| 테스트가 사실상 아무것도 검사하지 않는다 | 시작 전에 파일을 일부러 망가뜨려 봅니다. 어떤 검사도 실패하지 않으면 보고서만 씁니다 |
| 고친 파일에 테스트가 없다 | 고친 파일도 하나씩 일부러 망가뜨려 보고, 실패한 검사가 하나도 없는 파일을 보고서에 적습니다 |
| 에이전트가 테스트를 고쳐서 통과시킨다 | 테스트 수정은 거부합니다. 실행된 테스트 수가 줄어도 거부합니다 |
| 프레임워크가 이름으로 호출하는 코드다 | 언어별로 숨은 호출 경로를 확인하게 합니다. 다른 코드가 아직 부르는 함수나, 코드나 설정에 이름이 남아 있는 파일을 지우면 거부합니다 |
| 변경이 너무 커서 검토할 수 없다 | 하룻밤에 파일 20개, 800줄에서 멈춥니다 |
| 브랜치가 쌓인다 | 지난 브랜치를 합치거나 지울 때까지 그 프로젝트는 건너뜁니다. 거절했거나 나중에 되돌린 항목은 다시 제안하지 않습니다 |

서버가 이름으로 실행하는 스크립트처럼 프로젝트 밖에서 부르는 코드는 잘못 판단할 수 있습니다. 합치기 전에 브랜치의 변경 내용을 확인하세요.

## 밤에 하는 일

운영체제에 있는 스케줄러에 하루 한 번 도는 작업을 등록합니다. macOS는 launchd, Linux는 systemd 사용자 타이머나 cron, Windows는 작업 스케줄러를 쓰며 관리자 권한은 필요 없고 낮은 우선순위로 돕니다. 그 시각에 컴퓨터가 잠들었거나 꺼져 있었다면 다시 켜졌을 때 실행합니다.

매일 밤 에이전트가 응답하는지 아주 짧은 호출 한 번으로 먼저 확인합니다. 최근 14일 동안 커밋이 없는 프로젝트와, 지난번에 정리할 것이 없었고 그 뒤로 바뀐 것도 없는 프로젝트는 건너뜁니다. 이런 프로젝트에는 확인 호출 말고 다른 비용이 들지 않습니다.

실행할 때마다 여러분의 에이전트 요금제나 API 크레딧을 씁니다. Claude Code는 호출 한 번당 5달러 한도가 있으며, 바꿀 수 있습니다. 검사는 고치기 전에 두 번, 한 차례 고칠 때마다 한 번, 고친 파일마다 한 번 더 돌기 때문에 테스트가 느린 프로젝트는 오래 걸립니다.

| 에이전트 | 확인한 범위 |
| --- | --- |
| Claude Code | macOS에서 야간 실행 전체 |
| OpenCode, Grok, Antigravity | macOS에서 무인 편집 |
| Codex | 문서와 `--help`를 보고 작성, 아직 시험하지 않음 |

CI는 macOS, Linux, Windows에서 테스트를 돌리고, 실제 launchd, systemd, 작업 스케줄러에 매일 도는 작업을 등록해 응답을 확인한 뒤 지웁니다. 하룻밤 전체를 돌려 본 것은 아직 macOS뿐입니다. 문제가 있으면 이슈로 알려 주세요.

`nightprune status`는 마지막 실행 결과를 보여 주고, `nightprune projects remove 경로`는 그 프로젝트만 정리를 멈춥니다. Linux 서버에서는 `loginctl enable-linger`를 한 번 실행하세요. 그러지 않으면 로그아웃할 때 systemd 사용자 타이머도 멈춥니다.

## 언어

JavaScript, TypeScript, Python, Go, Rust, Swift 패키지, Gradle이나 Maven을 쓰는 Kotlin과 Java, Dart와 Flutter, PHP, Ruby, .NET 프로젝트의 검사 명령을 스스로 찾습니다. Xcode 프로젝트를 비롯한 나머지는 `.nightprune.json`에 빌드나 테스트 명령을 적어 주세요.

```json
{ "checks": ["xcodebuild -scheme App -destination 'platform=iOS Simulator,name=iPhone 17' test"] }
```

보고서의 설명을 한국어로 받으려면 같은 파일에 `"language": "ko"`를 넣으세요(제목과 고정 문구는 영어입니다). 모든 설정은 [config.md](skills/nightprune/references/config.md)에 있습니다.

## 업데이트

설치한 방법에 맞는 명령을 실행하세요.

```bash
git -C nightprune pull && python3 nightprune/install.py              # git clone으로 설치한 경우
npx skills update nightprune -g
claude plugin update nightprune@nightprune
```

매일 도는 작업은 따로 복사해 둔 파일로 실행됩니다. `install.py`를 실행하면 이 파일도 함께 갱신됩니다. 나머지 두 방법으로 업데이트했다면 에이전트에게 nightprune 상태를 한 번 물어보세요. 그러면 갱신됩니다.

## 삭제

매일 도는 작업을 먼저 지우고, 설치한 방법에 맞는 명령으로 스킬을 지우세요.

```bash
python3 ~/.nightprune/skill/scripts/nightprune.py schedule remove
# Windows PowerShell: py -3 "$HOME\.nightprune\skill\scripts\nightprune.py" schedule remove

python3 nightprune/install.py --remove
npx skills remove -g nightprune
claude plugin uninstall nightprune@nightprune
```

보고서와 설정은 `~/.nightprune` 폴더를 지울 때까지 남아 있습니다.

[MIT](LICENSE)
