"""
RISS 논문 크롤러 - "혈류제한운동" 검색 및 PDF 다운로드
=======================================================
사용법:
    python riss_crawler.py                    # 기본 (무료 논문만 다운로드, headless)
    python riss_crawler.py --pages 3          # 3페이지까지만 크롤링
    python riss_crawler.py --no-download      # 논문 목록만 수집
    python riss_crawler.py --keyword "키워드" # 다른 키워드로 검색

  [유료 논문 다운로드 - 대학교 프록시 인증]
    python riss_crawler.py --proxy "https://www-riss-kr.libra.cnu.ac.kr"
      → 브라우저에서 대학 도서관 프록시로 RISS에 로그인한 후,
        프록시 URL을 제공하면 유료 논문도 다운로드합니다.

  [유료 논문 다운로드 - RISS 계정 로그인]
    python riss_crawler.py --login --riss-id ID --riss-pw PW
"""

import os
import re
import csv
import sys
import time
import json
import argparse
import urllib.parse
from datetime import datetime

from selenium import webdriver
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import (
    TimeoutException,
    NoSuchElementException,
    StaleElementReferenceException,
)

# ── 설정 ──────────────────────────────────────────────
DEFAULT_KEYWORD = "혈류제한운동"
BASE_URL = "https://www.riss.kr"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(SCRIPT_DIR, "downloaded_papers")
RESULT_JSON = os.path.join(SCRIPT_DIR, "riss_crawl_results.json")
RESULT_CSV = os.path.join(SCRIPT_DIR, "riss_crawl_results.csv")
COOKIES_FILE = os.path.join(SCRIPT_DIR, "riss_cookies.json")


def build_search_url(keyword: str, page: int = 1, page_scale: int = 10,
                     base_url: str = None) -> str:
    base = base_url or BASE_URL
    start_count = (page - 1) * page_scale
    return (
        f"{base}/search/Search.do?"
        f"isDetailSearch=N&searchGubun=true&viewYn=OP"
        f"&query={urllib.parse.quote(keyword)}"
        f"&colName=re_a_kor&strSort=RANK"
        f"&pageScale={page_scale}&iStartCount={start_count}"
    )


