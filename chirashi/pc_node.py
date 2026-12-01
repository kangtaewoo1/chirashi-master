#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
찌라시 마스터 — PC 발행노드 (가입·발행 오프로드)
================================================
대표님 PC(강력·상시)에서 이 파일을 실행하면:
  1) 서버에서 '가입·발행 대기'(ready) 후보를 원자적으로 claim(잠금)해 받아오고
  2) PC의 크롬으로 자동가입 + 실제 글1건 발행테스트를 하고(app.py 엔진 그대로 재사용)
  3) 결과를 서버(/api/pipeline/report)로 회신 → 서버가 사이트등록·이력·상태를 반영한다.
서버의 backlog를 PC 메모리로 병렬 소진하는 것이 목적. PC를 꺼도 서버는 그대로 동작한다
(claim은 TTL 후 서버가 자동 회수).

★코드 복제 없음: 발행/가입 엔진은 같은 폴더의 app.py를 import해서 그대로 쓴다.
  (app.py는 import해도 서버가 안 뜬다 — 모든 루프는 main() 안, __main__ 가드로 보호됨.)
  GPT·2captcha 등 API 키는 서버가 내려주지 않고, PC 로컬 data/config.json 의 키를 쓴다.

── 준비 (한 번만) ──────────────────────────────────
  • 이 파일을 app.py 와 같은 폴더(chirashi/)에서 실행
  • pip install -r requirements.txt  (selenium 등 — 서버와 동일)
  • 크롬 설치되어 있어야 함(app.py get_driver 가 자동 드라이버 사용)
  • PC 로컬 data/config.json 에 GPT 키 등이 서버와 동일하게 있어야 발행 생성 성공

── 실행 ────────────────────────────────────────────
  기본(권장, 계속):   python pc_node.py
  한 배치만:          python pc_node.py --once
  동시 발행수 지정:    python pc_node.py --workers 6
  claim 간격(초):      python pc_node.py --idle 30

보안: 토큰은 환경변수 권장.  Windows(PowerShell):
  $env:CHIRASHI_TOKEN="..."; python pc_node.py
