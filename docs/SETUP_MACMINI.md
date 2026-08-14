# 맥미니 설치 가이드 — 로마드 챗봇

> 맥미니에 아무것도 설치되지 않은 상태에서 파일 복사로 구동하는 방법

---

## 1단계: 복사할 파일 목록

현재 PC에서 맥미니로 아래 파일/폴더만 복사합니다.
(`_workspace*`, `backups`, `.git` 등 불필요한 폴더는 제외)

```
chatbot-dev/
  app.py
  build_index.py
  ingest_kakao.py
  ask_test.py
  prompt.txt
  prompt_rag.txt
  requirements.txt
  start.sh
  data/
    faq.csv
  assets/          (있는 경우)
  chatbot.db       ← FAQ/설정 데이터가 이미 쌓인 경우 복사 (선택)
  .env             ← API 키 포함, 반드시 복사
```

> **주의**: `.env` 파일은 API 키가 담긴 민감한 파일입니다. USB나 암호화 채널로 전달하세요.

---

## 2단계: Homebrew 설치

맥미니 터미널을 열고 아래 명령어 실행:

```bash
/bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"
```

설치 후 터미널에 출력되는 안내에 따라 PATH 추가:
```bash
echo 'eval "$(/opt/homebrew/bin/brew shellenv)"' >> ~/.zprofile
eval "$(/opt/homebrew/bin/brew shellenv)"
```

---

## 3단계: Python 3 설치

```bash
brew install python@3.11
```

설치 확인:
```bash
python3 --version   # Python 3.11.x
pip3 --version
```

---

## 4단계: 프로젝트 파일 복사

USB, AirDrop, 또는 네트워크 공유로 파일 복사.
복사 위치 예시: `/Users/사용자명/chatbot-dev/`

---

## 5단계: 의존성 설치

터미널에서 프로젝트 폴더로 이동 후:

```bash
cd ~/chatbot-dev
pip3 install -r requirements.txt
```

> `sentence-transformers` 설치에 수 분 소요됩니다. 기다리세요.

---

## 6단계: .env 파일 생성/확인

```bash
cat .env
```

아래 형식이어야 합니다:
```
ANTHROPIC_API_KEY=sk-ant-xxxxxxxx
WEB_PASSWORD=your_password
```

파일이 없으면 직접 생성:
```bash
nano .env
```

---

## 7단계: DB 초기화 (chatbot.db를 복사하지 않은 경우만)

```bash
python3 ingest_kakao.py init
python3 ingest_kakao.py faq data/faq.csv
python3 build_index.py
```

> chatbot.db를 복사해온 경우 이 단계는 건너뜁니다.

---

## 8단계: 서버 시작

```bash
bash start.sh
```

브라우저에서 확인:
- 관리자: `http://맥미니IP:8000/admin`
- 채팅 테스트: `http://맥미니IP:8000/admin/chat-test`

맥미니 IP 확인 방법:
```bash
ipconfig getifaddr en0
```

---

## 9단계: 백그라운드 상시 실행 (선택)

터미널을 닫아도 서버가 계속 실행되게 하려면:

```bash
nohup bash start.sh > ~/chatbot.log 2>&1 &
echo "서버 PID: $!"
```

로그 확인:
```bash
tail -f ~/chatbot.log
```

서버 종료:
```bash
pkill -f "uvicorn app:app"
```

---

## 문제 해결

| 증상 | 해결 |
|------|------|
| `pip3: command not found` | `brew install python@3.11` 재실행 |
| `ANTHROPIC_API_KEY not found` | `.env` 파일 위치 확인 (start.sh와 같은 폴더) |
| 포트 8000 이미 사용 중 | `pkill -f uvicorn` 후 재시작 |
| 임베딩 모델 느림 | 최초 실행 시 모델 다운로드로 시간 소요, 정상 |
| `chatbot.db` 없다는 오류 | 7단계 DB 초기화 실행 |