def create_driver(headless: bool = False) -> webdriver.Chrome:
    """Chrome WebDriver 생성"""
    opts = Options()
    if headless:
        opts.add_argument("--headless=new")

    opts.add_argument("--no-sandbox")
    opts.add_argument("--disable-dev-shm-usage")
    opts.add_argument("--disable-gpu")
    opts.add_argument("--disable-popup-blocking")
    opts.add_argument("--window-size=1920,1080")
    opts.add_argument("--lang=ko-KR")
    opts.add_argument(
        "user-agent=Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )

    # 별도 사용자 프로필 (기존 Chrome과 충돌 방지) - GUI 모드에서만
    if not headless:
        import tempfile
        user_data_dir = tempfile.mkdtemp(prefix="riss_chrome_")
        opts.add_argument(f"--user-data-dir={user_data_dir}")

    # PDF 자동 다운로드 설정
    prefs = {
        "download.default_directory": DOWNLOAD_DIR,
        "download.prompt_for_download": False,
        "download.directory_upgrade": True,
        "plugins.always_open_pdf_externally": True,
    }
    opts.add_experimental_option("prefs", prefs)

    driver = webdriver.Chrome(options=opts)
    driver.implicitly_wait(3)
    return driver


def export_cookies_instruction(proxy_url: str):
    """브라우저에서 쿠키를 추출하는 방법 안내"""
    domain = urllib.parse.urlparse(proxy_url).netloc
    print()
    print("=" * 65)
    print("  [쿠키 추출 안내]")
    print("=" * 65)
    print()
    print("  1. 브라우저에서 대학 도서관을 통해 RISS에 로그인하세요:")
    print(f"     {proxy_url}")
    print()
    print("  2. 로그인 후, 브라우저에서 F12 → Console 탭을 열고")
    print("     아래 코드를 붙여넣고 Enter:")
    print()
    print("     copy(JSON.stringify(document.cookie.split('; ').map(c => {")
    print("       const [n,...v] = c.split('=');")
    print(f"       return {{name:n, value:v.join('='), domain:'{domain}'}}")
    print("     })))")
    print()
    print("  3. 클립보드에 복사된 내용을 아래 파일에 붙여넣기:")
    print(f"     {COOKIES_FILE}")
    print()
    print("  또는 터미널에 직접 붙여넣기 (Ctrl+V 후 Enter):")
    print("=" * 65)


def load_cookies_from_file() -> list:
    """저장된 쿠키 파일 로드"""
    if os.path.exists(COOKIES_FILE):
        with open(COOKIES_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def save_cookies_to_file(cookies: list):
    """쿠키를 파일로 저장"""
    with open(COOKIES_FILE, "w", encoding="utf-8") as f:
        json.dump(cookies, f, ensure_ascii=False, indent=2)


def _check_proxy_auth(driver, proxy_url: str) -> bool:
    """프록시 페이지를 로드하고 인증 상태를 확인"""
    driver.get(proxy_url)
    time.sleep(3)

    # alert 처리 (도서관 로그인 필요 알림 등)
    try:
        alert = driver.switch_to.alert
        alert_text = alert.text
        alert.accept()
        if "로그인" in alert_text:
            print(f"  [경고] 인증 실패: {alert_text}")
            return False
    except Exception:
        pass

    page_text = driver.find_element(By.TAG_NAME, "body").text
    if "로그아웃" in page_text or len(page_text) > 200:
        return True
    return False


def inject_proxy_cookies(driver, proxy_url: str) -> bool:
    """대학교 프록시 쿠키를 Selenium에 주입 (또는 네트워크 인증 시도)"""

    # 1) 먼저 쿠키 없이 프록시 접속 시도 (대학 네트워크 IP 인증)
    print("  프록시 접속 시도 중 (네트워크 인증)...")
    if _check_proxy_auth(driver, proxy_url):
        print("  네트워크 기반 프록시 인증 성공!")
        return True
    print("  네트워크 인증 안 됨 → 쿠키 인증 시도...")

    # 2) 저장된 쿠키 파일 확인
    cookies = load_cookies_from_file()

    # 3) 쿠키 파일 없으면 터미널 입력 시도 (대화형만)
    if not cookies:
        if sys.stdin.isatty():
            export_cookies_instruction(proxy_url)
            print()
            cookie_input = input("  쿠키 JSON을 붙여넣으세요 (없으면 Enter): ").strip()
            if cookie_input:
                try:
                    cookies = json.loads(cookie_input)
                    save_cookies_to_file(cookies)
                    print(f"  쿠키 저장 완료: {COOKIES_FILE}")
                except json.JSONDecodeError:
                    print("  [오류] 올바른 JSON 형식이 아닙니다.")
                    return False
            else:
                print("  쿠키 없이 진행합니다.")
                return False
        else:
            print(f"  [안내] 쿠키 파일이 없습니다: {COOKIES_FILE}")
            print(f"  쿠키 없이 진행합니다 (무료 논문만).")
            return False

    # 4) 쿠키 주입
    injected = 0
    for cookie in cookies:
        try:
            c = {
                "name": cookie["name"],
                "value": cookie["value"],
            }
            if "domain" in cookie:
                c["domain"] = cookie["domain"]
            driver.add_cookie(c)
            injected += 1
        except Exception:
            continue

    print(f"  쿠키 {injected}개 주입 완료")

    # 5) 새로고침 후 인증 확인
    if _check_proxy_auth(driver, proxy_url):
        print("  프록시 쿠키 인증 성공!")
        return True
    else:
        print("  [경고] 프록시 인증을 확인할 수 없습니다.")
        return False


def riss_login(driver, riss_id: str = None, riss_pw: str = None):
    """RISS 로그인 (자동 또는 수동)"""
    if not riss_id:
        print("  [건너뜀] RISS 로그인 정보 없음 - 무료 논문만 다운로드합니다.")
        return False

    login_url = "https://www.riss.kr/LoginRedirect.do?loginParameter=1"
    driver.get(login_url)
    time.sleep(2)

    try:
        id_input = driver.find_element(By.ID, "id")
        pw_input = driver.find_element(By.ID, "pw")
        id_input.clear()
        id_input.send_keys(riss_id)
        pw_input.clear()
        pw_input.send_keys(riss_pw)
        driver.find_element(By.CSS_SELECTOR, "input[type='submit']").click()
        time.sleep(3)
        print("  RISS 로그인 시도 완료")
    except Exception as e:
        print(f"  [경고] 로그인 실패: {e}")
        return False

    # 로그인 상태 확인
    driver.get("https://www.riss.kr/index.do")
    time.sleep(2)
    page_text = driver.find_element(By.TAG_NAME, "body").text
    if "로그아웃" in page_text or "마이페이지" in page_text:
        print("  로그인 상태 확인됨!")
        return True
    else:
        print("  [경고] 로그인 상태를 확인할 수 없습니다. 계속 진행합니다.")
        return False


def wait_for_page(driver, timeout=15):
    """페이지 완전 로딩 대기"""
    WebDriverWait(driver, timeout).until(
        lambda d: d.execute_script("return document.readyState") == "complete"
    )


def get_total_pages(driver) -> int:
    """페이지네이션에서 총 페이지 수 추출"""
    try:
        paging_links = driver.find_elements(By.CSS_SELECTOR, ".paging a")
        page_nums = []
        for link in paging_links:
            txt = link.text.strip()
            if txt.isdigit():
                page_nums.append(int(txt))
        if page_nums:
            return max(page_nums)
    except Exception:
        pass
    return 1


def extract_papers(driver) -> list:
    """현재 페이지에서 논문 정보 추출 (RISS HTML 구조 기반)"""
    papers = []
    items = driver.find_elements(By.CSS_SELECTOR, ".srchResultListW .cont")

    for item in items:
        try:
            paper = _extract_one(item)
            if paper and paper.get("title"):
                papers.append(paper)
        except StaleElementReferenceException:
            continue
        except Exception as e:
            print(f"    [경고] 추출 실패: {e}")
    return papers


def _extract_one(item) -> dict:
    """개별 논문 정보 추출"""
    paper = {}

    # ── 제목 & 상세 URL ──
    try:
        title_el = item.find_element(By.CSS_SELECTOR, "p.title a")
        paper["title"] = title_el.text.strip()
        paper["detail_url"] = title_el.get_attribute("href") or ""
    except NoSuchElementException:
        return {}

    if not paper["title"]:
        return {}

    # ── 저자 ──
    try:
        author_els = item.find_elements(By.CSS_SELECTOR, "span.writer a")
        paper["authors"] = ", ".join(a.text.strip() for a in author_els if a.text.strip())
    except Exception:
        paper["authors"] = ""

    # ── 발행기관 ──
    try:
        pub_el = item.find_element(By.CSS_SELECTOR, "span.assigned a")
        paper["publisher"] = pub_el.text.strip()
    except Exception:
        paper["publisher"] = ""

    # ── 연도 ──
    try:
        etc_el = item.find_element(By.CSS_SELECTOR, "p.etc")
        spans = etc_el.find_elements(By.TAG_NAME, "span")
        for span in spans:
            cls = span.get_attribute("class") or ""
            if not cls:  # class 없는 span = 연도 or 학술지
                txt = span.text.strip()
                if re.match(r"^(19|20)\d{2}$", txt):
                    paper["year"] = txt
                    break
        if "year" not in paper:
            year_match = re.search(r"(19|20)\d{2}", item.text)
            paper["year"] = year_match.group() if year_match else ""
    except Exception:
        paper["year"] = ""

    # ── 학술지명 & 권호 ──
    try:
        etc_el = item.find_element(By.CSS_SELECTOR, "p.etc")
        journal_links = etc_el.find_elements(
            By.CSS_SELECTOR, "a[href*='p_mat_type=3a11008f']"
        )
        if journal_links:
            paper["journal"] = journal_links[0].text.strip()
            if len(journal_links) > 1:
                paper["volume"] = journal_links[1].text.strip()
    except Exception:
        pass
    paper.setdefault("journal", "")
    paper.setdefault("volume", "")

    # ── 원문 링크 (무료/유료 구분) ──
    paper["fulltext_links"] = _extract_fulltext_links(item)
    paper["has_free_fulltext"] = any(
        link["access"] == "무료" for link in paper["fulltext_links"]
    )

    return paper


def _extract_fulltext_links(item) -> list:
    """openFulltext 링크 추출 및 무료/유료 구분"""
    links = []
    try:
        onclick_els = item.find_elements(By.CSS_SELECTOR, "a[onclick*='openFulltext']")
        for el in onclick_els:
            onclick = el.get_attribute("onclick") or ""
            # 무료/유료 판별 (이미지 alt 텍스트로 구분)
            access = "유료"
            try:
                img = el.find_element(By.TAG_NAME, "img")
                alt = img.get_attribute("alt") or ""
                if "무료" in alt:
                    access = "무료"
            except NoSuchElementException:
                pass

            # openFulltext 파라미터 추출
            match = re.search(
                r"openFulltext\('([^']+)',\s*'([^']+)',\s*'([^']+)',\s*'([^']+)',\s*'([^']+)'",
                onclick,
            )
            if match:
                links.append({
                    "control_no": match.group(1),
                    "p1": match.group(2),
                    "p2": match.group(3),
                    "p3": match.group(4),
                    "type_code": match.group(5),
                    "access": access,
                    "onclick": onclick,
                })
    except Exception:
        pass
    return links


def _wait_for_download(timeout=15) -> list:
    """다운로드 폴더에서 새로 생성된 파일 감지"""
    before = set(os.listdir(DOWNLOAD_DIR)) if os.path.exists(DOWNLOAD_DIR) else set()
    end_time = time.time() + timeout
    while time.time() < end_time:
        time.sleep(1)
        current = set(os.listdir(DOWNLOAD_DIR))
        new_files = current - before
        # .crdownload (chrome 임시) 파일 제외
        completed = [f for f in new_files if not f.endswith(".crdownload")]
        if completed:
            return completed
    return []


def _close_extra_windows(driver, keep_window):
    """원래 창 외의 모든 창 닫기"""
    try:
        handles = driver.window_handles
    except Exception:
        return  # driver가 응답하지 않으면 포기
    for w in handles:
        if w != keep_window:
            try:
                driver.switch_to.window(w)
                driver.close()
            except Exception:
                pass
    try:
        driver.switch_to.window(keep_window)
    except Exception:
        pass


def _dismiss_alerts(driver):
    """alert 팝업 모두 닫기"""
    for _ in range(3):
        try:
            alert = driver.switch_to.alert
            alert.accept()
            time.sleep(0.5)
        except Exception:
            break


def _wait_for_external_site(driver, timeout=15):
    """RISS 리다이렉트가 완료되어 외부사이트 URL로 변경될 때까지 대기"""
    # openFullText.do / UrlLoad.do 는 중간 리다이렉트 URL
    # FullTextDownload.do 는 RISS 자체 다운로드 → 최종 목적지로 취급
    redirect_patterns = ["openFullText.do", "UrlLoad.do", "about:blank"]
    end_time = time.time() + timeout
    while time.time() < end_time:
        try:
            _dismiss_alerts(driver)
            url = driver.current_url
            if url and not any(p in url for p in redirect_patterns):
                wait_for_page(driver)
                return url
        except Exception:
            pass
        time.sleep(1)
    try:
        return driver.current_url
    except Exception:
        return ""


def _detect_site(url: str) -> str:
    """URL로 사이트 종류 판별"""
    if "kci.go.kr" in url:
        return "kci"
    elif "scienceon" in url or "kisti.re.kr" in url:
        return "scienceon"
    elif "kstudy.com" in url or "kiss." in url:
        return "kiss"
    elif "dbpia" in url:
        return "dbpia"
    elif "earticle" in url:
        return "earticle"
    elif "kyobobook" in url or "scholar.dkyobobook" in url:
        return "kyobo"
    elif "dcollection.net" in url:
        return "dcollection"
    elif "riss.kr" in url:
        return "riss"
    return "unknown"


def try_download_pdf(driver, paper: dict, idx: int, include_paid: bool = False) -> str:
    """PDF 다운로드 (RISS → 외부사이트 → PDF)"""
    all_links = paper.get("fulltext_links", [])
    if not all_links:
        return "no_link"

    if include_paid:
        target_links = sorted(all_links, key=lambda x: 0 if x["access"] == "무료" else 1)
    else:
        target_links = [ft for ft in all_links if ft["access"] == "무료"]
        if not target_links:
            return "유료_only"

    original_window = driver.current_window_handle
    before_files = set(os.listdir(DOWNLOAD_DIR)) if os.path.exists(DOWNLOAD_DIR) else set()

    for ft_link in target_links:
        try:
            detail_url = paper.get("detail_url", "")
            if not detail_url:
                continue

            # 1) RISS 상세페이지를 새 탭에서 열기
            driver.execute_script("window.open(arguments[0], '_blank');", detail_url)
            time.sleep(2)

            if len(driver.window_handles) <= 1:
                continue
            detail_window = driver.window_handles[-1]
            driver.switch_to.window(detail_window)
            wait_for_page(driver)
            _dismiss_alerts(driver)
            time.sleep(1)

            # 2) openFulltext 실행 → 외부사이트 새 창 열기
            handles_before = set(driver.window_handles)
            try:
                driver.execute_script(ft_link["onclick"])
            except Exception:
                _close_extra_windows(driver, original_window)
                continue
            time.sleep(3)
            _dismiss_alerts(driver)

            # 3) 새 창(외부사이트) 감지 및 전환
            handles_after = set(driver.window_handles)
            new_handles = handles_after - handles_before

            if new_handles:
                # 새 창이 열림 → 전환
                ext_window = list(new_handles)[0]
                driver.switch_to.window(ext_window)
            else:
                # 새 창 안 열림 → 현재 창에서 리다이렉트 확인
                ext_window = detail_window

            # 4) 외부사이트 리다이렉트 완료 대기
            current_url = _wait_for_external_site(driver, timeout=15)
            site = _detect_site(current_url)

            downloaded = False

            # 5) 사이트별 PDF 다운로드
            if site == "kci":
                downloaded = _download_from_kci(driver)
            elif site == "scienceon":
                downloaded = _download_from_scienceon(driver)
            elif site == "kiss":
                downloaded = _download_from_kiss(driver)
            elif site == "dbpia":
                downloaded = _download_from_dbpia(driver)
            elif site == "earticle":
                downloaded = _download_from_earticle(driver)
            elif site == "dcollection":
                downloaded = _download_from_dcollection(driver)
            elif site == "riss":
                downloaded = _download_from_riss_direct(driver)

            if not downloaded and site not in ("unknown", "riss"):
                downloaded = _download_generic(driver)

            if not downloaded:
                print(f"         → [{site}] 다운로드 실패: {current_url[:80]}")

            # 6) 열린 탭 정리
            _close_extra_windows(driver, original_window)

            if downloaded:
                # 실제 파일이 다운로드되었는지 검증 (최대 8초 대기)
                for _ in range(8):
                    time.sleep(1)
                    current_files = set(os.listdir(DOWNLOAD_DIR))
                    new_files = [f for f in (current_files - before_files)
                                 if not f.endswith(".crdownload")]
                    if new_files:
                        _rename_downloaded(new_files[0], paper, idx)
                        return "downloaded"
                # 파일 없으면 실패로 처리하고 다음 링크 시도
                continue

        except Exception as e:
            err_msg = str(e)
            if "ReadTimeoutError" in err_msg or "MaxRetryError" in err_msg:
                print(f"         → [경고] Chrome 타임아웃 - 복구 중...")
                raise  # crawl_riss에서 Chrome 재시작 처리
            print(f"         → [오류] {e}")
            _close_extra_windows(driver, original_window)
            continue

    _close_extra_windows(driver, original_window)
    return "no_btn"


# ─────────────────────────────────────────────────────────
# 사이트별 PDF 다운로드 핸들러
# ─────────────────────────────────────────────────────────

def _download_from_kci(driver) -> bool:
    """KCI (kci.go.kr) 사이트에서 PDF 다운로드"""
    try:
        _dismiss_alerts(driver)
        time.sleep(2)
        src = driver.page_source
        current_url = driver.current_url

        # 1) fncDown('KCI_FI...') 호출 패턴 (가장 일반적)
        match = re.search(r"fncDown\('([^']+)'\)", src)
        if match:
            file_id = match.group(1)
            driver.execute_script(f"fncDown('{file_id}');")
            time.sleep(5)
            return True

        # 2) fncDown 버튼 클릭
        download_btns = driver.find_elements(By.CSS_SELECTOR, "a[onclick*='fncDown']")
        if download_btns:
            download_btns[0].click()
            time.sleep(5)
            return True

        # 3) KCI artiId 추출 → 직접 다운로드 iframe URL 구성
        #    fncDown 함수는 정의되어 있지만 호출 버튼이 없는 경우 (로그인 필요)
        #    artiId로 KCI 원문 다운로드 URL을 직접 시도
        arti_match = re.search(r'artiId=([A-Z]+\d+)', current_url)
        if not arti_match:
            arti_match = re.search(r'artiId=([A-Z]+\d+)', src)
        if arti_match:
            arti_id = arti_match.group(1)
            # KCI 원문 파일ID는 보통 artiId에서 ART→KCI_FI 패턴
            file_id_guess = arti_id.replace("ART", "KCI_FI")
            try:
                download_url = (
                    f"https://www.kci.go.kr/kciportal/ci/sereArticleSearch/"
                    f"ciSereArtiOrteServHistIFrame.kci?"
                    f"sereArticleSearchBean.artiId={arti_id}"
                    f"&sereArticleSearchBean.orteFileId={file_id_guess}"
                )
                driver.get(download_url)
                time.sleep(5)
                return True
            except Exception:
                pass

        # 4) goOrgFullText / goFullText 함수 (원문제공기관 링크)
        for func_name in ["goOrgFullText", "goFullText"]:
            func_match = re.search(rf"{func_name}\('([^']+)'\)", src)
            if func_match:
                try:
                    orig_handles = set(driver.window_handles)
                    driver.execute_script(f"{func_name}('{func_match.group(1)}');")
                    time.sleep(4)
                    new_handles = set(driver.window_handles) - orig_handles
                    if new_handles:
                        driver.switch_to.window(list(new_handles)[0])
                        time.sleep(2)
                        if _download_generic(driver):
                            return True
                except Exception:
                    pass

        # 5) KCI 원문 PDF iframe
        iframes = driver.find_elements(By.TAG_NAME, "iframe")
        for iframe in iframes:
            isrc = iframe.get_attribute("src") or ""
            if ".pdf" in isrc or "download" in isrc or "fileDown" in isrc:
                driver.get(isrc)
                time.sleep(5)
                return True

        # 6) 직접 PDF/다운로드 링크
        for selector in [
            "a[href*='fileDown']", "a[href*='download']", "a[href*='.pdf']",
            "a.btn-download", "a[class*='down']", "button[class*='down']",
            "a[onclick*='fileDown']", "a[onclick*='download']",
        ]:
            btns = driver.find_elements(By.CSS_SELECTOR, selector)
            for btn in btns:
                href = btn.get_attribute("href") or ""
                text = btn.text.strip()
                onclick = btn.get_attribute("onclick") or ""
                combined = (href + text + onclick).lower()
                if any(kw in combined for kw in ["pdf", "down", "원문", "file"]):
                    btn.click()
                    time.sleep(5)
                    return True

        # 7) 텍스트 기반 링크
        for link in driver.find_elements(By.TAG_NAME, "a"):
            text = link.text.strip()
            if text in ["원문보기", "원문받기", "PDF 다운로드", "다운로드", "PDF",
                         "원문", "Full Text", "FullText"]:
                link.click()
                time.sleep(5)
                return True

    except Exception:
        pass
    return False


def _download_from_scienceon(driver) -> bool:
    """ScienceON (scienceon.kisti.re.kr) 사이트에서 PDF 다운로드"""
    try:
        _dismiss_alerts(driver)
        current_url = driver.current_url

        # 1) originalView 페이지 → iframe src에서 PDF 직접 다운로드
        if "originalView" in current_url:
            iframes = driver.find_elements(By.TAG_NAME, "iframe")
            for iframe in iframes:
                isrc = iframe.get_attribute("src") or ""
                if "orgDocDown" in isrc or ".pdf" in isrc:
                    driver.get(isrc)
                    time.sleep(5)
                    return True

        src = driver.page_source

        # 2) fncOrgDown 버튼
        btns = driver.find_elements(By.CSS_SELECTOR, "a[onclick*='fncOrgDown']")
        if btns:
            orig_handles = set(driver.window_handles)
            driver.execute_script(btns[0].get_attribute("onclick"))
            time.sleep(3)

            new_handles = set(driver.window_handles) - orig_handles
            if new_handles:
                driver.switch_to.window(list(new_handles)[0])
                time.sleep(2)
                # originalView iframe 확인
                iframes = driver.find_elements(By.TAG_NAME, "iframe")
                for iframe in iframes:
                    isrc = iframe.get_attribute("src") or ""
                    if "orgDocDown" in isrc or ".pdf" in isrc:
                        driver.get(isrc)
                        time.sleep(5)
                        return True
            return True

        # 3) meta 태그 pdf_url
        pdf_meta = re.search(r'pdf_url"\s+content="([^"]+)"', src)
        if pdf_meta:
            pdf_url = pdf_meta.group(1).replace("&amp;", "&")
            driver.get(pdf_url)
            time.sleep(3)
            iframes = driver.find_elements(By.TAG_NAME, "iframe")
            for iframe in iframes:
                isrc = iframe.get_attribute("src") or ""
                if "orgDocDown" in isrc or ".pdf" in isrc:
                    driver.get(isrc)
                    time.sleep(5)
                    return True

        # 4) 직접 다운로드 링크
        for link in driver.find_elements(By.TAG_NAME, "a"):
            href = link.get_attribute("href") or ""
            text = link.text.strip()
            if "orgDocDown" in href or ("원문" in text and "보기" in text):
                link.click()
                time.sleep(5)
                return True

    except Exception:
        pass
    return False


def _download_from_kiss(driver) -> bool:
    """KISS (kiss.kstudy.com) 사이트에서 PDF 다운로드
    pdfDown(key) → /Down/Download?keyn={key} → kisspdf.kstudy.com/File/Down
    """
    try:
        _dismiss_alerts(driver)
        current_url = driver.current_url

        # 1) article key 추출 (URL 또는 hidden input)
        article_key = None
        key_match = re.search(r'[?&]key=(\d+)', current_url)
        if key_match:
            article_key = key_match.group(1)
        else:
            try:
                article_key = driver.find_element(By.ID, "Article").get_attribute("value")
            except Exception:
                pass

        if not article_key:
            # URL에서 key를 추출 못하면 페이지 소스에서 찾기
            src = driver.page_source
            key_match = re.search(r'id="Article"\s+value="(\d+)"', src)
            if key_match:
                article_key = key_match.group(1)

        if article_key:
            # 2) pdfDown API 호출 (2단계: 토큰 발급 → PDF 다운로드)
            result = driver.execute_script(f"""
                var result = null;
                try {{
                    $.ajax({{
                        url: '/Down/Download?keyn={article_key}',
                        type: 'POST',
                        dataType: 'json',
                        contentType: 'application/json; charset=utf-8',
                        async: false
                    }}).done(function(data) {{
                        result = data;
                    }}).fail(function() {{
                        result = {{'resultCode': 'Fail'}};
                    }});
                }} catch(e) {{
                    result = {{'resultCode': 'Error', 'msg': e.message}};
                }}
                return result;
            """)

            if result and str(result.get('resultCode', '')).lower() == 'success':
                down_token = result.get('down', '')
                code = result.get('code', '')
                if down_token and code:
                    pdf_url = f"https://kisspdf.kstudy.com/File/Down?keyn={down_token}&code={code}"
                    driver.get(pdf_url)
                    time.sleep(5)
                    return True

            # 3) pdfDown JavaScript 직접 호출 시도
            try:
                driver.execute_script(f"pdfDown('{article_key}');")
                time.sleep(5)
                # pdfDown이 location.href 변경하므로 다운로드 될 수 있음
                return True
            except Exception:
                pass

        # 4) 가격 버튼(₩ 0 = 무료) 클릭 시도
        try:
            price_btns = driver.find_elements(By.CSS_SELECTOR, "button.btn.btn_main")
            for btn in price_btns:
                text = btn.text.strip()
                if "₩ 0" in text or "0" == text:
                    btn.click()
                    time.sleep(3)
                    return True
        except Exception:
            pass

        # 5) 미리보기 → PDF URL 추출 시도
        if article_key:
            try:
                preview_html = driver.execute_script(f"""
                    var html = '';
                    $.ajax({{
                        url: '/Detail/PreView?wd=1920&ht=1080&keyn={article_key}',
                        type: 'GET',
                        async: false,
                        success: function(data) {{ html = data; }}
                    }});
                    return html;
                """)
                if preview_html:
                    pdf_match = re.search(
                        r'"url"\s*:\s*"(https://kisspdf\.kstudy\.com/File/Preview\?[^"]+)"',
                        preview_html
                    )
                    if pdf_match:
                        preview_pdf_url = pdf_match.group(1)
                        driver.get(preview_pdf_url)
                        time.sleep(5)
                        return True
            except Exception:
                pass

    except Exception:
        pass
    return False


def _download_from_dbpia(driver) -> bool:
    """DBpia 사이트에서 PDF 다운로드"""
    try:
        _dismiss_alerts(driver)
        time.sleep(2)

        # 1) DBpia 원문보기/다운로드 버튼
        for selector in [
            "a.btn_download", "a[class*='download']",
            "button[class*='download']", "a[href*='download']",
            "a[href*='pdf']", "a[onclick*='download']",
            "a[onclick*='pdf']", "a.btn-fulltext",
        ]:
            btns = driver.find_elements(By.CSS_SELECTOR, selector)
            for btn in btns:
                text = btn.text.strip()
                href = btn.get_attribute("href") or ""
                if any(kw in (text + href).lower() for kw in
                       ["pdf", "download", "원문", "내려받기", "다운로드", "열람"]):
                    btn.click()
                    time.sleep(5)
                    return True

        # 2) 텍스트 기반 링크 탐색
        for link in driver.find_elements(By.TAG_NAME, "a"):
            text = link.text.strip()
            if any(kw in text for kw in ["원문보기", "원문 받기", "PDF", "다운로드", "내려받기"]):
                link.click()
                time.sleep(5)
                return True

        # 3) 버튼 요소
        for btn in driver.find_elements(By.TAG_NAME, "button"):
            text = btn.text.strip()
            if any(kw in text for kw in ["원문보기", "PDF", "다운로드"]):
                btn.click()
                time.sleep(5)
                return True

    except Exception:
        pass
    return False


def _download_from_earticle(driver) -> bool:
    """eArticle (earticle.net) 사이트에서 PDF 다운로드"""
    try:
        _dismiss_alerts(driver)
        time.sleep(2)

        # 1) 원문 다운로드 버튼
        for selector in [
            "a[href*='download']", "a[href*='.pdf']",
            "a[onclick*='download']", "a[onclick*='pdf']",
            "a.btn-download", "a[class*='down']",
        ]:
            btns = driver.find_elements(By.CSS_SELECTOR, selector)
            for btn in btns:
                text = btn.text.strip()
                href = btn.get_attribute("href") or ""
                if any(kw in (text + href).lower() for kw in
                       ["pdf", "down", "원문", "full"]):
                    btn.click()
                    time.sleep(5)
                    return True

        # 2) 텍스트 링크
        for link in driver.find_elements(By.TAG_NAME, "a"):
            text = link.text.strip()
            if any(kw in text for kw in ["원문보기", "원문받기", "PDF", "다운로드"]):
                link.click()
                time.sleep(5)
                return True

    except Exception:
        pass
    return False


def _download_from_dcollection(driver) -> bool:
    """scholar.dcollection.net 학위논문 PDF 다운로드
    orgView 페이지는 location.replace로 즉시 리다이렉트하므로
    urllib로 HTML을 가져와 PDF URL을 추출한다.
    """
    try:
        _dismiss_alerts(driver)
        current_url = driver.current_url

        # Case 1: 이미 PDF URL로 리다이렉트됨 (Chrome 자동 다운로드)
        if "/public_resource/pdf/" in current_url and ".pdf" in current_url:
            time.sleep(5)
            return True

        # Case 2: orgView 페이지 → urllib로 HTML 가져와서 PDF URL 추출
        orgview_url = current_url
        if "/common/orgView/" not in orgview_url:
            # 상세페이지에서 orgView URL 구성
            item_match = re.search(r'/(\d{12,})', current_url)
            if item_match:
                base = urllib.parse.urlparse(current_url)
                orgview_url = f"{base.scheme}://{base.netloc}/common/orgView/{item_match.group(1)}"

        if "/common/orgView/" in orgview_url or "/orgView/" in orgview_url:
            # urllib로 HTML 가져오기 (JS 실행 안 됨 → 리다이렉트 안 됨)
            from urllib.request import urlopen, Request
            req = Request(orgview_url, headers={
                'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) Chrome/120.0.0.0'
            })
            resp = urlopen(req, timeout=10)
            html = resp.read().decode('utf-8', errors='ignore')

            # DRM 체크
            drm_match = re.search(r"var\s+drm\s*=\s*'(\w)'", html)
            if drm_match and drm_match.group(1) == 'Y':
                print("         → [dcollection] DRM 보호 문서")
                return False

            # location.replace에서 PDF 경로 추출
            pdf_match = re.search(
                r"location\.replace\('(/public_resource/pdf/[^']+)'", html
            )
            if pdf_match:
                pdf_path = pdf_match.group(1)
                base = urllib.parse.urlparse(orgview_url)
                pdf_url = f"{base.scheme}://{base.netloc}{pdf_path}"
                driver.get(pdf_url)
                time.sleep(5)
                return True

        # Case 3: 상세페이지에서 원문보기 링크 찾기
        try:
            for link in driver.find_elements(By.TAG_NAME, "a"):
                text = link.text.strip()
                href = link.get_attribute("href") or ""
                onclick = link.get_attribute("onclick") or ""
                if "원문보기" in text or "orgView" in href or "orgView" in onclick:
                    if "orgView" in href and "javascript:" not in href:
                        driver.get(href)
                    else:
                        link.click()
                    time.sleep(3)
                    return _download_from_dcollection(driver)
        except Exception:
            pass

    except Exception:
        pass
    return False


def _download_from_riss_direct(driver) -> bool:
    """RISS 자체 원문 다운로드 (학위논문 등)"""
    try:
        _dismiss_alerts(driver)
        current_url = driver.current_url

        # 1) FullTextDownload.do URL → 이미 다운로드 엔드포인트에 도달
        #    Chrome이 자동으로 PDF를 다운로드해야 함
        if "FullTextDownload.do" in current_url:
            time.sleep(5)
            return True

        # 2) fulltextDownload 함수 호출 시도
        src = driver.page_source
        match = re.search(r"fulltextDownload\('([^']+)'\)", src)
        if match:
            driver.execute_script(f"fulltextDownload('{match.group(1)}');")
            time.sleep(5)
            return True

        # 3) 원문보기 버튼
        for link in driver.find_elements(By.CSS_SELECTOR, "a[onclick*='fulltextDownload']"):
            link.click()
            time.sleep(5)
            return True

        # 4) PDF 직접 링크
        for link in driver.find_elements(By.CSS_SELECTOR, "a[href*='.pdf']"):
            href = link.get_attribute("href") or ""
            if ".pdf" in href:
                link.click()
                time.sleep(5)
                return True

    except Exception:
        pass
    return False


def _download_generic(driver) -> bool:
    """일반 사이트에서 PDF 다운로드 시도"""
    try:
        # 1) PDF 직접 링크
        pdf_links = driver.find_elements(
            By.CSS_SELECTOR, "a[href$='.pdf'], a[href*='download']"
        )
        for link in pdf_links:
            href = link.get_attribute("href") or ""
            if ".pdf" in href.lower() or "download" in href.lower():
                link.click()
                time.sleep(5)
                return True

        # 2) 텍스트 기반
        for link in driver.find_elements(By.TAG_NAME, "a"):
            text = link.text.strip()
            if any(kw in text for kw in ["원문", "다운로드", "PDF", "내려받기"]):
                link.click()
                time.sleep(5)
                return True
    except Exception:
        pass
    return False


def _rename_downloaded(filename: str, paper: dict, idx: int):
    """다운로드된 파일 이름을 논문 제목으로 변경"""
    old_path = os.path.join(DOWNLOAD_DIR, filename)
    ext = os.path.splitext(filename)[1] or ".pdf"
    title_clean = re.sub(r'[<>:"/\\|?*]', '_', paper.get("title", ""))
    title_clean = re.sub(r'\s+', ' ', title_clean).strip()[:100]
    year = paper.get("year", "")
    new_name = f"{idx:03d}_{year}_{title_clean}{ext}"
    new_path = os.path.join(DOWNLOAD_DIR, new_name)
    try:
        os.rename(old_path, new_path)
    except Exception:
        pass


def save_results(papers: list):
    """JSON 및 CSV로 결과 저장"""
    # JSON
    serializable = []
    for p in papers:
        s = {k: v for k, v in p.items() if k != "fulltext_links"}
        s["fulltext_count"] = len(p.get("fulltext_links", []))
        s["free_fulltext"] = p.get("has_free_fulltext", False)
        serializable.append(s)

    with open(RESULT_JSON, "w", encoding="utf-8") as f:
        json.dump(serializable, f, ensure_ascii=False, indent=2)

    # CSV
    with open(RESULT_CSV, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow([
            "번호", "제목", "저자", "발행기관", "학술지",
            "권호", "연도", "무료원문", "상세URL", "다운로드상태",
        ])
        for p in papers:
            writer.writerow([
                p.get("index", ""),
                p.get("title", ""),
                p.get("authors", ""),
                p.get("publisher", ""),
                p.get("journal", ""),
                p.get("volume", ""),
                p.get("year", ""),
                "O" if p.get("has_free_fulltext") else "X",
                p.get("detail_url", ""),
                p.get("download_status", ""),
            ])


def crawl_riss(keyword: str = DEFAULT_KEYWORD, max_pages: int = None,
               headless: bool = False, download_pdf: bool = True,
               login_mode: bool = False, riss_id: str = None, riss_pw: str = None,
               proxy_url: str = None):
    """RISS 크롤링 메인"""
    # 프록시 모드면 유료 포함
    include_paid = login_mode or bool(proxy_url)
    active_base_url = proxy_url.rstrip("/") if proxy_url else BASE_URL

    print("=" * 65)
    print(f"  RISS 논문 크롤러")
    print(f"  키워드: '{keyword}'")
    if proxy_url:
        print(f"  모드: 대학교 프록시 (유료 포함)")
        print(f"  프록시: {proxy_url}")
    elif login_mode:
        print(f"  모드: RISS 로그인 (유료 포함)")
    else:
        print(f"  모드: 기본 (무료만)")
    print(f"  시작: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 65)

    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    print(f"\n  PDF 저장 폴더: {DOWNLOAD_DIR}")

    if login_mode and not riss_id and not proxy_url:
        display = os.environ.get("DISPLAY", "")
        if not display:
            print("  [알림] GUI 디스플레이가 없습니다.")
            print("  --riss-id / --riss-pw 또는 --proxy 옵션을 사용하세요.")
            if not riss_id:
                riss_id = input("  RISS 아이디 (Enter=건너뛰기): ").strip()
                if riss_id:
                    import getpass
                    riss_pw = getpass.getpass("  비밀번호: ").strip()
            headless = True
        else:
            headless = False

    # 프록시 모드는 항상 headless 가능
    if proxy_url:
        headless = True

    print("  Chrome 드라이버 초기화 중...")
    driver = create_driver(headless=headless)
    all_papers = []

    try:
        # 프록시 쿠키 인증
        if proxy_url:
            auth_ok = inject_proxy_cookies(driver, proxy_url)
            if not auth_ok:
                print("  [알림] 프록시 인증 없이 진행합니다 (무료 논문만).")
                include_paid = False
                active_base_url = BASE_URL
        # RISS 로그인
        elif login_mode:
            riss_login(driver, riss_id, riss_pw)

        # 첫 페이지 접속
        first_url = build_search_url(keyword, page=1, base_url=active_base_url)
        print(f"  검색 페이지 접속 중...")
        driver.get(first_url)
        wait_for_page(driver)
        time.sleep(3)

        total_pages = get_total_pages(driver)
        if max_pages:
            total_pages = min(total_pages, max_pages)
        print(f"  총 페이지: {total_pages}\n")

        for page in range(1, total_pages + 1):
            print(f"  ── 페이지 {page}/{total_pages} ──")

            if page > 1:
                driver.get(build_search_url(keyword, page=page, base_url=active_base_url))
                wait_for_page(driver)
                time.sleep(2)

            papers = extract_papers(driver)
            print(f"  {len(papers)}개 논문 발견")

            for paper in papers:
                paper["page"] = page
                paper["index"] = len(all_papers) + 1
                title_short = (paper["title"][:55] + "...") if len(paper["title"]) > 55 else paper["title"]
                free_mark = " [무료원문]" if paper.get("has_free_fulltext") else ""
                print(f"    {paper['index']:3d}. [{paper.get('year','')}] {title_short}{free_mark}")

                if download_pdf:
                    try:
                        status = try_download_pdf(driver, paper, paper["index"],
                                                  include_paid=include_paid)
                    except Exception as dl_err:
                        err_msg = str(dl_err)
                        if "ReadTimeoutError" in err_msg or "MaxRetryError" in err_msg:
                            print(f"         → [복구] Chrome 재시작 중...")
                            try:
                                driver.quit()
                            except Exception:
                                pass
                            driver = create_driver(headless=headless)
                            driver.get(build_search_url(keyword, page=page,
                                                        base_url=active_base_url))
                            wait_for_page(driver)
                            time.sleep(2)
                            status = "chrome_crash"
                        else:
                            status = "error"
                    paper["download_status"] = status
                    if status == "downloaded":
                        print(f"         → PDF 다운로드 완료")
                    elif status == "유료_only":
                        if include_paid:
                            print(f"         → 유료 다운로드 실패 (기관인증 확인 필요)")
                        else:
                            print(f"         → 유료 (--proxy 또는 --login 으로 다운로드 가능)")
                    elif status == "chrome_crash":
                        print(f"         → Chrome 복구 완료 (이 논문 건너뜀)")
                else:
                    paper["download_status"] = "skip"

                all_papers.append(paper)

            time.sleep(1)

        # 결과 저장
        save_results(all_papers)

        # 요약
        free_count = sum(1 for p in all_papers if p.get("has_free_fulltext"))
        downloaded_count = sum(1 for p in all_papers if p.get("download_status") == "downloaded")
        pdf_files = [f for f in os.listdir(DOWNLOAD_DIR) if f.lower().endswith(".pdf")]

        print(f"\n{'=' * 65}")
        print(f"  크롤링 완료!")
        print(f"  총 논문 수: {len(all_papers)}건")
        print(f"  무료 원문 있음: {free_count}건")
        print(f"  다운로드 시도 성공: {downloaded_count}건")
        print(f"  다운로드 폴더 PDF 수: {len(pdf_files)}개")
        print(f"  결과 파일: {RESULT_JSON}")
        print(f"              {RESULT_CSV}")
        print(f"  종료: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        print("=" * 65)

        return all_papers

    except KeyboardInterrupt:
        print("\n  [중단] 사용자에 의해 중단됨")
        save_results(all_papers)
        return all_papers

    except Exception as e:
        print(f"\n  [오류] {e}")
        import traceback
        traceback.print_exc()
        save_results(all_papers)
        return all_papers

    finally:
        driver.quit()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="RISS 논문 크롤러")
    parser.add_argument("--keyword", type=str, default=DEFAULT_KEYWORD, help="검색 키워드")
    parser.add_argument("--pages", type=int, default=None, help="최대 페이지 수")
    parser.add_argument("--headless", action="store_true", help="헤드리스 모드")
    parser.add_argument("--no-download", action="store_true", help="PDF 다운로드 안 함")
    parser.add_argument("--login", action="store_true",
                        help="로그인 모드 (유료 논문 포함 다운로드)")
    parser.add_argument("--riss-id", type=str, default=None,
                        help="RISS 아이디 (자동 로그인용)")
    parser.add_argument("--riss-pw", type=str, default=None,
                        help="RISS 비밀번호 (자동 로그인용)")
    parser.add_argument("--proxy", type=str, default=None,
                        help="대학교 프록시 RISS URL (예: https://www-riss-kr.libra.cnu.ac.kr)")
    args = parser.parse_args()

    crawl_riss(
        keyword=args.keyword,
        max_pages=args.pages,
        headless=args.headless,
        download_pdf=not args.no_download,
        login_mode=args.login,
        riss_id=args.riss_id,
        riss_pw=args.riss_pw,
        proxy_url=args.proxy,
    )