"""
import os, sys, time, argparse, threading

# Windows 콘솔 cp949 크래시 방지(이모지·— 등) — app.py import 전에.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

try:
    import requests
except ImportError:
    print("requests 모듈이 없습니다. 먼저:  pip install requests"); sys.exit(1)
try:
    requests.packages.urllib3.disable_warnings()
except Exception:
    pass

# ─────────────────────── CONFIG ───────────────────────
SERVER       = os.environ.get("CHIRASHI_SERVER") or "https://google.twseo.kr"
SERVER_TOKEN = os.environ.get("CHIRASHI_TOKEN") or ""   # ★공개 저장소에 토큰 기본값 금지(2026-11-09) — 설치 시 환경변수로
import socket
NODE_ID      = os.environ.get("PC_NODE_ID") or ("pc-" + socket.gethostname().lower()[:20])
UA           = {"User-Agent": "chirashi-pc-node/1.0"}
# ──────────────────────────────────────────────────────


def log(msg):
    line = time.strftime("[%H:%M:%S] ") + str(msg)
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        print(line.encode("ascii", "replace").decode("ascii"), flush=True)


def _cleanup_stale_chrome_profiles(older_than_sec=1200):
    # ★1h→20분(2026-09-20 실측): 워커 6개가 1시간에 chr_* 110개·5.3GB를 만들어 디스크 0.5GB까지 소진('No space left').
    #   진행 중인 크롬은 프로필에 계속 쓰므로(mtime 갱신) 20분 미변경이면 죽은 프로필로 봐도 안전(사이트당 배치 타임아웃 300초).
    """★디스크 누수 근본해결(2026-09-14 대표님 '자꾸 멈춘다'): selenium 워커가 크롬 임시프로필을
       %LOCALAPPDATA%\\Temp\\chr_*·scoped_dir* 에 만들고 안 지워 30GB가 차 발행이 전멸했었다.
       매 루프마다 '지금 안 쓰는(1시간+ 미변경)' 프로필만 지운다 — 진행 중 발행은 최근 변경이라 안 건드림.
       반환: 지운 폴더 수(실측 로그용)."""
    try:
        base = os.path.join(os.environ.get("LOCALAPPDATA") or os.environ.get("TEMP") or "", "Temp")
        if not os.path.isdir(base):
            base = os.environ.get("TEMP") or ""
        if not base or not os.path.isdir(base):
            return 0
        import shutil
        cut = time.time() - older_than_sec
        removed = 0
        for nm in os.listdir(base):
            if not (nm.startswith("chr_") or nm.startswith("scoped_dir")):
                continue
            p = os.path.join(base, nm)
            try:
                if os.path.isdir(p) and os.path.getmtime(p) < cut:
                    shutil.rmtree(p, ignore_errors=True)
                    removed += 1
            except Exception:
                pass
        return removed
    except Exception:
        return 0


_BOT_CHROME_MARKERS = ('--enable-automation', '--test-type=webdriver', '--remote-debugging-port=0', '\\chr_', '/chr_', 'scoped_dir')


def _bot_chrome_pids():
    """★대표님 개인 크롬 보호(2026-10-07 '크롬창 자꾸 튕김' 실측): 예전엔 taskkill /IM chrome.exe 로
       PC의 모든 크롬(대표님이 쓰던 창·홀덤타이머 포함)을 3~9분마다 같이 죽였다.
       이제 selenium이 띄운 크롬(자동화 플래그·chr_/scoped_dir 임시프로필)과 그 자식 프로세스만 고른다."""
    pids = set()
    try:
        import psutil
        for pr in psutil.process_iter(['pid', 'name', 'cmdline']):
            try:
                if (pr.info.get('name') or '').lower() != 'chrome.exe':
                    continue
                cl = ' '.join(pr.info.get('cmdline') or [])
                if any(m in cl for m in _BOT_CHROME_MARKERS):
                    pids.add(pr.pid)
                    for ch in pr.children(recursive=True):
                        pids.add(ch.pid)
            except Exception:
                pass
        return pids
    except ImportError:
        pass
    try:
        import subprocess as _sp
        ps = ("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
              "Where-Object { $_.CommandLine -match 'enable-automation|test-type=webdriver|chr_|scoped_dir' } | "
              "ForEach-Object { $_.ProcessId }")
        out = _sp.run(['powershell', '-NoProfile', '-Command', ps], capture_output=True, text=True, timeout=30).stdout
        pids = {int(x) for x in out.split() if x.strip().isdigit()}
    except Exception:
        pass
    return pids


def _count_bot_chrome():
    return len(_bot_chrome_pids())


def _kill_bot_chrome():
    """자동화 크롬만 강제 종료(대표님 개인 크롬은 건드리지 않음). chromedriver는 원래 봇 전용이라 전부 정리."""
    import subprocess as _sp
    pids = _bot_chrome_pids()
    for pid in pids:
        try:
            _sp.run(['taskkill', '/F', '/PID', str(pid), '/T'], capture_output=True, timeout=10)
        except Exception:
            pass
    try:
        _sp.run(['taskkill', '/F', '/IM', 'chromedriver.exe', '/T'], capture_output=True, timeout=20)
    except Exception:
        pass
    return len(pids)


def _kill_orphan_chrome():
    """★좀비 크롬 정리(2026-09-18 동시4인데 크롬 45개 누적→메모리 4.5GB 잠식). 등록 드라이버를 먼저 quit하고
       남은 '자동화 크롬'만 OS 레벨에서 강제 정리한다(2026-10-07부터 개인 크롬 제외)."""
    try:
        app.quit_all_drivers()   # 등록된 드라이버 먼저 정상 종료
    except Exception: pass
    try:
        _kill_bot_chrome()
    except Exception: pass


# ── app.py 엔진 import (서버 로직 그대로 재사용, 서버는 안 뜸) ──
log("app.py 엔진 로딩 중...")
try:
    import app  # 같은 폴더의 app.py
except Exception as e:
    log(f"app.py import 실패: {e}")
    log("이 파일은 반드시 app.py와 같은 폴더(chirashi/)에서 실행하세요.")
    sys.exit(1)


# ★서버가 내려주는 글 생성 LLM 설정(대표님 2026-09-11 '비용 절감'): 서버 설정탭(제공자·NVIDIA 키·모델)이
#   노드 로컬 config보다 우선. claim 응답의 llm 블록을 보관해 두고 발행 직전 cfg에 덮어쓴다.
#   (노드가 로컬 config만 보면 서버에서 NVIDIA를 켜도 노드는 옛 OpenAI 키로 가던 빈틈.)
_SERVER_LLM = {}

def _apply_llm(cfg):
    """서버 LLM·IMAP 설정을 cfg에 반영. 서버가 안 주면(옛 서버) 로컬 값 유지."""
    try:
        s = _SERVER_LLM
        if s.get("provider"): cfg["llm_provider"] = s["provider"]
        if s.get("nvidia_api_key"): cfg["nvidia_api_key"] = s["nvidia_api_key"]
        if s.get("nvidia_model"): cfg["nvidia_model"] = s["nvidia_model"]
        if s.get("openrouter_api_key"): cfg["openrouter_api_key"] = s["openrouter_api_key"]
        if s.get("openrouter_model"): cfg["openrouter_model"] = s["openrouter_model"]
        # ★IMAP(2026-09-12): 서버가 내려준 지메일 앱비번을 노드 cfg에 반영 → cafe24 이메일인증 자동처리.
        if s.get("imap_email"): cfg["imap_email"] = s["imap_email"]
        if s.get("imap_password"): cfg["imap_password"] = s["imap_password"]
        if s.get("imap_host"): cfg["imap_host"] = s["imap_host"]
    except Exception:
        pass
    return cfg

def _sync_turnstile_to_local(s):
    """서버 관제실의 Turnstile 처리 설정(turnstile_mode·turnstile_human_wait_sec)을 노드 로컬 config.json에 반영(2026-10-02).
       cafe24_post가 load_config()로 직접 읽으므로 로컬 파일에 박아야 함(IMAP과 같은 패턴). 값이 바뀔 때만 저장."""
    try:
        mode = str(s.get("turnstile_mode") or "").strip().lower()
        if mode not in ("auto", "human", "2captcha"): return
        try: wait = int(s.get("turnstile_human_wait_sec") or 0)
        except Exception: wait = 0
        c = app.load_config(); changed = False
        if c.get("turnstile_mode") != mode: c["turnstile_mode"] = mode; changed = True
        if wait and c.get("turnstile_human_wait_sec") != wait: c["turnstile_human_wait_sec"] = wait; changed = True
        if changed:
            app.save_config(c)
            log(f"서버 Turnstile 설정 로컬 반영 — mode={mode} 대기={wait or c.get('turnstile_human_wait_sec')}초")
    except Exception as e:
        log(f"Turnstile 설정 로컬반영 실패(무시): {str(e)[:60]}")

# ★Turnstile 사람 클릭 대기 알림(2026-10-02): 엔진(app._turnstile_human_click)이 대기 시작('wait')/종료('done') 때 부른다.
#   이 노드에서 지금 몇 건이 클릭을 기다리는지 서버 관제실 노드 카드에 표시(🖱 사람 클릭 대기 N건) — 사무실 밖에서도 보이게.
_TS_PENDING = [0]; _TS_LOCK = threading.Lock()
def _turnstile_notify(site, state):
    with _TS_LOCK:
        _TS_PENDING[0] = max(0, _TS_PENDING[0] + (1 if state == "wait" else -1))
        n = _TS_PENDING[0]
    name = str(site.get("name") or site.get("site_url") or "")[:30]
    log(f"[사람클릭] {'대기 시작' if state == 'wait' else '종료'} — {name} (이 노드 대기 {n}건)")
    try:
        requests.post(f"{SERVER}/api/pipeline/node-beat?token={SERVER_TOKEN}",
                      json={"node_id": NODE_ID, "turnstile_pending": n,
                            "action": (f"🖱 Turnstile 사람 클릭 대기 — {name}" if state == "wait" else f"사람 클릭 처리 끝 — {name}")},
                      headers=UA, timeout=15, verify=False)
    except Exception:
        pass
app._turnstile_notify = _turnstile_notify

NODE_VER = 2   # ★노드 코드 세대. 서버는 ver<2(옛 가입 로직) 노드엔 cafe24 후보를 안 줌 — 옛 노드가 복원 후보를 태우던 사고 방지(2026-09-11)

def _claim(n):
    """서버에서 후보 n개를 claim(잠금)해 받아온다. 반환: 후보 리스트(빈 리스트면 대기)."""
    try:
        r = requests.post(f"{SERVER}/api/pipeline/claim?token={SERVER_TOKEN}",
                          json={"node_id": NODE_ID, "n": n, "ver": NODE_VER}, headers=UA, timeout=60, verify=False)
        if r.status_code != 200:
            log(f"claim 실패 HTTP {r.status_code}"); return []
        d = r.json()
        if isinstance(d.get("llm"), dict): _SERVER_LLM.update(d["llm"]); _sync_imap_to_local(d["llm"]); _sync_turnstile_to_local(d["llm"]); _sync_contact_to_local(d["llm"])   # 서버 LLM·IMAP·Turnstile·번호 보관
        return d.get("candidates") or []
    except Exception as e:
        log(f"claim 오류: {e}"); return []

def _sync_imap_to_local(s):
    """서버가 내려준 IMAP을 노드 로컬 config.json에 저장(2026-09-12). ★_imap_wait_verify/learn_signup_profile이
       load_config()로 IMAP을 직접 읽으므로, cfg 인자 반영만으론 안 되고 로컬 파일에 박아야 함. 값이 바뀔 때만 저장."""
    try:
        em=(s.get("imap_email") or "").strip(); pw=(s.get("imap_password") or "").strip()
        if not em or not pw: return
        c = app.load_config()
        if c.get("imap_email")==em and c.get("imap_password")==pw: return   # 이미 최신
        c["imap_email"]=em; c["imap_password"]=pw
        if s.get("imap_host"): c["imap_host"]=s["imap_host"]
        app.save_config(c)
        log("서버 IMAP(지메일) 로컬 반영 — cafe24 이메일인증 자동처리 활성")
    except Exception as e:
        log(f"IMAP 로컬반영 실패(무시): {str(e)[:60]}")


def _sync_contact_to_local(s):
    """서버가 내려준 발행 전화번호·브랜드를 노드 로컬 config.json에 저장(2026-12-01 대표님 '노드 발행글 번호가
       기본값 8275-5736으로 나옴'): pick_phone/_local_brand가 load_config()로 직접 읽어서, 노드 로컬 기본값을
       쓰지 않게 관제실의 실제 번호를 로컬에 박는다(IMAP 패턴). 값이 바뀔 때만 저장."""
    try:
        ph=(s.get("phone") or "").strip()
        if not ph: return
        c = app.load_config(); changed=False
        if c.get("phone")!=ph: c["phone"]=ph; changed=True
        if s.get("phones") is not None and c.get("phones")!=s.get("phones"): c["phones"]=s.get("phones"); changed=True
        if s.get("brand") and c.get("brand")!=s.get("brand"): c["brand"]=s.get("brand"); changed=True
        if changed:
            app.save_config(c)
            log(f"서버 발행번호·브랜드 로컬 반영 — {ph}")
    except Exception as e:
        log(f"번호/브랜드 로컬반영 실패(무시): {str(e)[:60]}")


def _report(results):
    """가입·발행 결과를 서버에 회신 → 서버가 사이트등록·이력·claim해제 반영.
       ★502/타임아웃(서버 재시작·게이트웨이 순간오류)에도 결과가 유실되지 않게 재시도(최대 5회, 지수백오프)."""
    if not results:
        return
    for attempt in range(1, 6):
        try:
            r = requests.post(f"{SERVER}/api/pipeline/report?token={SERVER_TOKEN}",
                              json={"node_id": NODE_ID, "results": results}, headers=UA, timeout=60, verify=False)
            if r.status_code == 200:
                d = r.json()
                log(f"회신 완료: 반영 {d.get('applied',0)} · 발행가능 등록 {d.get('registered',0)}")
                return
            log(f"report 실패 HTTP {r.status_code} (시도 {attempt}/5)")
        except Exception as e:
            log(f"report 오류: {e} (시도 {attempt}/5)")
        if attempt < 5:
            time.sleep(min(5 * attempt, 20))   # 5·10·15·20초 백오프
    log("report 최종 실패 — 결과 유실(다음 배치에서 서버가 만료 회수 후 재처리)")


def _claim_sites(n):
    """★등록 Cafe24 사이트(집 IP 필요)를 서버에서 claim. 반환: 사이트 리스트(비번 포함).
       ★2026-09-24 claim 타임아웃 완화(대표님 '노드가 claim 자주 놓침'): 서버(Vultr)가 6워커 발행+발굴로
       순간 응답이 밀리면 30/60초 타임아웃에 claim을 놓쳐 그 사이클 발행 0이 됐음(로그 'Read timed out').
       → 타임아웃 45초 + 타임아웃/네트워크 오류 시 1회 재시도(짧은 대기)로 순간 지연 흡수."""
    for _att in range(2):
        try:
            r = requests.post(f"{SERVER}/api/pipeline/claim-sites?token={SERVER_TOKEN}",
                              json={"node_id": NODE_ID, "n": n}, headers=UA, timeout=45, verify=False)
            if r.status_code != 200:
                return []
            d = r.json() or {}
            if isinstance(d.get("llm"), dict): _SERVER_LLM.update(d["llm"]); _sync_turnstile_to_local(d["llm"]); _sync_contact_to_local(d["llm"])   # 서버 LLM·Turnstile·번호 설정 보관
            return d.get("sites") or []
        except Exception:
            if _att < 1:
                time.sleep(3); continue   # 순간 지연 → 3초 후 1회 재시도
            return []
    return []


def _report_sites(results):
    """등록 Cafe24 사이트 로컬발행 결과 회신(재시도 포함)."""
    if not results: return
    for attempt in range(1, 4):
        try:
            r = requests.post(f"{SERVER}/api/pipeline/report-site?token={SERVER_TOKEN}",
                              json={"node_id": NODE_ID, "results": results}, headers=UA, timeout=60, verify=False)
            if r.status_code == 200:
                d = r.json(); log(f"Cafe24 회신: 반영 {d.get('applied',0)} · 발행성공 {d.get('passed',0)}"); return
        except Exception:
            pass
        if attempt < 3: time.sleep(5 * attempt)


def _process_site(s, cfg):
    """등록 Cafe24 사이트 1개를 로컬크롬으로 로그인·발행(app.py cafe24 엔진 경유). 반환: report용 dict.
       ★비번은 site dict 안에서만 쓰고 로그엔 남기지 않는다."""
    _apply_llm(cfg)   # 서버 설정탭의 LLM(제공자·키·모델)을 로컬 config보다 우선 적용
    sid = s.get("id"); base = str(s.get("site_url") or "").rstrip("/")
    name = s.get("name") or base
    # ★노드 발행 전담(2026-09-14): 서버가 넘긴 실제 platform을 쓴다(예전엔 cafe24 하드코딩이라
    #   그누보드 등록 사이트도 cafe24 엔진으로 발행 시도→'글쓰기 페이지 못찾음' 실패).
    _plat = s.get("platform") or "gnuboard"
    site = {"id": sid or "pcsite", "site_url": base, "platform": _plat,
            "bo_table": s.get("bo_table") or ("1" if _plat=="cafe24" else "free"), "name": name,
            "mb_id": s.get("mb_id", ""), "mb_pass": s.get("mb_pass", ""),
            "write_entry_url": s.get("write_entry_url", ""), "article_board_name": s.get("article_board_name", ""),
            # ★verified_post_url 전달(2026-09-19 kuspoon 실측): 서버 claim 페이로드엔 넣었는데 여기서 site dict로 옮길 때 빠져
            #   엔진의 board_no 짝맞춤(_extract_board_pairs)이 노드에선 계속 빈 값 → /board/free/write.html부터 헛순회.
            "verified_post_url": s.get("verified_post_url", ""),
            # ★posting_authorized 전달(2026-12-01 실측: 노드가 claim한 사이트 전부 do_post에서 '승인 필요' 보류=발행0):
            #   claim-sites는 posting_authorized=True 사이트만 주는데 site dict로 옮길 때 빠져 do_post 게이트에 걸렸다.
            "posting_authorized": True,
            "login_required": bool(s.get("login_required"))}
    res = {"site_id": sid, "ok": False, "result_url": "", "msg": ""}
    try:
        # ★작업실 이력 유지(2026-09-15 대표님 '노드 발행+작업실 이력 유지'): 서버가 claim 때 배정한
        #   작업실 키워드(kw)·작업실명이 있으면 그걸로 발행하고 회신에 실어 서버 이력이 작업실별로 쌓이게 한다.
        #   없으면(구버전/후보) 기존대로 통합풀 랜덤.
        _srv_kw = s.get("kw") if isinstance(s.get("kw"), dict) else {}   # ★서버 kw는 dict만 신뢰(튜플→JSON배열 방어)
        if _srv_kw.get("지역") or _srv_kw.get("서비스") or _srv_kw.get("_main"):
            kw = _srv_kw   # ★지역/서비스 조합이든 _main_only(메인 한 줄) 조합이든 그대로 generate_article로 — app이 두 형식 다 처리(2026-12-01 수정)
        else:
            pool = app.collect_all_keywords()
            # ★인천노래방 폴백 제거(2026-09-29 대표님 '인천노래방 테스트용으로 계속되냐'): 서버가 kw를 안
            #   실어준 사이트에서, 노드 로컬엔 작업실(workrooms.json)이 없어 collect_all_keywords가 빈 풀 →
            #   {인천/노래방} 고정 폴백으로 엉뚱한 '인천노래방'이 대량 발행됐음(마사지 워커까지). 이제 kw도
            #   pool도 없으면 억지 발행하지 말고 이 사이트를 건너뛴다(정상 글은 서버가 kw 실어준 사이트로 계속).
            if pool:
                kw = app.pick_keywords(pool, cfg)
            else:
                res["msg"] = "키워드 없음(서버 kw 미배정+로컬 풀 빔) — 인천노래방 폴백 대신 스킵"
                return res
        # ★작업실 이미지 사용(2026-09-18 대표님 '저장해둔 이미지 쓰라했는데 랜덤이미지 나옴'): 이미지·작업실
        #   데이터는 서버 data/에만 있고 노드 로컬엔 없으므로, 서버가 claim때 실어보낸 image_urls(그 작업실
        #   저장이미지 절대URL)를 generate_article에 직접 넘긴다. 없으면 이미지 없이(picsum 랜덤 폴백 안 함).
        html, title = app.generate_article(kw, cfg, unique=True,
                                           workroom_id=s.get("workroom_id") or None,
                                           image_urls=s.get("image_urls") or None)
        res.update({"title": title, "region": kw.get("지역", "") or kw.get("_main",""), "service": kw.get("서비스", ""),
                    "workroom_id": s.get("workroom_id",""), "workroom_name": s.get("workroom_name","")})   # 서버 이력(작업실별)용
        ok, msg = app.do_post(site, title, html, skip_login=False)   # 저장 계정으로 로그인 발행
        # ★로그인 필요 사이트 자동가입 후 발행(대표님 지시 2026-09-14): 저장 계정이 없거나 로그인폼이라
        #   'wr_subject 없음/로그인 필요'로 실패하면, 자동가입→그 세션으로 재발행. 성공하면 계정을 서버에 저장.
        import re as _re
        # ★자동가입 재시도 낭비 차단(2026-09-18 대표님 '실패 원인 다 잡아 성공률↑'): 타임아웃 87건 중 62건이
        #   '등록사이트 재발행'인데, 계정없는 로그인필요 사이트에 매 사이클 자동가입을 재시도해 60초씩 낭비
        #   (점토벽돌 fs=137 = 137번 헛시도). 서버가 signup_exhausted 마킹한 사이트는 자동가입 스킵 → 즉시 실패반환.
        _signup_exhausted = bool(site.get("signup_exhausted"))
        _need_signup = (not ok) and (not str(site.get("mb_id") or "").strip()) and (not _signup_exhausted) and \
            _re.search(r'(로그인이? 필요|wr_subject.*없음|글쓰기 폼.*없음|비회원 글쓰기 불가|권한이? 없)', str(msg))
        if _need_signup:
            try: app.reset_driver()
            except Exception: pass
            time.sleep(1)
            log(f"[등록 자동가입] {name} — 로그인 필요 → 자동가입 시도")
            try:
                ok_su, msg_su = app.auto_signup_guarded(site, submit=True)
            except Exception as _e:
                ok_su, msg_su = False, str(_e)[:60]
            if ok_su and site.get("mb_id"):
                # 가입 직후 로그인 세션 그대로 재발행(재로그인이 세션 깨는 것 방지)
                ok, msg = app.do_post(site, title, html, skip_login=(_plat != "cafe24"))
                if ok:
                    # 새 계정을 서버에 저장(다음부턴 로그인만)
                    res["new_mb_id"] = site.get("mb_id", ""); res["new_mb_pass"] = site.get("mb_pass", "")
                    log(f"[등록 자동가입 성공] {name} — {site.get('mb_id','')} 계정으로 발행")
            else:
                log(f"[등록 자동가입 실패] {name} — {str(msg_su)[:60]}")
                msg = f"{msg} · 자동가입: {str(msg_su)[:50]}"
                res["signup_failed"] = True   # 서버가 signup_fail_count 누적 → 임계 넘으면 signup_exhausted 마킹
        _tag = 'Cafe24' if _plat=='cafe24' else '등록'
        if ok and str(msg).startswith(("http://", "https://")):
            res.update({"ok": True, "result_url": msg}); log(f"[{_tag} 발행성공] {name} → {msg}")
        elif ok:
            res.update({"ok": True, "result_url": ""}); log(f"[{_tag} 발행성공] {name} — {str(msg)[:40]}")
        else:
            res["msg"] = str(msg)[:120]; log(f"[{_tag} 발행실패] {name} — {str(msg)[:80]}")
    except Exception as e:
        res["msg"] = f"예외:{str(e)[:80]}"; log(f"[등록 예외] {name} — {str(e)[:70]}")
    finally:
        try: app.reset_driver()
        except Exception: pass
    return res


def _process_one(cand, cfg, pool):
    """후보 1개를 PC 크롬으로 가입·발행테스트(app.py 엔진). auto_pipeline_once의 _proc 로직과 동일.
       반환: report용 result dict."""
    _apply_llm(cfg)   # 서버 설정탭의 LLM(제공자·키·모델)을 로컬 config보다 우선 적용
    cid = cand.get("id")
    name = cand.get("board_name") or cand.get("domain") or (cand.get("url", "") or "")[:30]
    # 발행 엔진이 기대하는 site dict를 후보로 구성(_proc와 동일)
    import re as _re
    _curl = cand.get("url", "")
    m = _re.match(r"(https?://[^/]+)", _curl); base = m.group(1) if m else _curl
    tmp = {"id": "cand_" + str(cid), "site_url": base, "platform": cand.get("platform", "gnuboard"),
           "posting_authorized": cand.get("posting_authorized") is True,   # ★서버 claim은 승인된 후보만 주는데(app.py elig posting_authorized is True) tmp로 옮길 때 빠져 do_post가 전부 '승인 필요' 보류하던 버그(2026-11-10). 서버 _proc(app.py:10154)와 동일하게 전달.
           "bo_table": cand.get("bo_table") or "free", "name": name, "mb_id": "", "mb_pass": ""}
    # ★Cafe24: 처음 발굴한 글목록 URL을 진입점으로(대표님 지시 2026-09-11). write.html 추측→404 방지.
    if cand.get("platform") == "cafe24":
        _am = _re.search(r"/(?:article|board)/([^/]+)/(\d+)/", _curl)
        if _am and _am.group(1).lower() not in ("write", "list", "read", "view", "product", "free"):
            tmp["article_board_name"] = _am.group(1); tmp["bo_table"] = _am.group(2)
            tmp["write_entry_url"] = base + f"/board/{_am.group(1)}/{_am.group(2)}/"
        elif _curl:
            tmp["write_entry_url"] = _curl
    res = {"cand_id": cid, "ok": False, "result_url": "", "mb_id": "", "mb_pass": "",
           "bo_table": tmp["bo_table"], "msg": "", "is_temp": False}
    try:
        kw = app.pick_keywords(pool, cfg) if pool else {"지역": "인천", "서비스": "셔츠룸", "브랜드": app._local_brand("인천","셔츠룸")}   # 인천홍마니 폴백 제거(2026-09-25)
        # 후보(미승격)엔 작업실이 대개 없지만, 있으면 그 작업실 저장 이미지 사용(없으면 None→이미지 없이 or 전역풀).
        html, title = app.generate_article(kw, cfg, unique=True, workroom_id=cand.get("workroom_id") or None)
        _just_signed = False
        _login_first = bool(cand.get("login_required")) and not cand.get("write_form")
        if _login_first:
            ok_su, msg_su = app.auto_signup_guarded(tmp, submit=True)
            if ok_su:
                _just_signed = True
                res["mb_id"] = tmp.get("mb_id", ""); res["mb_pass"] = tmp.get("mb_pass", "")
            else:
                res["msg"] = f"자동가입 실패: {str(msg_su)[:80]}"
                log(f"[가입실패] {name} — {str(msg_su)[:70]}")
                return res
        # ★cafe24는 가입 직후여도 skip_login=False로 실제 로그인해야 함(2026-09-12 실측): 가입완료 세션과 write.html
        #   접근 세션이 별개라, 재로그인을 건너뛰면 write가 member/login.html로 튕겨 '글쓰기 페이지 못찾음/404'로 죽었음
        #   (로그인튕김 59 vs 폼진입 2). ★2026-09-12 재수정: cafe24도 가입 직후 세션이 살아있으면 그 세션 재사용(mereta는
        #   재로그인하면 secur_check 등으로 깨짐). skip_login=_just_signed로 넘기고, do_post가 세션 죽었으면 알아서 로그인.
        ok, msg = app.do_post(tmp, title, html, skip_login=_just_signed)
        # write가 로그인으로 튕기면 가입 후 1회 재시도. ★Cafe24는 '글쓰기 페이지 못찾음'도 대개 로그인 필요이므로
        #   그 사유도 자동가입 트리거에 포함(대표님 지시 2026-09-11 '각 사이트 자동가입').
        _need_signup = _re.search(r"(로그인이 필요|로그인 실패|로그인 화면|권한이 없|권한 없)", str(msg)) or \
                       (tmp.get("platform")=="cafe24" and ("글쓰기 페이지 못찾음" in str(msg) or "게시판번호" in str(msg)))
        if (not ok) and (not tmp.get("mb_id")) and _need_signup:
            app.reset_driver(); time.sleep(1)
            ok_su, msg_su = app.auto_signup_guarded(tmp, submit=True)
            if ok_su:
                res["mb_id"] = tmp.get("mb_id", ""); res["mb_pass"] = tmp.get("mb_pass", "")
                # 재가입 후에도 cafe24는 실제 로그인(위와 같은 이유)
                ok, msg = app.do_post(tmp, title, html, skip_login=(tmp.get("platform") != "cafe24"))
            else:
                msg = f"{msg} · 자동가입 실패: {str(msg_su)[:60]}"
        result_url = msg if (ok and str(msg).startswith(("http://", "https://"))) else ""
        if ok and result_url:
            res.update({"ok": True, "result_url": result_url, "bo_table": tmp.get("bo_table")})
            log(f"[발행성공] {name} → {result_url}")
        elif ok:
            res["msg"] = "결과 URL 없음"; log(f"[URL없음] {name}")
        else:
            reason, _, is_temp = app.classify_fail(msg)
            res["msg"] = str(msg)[:90]; res["is_temp"] = bool(is_temp)
            log(f"[발행실패] {name} — {str(msg)[:70]}")
    except Exception as e:
        res["msg"] = f"처리 예외: {str(e)[:80]}"; res["is_temp"] = True
        log(f"[예외] {name} — {str(e)[:70]}")
    finally:
        try: app.reset_driver()
        except Exception: pass
    return res


def _safe_workers(requested):
    """동시 크롬 수 결정. --workers 지정 시 그대로(1~8). 미지정이면 메모리 여유 기반 보수적 산정.
       ★크롬 크래시(GetHandleVerifier·빈 Message) 원인 규명(2026-09-13 대표님 '다 해결'): 사이트 자체는
       정상 로드되는데 동시 4~6개 크롬이 가입/발행하며 메모리 압박→프로세스 급사. 크롬 1개 발행중 ~0.7~1GB.
       여유 메모리에 맞춰 2~4개로 낮춰 크래시를 줄인다(처리량보다 안정성 우선 — hang/크래시로 0건 나던 것 방지)."""
    if requested:
        return max(1, min(8, int(requested)))
    try:
        import psutil
        avail_mb = psutil.virtual_memory().available // (1024 * 1024)
        # 크롬 1개당 ~1GB 여유 필요 가정. 여유가 6GB+면 4, 4GB+면 3, 그 이하면 2. 하한 2.
        if avail_mb > 6000: return 4
        if avail_mb > 4000: return 3
        return 2
    except Exception:
        return 2


def _force_local_chrome():
    """Bright Data(Scraping Browser·Web Unlocker·프록시)를 노드 로컬 config에서 영구 OFF.
       ★근본원인(2026-09-11 대표님 '카페24 왜 안되냐/오류 계속뜸'): do_post·cafe24_post가 내부에서
       app.load_config()를 다시 읽어 sbr_enabled를 보는데, 노드 로컬 config에 SBR endpoint가 남아 있으면
       webdriver.Remote(SBR)로 접속→계정 정지된 Bright Data가 'Wrong customer name'으로 거부→발행 0.
       Bright Data는 계정정지로 폐기했고 PC 로컬크롬이 실제 IP로 CF를 넘으므로, 노드에선 항상 로컬크롬만 쓴다.
       save_config로 박아 넣어야 이후 어디서 load_config()가 불려도 OFF가 유지된다."""
    try:
        c = app.load_config(); changed = False
        for k in ("sbr_enabled", "unlocker_enabled", "proxy_enabled"):
            if c.get(k):
                c[k] = False; changed = True
        if changed:
            app.save_config(c)
            log("⚠ Bright Data(SBR·Unlocker·프록시) 로컬 강제 OFF — 로컬크롬만 사용(Wrong customer name 방지)")
    except Exception as e:
        log(f"로컬크롬 강제 설정 실패(무시): {str(e)[:60]}")

def run(once=False, workers=None, idle=30):
    _force_local_chrome()
    cfg = app.load_config()
    n = _safe_workers(workers)
    log(f"PC 발행노드 시작 — node_id={NODE_ID} · 서버={SERVER} · 동시 {n}개")
    # ★하트비트 백그라운드 스레드(2026-11-10 '노드 0건 발행' 실측 — watchdog이 정상 긴 배치를 행으로 오판):
    #   기존엔 run() 루프 '꼭대기'에서만 .node_heartbeat 기록 → 배치가 STALE(300초)을 넘기면
    #   (후보25·워커3 → 데드라인 최대 2500초) watchdog이 발행 중인 노드를 죽여 claim분 전멸(0건).
    #   → 20초마다 독립 기록. selenium/do_post는 I/O라 GIL을 풀어 이 스레드가 계속 돌다.
    #   프로세스가 '진짜' 얼면(OS 프리즈) 이 스레드도 못 돌아 heartbeat가 멈고 watchdog이 정상 복구.
    _HB_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.node_heartbeat')
    _hb_stop = threading.Event()
    def _hb_beat():
        _tick = 0
        while not _hb_stop.is_set():
            try:
                with open(_HB_FILE, 'w', encoding='utf-8') as _f: _f.write(str(int(time.time())))
            except Exception: pass
            # ★서버 생존 하트비트(2026-12-01 대표님 'PC 24시간 켜뒀는데 끊김 뜬다'): 60초마다 서버에 생존신호 →
            #   발행 배치가 길거나 할 일이 없어(claim/report를 안 해도) 관제실에 항상 '온라인' 표시. action은 비워
            #   보내 마지막 상태(발행 N곳 등)는 유지(_node_beat는 action 비면 last만 갱신).
            _tick += 1
            if _tick % 3 == 0:
                try:
                    requests.post(f"{SERVER}/api/pipeline/node-beat?token={SERVER_TOKEN}",
                                  json={"node_id": NODE_ID}, headers=UA, timeout=15, verify=False)
                except Exception: pass
            _hb_stop.wait(20)
    threading.Thread(target=_hb_beat, name='node-heartbeat', daemon=True).start()
    _last_prof_clean = 0.0
    _last_orphan_kill = [0.0]
    _last_orphan_sweep = [0.0]
    while True:
        try:
            # ★자동재시작 heartbeat(2026-09-26 대표님 '노드 자동재시작' — 사무실 노트북 5대 무인운영):
            #   루프마다 타임스탬프 파일 기록. watchdog.bat가 이 파일이 N분 이상 안 바뀌면(=행) 파이썬을
            #   kill하고 재시작한다. 프로세스가 죽는 것뿐 아니라 '살아있는데 멈춘(행)' 상태도 복구.
            try:
                with open(os.path.join(os.path.dirname(os.path.abspath(__file__)),'.node_heartbeat'),'w',encoding='utf-8') as _hb:
                    _hb.write(str(int(time.time())))
            except Exception: pass
            cfg = app.load_config()
            pool = app.collect_all_keywords()
            # ★임시 크롬프로필 누수 정리(10분마다, 20분+ 미사용분만) — 디스크 참으로 인한 발행 전멸 방지.
            # ★디스크 압박 즉시정리(2026-09-30 대표님 '문제 전부 조치' — 디스크 0.25GB로 노드 10시간 정지 실측):
            #   여유 1GB 미만이면 10분 간격을 안 기다리고 60초+ 미변경 프로필 전부 정리 + 좀비크롬 kill.
            #   그래도 0.5GB 미만이면 이번 루프 발행을 건너뛰어(60초 대기) 프로필 폭주→'No space left'로
            #   가입·발행·prefs 쓰기까지 전멸하는 걸 막는다(디스크 회복되면 자동 재개).
            try:
                import shutil as _shu
                _free_gb = _shu.disk_usage(os.path.dirname(os.path.abspath(__file__))).free / (1024 ** 3)
            except Exception:
                _free_gb = 99.0
            if _free_gb < 1.0:
                _rm = _cleanup_stale_chrome_profiles(older_than_sec=60)
                _kill_orphan_chrome()
                _last_prof_clean = time.time()
                try: _free_gb = _shu.disk_usage(os.path.dirname(os.path.abspath(__file__))).free / (1024 ** 3)
                except Exception: pass
                log(f"[디스크부족] 여유 {_free_gb:.2f}GB — 크롬프로필 {_rm}개 즉시정리")
                if _free_gb < 0.5:
                    log("[디스크부족] 0.5GB 미만 — 이번 루프 발행 건너뜀(60초 대기, 프로필 폭주 방지)")
                    time.sleep(60)
                    continue
            elif time.time() - _last_prof_clean > 600:
                _last_prof_clean = time.time()
                _rm = _cleanup_stale_chrome_profiles()
                if _rm: log(f"임시 크롬프로필 {_rm}개 정리(디스크 누수 방지)")
            # ★루프-탑 좀비 크롬 정리(2026-09-18 대표님 '동시6 실측': idle 정리만으론 부족 — 후보 백로그가
            #   커서 노드가 계속 바빠 idle 분기에 안 닿으면 orphan(41개까지 관측)이 무한 누적→메모리 압박→
            #   동시성 상향이 오히려 크래시로 역효과. 배치와 배치 사이(다음 claim 직전)엔 발행 중 크롬이 없어야
            #   하므로, 크롬 수가 동시수+2를 넘고 마지막 정리 후 180초 지났으면 loop-top에서 강제 정리.
            #   기존 배치-타임아웃 taskkill(진행 중 워커 있을 때도 kill)과 동일한 확립된 거동이라 안전.
            if time.time() - _last_orphan_sweep[0] > 180:
                _last_orphan_sweep[0] = time.time()
                try:
                    import subprocess as _sp
                    _cn = _count_bot_chrome()
                except Exception: _cn = 0
                if _cn > n + 2:
                    _kill_orphan_chrome()
                    log(f"배치간 좀비 크롬 정리 — {_cn}개 종료(동시 {n})")
            # ① 등록 사이트 발행(★노드 발행 전담 2026-09-14 대표님 지시: 서버엔 ddddocr 없어 kcaptcha 못 풂 →
            #    노드가 등록 사이트 전부를 무료 OCR로 발행). node_publish_all이면 동시 n곳, 아니면 기존처럼 소수.
            _site_n = n if cfg.get('node_publish_all', True) else min(2, n)
            sites = _claim_sites(_site_n)
            if sites:
                log(f"등록 사이트 {len(sites)}곳 로컬발행(무료OCR)")
                # 동시 처리(병렬) — 배치 타임아웃으로 hang 방어.
                _sres = []; _slock = threading.Lock(); _sthreads = []
                def _sw(_s):
                    r = _process_site(_s, cfg)
                    with _slock: _sres.append(r)
                for _s in sites:
                    _t = threading.Thread(target=_sw, args=(_s,), name=f"SITE-{str(_s.get('id',''))[:6]}", daemon=True)
                    _t.start(); _sthreads.append(_t)
                _sdead = time.time() + max(300, 300 * len(sites) // max(1, n))
                for _t in _sthreads:
                    _left = _sdead - time.time()
                    if _left <= 0: break
                    _t.join(timeout=_left)
                if [t for t in _sthreads if t.is_alive()]:
                    try: app.quit_all_drivers()
                    except Exception: pass
                    import subprocess as _sp
                    try:
                        _kill_bot_chrome()   # ★자동화 크롬만(개인 크롬 보호)
                    except Exception: pass
                _report_sites(_sres)
            # ② 미등록 후보 가입·발행테스트(동시 n).
            cands = _claim(n)
            if not cands and not sites:
                if once:
                    log("claim할 후보 없음 — 종료(--once)"); break
                # ★idle이면 좀비 크롬 정리(정상적으로 크롬 0이어야 함). 5분에 1회로 스로틀.
                if time.time() - _last_orphan_kill[0] > 300:
                    _last_orphan_kill[0] = time.time()
                    try:
                        import subprocess as _sp
                        _n = _count_bot_chrome()
                    except Exception: _n = 0
                    if _n > 0:
                        _kill_orphan_chrome()
                        log(f"idle 좀비 크롬 {_n}개 정리")
                log(f"대기 후보 없음 — {idle}초 후 재시도"); time.sleep(idle); continue
            if cands:
                log(f"{len(cands)}곳 claim — 가입·발행 시작(동시 {n})")
                results = []; lock = threading.Lock(); threads = []
                def _w(c):
                    r = _process_one(c, cfg, pool)
                    with lock: results.append(r)
                for c in cands:
                    t = threading.Thread(target=_w, args=(c,), name=f"NODE-{str(c.get('id',''))[:6]}", daemon=True)
                    t.start(); threads.append(t)
                # ★배치 전체 타임아웃(대표님 '발행가능 떴다 사라짐' 실측 중 노드 10분 hang 발견 2026-09-13):
                #   워커 하나가 do_post/selenium에서 무한 hang하면 t.join()(무제한)이 노드 전체를 멈춰 세웠음.
                #   사이트당 최대 300초 예산으로 배치 전체 데드라인을 두고, 넘긴 스레드는 daemon이라 버리고 진행.
                #   버려진 후보는 서버 claim TTL 만료로 자동 회수돼 다음에 다시 잡힌다.
                _batch_deadline = time.time() + max(300, 300 * len(cands) // max(1, n))
                for t in threads:
                    _left = _batch_deadline - time.time()
                    if _left <= 0: break
                    t.join(timeout=_left)
                _alive = [t.name for t in threads if t.is_alive()]
                if _alive:
                    log(f"⚠ 배치 타임아웃 — hang 워커 {len(_alive)}개 버리고 진행({','.join(_alive)[:60]})")
                    # ★좀비 크롬 정리(2026-09-13): hang 워커는 daemon이라 못 죽이지만, 그 드라이버를 모두 quit해
                    #   크롬 프로세스가 쌓여 메모리를 먹고 다음 배치까지 hang시키던 악순환을 끊는다.
                    try:
                        _qn = app.quit_all_drivers() if hasattr(app,'quit_all_drivers') else 0
                        log(f"  좀비 드라이버 {_qn}개 정리")
                    except Exception: pass
                    # 하드 백스톱: OS 레벨에 남은 크롬/드라이버 강제 종료(Windows)
                    try:
                        import subprocess as _sp
                        _kill_bot_chrome()   # ★자동화 크롬만(개인 크롬 보호)
                    except Exception: pass
                _report(results)
            if once:
                log("배치 1회 완료 — 종료(--once)"); break
        except KeyboardInterrupt:
            log("중단(Ctrl+C) — 종료"); break
        except Exception as e:
            log(f"루프 오류: {e} — 15초 후 계속"); time.sleep(15)


#  ═══════════════ 한국 IP 발굴 수집기(2026-11-17) ═══════════════
#  서버(Hetzner)는 Brave 크레딧 0 + Bing/DDG/Google이 서버 IP엔 결과 0(차단/JS셸)이라 신규 발굴이 0에 수렴.
#  노드는 한국 주거 IP라 Google(크롬 렌더링)이 깊은 한국 게시판 색인을 땀 → 신규 게시판 URL만
#  서버 /api/candidates/ingest로 보낸다(source='pc', 서버가 검수·발행테스트).
#  Google은 크롬 필요(JS 렌더링)·Bing은 HTTP 보조(크롬 없어도 됨).
import re as _dre, json as _djson, random as _drandom, urllib.parse as _duparse, base64 as _db64

_DISC_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
_DISC_BLACK = ('naver.', 'daum.net', 'google.', 'youtube.', 'facebook.', 'instagram.',
               'tistory.com', 'blog.', 'bing.com', 'microsoft', 'msn.com', 'wikipedia.',
               'namu.wiki', 'kakao.', 'tiktok.', 'twitter.', 'x.com', 'pinterest.',
               'zhihu', 'gstatic', 'gov.kr', 'go.kr')   # 공공기관은 홍보 부적합·검수에서 어차피 탈락
_DISC_BOARD = ('/bbs/board.php', 'bo_table=', '/board/', 'mid=', '/zboard/',
               'write.php', '/g5/', 'board_no=', '/community')
_DISC_CURSOR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.discover_cursor')


def _disc_get_queries():
    """서버에서 발굴 쿼리 + known/rejected 도메인을 받는다(서버와 단일 소스)."""
    try:
        r = requests.get(f"{SERVER}/api/discovery/queries?token={SERVER_TOKEN}",
                         headers=UA, timeout=60, verify=False)
        if r.status_code != 200:
            log(f"[발굴] 쿼리 수신 실패 HTTP {r.status_code}"); return [], set(), set()
        j = r.json()
        if not j.get('ok'):
            log(f"[발굴] 쿼리 수신 실패: {str(j.get('error'))[:80]}"); return [], set(), set()
        qs = j.get('queries') or []
        known = set(j.get('known_domains') or [])
        rej = set(j.get('rejected_domains') or [])
        return qs, known, rej
    except Exception as e:
        log(f"[발굴] 쿼리 수신 오류: {str(e)[:80]}"); return [], set(), set()


def _disc_domain(u):
    try: return (_duparse.urlparse(u).netloc or '').lower().lstrip('www.')
    except Exception: return ''


def _disc_boardish(u):
    lu = u.lower()
    if any(b in lu for b in _DISC_BLACK): return False
    return any(p in lu for p in _DISC_BOARD)


def _disc_fetch(url, timeout=20):
    try:
        r = requests.get(url, headers={'User-Agent': _DISC_UA,
                         'Accept-Language': 'ko-KR,ko;q=0.9,en;q=0.5'},
                         timeout=timeout, verify=False)
        return r.text or '' if r.status_code == 200 else ''
    except Exception:
        return ''


def _disc_search_bing(query, pages=1):
    """Bing을 한국 IP로 검색(보조). 결과를 직접 <h2><a>·추적 리다이렉트(&u=a1<b64>)에서 추출."""
    out = []
    for p in range(pages):
        first = 1 + p * 10
        u = ('https://www.bing.com/search?q=' + _duparse.quote(query)
             + f'&first={first}&setlang=ko&cc=kr&count=20')
        h = _disc_fetch(u)
        if not h: continue
        for m in _dre.findall(r'<h2>\s*<a[^>]+href="(https?://[^"]+)"', h):
            out.append(m)
        for m in _dre.findall(r'[?&]u=a1([A-Za-z0-9_\-]+)', h):
            try:
                s = m + '=' * (-len(m) % 4)
                dec = _db64.urlsafe_b64decode(s).decode('utf-8', 'ignore')
                if dec.startswith('http'): out.append(dec)
            except Exception: pass
        time.sleep(_drandom.uniform(1.2, 2.6))
    return out


def _disc_search_google_browser(driver, query, pages=2):
    """★Google을 노드의 실제 크롬(한국 주거 IP)으로 검색. Google은 순수 HTTP엔 JS셸만 주므로
       브라우저 렌더링이 필수. 서버(데이터센터 IP)는 절대 못 얻는 깊은 한국 게시판 색인을 땀.
       반환: (url리스트, ok). ok=False면 캡차/동의 차단 감지 → 이번 사이클 Google 중단."""
    out = []
    for p in range(pages):
        start = p * 10
        u = ('https://www.google.com/search?q=' + _duparse.quote(query)
             + f'&num=20&hl=ko&gl=kr&start={start}')
        try:
            driver.get(u)
        except Exception:
            return out, True
        time.sleep(_drandom.uniform(1.8, 3.2))
        cur = ''
        try: cur = (driver.current_url or '').lower()
        except Exception: pass
        if '/sorry/' in cur or 'consent.google' in cur or 'captcha' in cur:
            return out, False       # 구글 차단 — 중단 신호(Bing으로 폴백)
        try:
            links = driver.execute_script(
                "return Array.from(document.querySelectorAll('a[href^=\"http\"]')).map(function(a){return a.href;});") or []
            out.extend(links)
        except Exception:
            pass
    return out, True


def discover_run(once=False, idle=45, batch=40):
    """★한국 IP 발굴 루프: 서버 쿼리를 회전 슬라이스로 받아 Google(크롬)+Bing(HTTP) 검색 →
       신규 게시판 URL만 서버 ingest. 서버가 최종 검수(screen)·발행테스트하므로 노드는 수집만.
       Google 렌더링에 크롬 필요(발행노드와 동일 환경). Bing은 크롬 없이도 보조로 동작."""
    log(f"한국IP 발굴노드 시작 — node_id={NODE_ID} · 서버={SERVER} · 배치 {batch}쿼리/사이클")
    sent_session = set()
    while True:
        try:
            qs, known, rej = _disc_get_queries()
            if not qs:
                log("[발굴] 쿼리 0개 — 60초 후 재시도"); time.sleep(60)
                if once: break
                continue
            # 회전 커서(재시작해도 이어감) — 매 사이클 batch개씩 다른 구간 검색
            try: cur = int(open(_DISC_CURSOR).read().strip())
            except Exception: cur = 0
            cur %= len(qs)
            slice_qs = [qs[(cur + i) % len(qs)] for i in range(min(batch, len(qs)))]
            try: open(_DISC_CURSOR, 'w').write(str((cur + len(slice_qs)) % len(qs)))
            except Exception: pass

            # 크롬 1개를 사이클 내내 재사용(Google 렌더링용). 실패하면 Bing만 사용.
            driver = None; google_ok = True
            try:
                driver = app.get_driver()
            except Exception as e:
                google_ok = False
                log(f"[발굴] 크롬 준비 실패({str(e)[:50]}) — 이번 사이클 Bing만 사용")

            found, pushed, g_blocked = [], 0, False
            try:
                for q in slice_qs:
                    urls = []
                    if driver is not None and google_ok and not g_blocked:
                        g, ok = _disc_search_google_browser(driver, q, pages=2)
                        urls += g
                        if not ok:
                            g_blocked = True
                            log("[발굴] Google 차단 감지 — 이번 사이클 나머지는 Bing만")
                    urls += _disc_search_bing(q, pages=1)   # Bing은 보조(한국결과 약하나 공짜)
                    for u in urls:
                        u = u.split('#')[0].strip()
                        if not _disc_boardish(u): continue
                        dom = _disc_domain(u)
                        if not dom or dom in known or dom in rej: continue
                        if u in sent_session: continue
                        found.append(u); sent_session.add(u)
                    if len(found) >= 100:
                        pushed += _disc_ingest(found[:100]); found = found[100:]
            finally:
                if driver is not None:
                    try: app.reset_driver()
                    except Exception: pass
            if found:
                pushed += _disc_ingest(found)
            log(f"[발굴] 사이클 완료 — 쿼리 {len(slice_qs)}개 검색 · 신규 게시판 {pushed}개 서버전송 "
                f"(커서 {cur}→{(cur + len(slice_qs)) % len(qs)}/{len(qs)})")
            if once: break
            time.sleep(max(10, idle))
        except KeyboardInterrupt:
            log("발굴 중단(Ctrl+C)"); break
        except Exception as e:
            log(f"[발굴] 루프 오류: {str(e)[:80]} — 30초 후 계속"); time.sleep(30)


def _disc_ingest(urls):
    """신규 URL을 서버 ingest로 전송(≤100). 반환: 전송 개수(서버 수신 기준)."""
    urls = list(dict.fromkeys([u for u in urls if u.startswith('http')]))[:100]
    if not urls: return 0
    try:
        r = requests.post(f"{SERVER}/api/candidates/ingest?token={SERVER_TOKEN}",
                         json={'urls': urls, 'node_id': NODE_ID}, headers=UA,
                         timeout=90, verify=False)
        if r.status_code != 200:
            log(f"[발굴] ingest 실패 HTTP {r.status_code}"); return 0
        return len(urls)
    except Exception as e:
        log(f"[발굴] ingest 오류: {str(e)[:80]}"); return 0


def cafe24_test(url, mb_id="", mb_pass=""):
    """★Cafe24 로컬크롬 발행 테스트(대표님 지시 2026-09-09 'PC 로컬크롬로 Cafe24 뚫기').
       Bright Data 없이 PC 실제 IP·실제 크롬으로 CF 통과 + (계정 주면)로그인 + 실제 글1건 발행 검증.
       계정(--id/--pw)을 주면 로그인 발행, 안 주면 비회원/CF만 확인. (서버 claim 안 기다리고 직접 URL 지정.)"""
    import re as _re
    m = _re.match(r"(https?://[^/]+)", url); base = m.group(1) if m else url
    cfg = app.load_config()
    if cfg.get("sbr_enabled"):
        log("⚠ 로컬 config에 sbr_enabled=True — 로컬크롬 테스트 위해 이번 실행만 강제 OFF")
        cfg["sbr_enabled"] = False
    # bo_table 추출. /article/{명}/{no}/ 또는 /board/{명}/{no}/ SEO-URL, ?board_no=·bo_table= 지원.
    #  ★2026-09-11 버그수정: /board/상품-qa/6/ 이 매칭 안 돼 board_no=1로 잘못 파싱됐음(대표님 실측).
    bo = ""; art_name = ""
    am = _re.search(r"/(?:article|board)/([^/]+)/(\d+)/", url)
    if am and am.group(1).lower() not in ("write", "list", "read", "view", "product", "free"):
        art_name = am.group(1); bo = am.group(2)
    else:
        bm = _re.search(r"[?&]board_no=(\d+)", url) or _re.search(r"bo_table=([A-Za-z0-9_]+)", url)
        if bm: bo = bm.group(1)
    site = {"id": "cafe24test", "site_url": base, "platform": "cafe24",
            "bo_table": bo or "1", "name": base, "mb_id": mb_id, "mb_pass": mb_pass}
    # ★대표님이 지정한 '진짜 글쓰기 진입 링크'를 최우선 진입점으로(엔진 write_entry_url/article_board_name 재사용).
    #   /article/ 뿐 아니라 /board/{명}/{no}/ 도 진입링크로(대표님 지정 URL이 /board/상품-qa/6/).
    if url != base and ("/article/" in url or ("/board/" in url and art_name)):
        site["write_entry_url"] = url
        if art_name: site["article_board_name"] = art_name
    _login = bool(mb_id)
    log(f"Cafe24 로컬크롬 발행 테스트 — {base} (bo={site['bo_table']}) · {'계정 로그인' if _login else '비회원(계정없음)'}")
    log("크롬 띄우는 중... CF 통과 시도(실제 IP라 데이터센터보다 유리). 최대 1~2분.")
    try:
        kw = {"지역": "인천", "서비스": "노래방", "브랜드": app._local_brand("인천","노래방")}   # 인천홍마니 폴백 제거(2026-09-25)
        html, title = app.generate_article(kw, cfg, unique=True)
        ok, msg = app.cafe24_post(site, title, html, skip_login=not _login)  # 계정 주면 로그인 발행
        if ok and str(msg).startswith(("http://", "https://")):
            log(f"✅ 발행 성공! → {msg}")
            log("→ PC 로컬크롬이 이 Cafe24의 CF를 통과했습니다. Bright Data 불필요.")
        elif ok:
            log(f"△ 발행됐으나 결과 URL 불명: {str(msg)[:100]}")
        else:
            log(f"✗ 실패: {str(msg)[:140]}")
            low = str(msg).lower()
            if "just a moment" in low or "cloudflare" in low or "챌린지" in msg:
                log("→ CF를 아직 못 넘음. 크롬이 챌린지에 걸림(재시도/수동확인 필요).")
            elif "로그인" in msg or "권한" in msg:
                log("→ CF는 넘었으나 로그인 필요. 이 게시판은 계정이 있어야 발행 가능.")
    except Exception as e:
        log(f"✗ 예외: {str(e)[:140]}")
    finally:
        try: app.reset_driver()
        except Exception: pass
    # ★엔진 내부 진단로그 출력(대표님 'Cafe24 글쓰기 못찾음 더 파기'): app.py add_log는 로컬 logs.json에만
    #   쌓여 콘솔에 안 보인다 → 방금 시도의 Cafe24 관련 진단([Cafe24글쓰기시도]·[Cafe24폼진단] 등)을 뽑아 출력.
    try:
        import json as _j
        lg = _j.load(open(app.LOG_FILE, encoding="utf-8"))
        rel = [l for l in lg if any(k in l.get("msg","") for k in
               ["Cafe24", "글쓰기", "폼진단", "Turnstile", "로그인"])][-12:]
        if rel:
            log("──── 엔진 내부 진단(최근) ────")
            for l in rel: log(f"  {l.get('time','')} {l.get('msg','')[:150]}")
            log("────────────────────────────")
    except Exception as e:
        log(f"(진단로그 읽기 실패: {str(e)[:50]})")


def cafe24_inspect(url):
    """★Cafe24 사이트 구조 분석(대표님 지시 2026-09-09 '해당 사이트 로직에 맞게').
       로컬크롬으로 CF통과 후, 로그인폼·글쓰기 진입·게시판 구조의 실제 DOM을 뽑아
       cafe24_post 로직을 이 사이트에 맞출 근거를 만든다. 계정 불필요(구조만 관찰)."""
    from selenium.webdriver.common.by import By
    import re as _re, json as _json
    m = _re.match(r"(https?://[^/]+)", url); base = m.group(1) if m else url
    cfg = app.load_config()
    if cfg.get("sbr_enabled"): cfg["sbr_enabled"] = False
    d = app.get_driver(remote=False)
    out = {}
    def _grab(u, label):
        log(f"[{label}] 접속: {u}")
        try: d.get(u)
        except Exception: pass
        # CF 통과 대기
        t0 = time.time()
        while time.time() - t0 < 20:
            try:
                t = (d.title or "").lower()
                if not ("just a moment" in t or "attention" in t or "잠시" in t): break
            except Exception: pass
            time.sleep(0.7)
        info = {}
        try: info["title"] = d.title
        except Exception: info["title"] = "?"
        try: info["url"] = d.current_url
        except Exception: info["url"] = "?"
        # 로그인 관련 필드/버튼
        try:
            info["inputs"] = d.execute_script(
                "return Array.from(document.querySelectorAll('input')).slice(0,40).map(function(i){return (i.name||i.id||i.type||'?')+'['+i.type+']'});")
        except Exception as e: info["inputs"] = "js오류:"+str(e)[:40]
        # 글쓰기/로그인 버튼·링크
        try:
            info["buttons"] = d.execute_script(
                "return Array.from(document.querySelectorAll('a,button')).map(function(b){var t=(b.textContent||'').trim().slice(0,14);var h=b.getAttribute('href')||b.getAttribute('onclick')||'';return t?(t+(h?(' → '+String(h).slice(0,40)):'')):null}).filter(Boolean).slice(0,40);")
        except Exception as e: info["buttons"] = "js오류:"+str(e)[:40]
        # /article/ 링크(글쓰기 진입 후보)
        try:
            info["article_links"] = d.execute_script(
                "return Array.from(document.querySelectorAll(\"a[href*='/article/'],a[href*='write'],a[href*='login'],a[href*='member']\")).map(function(a){return a.getAttribute('href')}).slice(0,30);")
        except Exception as e: info["article_links"] = "js오류:"+str(e)[:40]
        return info
    try:
        out["home"] = _grab(base, "홈")
        out["login"] = _grab(base + "/member/login.html", "로그인페이지")
        if url != base:
            out["target"] = _grab(url, "지정링크(글목록)")
        # 결과를 파일로 저장(대표님이 보여줄 수 있게)
        p = "cafe24_inspect.json"
        open(p, "w", encoding="utf-8").write(_json.dumps(out, ensure_ascii=False, indent=2))
        log("─" * 40)
        log(f"구조 분석 완료 → {p} 저장됨. 아래 요약:")
        for k, v in out.items():
            log(f"[{k}] title={str(v.get('title'))[:40]} url={str(v.get('url'))[:60]}")
            log(f"   inputs={v.get('inputs')}")
            log(f"   buttons(일부)={str(v.get('buttons'))[:200]}")
            log(f"   links={str(v.get('article_links'))[:200]}")
        log("─" * 40)
        log("이 출력을 캡처해 보내주시면 Claude가 이 사이트 로직에 맞게 코드를 맞춥니다.")
    except Exception as e:
        log(f"✗ 분석 예외: {str(e)[:140]}")
    finally:
        try: app.reset_driver()
        except Exception: pass


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="한 배치만 처리하고 종료")
    ap.add_argument("--workers", type=int, default=0, help="동시 발행 크롬 수(미지정=메모리 자동)")
    ap.add_argument("--idle", type=int, default=30, help="claim 없을 때 대기 초")
    ap.add_argument("--cafe24-test", dest="cafe24_test", default="", help="지정 Cafe24 URL에 로컬크롬 발행 테스트")
    ap.add_argument("--cafe24-inspect", dest="cafe24_inspect", default="", help="지정 Cafe24 사이트 구조 분석(로그인폼·글쓰기 진입 DOM 추출)")
    ap.add_argument("--id", dest="mb_id", default="", help="(선택) Cafe24 로그인 아이디 — 주면 로그인 발행 테스트")
    ap.add_argument("--pw", dest="mb_pass", default="", help="(선택) Cafe24 로그인 비번 — 명령줄 노출 주의, 테스트 후 창 닫기 권장")
    ap.add_argument("--headful", action="store_true", help="크롬 창을 보이게 실행 — Turnstile '사람 클릭 모드'(직원이 체크박스 클릭)에 필요")
    ap.add_argument("--discover", action="store_true", help="한국 IP 발굴 모드 — Google(크롬)+Bing 검색해 신규 게시판 URL을 서버로 전송")
    ap.add_argument("--batch", type=int, default=40, help="발굴 1사이클당 검색 쿼리 수(--discover)")
    a = ap.parse_args()
    if a.headful:
        os.environ["CHIRASHI_HEADFUL"] = "1"   # app.get_driver가 이 값을 보고 headless를 끈다(드라이버 생성 전에 설정)
    # ★노드 실행 모드(2026-10-23 대표님 '전처럼 발굴→가입→캡차→승격 다 해' 실측): 자율 유지보수가 노드 진입점을
    #   pc_queue.run(가입·캡차 없음, 'No signup or challenge solver')으로 바꿔 등록 사이트 비회원 발행만 하고
    #   ready 후보 승격(자동가입·캡차풀이)이 전부 멈췄음. 환경변수 PC_NODE_MODE로 선택:
    #     full(기본) = pc_node.run — 등록 사이트 발행 + 미등록 후보 claim→자동가입→캡차→발행테스트→승격(예전 방식).
    #     queue      = pc_queue.run — 서버 리뷰 큐만(자율AI 새 방식, 가입·캡차 없음).
    #   full이어도 서버가 claim으로 ready 후보를 내려줘야 승격함(서버 node_publish_all·claim 조건은 서버쪽 별도 수정).
    _mode=os.environ.get('PC_NODE_MODE','full').strip().lower()
    if a.discover or _mode=='discover':
        # 한국 IP 발굴 — Google(크롬)+Bing 검색으로 신규 게시판 수집. 발행노드와 별도 실행 가능(다른 터미널/PC).
        discover_run(once=a.once, idle=a.idle, batch=a.batch)
    elif a.cafe24_inspect:
        cafe24_inspect(a.cafe24_inspect)
    elif a.cafe24_test:
        cafe24_test(a.cafe24_test, mb_id=a.mb_id, mb_pass=a.mb_pass)
    elif _mode=='queue':
        from pc_queue import run as run_queue
        run_queue(once=a.once,idle=min(a.idle,10))
    else:
        # ★full(기본): 서버 claim-sites(서버 IP로 안 되는 허가 사이트) + claim(후보) 로컬 처리.
        #   (2026-11-09: else 분기도 pc_queue로 바뀌어 있어 full 모드가 죽어 있었음 — 원래대로 run()으로)
        run(once=a.once, workers=a.workers, idle=a.idle)
